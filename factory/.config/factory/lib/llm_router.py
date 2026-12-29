"""Multi-provider Flash LLM router with SQLite circuit breaker and deterministic fail-closed fallback.

Default provider order (matching Hermes / Pi Team conventions):
  1. opencode-go / deepseek-v4.1-flash (OPENCODE_GO_API_KEY, OPENCODE_GO_BASE_URL)
  2. deepseek    / deepseek-flash      (DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL)
  3. Deterministic fail-closed (caller handles `FlashRouteResult.ok == False`)
"""

from __future__ import annotations

from dataclasses import dataclass, field
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .jev_questions import DEFAULT_CONFIG_DIR, read_secure_env_key
from .ledger import FactoryLedger
from .telemetry import record_llm_usage

DEFAULT_ENV_PATHS: tuple[Path, ...] = (
    DEFAULT_CONFIG_DIR / ".env",
    Path.home() / ".hermes" / ".env",
)

DEFAULT_OPENCODE_BASE_URL = "https://opencode.ai/zen/go/v1"
DEFAULT_OPENCODE_MODEL = "deepseek-v4.1-flash"
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_DEEPSEEK_MODEL = "deepseek-flash"

DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_CIRCUIT_COOLDOWN_S = 600.0
DEFAULT_REQUEST_TIMEOUT_S = 30.0

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)


def _strip_code_fences(text: str) -> str:
    stripped = text.strip()
    m = _CODE_FENCE_RE.match(stripped)
    if m:
        return m.group(1).strip()
    return stripped


def _read_env_or_secure_files(key_name: str, *, env_paths: Sequence[Path] | None = None) -> str:
    from_env = os.environ.get(key_name, "").strip()
    if from_env:
        return from_env
    paths = tuple(env_paths) if env_paths is not None else DEFAULT_ENV_PATHS
    for path in paths:
        val = read_secure_env_key(key_name, env_path=path)
        if val:
            return val
    return ""


def _normalize_chat_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    if cleaned == "https://api.deepseek.com":
        return f"{cleaned}/v1/chat/completions"
    return f"{cleaned}/chat/completions"


