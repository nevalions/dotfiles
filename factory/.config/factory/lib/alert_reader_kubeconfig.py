"""Least-privilege TokenRequest kubeconfig provisioning and inspection for `factory-alert-reader`."""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence

DEFAULT_ALERT_READER_NAMESPACE = "monitoring"
DEFAULT_ALERT_READER_SA = "factory-alert-reader"
DEFAULT_TOKEN_DURATION = "24h"
DEFAULT_ALERTMANAGER_SERVICE = "http:kube-prometheus-stack-alertmanager:9093"
DEFAULT_CI_READER_CLUSTER = "bay"
DEFAULT_CI_READER_NAMESPACE = "forgejo"
DEFAULT_CI_READER_SA = "factory-ci-reader"
DEFAULT_CI_BRIDGE_SERVICE = "http:ci-event-bridge:8080"
MAX_TOKEN_DURATION_S = 86400
MIN_TOKEN_DURATION_S = 60

_SAFE_KUBE_IDENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_SERVICE_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_DURATION_RE = re.compile(r"^([1-9][0-9]*)([smh])$")


def default_kubeconfigs_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "factory" / "kubeconfigs"


def _validate_kube_ident(value: str, label: str) -> str:
    clean = str(value or "").strip()
    if not clean or not _SAFE_KUBE_IDENT_RE.match(clean):
        raise ValueError(f"Invalid {label}: {value!r}")
    return clean


def default_alert_reader_context(cluster: str) -> str:
    clean = _validate_kube_ident(cluster, "cluster")
    return f"{clean}-alert-reader"


def default_alert_reader_kubeconfig_path(
    cluster: str,
    *,
    output_dir: Path | str | None = None,
) -> Path:
    clean = _validate_kube_ident(cluster, "cluster")
    base = Path(output_dir).expanduser() if output_dir is not None else default_kubeconfigs_dir()
    return base / f"{clean}-alert-reader.kubeconfig"


def default_ci_reader_context(cluster: str = DEFAULT_CI_READER_CLUSTER) -> str:
    clean = _validate_kube_ident(cluster, "cluster")
    return f"{clean}-ci-reader"


def default_ci_reader_kubeconfig_path(
    cluster: str = DEFAULT_CI_READER_CLUSTER,
    *,
    output_dir: Path | str | None = None,
) -> Path:
    clean = _validate_kube_ident(cluster, "cluster")
    base = Path(output_dir).expanduser() if output_dir is not None else default_kubeconfigs_dir()
    return base / f"{clean}-ci-reader.kubeconfig"


def parse_token_duration_seconds(duration: str) -> int:
    clean = str(duration or "").strip()
    m = _DURATION_RE.match(clean)
    if not m:
        raise ValueError(f"Invalid token duration {duration!r}; expected <N>[s|m|h]")
    amount = int(m.group(1))
    unit = m.group(2)
    mult = {"s": 1, "m": 60, "h": 3600}[unit]
    seconds = amount * mult
    if seconds < MIN_TOKEN_DURATION_S or seconds > MAX_TOKEN_DURATION_S:
        raise ValueError(
            f"Token duration {duration!r} ({seconds}s) out of bounds "
            f"({MIN_TOKEN_DURATION_S}s..{MAX_TOKEN_DURATION_S}s)"
        )
    return seconds


def parse_threshold_seconds(value: int | float | str | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        secs = int(value)
        if secs < 0:
            raise ValueError(f"Threshold must be non-negative, got {value!r}")
        return secs
    clean = str(value).strip()
    if not clean:
        return None
    if clean.isdigit():
        return int(clean)
    m = _DURATION_RE.match(clean)
    if not m:
        raise ValueError(f"Invalid duration threshold {value!r}; expected seconds or <N>[s|m|h]")
    amount = int(m.group(1))
    mult = {"s": 1, "m": 60, "h": 3600}[m.group(2)]
    return amount * mult


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _unquote_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
            return str(decoded)
        except ValueError:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _split_yaml_kv(text: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(text) or text[idx + 1].isspace():
                return text[:idx].strip(), text[idx + 1 :].strip()
    return None


def _parse_kubeconfig_yaml_subset(text: str) -> dict[str, Any]:
    """Parse the subset of kubeconfig YAML needed for offline context/user/token inspection."""
    result: dict[str, Any] = {
        "current-context": "",
        "contexts": [],
        "users": [],
    }
    section: str | None = None
    section_indent = -1
    current_item: dict[str, Any] | None = None
    item_indent = -1
    nested_key: str | None = None
    nested_indent = -1

    for raw_line in text.splitlines():
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.lstrip(" ")
        if stripped in ("---", "..."):
            continue

        if indent == 0 and not stripped.startswith("- "):
            kv = _split_yaml_kv(stripped)
            current_item = None
            nested_key = None
            section = None
            if kv is None:
                continue
            key, val = kv
            if key == "current-context":
                result["current-context"] = _unquote_yaml_scalar(val)
            elif key in ("contexts", "users"):
                section = key
                section_indent = indent
                if val == "[]":
                    section = None
            continue

        if section not in ("contexts", "users"):
            continue

        if indent <= section_indent and not stripped.startswith("- "):
            section = None
            current_item = None
            nested_key = None
            continue

        if stripped.startswith("- "):
            rest = stripped[2:].lstrip(" ")
            current_item = {}
            result[section].append(current_item)
            item_indent = indent
            nested_key = None
            nested_indent = -1
            if rest:
                kv = _split_yaml_kv(rest)
                if kv is not None:
                    k, v = kv
                    if v:
                        current_item[k] = _unquote_yaml_scalar(v)
                    else:
                        nested_key = k
                        nested_indent = indent + 2
                        current_item.setdefault(k, {})
            continue

        if current_item is None:
            continue

        kv = _split_yaml_kv(stripped)
        if kv is None:
            continue
        k, v = kv

        if nested_key is not None and indent > nested_indent and isinstance(current_item.get(nested_key), dict):
            current_item[nested_key][k] = _unquote_yaml_scalar(v) if v else ""
            continue

        if indent > item_indent:
            nested_key = None
            if v:
                current_item[k] = _unquote_yaml_scalar(v)
            else:
                nested_key = k
                nested_indent = indent
                current_item.setdefault(k, {})

    return result


def _parse_kubeconfig(text: str) -> dict[str, Any]:
    stripped = text.lstrip()
    if stripped.startswith("{"):
        loaded = json.loads(text)
        if not isinstance(loaded, dict):
            raise ValueError("Kubeconfig JSON root must be an object")
        return loaded
    return _parse_kubeconfig_yaml_subset(text)


def _decode_jwt_claims(token: str) -> dict[str, Any] | None:
    parts = token.split(".")
    if len(parts) != 3 or any(not p for p in parts):
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        claims = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(claims, dict):
        return None
    return claims


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_token_from_kubeconfig(data: Mapping[str, Any], *, context: str = "") -> str:
    target_ctx = str(context or "").strip() or str(data.get("current-context") or "").strip()
    contexts = data.get("contexts")
    users = data.get("users")

    target_user = ""
    if target_ctx and isinstance(contexts, list):
        for entry in contexts:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("name") or "").strip() == target_ctx:
                ctx_obj = entry.get("context")
                if isinstance(ctx_obj, Mapping):
                    target_user = str(ctx_obj.get("user") or "").strip()
                break

    if not isinstance(users, list):
        return ""

    if target_user:
        for entry in users:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("name") or "").strip() == target_user:
                user_obj = entry.get("user")
                if isinstance(user_obj, Mapping):
                    return str(user_obj.get("token") or "").strip()
        return ""

    if target_ctx:
        for entry in users:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("name") or "").strip() == target_ctx:
                user_obj = entry.get("user")
                if isinstance(user_obj, Mapping):
                    return str(user_obj.get("token") or "").strip()
        if len(users) == 1 and isinstance(users[0], Mapping):
            user_obj = users[0].get("user")
            if isinstance(user_obj, Mapping):
                return str(user_obj.get("token") or "").strip()
        return ""

    if len(users) == 1 and isinstance(users[0], Mapping):
        user_obj = users[0].get("user")
        if isinstance(user_obj, Mapping):
            return str(user_obj.get("token") or "").strip()
    return ""


def inspect_kubeconfig_token_expiry(
    path: Path | str,
    *,
    context: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Inspect kubeconfig permissions and bearer token expiry without ever returning the token."""
    kc_path = Path(path).expanduser()
    now_val = float(time.time() if now is None else now)

    def _base(
        *,
        exists: bool,
        is_file: bool,
        mode: str | None = None,
        permissions_ok: bool = False,
        has_token: bool = False,
        token_format: str = "none",
        subject: str | None = None,
        issued_at: str | None = None,
        expires_at: str | None = None,
        expires_at_epoch: float | None = None,
        seconds_remaining: float | None = None,
        expired: bool | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        return {
            "path": str(kc_path),
            "exists": exists,
            "is_file": is_file,
            "mode": mode,
            "permissions_ok": permissions_ok,
            "has_token": has_token,
            "token_format": token_format,
            "subject": subject,
            "issued_at": issued_at,
            "expires_at": expires_at,
            "expires_at_epoch": expires_at_epoch,
            "seconds_remaining": seconds_remaining,
            "expired": expired,
            "error": error,
        }

    if not kc_path.exists():
        return _base(exists=False, is_file=False, error="kubeconfig_missing")
    if not kc_path.is_file():
        return _base(exists=True, is_file=False, error="kubeconfig_not_file")

    try:
        st = kc_path.stat()
        mode_int = stat.S_IMODE(st.st_mode)
        mode_str = f"{mode_int:04o}"
        perms_ok = mode_int == 0o600
    except OSError:
        return _base(exists=True, is_file=True, error="kubeconfig_unreadable")

    try:
        raw_text = kc_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return _base(exists=True, is_file=True, mode=mode_str, permissions_ok=perms_ok, error="kubeconfig_unreadable")

    if not raw_text.strip():
        return _base(exists=True, is_file=True, mode=mode_str, permissions_ok=perms_ok, error="kubeconfig_empty")

    try:
        parsed = _parse_kubeconfig(raw_text)
    except Exception:
        return _base(exists=True, is_file=True, mode=mode_str, permissions_ok=perms_ok, error="kubeconfig_malformed")

    token = _extract_token_from_kubeconfig(parsed, context=context)
    if not token:
        return _base(exists=True, is_file=True, mode=mode_str, permissions_ok=perms_ok, error="kubeconfig_missing_token")

    claims = _decode_jwt_claims(token)
    if claims is None:
        return _base(
            exists=True,
            is_file=True,
            mode=mode_str,
            permissions_ok=perms_ok,
            has_token=True,
            token_format="opaque",
            expired=None,
            error=None,
        )

    subject = str(claims.get("sub")) if claims.get("sub") is not None else None
    iat_iso: str | None = None
    if isinstance(claims.get("iat"), (int, float)) and not isinstance(claims.get("iat"), bool):
        iat_iso = _iso_utc(float(claims["iat"]))

    exp_epoch: float | None = None
    exp_iso: str | None = None
    secs_rem: float | None = None
    expired: bool | None = None
    if isinstance(claims.get("exp"), (int, float)) and not isinstance(claims.get("exp"), bool):
        exp_epoch = float(claims["exp"])
        exp_iso = _iso_utc(exp_epoch)
        secs_rem = round(exp_epoch - now_val, 3)
        expired = secs_rem <= 0.0

    return _base(
        exists=True,
        is_file=True,
        mode=mode_str,
        permissions_ok=perms_ok,
        has_token=True,
        token_format="jwt",
        subject=subject,
        issued_at=iat_iso,
        expires_at=exp_iso,
        expires_at_epoch=exp_epoch,
        seconds_remaining=secs_rem,
        expired=expired,
        error=None,
    )


def render_alert_reader_kubeconfig(
    *,
    cluster_name: str,
    context_name: str,
    user_name: str,
    namespace: str,
    server: str,
    token: str,
    ca_data: str = "",
    ca_file: str = "",
    tls_server_name: str = "",
    insecure_skip_tls_verify: bool = False,
) -> str:
    """Render a minimal single-cluster, bearer-token-only kubeconfig YAML."""
    lines = [
        "apiVersion: v1",
        "kind: Config",
        "preferences: {}",
        "clusters:",
        f"  - name: {json.dumps(cluster_name)}",
        "    cluster:",
        f"      server: {json.dumps(server)}",
    ]
    if ca_data:
        lines.append(f"      certificate-authority-data: {json.dumps(ca_data)}")
    if ca_file:
        lines.append(f"      certificate-authority: {json.dumps(ca_file)}")
    if tls_server_name:
        lines.append(f"      tls-server-name: {json.dumps(tls_server_name)}")
    if insecure_skip_tls_verify:
        lines.append("      insecure-skip-tls-verify: true")
    lines.extend(
        [
            "contexts:",
            f"  - name: {json.dumps(context_name)}",
            "    context:",
            f"      cluster: {json.dumps(cluster_name)}",
            f"      user: {json.dumps(user_name)}",
            f"      namespace: {json.dumps(namespace)}",
            f"current-context: {json.dumps(context_name)}",
            "users:",
            f"  - name: {json.dumps(user_name)}",
            "    user:",
            f"      token: {json.dumps(token)}",
        ]
    )
    return "\n".join(lines) + "\n"


def write_kubeconfig_atomic(dest_path: Path | str, content: str) -> Path:
    """Atomically write kubeconfig content with strict 0600 file permissions."""
    dest = Path(dest_path).expanduser()
    if not dest.parent.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(dest.parent, 0o700)

    tmp_path = dest.parent / f".{dest.name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    fd: int | None = None
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        data = content.encode("utf-8")
        view = memoryview(data)
        written = 0
        while written < len(data):
            written += os.write(fd, view[written:])
        os.fchmod(fd, 0o600)
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(tmp_path, dest)
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return dest


def _default_kubectl_runner(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["kubectl", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=dict(env) if env is not None else None,
    )


def _run_kubectl(
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None,
    args: list[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[str]:
    if cmd_runner is None:
        return _default_kubectl_runner(args, env=env, timeout=timeout)
    if env is not None:
        try:
            return cmd_runner(args, env=env)
        except TypeError:
            pass
    return cmd_runner(args)


def _kubectl_error_summary(proc: subprocess.CompletedProcess[str]) -> str:
    msg = (proc.stderr or "").strip() or (proc.stdout or "").strip() or f"exit {proc.returncode}"
    return msg.splitlines()[-1][:180]


def verify_alert_reader_kubeconfig(
    kubeconfig_path: Path | str,
    *,
    context_name: str,
    namespace: str = DEFAULT_ALERT_READER_NAMESPACE,
    alertmanager_service: str = DEFAULT_ALERTMANAGER_SERVICE,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Run read-only Alertmanager proxy check and negative secrets RBAC check."""
    kc_path = Path(kubeconfig_path).expanduser()
    clean_ctx = _validate_kube_ident(context_name, "context_name")
    clean_ns = _validate_kube_ident(namespace, "namespace")
    clean_svc = str(alertmanager_service or "").strip()
    if not clean_svc or not _SAFE_SERVICE_RE.match(clean_svc):
        raise ValueError(f"Invalid alertmanager_service: {alertmanager_service!r}")

    isolated_env = {**os.environ, "KUBECONFIG": str(kc_path)}
    raw_path = (
        f"/api/v1/namespaces/{clean_ns}/services/{clean_svc}/proxy/api/v2/alerts"
        "?active=true&silenced=false&inhibited=false"
    )
    am_args = [
        "--kubeconfig",
        str(kc_path),
        "--context",
        clean_ctx,
        "--request-timeout=10s",
        "get",
        "--raw",
        raw_path,
    ]
    am_proc = _run_kubectl(cmd_runner, am_args, env=isolated_env)
    if am_proc.returncode != 0:
        raise RuntimeError(f"Alertmanager verification failed: {_kubectl_error_summary(am_proc)}")
    try:
        am_payload = json.loads(am_proc.stdout or "")
    except ValueError as exc:
        raise RuntimeError(f"Alertmanager verification returned invalid JSON: {exc}") from exc
    if not isinstance(am_payload, list):
        raise RuntimeError("Alertmanager verification returned non-list payload")

    cani_args = [
        "--kubeconfig",
        str(kc_path),
        "--context",
        clean_ctx,
        "--request-timeout=10s",
        "auth",
        "can-i",
        "get",
        "secrets",
        "-n",
        clean_ns,
    ]
    cani_proc = _run_kubectl(cmd_runner, cani_args, env=isolated_env)
    cani_out = (cani_proc.stdout or "").strip().lower()
    if cani_out != "no":
        raise RuntimeError(
            f"Negative RBAC check failed: expected 'auth can-i get secrets -n {clean_ns}' == 'no', got {cani_out or 'empty'!r}"
        )

    return {
        "alertmanager_ok": True,
        "alert_count": len(am_payload),
        "secrets_denied": True,
    }


def _resolve_embedded_ca_data(cluster_obj: Mapping[str, Any], *, cluster: str) -> str:
    if bool(cluster_obj.get("insecure-skip-tls-verify", False)):
        raise RuntimeError(
            f"Refusing to provision ci-reader kubeconfig for {cluster}: insecure-skip-tls-verify is forbidden"
        )
    ca_data = str(cluster_obj.get("certificate-authority-data") or "").strip()
    if ca_data:
        return ca_data
    ca_file = str(cluster_obj.get("certificate-authority") or "").strip()
    if ca_file:
        ca_path = Path(ca_file).expanduser()
        try:
            raw_ca = ca_path.read_bytes()
        except OSError as exc:
            raise RuntimeError(
                f"Failed to read certificate-authority file {ca_file!r} for {cluster}: {exc}"
            ) from exc
        if not raw_ca.strip():
            raise RuntimeError(f"certificate-authority file {ca_file!r} for {cluster} is empty")
        return base64.b64encode(raw_ca).decode("ascii")
    raise RuntimeError(
        f"Refusing to provision ci-reader kubeconfig for {cluster}: embedded certificate-authority-data is required"
    )


def verify_ci_reader_kubeconfig(
    kubeconfig_path: Path | str,
    *,
    context_name: str,
    namespace: str = DEFAULT_CI_READER_NAMESPACE,
    ci_bridge_service: str = DEFAULT_CI_BRIDGE_SERVICE,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Run read-only ci-event-bridge healthz proxy check and negative RBAC checks."""
    kc_path = Path(kubeconfig_path).expanduser()
    clean_ctx = _validate_kube_ident(context_name, "context_name")
    clean_ns = _validate_kube_ident(namespace, "namespace")
    clean_svc = str(ci_bridge_service or "").strip()
    if not clean_svc or not _SAFE_SERVICE_RE.match(clean_svc):
        raise ValueError(f"Invalid ci_bridge_service: {ci_bridge_service!r}")

    isolated_env = {**os.environ, "KUBECONFIG": str(kc_path)}
    raw_path = f"/api/v1/namespaces/{clean_ns}/services/{clean_svc}/proxy/healthz"
    hz_args = [
        "--kubeconfig",
        str(kc_path),
        "--context",
        clean_ctx,
        "--request-timeout=10s",
        "get",
        "--raw",
        raw_path,
    ]
    hz_proc = _run_kubectl(cmd_runner, hz_args, env=isolated_env)
    if hz_proc.returncode != 0:
        raise RuntimeError(f"ci-event-bridge healthz verification failed: {_kubectl_error_summary(hz_proc)}")
    try:
        hz_payload = json.loads(hz_proc.stdout or "")
    except ValueError as exc:
        raise RuntimeError(f"ci-event-bridge healthz returned invalid JSON: {exc}") from exc
    if not isinstance(hz_payload, dict):
        raise RuntimeError("ci-event-bridge healthz returned non-object payload")
    if hz_payload.get("status") != "ok":
        raise RuntimeError(
            f"ci-event-bridge healthz reported unexpected status: {hz_payload.get('status')!r}"
        )
    if hz_payload.get("actions_log_readable") is not True:
        raise RuntimeError(
            f"ci-event-bridge healthz reported actions_log_readable={hz_payload.get('actions_log_readable')!r}"
        )

    secrets_args = [
        "--kubeconfig",
        str(kc_path),
        "--context",
        clean_ctx,
        "--request-timeout=10s",
        "auth",
        "can-i",
        "get",
        "secrets",
        "-n",
        clean_ns,
    ]
    secrets_proc = _run_kubectl(cmd_runner, secrets_args, env=isolated_env)
    secrets_out = (secrets_proc.stdout or "").strip().lower()
    if secrets_out != "no":
        raise RuntimeError(
            f"Negative RBAC check failed: expected 'auth can-i get secrets -n {clean_ns}' == 'no', got {secrets_out or 'empty'!r}"
        )

    proxy_create_args = [
        "--kubeconfig",
        str(kc_path),
        "--context",
        clean_ctx,
        "--request-timeout=10s",
        "auth",
        "can-i",
        "create",
        f"services/{clean_svc}",
        "--subresource=proxy",
        "-n",
        clean_ns,
    ]
    proxy_proc = _run_kubectl(cmd_runner, proxy_create_args, env=isolated_env)
    proxy_out = (proxy_proc.stdout or "").strip().lower()
    if proxy_out != "no":
        raise RuntimeError(
            "Negative RBAC check failed: expected "
            f"'auth can-i create services/{clean_svc} --subresource=proxy -n {clean_ns}' == 'no', "
            f"got {proxy_out or 'empty'!r}"
        )

    return {
        "ci_bridge_ok": True,
        "healthz": hz_payload,
        "secrets_denied": True,
        "proxy_create_denied": True,
    }


def provision_ci_reader_kubeconfig(
    cluster: str = DEFAULT_CI_READER_CLUSTER,
    *,
    source_context: str = "",
    source_kubeconfig: Path | str | None = None,
    output_path: Path | str | None = None,
    output_dir: Path | str | None = None,
    context_name: str = "",
    namespace: str = DEFAULT_CI_READER_NAMESPACE,
    service_account: str = DEFAULT_CI_READER_SA,
    duration: str = DEFAULT_TOKEN_DURATION,
    ci_bridge_service: str = DEFAULT_CI_BRIDGE_SERVICE,
    if_expiring_within: int | float | str | None = None,
    force: bool = False,
    verify: bool = False,
    dry_run: bool = False,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Mint or renew a least-privilege TokenRequest kubeconfig for `factory-ci-reader`."""
    clean_cluster = _validate_kube_ident(cluster, "cluster")
    clean_src_ctx = _validate_kube_ident(source_context or clean_cluster, "source_context")
    clean_ctx_name = _validate_kube_ident(
        context_name or default_ci_reader_context(clean_cluster),
        "context_name",
    )
    clean_ns = _validate_kube_ident(namespace, "namespace")
    clean_sa = _validate_kube_ident(service_account, "service_account")
    clean_svc = str(ci_bridge_service or "").strip()
    if not clean_svc or not _SAFE_SERVICE_RE.match(clean_svc):
        raise ValueError(f"Invalid ci_bridge_service: {ci_bridge_service!r}")
    duration_s = parse_token_duration_seconds(duration)
    clean_duration = str(duration).strip()
    threshold_s = parse_threshold_seconds(if_expiring_within)

    dest_path = (
        Path(output_path).expanduser()
        if output_path is not None
        else default_ci_reader_kubeconfig_path(clean_cluster, output_dir=output_dir)
    )
    src_kc_path = Path(source_kubeconfig).expanduser() if source_kubeconfig is not None else None
    now_val = float((now_fn or time.time)())

    if threshold_s is not None and not force:
        current = inspect_kubeconfig_token_expiry(dest_path, context=clean_ctx_name, now=now_val)
        rem = current.get("seconds_remaining")
        if (
            current.get("exists")
            and current.get("permissions_ok") is True
            and current.get("expired") is False
            and isinstance(rem, (int, float))
            and rem > threshold_s
        ):
            verify_res: dict[str, Any] | None = None
            if verify and not dry_run:
                verify_res = verify_ci_reader_kubeconfig(
                    dest_path,
                    context_name=clean_ctx_name,
                    namespace=clean_ns,
                    ci_bridge_service=clean_svc,
                    cmd_runner=cmd_runner,
                )
            return {
                "ok": True,
                "cluster": clean_cluster,
                "source_context": clean_src_ctx,
                "context_name": clean_ctx_name,
                "output_path": str(dest_path),
                "duration": clean_duration,
                "duration_seconds": duration_s,
                "action": "skipped",
                "reason": "token_still_valid",
                "inspection": current,
                "verification": verify_res,
            }

    src_prefix = ["--kubeconfig", str(src_kc_path)] if src_kc_path is not None else []
    view_args = [
        *src_prefix,
        "--context",
        clean_src_ctx,
        "config",
        "view",
        "--minify",
        "--raw",
        "-o",
        "json",
    ]
    token_args = [
        *src_prefix,
        "--context",
        clean_src_ctx,
        "-n",
        clean_ns,
        "create",
        "token",
        clean_sa,
        f"--duration={clean_duration}",
    ]

    if dry_run:
        return {
            "ok": True,
            "cluster": clean_cluster,
            "source_context": clean_src_ctx,
            "context_name": clean_ctx_name,
            "output_path": str(dest_path),
            "duration": clean_duration,
            "duration_seconds": duration_s,
            "action": "dry_run",
            "planned_commands": [
                ["kubectl", *view_args],
                ["kubectl", *token_args],
            ],
        }

    view_proc = _run_kubectl(cmd_runner, view_args)
    if view_proc.returncode != 0:
        raise RuntimeError(
            f"Failed to inspect cluster config for {clean_cluster} (context={clean_src_ctx}): "
            f"{_kubectl_error_summary(view_proc)}"
        )
    try:
        view_data = json.loads(view_proc.stdout or "{}")
    except ValueError as exc:
        raise RuntimeError(f"Invalid JSON from kubectl config view for {clean_cluster}: {exc}") from exc
    clusters_list = view_data.get("clusters") if isinstance(view_data, Mapping) else None
    if not isinstance(clusters_list, list) or not clusters_list or not isinstance(clusters_list[0], Mapping):
        raise RuntimeError(f"No cluster entry returned by kubectl config view for {clean_src_ctx}")
    cluster_obj = clusters_list[0].get("cluster")
    if not isinstance(cluster_obj, Mapping):
        raise RuntimeError(f"Malformed cluster entry returned by kubectl config view for {clean_src_ctx}")
    server = str(cluster_obj.get("server") or "").strip()
    if not server:
        raise RuntimeError(f"Missing cluster server URL for {clean_src_ctx}")

    ca_data = _resolve_embedded_ca_data(cluster_obj, cluster=clean_cluster)
    tls_server_name = str(cluster_obj.get("tls-server-name") or "").strip()

    token_proc = _run_kubectl(cmd_runner, token_args)
    if token_proc.returncode != 0:
        raise RuntimeError(
            f"Failed to mint TokenRequest for {clean_cluster} ({clean_ns}/{clean_sa}): "
            f"{_kubectl_error_summary(token_proc)}"
        )
    raw_token = (token_proc.stdout or "").strip()
    if not raw_token or "\n" in raw_token or "\r" in raw_token or any(ch.isspace() for ch in raw_token):
        raise RuntimeError(f"Minted token for {clean_cluster} is empty or malformed")

    user_name = f"{clean_cluster}-{clean_sa}"
    rendered = render_alert_reader_kubeconfig(
        cluster_name=clean_cluster,
        context_name=clean_ctx_name,
        user_name=user_name,
        namespace=clean_ns,
        server=server,
        token=raw_token,
        ca_data=ca_data,
        ca_file="",
        tls_server_name=tls_server_name,
        insecure_skip_tls_verify=False,
    )
    written_path = write_kubeconfig_atomic(dest_path, rendered)
    inspection = inspect_kubeconfig_token_expiry(written_path, context=clean_ctx_name, now=now_val)

    verify_res = None
    if verify:
        verify_res = verify_ci_reader_kubeconfig(
            written_path,
            context_name=clean_ctx_name,
            namespace=clean_ns,
            ci_bridge_service=clean_svc,
            cmd_runner=cmd_runner,
        )

    return {
        "ok": True,
        "cluster": clean_cluster,
        "source_context": clean_src_ctx,
        "context_name": clean_ctx_name,
        "output_path": str(written_path),
        "duration": clean_duration,
        "duration_seconds": duration_s,
        "tls_server_name": tls_server_name or None,
        "action": "renewed",
        "inspection": inspection,
        "verification": verify_res,
    }


def status_ci_reader(
    cluster: str = DEFAULT_CI_READER_CLUSTER,
    *,
    output_path: Path | str | None = None,
    output_dir: Path | str | None = None,
    context_name: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Inspect existing factory-ci-reader kubeconfig permissions and expiry."""
    clean_cluster = _validate_kube_ident(cluster, "cluster")
    ctx_name = _validate_kube_ident(
        context_name or default_ci_reader_context(clean_cluster),
        "context_name",
    )
    kc_path = (
        Path(output_path).expanduser()
        if output_path is not None
        else default_ci_reader_kubeconfig_path(clean_cluster, output_dir=output_dir)
    )
    info = inspect_kubeconfig_token_expiry(kc_path, context=ctx_name, now=now)
    healthy = (
        info.get("exists") is True
        and info.get("permissions_ok") is True
        and info.get("has_token") is True
        and info.get("expired") is not True
        and info.get("error") is None
    )
    return {
        "cluster": clean_cluster,
        "context": ctx_name,
        "healthy": healthy,
        **info,
    }


def provision_alert_reader_kubeconfig(
    cluster: str,
    *,
    source_context: str = "",
    source_kubeconfig: Path | str | None = None,
    output_path: Path | str | None = None,
    output_dir: Path | str | None = None,
    context_name: str = "",
    namespace: str = DEFAULT_ALERT_READER_NAMESPACE,
    service_account: str = DEFAULT_ALERT_READER_SA,
    duration: str = DEFAULT_TOKEN_DURATION,
    alertmanager_service: str = DEFAULT_ALERTMANAGER_SERVICE,
    if_expiring_within: int | float | str | None = None,
    force: bool = False,
    verify: bool = False,
    dry_run: bool = False,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Mint or renew a least-privilege TokenRequest kubeconfig for `factory-alert-reader`."""
    clean_cluster = _validate_kube_ident(cluster, "cluster")
    clean_src_ctx = _validate_kube_ident(source_context or clean_cluster, "source_context")
    clean_ctx_name = _validate_kube_ident(
        context_name or default_alert_reader_context(clean_cluster),
        "context_name",
    )
    clean_ns = _validate_kube_ident(namespace, "namespace")
    clean_sa = _validate_kube_ident(service_account, "service_account")
    clean_svc = str(alertmanager_service or "").strip()
    if not clean_svc or not _SAFE_SERVICE_RE.match(clean_svc):
        raise ValueError(f"Invalid alertmanager_service: {alertmanager_service!r}")
    duration_s = parse_token_duration_seconds(duration)
    clean_duration = str(duration).strip()
    threshold_s = parse_threshold_seconds(if_expiring_within)

    dest_path = (
        Path(output_path).expanduser()
        if output_path is not None
        else default_alert_reader_kubeconfig_path(clean_cluster, output_dir=output_dir)
    )
    src_kc_path = Path(source_kubeconfig).expanduser() if source_kubeconfig is not None else None
    now_val = float((now_fn or time.time)())

    if threshold_s is not None and not force:
        current = inspect_kubeconfig_token_expiry(dest_path, context=clean_ctx_name, now=now_val)
        rem = current.get("seconds_remaining")
        if (
            current.get("exists")
            and current.get("permissions_ok") is True
            and current.get("expired") is False
            and isinstance(rem, (int, float))
            and rem > threshold_s
        ):
            verify_res: dict[str, Any] | None = None
            if verify and not dry_run:
                verify_res = verify_alert_reader_kubeconfig(
                    dest_path,
                    context_name=clean_ctx_name,
                    namespace=clean_ns,
                    alertmanager_service=clean_svc,
                    cmd_runner=cmd_runner,
                )
            return {
                "cluster": clean_cluster,
                "source_context": clean_src_ctx,
                "context_name": clean_ctx_name,
                "output_path": str(dest_path),
                "duration": clean_duration,
                "duration_seconds": duration_s,
                "action": "skipped",
                "reason": "token_still_valid",
                "inspection": current,
                "verification": verify_res,
            }

    src_prefix = ["--kubeconfig", str(src_kc_path)] if src_kc_path is not None else []
    view_args = [
        *src_prefix,
        "--context",
        clean_src_ctx,
        "config",
        "view",
        "--minify",
        "--raw",
        "-o",
        "json",
    ]
    token_args = [
        *src_prefix,
        "--context",
        clean_src_ctx,
        "-n",
        clean_ns,
        "create",
        "token",
        clean_sa,
        f"--duration={clean_duration}",
    ]

    if dry_run:
        return {
            "cluster": clean_cluster,
            "source_context": clean_src_ctx,
            "context_name": clean_ctx_name,
            "output_path": str(dest_path),
            "duration": clean_duration,
            "duration_seconds": duration_s,
            "action": "dry_run",
            "planned_commands": [
                ["kubectl", *view_args],
                ["kubectl", *token_args],
            ],
        }

    view_proc = _run_kubectl(cmd_runner, view_args)
    if view_proc.returncode != 0:
        raise RuntimeError(
            f"Failed to inspect cluster config for {clean_cluster} (context={clean_src_ctx}): "
            f"{_kubectl_error_summary(view_proc)}"
        )
    try:
        view_data = json.loads(view_proc.stdout or "{}")
    except ValueError as exc:
        raise RuntimeError(f"Invalid JSON from kubectl config view for {clean_cluster}: {exc}") from exc
    clusters_list = view_data.get("clusters") if isinstance(view_data, Mapping) else None
    if not isinstance(clusters_list, list) or not clusters_list or not isinstance(clusters_list[0], Mapping):
        raise RuntimeError(f"No cluster entry returned by kubectl config view for {clean_src_ctx}")
    cluster_obj = clusters_list[0].get("cluster")
    if not isinstance(cluster_obj, Mapping):
        raise RuntimeError(f"Malformed cluster entry returned by kubectl config view for {clean_src_ctx}")
    server = str(cluster_obj.get("server") or "").strip()
    if not server:
        raise RuntimeError(f"Missing cluster server URL for {clean_src_ctx}")

    ca_data = str(cluster_obj.get("certificate-authority-data") or "").strip()
    ca_file = str(cluster_obj.get("certificate-authority") or "").strip()
    tls_server_name = str(cluster_obj.get("tls-server-name") or "").strip()
    insecure_skip = bool(cluster_obj.get("insecure-skip-tls-verify", False))

    token_proc = _run_kubectl(cmd_runner, token_args)
    if token_proc.returncode != 0:
        raise RuntimeError(
            f"Failed to mint TokenRequest for {clean_cluster} ({clean_ns}/{clean_sa}): "
            f"{_kubectl_error_summary(token_proc)}"
        )
    raw_token = (token_proc.stdout or "").strip()
    if not raw_token or "\n" in raw_token or "\r" in raw_token or any(ch.isspace() for ch in raw_token):
        raise RuntimeError(f"Minted token for {clean_cluster} is empty or malformed")

    user_name = f"{clean_cluster}-{clean_sa}"
    rendered = render_alert_reader_kubeconfig(
        cluster_name=clean_cluster,
        context_name=clean_ctx_name,
        user_name=user_name,
        namespace=clean_ns,
        server=server,
        token=raw_token,
        ca_data=ca_data,
        ca_file=ca_file,
        tls_server_name=tls_server_name,
        insecure_skip_tls_verify=insecure_skip,
    )
    written_path = write_kubeconfig_atomic(dest_path, rendered)
    inspection = inspect_kubeconfig_token_expiry(written_path, context=clean_ctx_name, now=now_val)

    verify_res = None
    if verify:
        verify_res = verify_alert_reader_kubeconfig(
            written_path,
            context_name=clean_ctx_name,
            namespace=clean_ns,
            alertmanager_service=clean_svc,
            cmd_runner=cmd_runner,
        )

    return {
        "cluster": clean_cluster,
        "source_context": clean_src_ctx,
        "context_name": clean_ctx_name,
        "output_path": str(written_path),
        "duration": clean_duration,
        "duration_seconds": duration_s,
        "action": "renewed",
        "inspection": inspection,
        "verification": verify_res,
    }


def _parse_cluster_kv_list(items: Sequence[str] | None, label: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in items or ():
        s = str(raw or "").strip()
        if "=" not in s:
            raise ValueError(f"Expected CLUSTER=VALUE for {label}, got {raw!r}")
        k, v = s.split("=", 1)
        clean_k = _validate_kube_ident(k, f"{label} cluster")
        clean_v = _validate_kube_ident(v, f"{label} value")
        out[clean_k] = clean_v
    return out


def _resolve_target_clusters(
    *,
    clusters: Sequence[str] | None,
    from_config: bool,
    config_path: Path | None,
) -> list[str]:
    from .kube_watch import load_kube_watch_config

    resolved: list[str] = []
    for raw in clusters or ():
        clean = _validate_kube_ident(raw, "cluster")
        if clean not in resolved:
            resolved.append(clean)
    if from_config or not resolved:
        cfg = load_kube_watch_config(config_path=config_path)
        for c in cfg.clusters:
            clean = _validate_kube_ident(c, "cluster")
            if clean not in resolved:
                resolved.append(clean)
    return resolved


def provision_many(
    clusters: Sequence[str],
    *,
    source_contexts: Mapping[str, str] | None = None,
    source_kubeconfig: Path | str | None = None,
    output_dir: Path | str | None = None,
    namespace: str = DEFAULT_ALERT_READER_NAMESPACE,
    service_account: str = DEFAULT_ALERT_READER_SA,
    duration: str = DEFAULT_TOKEN_DURATION,
    alertmanager_service: str = DEFAULT_ALERTMANAGER_SERVICE,
    if_expiring_within: int | float | str | None = None,
    force: bool = False,
    verify: bool = False,
    update_config: bool = False,
    from_config: bool = False,
    config_path: Path | str | None = None,
    dry_run: bool = False,
    cmd_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Provision or renew kubeconfigs for multiple clusters and optionally update `kube-watch.json`."""
    from dataclasses import replace
    from .kube_watch import AlertmanagerClusterAuth, load_kube_watch_config, save_kube_watch_config

    cfg_p = Path(config_path).expanduser() if config_path is not None else None
    existing_cfg = load_kube_watch_config(config_path=cfg_p) if (from_config or config_path is not None or update_config) else None

    src_map = dict(source_contexts or {})
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for cluster in clusters:
        override = (
            existing_cfg.alertmanager_clusters.get(cluster)
            if existing_cfg is not None
            else None
        )
        eff_output_path = (
            override.kubeconfig
            if (output_dir is None and override is not None and not override.error and override.kubeconfig)
            else None
        )
        eff_context_name = (
            override.context
            if (override is not None and not override.error and override.context)
            else ""
        )
        try:
            res = provision_alert_reader_kubeconfig(
                cluster,
                source_context=src_map.get(cluster, cluster),
                source_kubeconfig=source_kubeconfig,
                output_path=eff_output_path,
                output_dir=output_dir,
                context_name=eff_context_name,
                namespace=namespace,
                service_account=service_account,
                duration=duration,
                alertmanager_service=alertmanager_service,
                if_expiring_within=if_expiring_within,
                force=force,
                verify=verify,
                dry_run=dry_run,
                cmd_runner=cmd_runner,
                now_fn=now_fn,
            )
            results.append(res)
        except Exception as exc:
            errors.append({"cluster": cluster, "error": str(exc)})

    updated_config_path: str | None = None
    if update_config and not dry_run and not errors and results:
        existing = existing_cfg if existing_cfg is not None else load_kube_watch_config(config_path=cfg_p)
        new_auth = dict(existing.alertmanager_clusters)
        for res in results:
            new_auth[res["cluster"]] = AlertmanagerClusterAuth(
                kubeconfig=res["output_path"],
                context=res["context_name"],
            )
        updated_cfg = replace(existing, alertmanager_clusters=new_auth)
        saved = save_kube_watch_config(updated_cfg, config_path=cfg_p)
        updated_config_path = str(saved)

    return {
        "ok": len(errors) == 0,
        "dry_run": dry_run,
        "results": results,
        "errors": errors,
        "updated_config_path": updated_config_path,
    }


def status_many(
    clusters: Sequence[str],
    *,
    output_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Inspect existing alert-reader kubeconfigs for the given clusters."""
    from .kube_watch import load_kube_watch_config

    cfg_p = Path(config_path).expanduser() if config_path is not None else None
    cfg = load_kube_watch_config(config_path=cfg_p)
    entries: dict[str, dict[str, Any]] = {}
    all_healthy = True

    for cluster in clusters:
        override = cfg.alertmanager_clusters.get(cluster)
        if override is not None and override.error:
            all_healthy = False
            entries[cluster] = {
                "context": override.context or default_alert_reader_context(cluster),
                "healthy": False,
                "path": override.kubeconfig or str(default_alert_reader_kubeconfig_path(cluster, output_dir=output_dir)),
                "exists": False,
                "is_file": False,
                "mode": None,
                "permissions_ok": False,
                "has_token": False,
                "token_format": "none",
                "subject": None,
                "issued_at": None,
                "expires_at": None,
                "expires_at_epoch": None,
                "seconds_remaining": None,
                "expired": None,
                "error": f"invalid_auth_config:{override.error}",
            }
            continue
        if output_dir is not None:
            kc_path = default_alert_reader_kubeconfig_path(cluster, output_dir=output_dir)
            ctx_name = (override.context if override is not None and override.context else default_alert_reader_context(cluster))
        elif override is not None and override.kubeconfig:
            kc_path = Path(override.kubeconfig).expanduser()
            ctx_name = override.context or default_alert_reader_context(cluster)
        else:
            kc_path = default_alert_reader_kubeconfig_path(cluster, output_dir=output_dir)
            ctx_name = (override.context if override is not None and override.context else default_alert_reader_context(cluster))
        info = inspect_kubeconfig_token_expiry(kc_path, context=ctx_name, now=now)
        healthy = (
            info.get("exists") is True
            and info.get("permissions_ok") is True
            and info.get("has_token") is True
            and info.get("expired") is not True
            and info.get("error") is None
        )
        if not healthy:
            all_healthy = False
        entries[cluster] = {
            "context": ctx_name,
            "healthy": healthy,
            **info,
        }

    return {
        "healthy": all_healthy and len(entries) > 0,
        "clusters": entries,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="factory-alert-reader-kubeconfig",
        description="Provision, renew, and inspect short-lived factory-alert-reader TokenRequest kubeconfigs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_renew = sub.add_parser("renew", help="Mint or renew per-cluster factory-alert-reader kubeconfigs")
    p_renew.add_argument("--cluster", action="append", default=None, help="Target logical cluster (repeatable)")
    p_renew.add_argument("--from-config", action="store_true", help="Read clusters from kube-watch.json")
    p_renew.add_argument(
        "--source-context",
        action="append",
        default=None,
        help="Admin source context mapping CLUSTER=CTX (repeatable)",
    )
    p_renew.add_argument("--source-kubeconfig", default=None, help="Path to source admin kubeconfig")
    p_renew.add_argument("--output-dir", default=None, help="Directory for <cluster>-alert-reader.kubeconfig")
    p_renew.add_argument("--duration", default=DEFAULT_TOKEN_DURATION, help="TokenRequest duration (default: 24h)")
    p_renew.add_argument("--namespace", default=DEFAULT_ALERT_READER_NAMESPACE, help="ServiceAccount namespace")
    p_renew.add_argument("--service-account", default=DEFAULT_ALERT_READER_SA, help="ServiceAccount name")
    p_renew.add_argument(
        "--alertmanager-service",
        default=DEFAULT_ALERTMANAGER_SERVICE,
        help="Alertmanager service proxy resource name",
    )
    p_renew.add_argument(
        "--if-expiring-within",
        default=None,
        help="Skip renewal when existing 0600 token has more than this duration remaining (e.g. 2h)",
    )
    p_renew.add_argument("--force", action="store_true", help="Force renewal even if token is still valid")
    p_renew.add_argument("--verify", action="store_true", help="Verify Alertmanager proxy and negative secrets RBAC")
    p_renew.add_argument(
        "--update-config",
        action="store_true",
        help="Atomically update alertmanager_clusters in kube-watch.json after successful renewal",
    )
    p_renew.add_argument("--config", default=None, help="Override path to kube-watch.json")
    p_renew.add_argument("--dry-run", action="store_true", help="Print planned actions without running kubectl or writing")
    p_renew.add_argument(
        "--with-ci-reader",
        action="store_true",
        help="Also mint or renew bay-ci-reader.kubeconfig in the same run",
    )

    p_status = sub.add_parser("status", help="Inspect existing factory-alert-reader kubeconfig permissions and expiry")
    p_status.add_argument("--cluster", action="append", default=None, help="Target logical cluster (repeatable)")
    p_status.add_argument("--from-config", action="store_true", help="Read clusters from kube-watch.json")
    p_status.add_argument("--output-dir", default=None, help="Directory for <cluster>-alert-reader.kubeconfig")
    p_status.add_argument("--config", default=None, help="Override path to kube-watch.json")

    p_renew_ci = sub.add_parser("renew-ci", help="Mint or renew bay-ci-reader TokenRequest kubeconfig")
    p_renew_ci.add_argument("--cluster", default=DEFAULT_CI_READER_CLUSTER, help="Target logical cluster (default: bay)")
    p_renew_ci.add_argument("--source-context", default="", help="Admin source kubeconfig context")
    p_renew_ci.add_argument("--source-kubeconfig", default=None, help="Path to source admin kubeconfig")
    p_renew_ci.add_argument("--output-path", default=None, help="Explicit destination kubeconfig path")
    p_renew_ci.add_argument("--output-dir", default=None, help="Directory for <cluster>-ci-reader.kubeconfig")
    p_renew_ci.add_argument("--context-name", default="", help="Override rendered context name")
    p_renew_ci.add_argument("--duration", default=DEFAULT_TOKEN_DURATION, help="TokenRequest duration (default: 24h)")
    p_renew_ci.add_argument("--namespace", default=DEFAULT_CI_READER_NAMESPACE, help="ServiceAccount namespace")
    p_renew_ci.add_argument("--service-account", default=DEFAULT_CI_READER_SA, help="ServiceAccount name")
    p_renew_ci.add_argument("--ci-bridge-service", default=DEFAULT_CI_BRIDGE_SERVICE, help="ci-event-bridge service proxy resource name")
    p_renew_ci.add_argument("--if-expiring-within", default=None, help="Skip renewal when existing 0600 token has more than this duration remaining")
    p_renew_ci.add_argument("--force", action="store_true", help="Force renewal even if token is still valid")
    p_renew_ci.add_argument("--verify", action="store_true", help="Verify ci-event-bridge healthz proxy and negative RBAC")
    p_renew_ci.add_argument("--dry-run", action="store_true", help="Print planned actions without running kubectl or writing")

    p_status_ci = sub.add_parser("status-ci", help="Inspect existing factory-ci-reader kubeconfig permissions and expiry")
    p_status_ci.add_argument("--cluster", default=DEFAULT_CI_READER_CLUSTER, help="Target logical cluster (default: bay)")
    p_status_ci.add_argument("--output-path", default=None, help="Explicit kubeconfig path")
    p_status_ci.add_argument("--output-dir", default=None, help="Directory for <cluster>-ci-reader.kubeconfig")
    p_status_ci.add_argument("--context-name", default="", help="Override context name to inspect")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    cfg_path = Path(args.config).expanduser() if getattr(args, "config", None) else None

    try:
        if args.command == "renew-ci":
            report = provision_ci_reader_kubeconfig(
                args.cluster,
                source_context=args.source_context,
                source_kubeconfig=args.source_kubeconfig,
                output_path=args.output_path,
                output_dir=args.output_dir,
                context_name=args.context_name,
                namespace=args.namespace,
                service_account=args.service_account,
                duration=args.duration,
                ci_bridge_service=args.ci_bridge_service,
                if_expiring_within=args.if_expiring_within,
                force=bool(args.force),
                verify=bool(args.verify),
                dry_run=bool(args.dry_run),
            )
            print(json.dumps(report, indent=2))
            return 0 if report.get("ok") else 1

        if args.command == "status-ci":
            report = status_ci_reader(
                args.cluster,
                output_path=args.output_path,
                output_dir=args.output_dir,
                context_name=args.context_name,
            )
            print(json.dumps(report, indent=2))
            return 0 if report.get("healthy") else 1

        clusters = _resolve_target_clusters(
            clusters=getattr(args, "cluster", None),
            from_config=bool(getattr(args, "from_config", False)),
            config_path=cfg_path,
        )
        if args.command == "renew":
            src_map = _parse_cluster_kv_list(getattr(args, "source_context", None), "--source-context")
            report = provision_many(
                clusters,
                source_contexts=src_map,
                source_kubeconfig=args.source_kubeconfig,
                output_dir=args.output_dir,
                namespace=args.namespace,
                service_account=args.service_account,
                duration=args.duration,
                alertmanager_service=args.alertmanager_service,
                if_expiring_within=args.if_expiring_within,
                force=bool(args.force),
                verify=bool(args.verify),
                update_config=bool(args.update_config),
                from_config=bool(getattr(args, "from_config", False)),
                config_path=cfg_path,
                dry_run=bool(args.dry_run),
            )
            if bool(getattr(args, "with_ci_reader", False)):
                ci_ok = False
                try:
                    ci_res = provision_ci_reader_kubeconfig(
                        DEFAULT_CI_READER_CLUSTER,
                        source_context=src_map.get(DEFAULT_CI_READER_CLUSTER, DEFAULT_CI_READER_CLUSTER),
                        source_kubeconfig=args.source_kubeconfig,
                        output_dir=args.output_dir,
                        duration=args.duration,
                        if_expiring_within=args.if_expiring_within,
                        force=bool(args.force),
                        verify=bool(args.verify),
                        dry_run=bool(args.dry_run),
                    )
                    ci_ok = bool(ci_res.get("ok"))
                except Exception as exc:
                    ci_res = {"ok": False, "cluster": DEFAULT_CI_READER_CLUSTER, "error": str(exc)}
                report["ci_reader"] = ci_res
                report["ok"] = bool(report.get("ok")) and ci_ok
            print(json.dumps(report, indent=2))
            return 0 if report.get("ok") else 1

        if args.command == "status":
            report = status_many(
                clusters,
                output_dir=args.output_dir,
                config_path=cfg_path,
            )
            print(json.dumps(report, indent=2))
            return 0 if report.get("healthy") else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