def _has_socks_proxy(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = str(environ.get(key) or "").strip().lower()
        if val.startswith("socks"):
            return True
    return False


def _curl_escape(value: str) -> str:
    cleaned = value.replace("\r", "").replace("\n", "")
    return cleaned.replace("\\", "\\\\").replace('"', '\\"')


def request_bytes_with_socks_fallback(
    method: str,
    url: str,
    headers: dict[str, str],
    timeout: float,
    *,
    body_bytes: bytes | None = None,
    max_bytes: int | None = None,
    follow_redirects: bool = True,
    max_redirs: int = 5,
) -> bytes:
    """Send an HTTP request returning raw bytes, falling back to curl when a SOCKS proxy is configured."""
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {scheme!r}")
    limit = int(max_bytes) if (max_bytes is not None and max_bytes >= 0) else None
    if _has_socks_proxy() and shutil.which("curl"):
        tmp_path: Path | None = None
        try:
            cfg_lines = [
                f'url = "{_curl_escape(url)}"',
                f'request = "{_curl_escape(method)}"',
            ]
            if body_bytes is not None:
                with tempfile.NamedTemporaryFile(mode="wb", prefix="factory-http-", suffix=".bin", delete=False) as tf:
                    tf.write(body_bytes)
                    tmp_path = Path(tf.name)
                os.chmod(tmp_path, 0o600)
                cfg_lines.append(f'data-binary = "@{_curl_escape(str(tmp_path))}"')
            for hk, hv in headers.items():
                cfg_lines.append(f'header = "{_curl_escape(hk)}: {_curl_escape(hv)}"')
            cmd = ["curl", "-sS", "--max-time", str(max(1.0, float(timeout)))]
            if follow_redirects:
                cmd.extend(["--location", "--max-redirs", str(max(0, int(max_redirs)))])
            cmd.extend(["--proto", "=http,https", "--proto-redir", "=http,https", "-K", "-", "-w", "\n%{http_code}"])
            proc = subprocess.run(
                cmd,
                input=("\n".join(cfg_lines) + "\n").encode("utf-8"),
                capture_output=True,
                text=False,
                timeout=max(2.0, float(timeout) + 5.0),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(str(exc)) from exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        if proc.returncode != 0:
            err_text = proc.stderr.decode("utf-8", errors="replace").strip()
            raise urllib.error.URLError(err_text or f"curl exited {proc.returncode}")
        raw_body, _, code_bytes = proc.stdout.rpartition(b"\n")
        try:
            status_code = int(code_bytes.decode("ascii", errors="ignore").strip())
        except ValueError:
            status_code = 0
        if limit is not None and len(raw_body) > limit:
            raw_body = raw_body[:limit]
        if status_code >= 400:
            raise urllib.error.HTTPError(
                url,
                status_code,
                f"HTTP {status_code}",
                {},
                io.BytesIO(raw_body),
            )
        return raw_body

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if limit is not None:
            data = resp.read(limit + 1)
            return data[:limit]
        return resp.read()


def request_json_with_socks_fallback(
    method: str,
    url: str,
    headers: dict[str, str],
    body_bytes: bytes | None,
    timeout: float,
    *,
    response_label: str = "HTTP",
    allow_empty: bool = False,
    require_dict: bool = False,
) -> Any:
    """Send an HTTP JSON request via urllib, falling back to curl when a SOCKS proxy is configured."""
    if _has_socks_proxy() and shutil.which("curl"):
        tmp_path: Path | None = None
        try:
            cfg_lines = [
                f'url = "{_curl_escape(url)}"',
                f'request = "{_curl_escape(method)}"',
            ]
            if body_bytes is not None:
                with tempfile.NamedTemporaryFile(mode="wb", prefix="factory-http-", suffix=".json", delete=False) as tf:
                    tf.write(body_bytes)
                    tmp_path = Path(tf.name)
                os.chmod(tmp_path, 0o600)
                cfg_lines.append(f'data-binary = "@{_curl_escape(str(tmp_path))}"')
            for hk, hv in headers.items():
                cfg_lines.append(f'header = "{_curl_escape(hk)}: {_curl_escape(hv)}"')
            proc = subprocess.run(
                [
                    "curl",
                    "-sS",
                    "--max-time",
                    str(max(1.0, float(timeout))),
                    "-K",
                    "-",
                    "-w",
                    "\n%{http_code}",
                ],
                input="\n".join(cfg_lines) + "\n",
                capture_output=True,
                text=True,
                timeout=max(2.0, float(timeout) + 5.0),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(str(exc)) from exc
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        if proc.returncode != 0:
            raise urllib.error.URLError(proc.stderr.strip() or f"curl exited {proc.returncode}")
        raw_out = proc.stdout
        raw_body, _, code_str = raw_out.rpartition("\n")
        try:
            status_code = int(code_str.strip())
        except ValueError:
            status_code = 0
        if status_code >= 400:
            raise urllib.error.HTTPError(
                url,
                status_code,
                f"HTTP {status_code}",
                {},
                io.BytesIO(raw_body.encode("utf-8", errors="replace")),
            )
        stripped = raw_body.strip()
        if allow_empty and not stripped:
            return None
        parsed = json.loads(stripped)
        if require_dict and not isinstance(parsed, dict):
            raise ValueError(f"{response_label} response must be a JSON object")
        return parsed

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
    if allow_empty and not raw:
        return None
    parsed = json.loads(raw)
    if require_dict and not isinstance(parsed, dict):
        raise ValueError(f"{response_label} response must be a JSON object")
    return parsed


def post_json_with_socks_fallback(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
    *,
    response_label: str = "LLM",
) -> dict[str, Any]:
    """POST JSON using urllib, falling back to curl when a SOCKS proxy is configured."""
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return request_json_with_socks_fallback(
        "POST",
        url,
        headers,
        body_bytes,
        timeout,
        response_label=response_label,
        allow_empty=False,
        require_dict=True,
    )


def _default_transport(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    return post_json_with_socks_fallback(url, headers, payload, timeout, response_label="LLM")


@dataclass(frozen=True)
class LLMProviderSpec:
    """Configuration for a single OpenAI-compatible provider route."""

    provider: str
    model: str
    base_url: str
    api_key_env: str
    base_url_env: str = ""
    runtime: str = "opencode_go"
    usage_source: str = "opencode_api"
    extra_headers: tuple[tuple[str, str], ...] = ()
    requires_opencode_session: bool = False
    reasoning_effort: str = ""
    api_key_override: str | None = None

    @property
    def provider_key(self) -> str:
        return f"{self.provider}/{self.model}"

    def resolve_api_key(self, *, env_paths: Sequence[Path] | None = None) -> str:
        if self.api_key_override is not None:
            return self.api_key_override.strip()
        return _read_env_or_secure_files(self.api_key_env, env_paths=env_paths)

    def resolve_base_url(self, *, env_paths: Sequence[Path] | None = None) -> str:
        if self.base_url_env:
            override = _read_env_or_secure_files(self.base_url_env, env_paths=env_paths)
            if override:
                return override.rstrip("/")
        return self.base_url.rstrip("/")


def default_flash_providers(
    *,
    primary_model: str = DEFAULT_OPENCODE_MODEL,
) -> tuple[LLMProviderSpec, ...]:
    """Return the default Flash -> DeepSeek fallback chain."""
    return (
        LLMProviderSpec(
            provider="opencode-go",
            model=primary_model,
            base_url=DEFAULT_OPENCODE_BASE_URL,
            api_key_env="OPENCODE_GO_API_KEY",
            base_url_env="OPENCODE_GO_BASE_URL",
            runtime="opencode_go",
            usage_source="opencode_api",
            extra_headers=(("User-Agent", "opencode/1.0"),),
            requires_opencode_session=True,
            reasoning_effort="none",
        ),
        LLMProviderSpec(
            provider="deepseek",
            model=DEFAULT_DEEPSEEK_MODEL,
            base_url=DEFAULT_DEEPSEEK_BASE_URL,
            api_key_env="DEEPSEEK_API_KEY",
            base_url_env="DEEPSEEK_BASE_URL",
            runtime="deepseek",
            usage_source="deepseek_api",
        ),
    )


def load_flash_providers_from_config(raw: Any) -> tuple[LLMProviderSpec, ...]:
    """Parse optional provider chain overrides from JSON config; defaults to `default_flash_providers()`."""
    if not isinstance(raw, list) or not raw:
        return default_flash_providers()
    defaults_by_provider = {spec.provider: spec for spec in default_flash_providers()}
    specs: list[LLMProviderSpec] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        provider = str(item.get("provider") or "").strip()
        model = str(item.get("model") or "").strip()
        if not provider or not model:
            continue
        base_spec = defaults_by_provider.get(provider)
        base_url = str(item.get("base_url") or (base_spec.base_url if base_spec else "")).strip()
        api_key_env = str(item.get("api_key_env") or (base_spec.api_key_env if base_spec else "")).strip()
        base_url_env = str(item.get("base_url_env") or (base_spec.base_url_env if base_spec else "")).strip()
        if not base_url or not api_key_env:
            continue
        runtime = str(item.get("runtime") or (base_spec.runtime if base_spec else provider.replace("-", "_")))
        usage_source = str(item.get("usage_source") or (base_spec.usage_source if base_spec else f"{runtime}_api"))
        extra_headers = base_spec.extra_headers if base_spec else ()
        req_session = bool(item.get("requires_opencode_session", base_spec.requires_opencode_session if base_spec else False))
        reasoning_effort = str(
            item.get("reasoning_effort", base_spec.reasoning_effort if base_spec else "") or ""
        ).strip()
        specs.append(
            LLMProviderSpec(
                provider=provider,
                model=model,
                base_url=base_url,
                api_key_env=api_key_env,
                base_url_env=base_url_env,
                runtime=runtime,
                usage_source=usage_source,
                extra_headers=extra_headers,
                requires_opencode_session=req_session,
                reasoning_effort=reasoning_effort,
            )
        )
    return tuple(specs) if specs else default_flash_providers()


@dataclass(frozen=True)
class FlashRouteResult:
    """Structured result of a routed Flash JSON completion attempt."""

    ok: bool
    provider: str = ""
    model: str = ""
    runtime: str = ""
    session_id: str = ""
    parsed: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    usage_row: dict[str, Any] | None = None
    fallback_used: bool = False
    attempts: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "provider": self.provider,
            "model": self.model,
            "runtime": self.runtime,
            "session_id": self.session_id,
            "parsed": self.parsed,
            "usage": self.usage,
            "usage_row": self.usage_row,
            "fallback_used": self.fallback_used,
            "attempts": list(self.attempts),
            "error": self.error,
        }


class FlashRouter:
    """Route structured JSON tasks to OpenCode Go Flash with ordered fallbacks and SQLite circuit breaker."""

    def __init__(
        self,
        *,
        providers: Sequence[LLMProviderSpec] | None = None,
        ledger: FactoryLedger | None = None,
        env_paths: Sequence[Path] | None = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        circuit_cooldown_s: float = DEFAULT_CIRCUIT_COOLDOWN_S,
        transport: Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.providers = tuple(providers) if providers is not None else default_flash_providers()
        self.ledger = ledger
        self.env_paths = tuple(env_paths) if env_paths is not None else DEFAULT_ENV_PATHS
        self.timeout = float(timeout)
        self.failure_threshold = max(1, int(failure_threshold))
        self.circuit_cooldown_s = max(1.0, float(circuit_cooldown_s))
        self.transport = transport or _default_transport
        self._now = now_fn or time.time

    def _is_circuit_open(self, provider_key: str, now: float) -> bool:
        if self.ledger is None:
            return False
        try:
            rec = self.ledger.get_provider_health(provider_key)
        except Exception:
            return False
        return rec is not None and rec.is_open(now=now)

    def _record_ok(self, provider_key: str, now: float) -> None:
        if self.ledger is None or self.ledger.read_only:
            return
        try:
            self.ledger.record_provider_success(provider_key, now=now)
        except Exception:
            pass

    def _record_fail(self, provider_key: str, err: str, now: float) -> None:
        if self.ledger is None or self.ledger.read_only:
            return
        try:
            self.ledger.record_provider_failure(
                provider_key,
                err,
                failure_threshold=self.failure_threshold,
                cooldown_s=self.circuit_cooldown_s,
                now=now,
            )
        except Exception:
            pass

    def chat_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        session_prefix: str = "factory-flash",
        session_id: str | None = None,
        temperature: float = 0.0,
        role: str = "triage",
        scope: str = "flash_router",
        lane_id: str = "",
        reasoning_effort: str | None = None,
    ) -> FlashRouteResult:
        """Attempt each configured provider in order until one returns a valid JSON object."""
        now = float(self._now())
        attempts: list[dict[str, Any]] = []
        base_sid = session_id or f"{session_prefix}-{uuid.uuid4()}"

        for idx, spec in enumerate(self.providers):
            key = spec.provider_key
            if self._is_circuit_open(key, now):
                attempts.append({"provider_key": key, "status": "skipped", "reason": "circuit_open"})
                continue

            api_key = spec.resolve_api_key(env_paths=self.env_paths)
            if not api_key:
                attempts.append({"provider_key": key, "status": "skipped", "reason": "missing_api_key"})
                continue

            url = _normalize_chat_url(spec.resolve_base_url(env_paths=self.env_paths))
            sid = base_sid if idx == 0 else f"{base_sid}-fb{idx}"
            headers: dict[str, str] = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            for hk, hv in spec.extra_headers:
                headers[hk] = hv
            if spec.requires_opencode_session:
                headers["x-opencode-session"] = sid

            req_payload = {
                "model": spec.model,
                "temperature": temperature,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            eff_reasoning = spec.reasoning_effort if reasoning_effort is None else reasoning_effort.strip()
            if eff_reasoning:
                req_payload["reasoning_effort"] = eff_reasoning

            try:
                try:
                    raw_resp = self.transport(url, headers, req_payload, self.timeout)
                except urllib.error.HTTPError as exc:
                    if exc.code == 400 and "reasoning_effort" in req_payload:
                        try:
                            exc.close()
                        except Exception:
                            pass
                        retry_payload = {k: v for k, v in req_payload.items() if k != "reasoning_effort"}
                        raw_resp = self.transport(url, headers, retry_payload, self.timeout)
                    else:
                        raise
                choices = raw_resp.get("choices") or []
                if not choices or not isinstance(choices[0], Mapping):
                    raise ValueError("LLM response missing choices[0]")
                msg = choices[0].get("message") or {}
                content = str(msg.get("content") or "")
                parsed = json.loads(_strip_code_fences(content))
                if not isinstance(parsed, dict):
                    raise ValueError("LLM assistant content must parse to a JSON object")
            except urllib.error.HTTPError as exc:
                code = exc.code
                try:
                    exc.close()
                except Exception:
                    pass
                err = f"http_{code}"
                self._record_fail(key, err, now)
                attempts.append({"provider_key": key, "status": "failed", "reason": err})
                continue
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                err = f"transport_{type(exc).__name__}"
                self._record_fail(key, err, now)
                attempts.append({"provider_key": key, "status": "failed", "reason": err})
                continue
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                err = f"parse_{type(exc).__name__}"
                self._record_fail(key, err, now)
                attempts.append({"provider_key": key, "status": "failed", "reason": err})
                continue
            except Exception as exc:
                err = f"error_{type(exc).__name__}"
                self._record_fail(key, err, now)
                attempts.append({"provider_key": key, "status": "failed", "reason": err})
                continue

            self._record_ok(key, now)
            resp_model = str(raw_resp.get("model") or spec.model)
            usage = dict(raw_resp["usage"]) if isinstance(raw_resp.get("usage"), Mapping) else None
            usage_row: dict[str, Any] | None = None
            if self.ledger is not None and not self.ledger.read_only:
                try:
                    usage_row = record_llm_usage(
                        self.ledger,
                        model=f"{spec.provider}/{resp_model}" if "/" not in resp_model else resp_model,
                        session_id=sid,
                        usage=usage,
                        runtime=spec.runtime,
                        source=spec.usage_source,
                        lane_id=lane_id,
                        role=role,
                        scope=scope,
                    )
                except Exception:
                    usage_row = None

            attempts.append({"provider_key": key, "status": "ok"})
            return FlashRouteResult(
                ok=True,
                provider=spec.provider,
                model=resp_model,
                runtime=spec.runtime,
                session_id=sid,
                parsed=parsed,
                usage=usage,
                usage_row=usage_row,
                fallback_used=idx > 0,
                attempts=tuple(attempts),
            )

        summary = "; ".join(f"{a['provider_key']}:{a.get('reason', a['status'])}" for a in attempts) or "no_providers"
        return FlashRouteResult(
            ok=False,
            attempts=tuple(attempts),
            error=summary,
        )
