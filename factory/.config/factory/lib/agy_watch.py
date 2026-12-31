"""Proactive Antigravity CLI (agy) compatibility smoke suite and version-bump watcher."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request

from .artifacts import apply_agy_proxy_env, build_headless_agy_env, prepare_isolated_agy_home
from .beads import BeadIssue, _best_effort_bd_dolt_push, close_bead, create_bead, list_open_beads
from .capabilities import probe_agy_version
from .experiments import load_experiments_config
from .herdr_backends import (
    AGY_ELIGIBILITY_ERROR_RE,
    AGY_EXPERIMENTS_FAILED_RE,
    AGY_EXPERIMENTS_REFRESHED_MARKER,
    AGY_MODEL_ERROR_RE,
    AGY_MODEL_FLAG_FAILED_RE,
    AGY_MODEL_PROPAGATED_LABEL_RE,
    AGY_MODEL_PROPAGATED_MARKER,
    AGY_NETWORK_TIMEOUT_RE,
    agy_model_matches_label,
)
from .jev_questions import (
    DEFAULT_CONFIG_DIR,
    MODEL_BRAIN,
    MODEL_BRAIN_FAST,
    MODEL_BRAIN_STANDARD,
    MODEL_BUILDER_DEFAULT,
    MODEL_BUILDER_FAST,
    MODEL_CEO,
    MODEL_ORCHESTRATOR,
    agy_model_args,
)
from .ledger import AgyStartupErrorRecord, FactoryLedger
from .proactive import ProactiveConfig, load_proactive_config
from .telemetry import parse_agy_stream_json
from .thinker_watch import ThinkerWatchConfig, load_thinker_watch_config

DEFAULT_AGY_WATCH_CONFIG_PATH = (
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "factory" / "agy-watch.json"
)
DEFAULT_RELEASES_URL = "https://antigravity.google/api/releases.json"
VALID_AGY_WATCH_MODES = ("propose", "auto_fix")

REQUIRED_FACTORY_FLAGS: frozenset[str] = frozenset(
    {
        "--add-dir",
        "--disable-slash-commands",
        "--effort",
        "--log-file",
        "--mode",
        "--model",
        "--no-server",
        "--output-format",
        "--print",
        "--resume",
        "--sandbox",
        "--settings",
    }
)

KNOWN_AGY_BOOL_FLAGS: frozenset[str] = frozenset(
    {
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--no-server",
        "--remote-agent",
        "--remote-control",
        "--sandbox",
    }
)

FALLBACK_OSC7577_FLAGS: frozenset[str] = frozenset(
    {
        "-c",
        "-h",
        "-i",
        "-p",
        "-r",
        "-v",
        "--add-dir",
        "--agent",
        "--continue",
        "--conversation",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--effort",
        "--help",
        "--hub",
        "--hub-port",
        "--input-format",
        "--json-schema",
        "--log-file",
        "--mode",
        "--model",
        "--new-project",
        "--no-server",
        "--output-format",
        "--print",
        "--print-timeout",
        "--project",
        "--prompt",
        "--prompt-interactive",
        "--remote-agent",
        "--remote-control",
        "--remote-control-name",
        "--resume",
        "--sandbox",
        "--server",
        "--settings",
        "--version",
    }
)

FALLBACK_OSC7577_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "acp",
        "agent",
        "agents",
        "agentview",
        "changelog",
        "conversations",
        "help",
        "install",
        "login",
        "logout",
        "mcp",
        "mic-serve",
        "models",
        "plugin",
        "plugins",
        "remote-control",
        "server",
        "update",
        "usage",
    }
)

_SEMVER_RE = re.compile(r"\b(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?\b")
_MAX_RELEASES_BYTES = 2 * 1024 * 1024
_HELP_FLAG_RE = re.compile(r"^\s+(--?[A-Za-z0-9][A-Za-z0-9_-]*)\b")
_HELP_SUBCMD_RE = re.compile(r"^\s+([a-z][a-z0-9_-]*)\s{2,}\S")
_MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._/@-]*[a-z0-9]$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_STDERR_WARNING_RE = re.compile(
    r"(?:warning:|not supported|not recognized|ignoring the flag|deprecated|failed to construct executor|plan model not specified|tls\s+handshake\s+timeout|eligibility\s+check\s+failed|loadcodeassist[^\n]*(?:\beof\b|unexpected\s+eof|connection\s+reset|context\s+deadline\s+exceeded))",
    re.IGNORECASE,
)
_LOG_HARD_ERROR_RE = re.compile(
    r"(?:--effort is not supported|plan model not specified|failed to construct executor|failed to parse hooks\.json)",
    re.IGNORECASE,
)
_LOG_AUTH_REQUIRED_RE = re.compile(
    r"(?:print mode:\s*silent auth failed|print mode:\s*triggering interactive oauth|consumeroauth:\s*starting oauth flow|authentication required)",
    re.IGNORECASE,
)
_LOG_SILENT_AUTH_OK_MARKER = "Print mode: silent auth succeeded"
_MODELS_TIMEOUT_RE = re.compile(
    r"(?:timed?\s*out|timeout|unexpected\s+eof|\beof\b|connection\s+reset|tls\s+handshake\s+timeout)",
    re.IGNORECASE,
)
_MODELS_AUTH_ERROR_RE = re.compile(
    r"(?:please\s+sign\s+in|sign\s+in\s+to\s+view\s+available\s+models|authentication\s+required)",
    re.IGNORECASE,
)
_MODELS_MAX_ATTEMPTS = 2
_PRINT_SMOKE_MAX_ATTEMPTS = 2


def default_dotfiles_repo() -> Path:
    here = Path(__file__).resolve()
    if len(here.parents) >= 5:
        candidate = here.parents[4]
        if (candidate / "validate.py").is_file() and (candidate / "factory").is_dir():
            return candidate
    return (Path.home() / "dotfiles").expanduser()


def resolve_agy_watch_config_path(config_path: str | Path | None = None) -> Path:
    if config_path is not None:
        return Path(config_path).expanduser()
    env_override = os.environ.get("FACTORY_AGY_WATCH_CONFIG", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return DEFAULT_AGY_WATCH_CONFIG_PATH


@dataclass(frozen=True)
class AgyWatchConfig:
    enabled: bool = False
    paused: bool = False
    mode: str = "propose"
    auto_spawn_label: str = "auto-factory"
    auto_spawn_on_warn: bool = False
    auto_close_resolved: bool = True
    dotfiles_repo: str = ""
    releases_url: str = DEFAULT_RELEASES_URL
    check_upstream: bool = True
    check_fleet: bool = True
    local_poll_interval_s: float = 300.0
    upstream_poll_interval_s: float = 21600.0
    smoke_max_age_s: float = 86400.0
    smoke_model: str = MODEL_BUILDER_FAST
    smoke_timeout_s: float = 60.0
    sync_dolt: bool = True
    collect_startup_errors: bool = True
    startup_error_window_s: float = 21600.0
    startup_error_unrecovered_threshold: int = 1
    startup_error_burst_threshold: int = 3
    startup_error_post_upgrade_burst_threshold: int = 2
    startup_error_post_upgrade_window_s: float = 86400.0

    def resolved_dotfiles_repo(self) -> Path:
        raw = self.dotfiles_repo.strip()
        return Path(raw).expanduser() if raw else default_dotfiles_repo()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _safe_float(raw: Any, default: float, *, minimum: float) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return max(minimum, default)
    return max(minimum, val)


def _safe_int(raw: Any, default: int, *, minimum: int) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return max(minimum, default)
    return max(minimum, val)


def validate_releases_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError(f"Unsupported releases_url (expected http(s) URL with host): {cleaned!r}")
    return cleaned


def load_agy_watch_config(config_path: str | Path | None = None) -> AgyWatchConfig:
    path = resolve_agy_watch_config_path(config_path)
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            raw = {}
    mode = str(raw.get("mode") or "propose").strip()
    if mode not in VALID_AGY_WATCH_MODES:
        mode = "propose"
    paused = bool(raw.get("paused", False))
    env_paused = os.environ.get("FACTORY_AGY_WATCH_PAUSED", "").strip().lower()
    if env_paused in ("1", "true", "yes", "on"):
        paused = True
    elif env_paused in ("0", "false", "no", "off"):
        paused = False
    raw_url = str(raw.get("releases_url") or DEFAULT_RELEASES_URL).strip() or DEFAULT_RELEASES_URL
    try:
        releases_url = validate_releases_url(raw_url)
    except ValueError:
        releases_url = DEFAULT_RELEASES_URL
    return AgyWatchConfig(
        enabled=bool(raw.get("enabled", False)),
        paused=paused,
        mode=mode,
        auto_spawn_label=str(raw.get("auto_spawn_label") or "auto-factory").strip() or "auto-factory",
        auto_spawn_on_warn=bool(raw.get("auto_spawn_on_warn", False)),
        auto_close_resolved=bool(raw.get("auto_close_resolved", True)),
        dotfiles_repo=str(raw.get("dotfiles_repo") or "").strip(),
        releases_url=releases_url,
        check_upstream=bool(raw.get("check_upstream", True)),
        check_fleet=bool(raw.get("check_fleet", True)),
        local_poll_interval_s=_safe_float(raw.get("local_poll_interval_s", 300.0), 300.0, minimum=10.0),
        upstream_poll_interval_s=_safe_float(raw.get("upstream_poll_interval_s", 21600.0), 21600.0, minimum=60.0),
        smoke_max_age_s=_safe_float(raw.get("smoke_max_age_s", 86400.0), 86400.0, minimum=60.0),
        smoke_model=str(raw.get("smoke_model") or MODEL_BUILDER_FAST).strip() or MODEL_BUILDER_FAST,
        smoke_timeout_s=_safe_float(raw.get("smoke_timeout_s", 60.0), 60.0, minimum=10.0),
        sync_dolt=bool(raw.get("sync_dolt", True)),
        collect_startup_errors=bool(raw.get("collect_startup_errors", True)),
        startup_error_window_s=_safe_float(raw.get("startup_error_window_s", 21600.0), 21600.0, minimum=300.0),
        startup_error_unrecovered_threshold=_safe_int(
            raw.get("startup_error_unrecovered_threshold", 1), 1, minimum=1
        ),
        startup_error_burst_threshold=_safe_int(
            raw.get("startup_error_burst_threshold", 3), 3, minimum=1
        ),
        startup_error_post_upgrade_burst_threshold=_safe_int(
            raw.get("startup_error_post_upgrade_burst_threshold", 2), 2, minimum=1
        ),
        startup_error_post_upgrade_window_s=_safe_float(
            raw.get("startup_error_post_upgrade_window_s", 86400.0), 86400.0, minimum=600.0
        ),
    )


def save_agy_watch_config(cfg: AgyWatchConfig, *, config_path: str | Path | None = None) -> Path:
    path = resolve_agy_watch_config_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(cfg.to_dict(), indent=2, sort_keys=True) + "\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def parse_semver(version: str | None) -> tuple[int, int, int, int, str] | None:
    if not version:
        return None
    m = _SEMVER_RE.search(str(version))
    if not m:
        return None
    prerelease = m.group(4) or ""
    is_final = 0 if prerelease else 1
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), is_final, prerelease)


def is_newer_version(candidate: str | None, current: str | None) -> bool:
    cand_t = parse_semver(candidate)
    curr_t = parse_semver(current)
    if cand_t is not None and curr_t is not None:
        return cand_t > curr_t
    c_str = (candidate or "").strip()
    cur_str = (current or "").strip()
    return bool(c_str and cur_str and c_str != cur_str)


def _load_osc7577_known_sets(dotfiles_repo: Path | None = None) -> tuple[frozenset[str], frozenset[str]]:
    candidates = [
        (dotfiles_repo or default_dotfiles_repo()) / "agy" / ".gemini" / "antigravity-cli" / "osc7577.py",
        Path.home() / ".gemini" / "antigravity-cli" / "osc7577.py",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location("_agy_watch_osc7577", str(path))
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            flags: set[str] = set(KNOWN_AGY_BOOL_FLAGS)
            for attr in (
                "_NON_INTERACTIVE_FLAGS",
                "_PRESERVE_VALUE_FLAGS",
                "_PRESERVE_BOOL_FLAGS",
                "_STRIP_BOOL_FLAGS",
                "_STRIP_VALUE_FLAGS",
                "_STRIP_PROMPT_VALUE_FLAGS",
            ):
                val = getattr(mod, attr, ())
                if isinstance(val, (set, frozenset, list, tuple)):
                    flags.update(str(item) for item in val)
            subcmds_raw = getattr(mod, "_NON_INTERACTIVE_SUBCOMMANDS", ())
            subcmds = frozenset(str(item) for item in subcmds_raw) if subcmds_raw else FALLBACK_OSC7577_SUBCOMMANDS
            return (frozenset(flags), subcmds)
        except Exception:
            continue
    return (frozenset(FALLBACK_OSC7577_FLAGS | KNOWN_AGY_BOOL_FLAGS), FALLBACK_OSC7577_SUBCOMMANDS)


def parse_agy_help(help_text: str) -> tuple[set[str], set[str]]:
    flags: set[str] = set()
    subcommands: set[str] = set()
    in_subcommands = False
    for raw_line in (help_text or "").splitlines():
        line = raw_line.rstrip("\r\n")
        stripped = line.strip()
        if stripped.lower().startswith("available subcommands:"):
            in_subcommands = True
            continue
        if not stripped:
            continue
        if in_subcommands:
            m_sub = _HELP_SUBCMD_RE.match(line)
            if m_sub:
                subcommands.add(m_sub.group(1))
        else:
            m_flag = _HELP_FLAG_RE.match(line)
            if m_flag:
                flags.add(m_flag.group(1))
    return flags, subcommands


def parse_agy_models_output(stdout: str) -> set[str]:
    cleaned = _ANSI_RE.sub("", stdout or "")
    models: set[str] = set()
    for raw_line in cleaned.splitlines():
        segment = raw_line.split("\r")[-1].strip()
        if not segment:
            continue
        if "fetching available models" in segment.lower():
            continue
        token = segment.split()[0].strip()
        if _MODEL_ID_RE.match(token) and ("-" in token or "/" in token):
            models.add(token)
    return models


def _xdg_factory_override(env_var: str, filename: str) -> Path | None:
    if os.environ.get(env_var, "").strip():
        return None
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if not xdg:
        return None
    candidate = Path(xdg).expanduser() / "factory" / filename
    if candidate.parent == DEFAULT_CONFIG_DIR:
        return None
    return candidate


def required_factory_models() -> tuple[str, ...]:
    try:
        proactive_model = str(load_proactive_config().model or "").strip() or ProactiveConfig().model
    except Exception:
        proactive_model = ProactiveConfig().model

    thinker_override = _xdg_factory_override("FACTORY_THINKER_WATCH_CONFIG", "thinker-watch.json")
    try:
        thinker_cfg = (
            load_thinker_watch_config(config_path=thinker_override)
            if thinker_override is not None
            else load_thinker_watch_config()
        )
        thinker_model = str(thinker_cfg.stage1_agy_model or "").strip() or ThinkerWatchConfig().stage1_agy_model
    except Exception:
        thinker_model = ThinkerWatchConfig().stage1_agy_model

    exp_override = _xdg_factory_override("FACTORY_EXPERIMENTS_CONFIG", "experiments.json")
    exp_models: list[str] = []
    try:
        exp_cfg = (
            load_experiments_config(config_path=exp_override)
            if exp_override is not None
            else load_experiments_config()
        )
        if isinstance(exp_cfg, Mapping):
            for exp in exp_cfg.get("experiments") or ():
                if not isinstance(exp, Mapping) or not exp.get("enabled", True):
                    continue
                dim = str(exp.get("dimension") or "").strip()
                if dim not in ("builder_model", "brain_model"):
                    continue
                for var in exp.get("variants") or ():
                    if not isinstance(var, Mapping):
                        continue
                    val = var.get("value")
                    if isinstance(val, str) and val.strip():
                        exp_models.append(val.strip())
    except Exception:
        exp_models = []

    models = [
        MODEL_CEO,
        MODEL_ORCHESTRATOR,
        MODEL_BRAIN,
        MODEL_BRAIN_STANDARD,
        MODEL_BRAIN_FAST,
        MODEL_BUILDER_DEFAULT,
        MODEL_BUILDER_FAST,
        proactive_model,
        thinker_model,
        *exp_models,
    ]
    return tuple(dict.fromkeys(m for m in models if m))


def fetch_upstream_cli_release(
    url: str = DEFAULT_RELEASES_URL,
    *,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    validated = validate_releases_url(url)
    req = urllib.request.Request(
        validated,
        headers={"User-Agent": "factory-agy-watch/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw_bytes = resp.read(_MAX_RELEASES_BYTES + 1)
    if len(raw_bytes) > _MAX_RELEASES_BYTES:
        raise ValueError(f"releases.json exceeded {_MAX_RELEASES_BYTES} bytes")
    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    latest = data.get("latest") if isinstance(data, dict) else None
    cli = latest.get("cli") if isinstance(latest, dict) else None
    if not isinstance(cli, dict):
        raise ValueError("releases.json missing latest.cli object")
    highlights = cli.get("highlights")
    return {
        "version": str(cli.get("version") or "").strip(),
        "date": str(cli.get("date") or "").strip(),
        "url": str(cli.get("url") or "").strip(),
        "highlights": [str(item) for item in highlights] if isinstance(highlights, list) else [],
    }


def _check_status_rank(status: str) -> int:
    return {"ok": 0, "skipped": 0, "warn": 1, "fail": 2}.get(status, 2)


def _smoke_env(
    env: Mapping[str, str] | None = None,
    *,
    apply_proxy: bool = False,
) -> dict[str, str]:
    """Build a headless subprocess env for run_agy_smoke without browser or ANTIGRAVITY_* leakage."""
    return build_headless_agy_env(
        env,
        apply_proxy=apply_proxy,
        zshrc_local_path=Path.home() / ".zshrc.local",
        proxy_fn=apply_agy_proxy_env,
    )


def _is_models_timeout_output(stdout: str | None, stderr: str | None) -> bool:
    combined = f"{stderr or ''}\n{stdout or ''}"
    return bool(_MODELS_TIMEOUT_RE.search(combined))


def _is_models_auth_error_output(stdout: str | None, stderr: str | None = None) -> bool:
    combined = f"{stderr or ''}\n{stdout or ''}"
    return bool(_MODELS_AUTH_ERROR_RE.search(combined))


def _evaluate_models_completed_proc(
    proc: subprocess.CompletedProcess[str],
    req_models: Sequence[str],
    *,
    attempt: int,
    retried_after_print_auth: bool = False,
) -> dict[str, Any]:
    if proc.returncode != 0:
        result: dict[str, Any] = {
            "status": "warn",
            "returncode": proc.returncode,
            "error": (proc.stderr or proc.stdout or "").strip()[:300],
            "attempts": attempt,
        }
    else:
        available_models = parse_agy_models_output(proc.stdout or "")
        missing_models = sorted(m for m in req_models if m not in available_models)
        result = {
            "status": "fail" if missing_models else "ok",
            "model_count": len(available_models),
            "required_models": list(req_models),
            "missing_models": missing_models,
            "attempts": attempt,
        }
    if retried_after_print_auth:
        result["retried_after_print_auth"] = True
    return result


def _is_network_transient_startup_error(rec: AgyStartupErrorRecord) -> bool:
    kind = (rec.error_kind or "").strip()
    if kind in ("network_timeout", "eligibility_network_error"):
        return True
    if int(rec.network_timeouts or 0) > 0 and kind not in ("model_mismatch", "eligibility_permanent"):
        return True
    return False


def _record_agy_smoke_token_usage(
    ledger: FactoryLedger | None,
    *,
    model: str,
    host: str,
    parsed_stream: Mapping[str, Any],
    attempt: int = 1,
) -> bool:
    if ledger is None or getattr(ledger, "read_only", False):
        return False
    usage = parsed_stream.get("usage")
    if not isinstance(usage, Mapping) or not usage:
        return False
    try:
        input_tokens = int(usage.get("input_tokens") or 0)
        cache_read_tokens = int(usage.get("cache_read_tokens") or 0)
        cache_write_tokens = int(usage.get("cache_write_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        reasoning_tokens = int(usage.get("reasoning_tokens") or 0)
        if not (input_tokens or cache_read_tokens or cache_write_tokens or output_tokens or reasoning_tokens):
            return False
        conv_id = str(parsed_stream.get("conversation_id") or "").strip()
        session_id = conv_id or f"agy_smoke:{host or 'local'}:{int(time.time())}:{attempt}"
        api_calls = max(1, int(parsed_stream.get("api_calls") or 1))
        parsed_model = str(parsed_stream.get("model") or "").strip()
        resolved_model = (
            parsed_model
            if parsed_model and parsed_model.lower() != "unknown"
            else (str(model or "").strip() or "unknown")
        )
        ledger.record_token_usage(
            lane_id="",
            scope="agy_smoke",
            runtime="agy",
            role="agy_smoke",
            model=resolved_model,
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
        return True
    except Exception:
        return False


def run_agy_smoke(
    *,
    agy_bin: str = "agy",
    model: str = MODEL_BUILDER_FAST,
    timeout_s: float = 60.0,
    skip_network: bool = False,
    host_name: str = "",
    dotfiles_repo: Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ledger: FactoryLedger | None = None,
) -> dict[str, Any]:
    """Run deterministic AGY CLI compatibility checks against an isolated workspace."""
    finder = which_fn or shutil.which
    runner = run_fn or subprocess.run
    resolved_host = host_name.strip() or socket.gethostname()
    resolved_bin = finder(agy_bin) if "/" not in agy_bin else agy_bin
    checks: dict[str, dict[str, Any]] = {}
    ts = time.time()

    if not resolved_bin:
        checks["version"] = {"status": "fail", "error": f"{agy_bin} not found on PATH"}
        return {
            "ok": False,
            "status": "fail",
            "host": resolved_host,
            "version": "",
            "ts": ts,
            "checks": checks,
            "failed_checks": ["version"],
            "warn_checks": [],
            "summary": f"agy binary '{agy_bin}' not found on PATH",
        }

    clean_env = _smoke_env(os.environ, apply_proxy=False)

    def _version_runner(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        call_kwargs = dict(kwargs)
        call_kwargs.setdefault("env", dict(clean_env))
        return runner(cmd, **call_kwargs)

    version = probe_agy_version(which_fn=lambda _name: resolved_bin, run_fn=_version_runner, timeout_s=min(10.0, timeout_s))
    if version:
        checks["version"] = {"status": "ok", "version": version, "binary": resolved_bin}
    else:
        checks["version"] = {"status": "fail", "error": "agy --version failed or returned empty output", "binary": resolved_bin}

    known_flags, known_subcmds = _load_osc7577_known_sets(dotfiles_repo)
    try:
        help_proc = runner(
            [resolved_bin, "--help"],
            capture_output=True,
            text=True,
            env=dict(clean_env),
            timeout=min(15.0, timeout_s),
            check=False,
        )
        help_text = (help_proc.stdout or "") + "\n" + (help_proc.stderr or "")
        if help_proc.returncode != 0:
            checks["cli_flags"] = {
                "status": "fail",
                "returncode": help_proc.returncode,
                "error": help_text.strip()[:300],
            }
        else:
            seen_flags, seen_subcmds = parse_agy_help(help_text)
            missing_required = sorted(REQUIRED_FACTORY_FLAGS - seen_flags)
            new_flags = sorted(seen_flags - known_flags)
            new_subcmds = sorted(seen_subcmds - known_subcmds)
            if missing_required:
                flag_status = "fail"
            elif new_flags or new_subcmds:
                flag_status = "warn"
            else:
                flag_status = "ok"
            checks["cli_flags"] = {
                "status": flag_status,
                "flag_count": len(seen_flags),
                "subcommand_count": len(seen_subcmds),
                "missing_required": missing_required,
                "new_flags": new_flags,
                "new_subcommands": new_subcmds,
            }
    except (OSError, subprocess.SubprocessError) as exc:
        checks["cli_flags"] = {"status": "fail", "error": str(exc)}

    if skip_network:
        checks["models"] = {"status": "skipped", "reason": "skip_network"}
        checks["print_stream_and_hook"] = {"status": "skipped", "reason": "skip_network"}
        checks["cli_log_markers"] = {"status": "skipped", "reason": "skip_network"}
    else:
        base_env = _smoke_env(clean_env, apply_proxy=True)
        req_models = required_factory_models()
        models_result: dict[str, Any] = {"status": "warn", "error": "models check did not run", "attempts": 0}
        for attempt in range(1, _MODELS_MAX_ATTEMPTS + 1):
            try:
                models_proc = runner(
                    [resolved_bin, "models"],
                    capture_output=True,
                    text=True,
                    env=dict(base_env),
                    timeout=min(45.0, timeout_s),
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                models_result = {"status": "warn", "error": str(exc), "attempts": attempt}
                if attempt < _MODELS_MAX_ATTEMPTS:
                    continue
                break
            except (OSError, subprocess.SubprocessError) as exc:
                models_result = {"status": "warn", "error": str(exc), "attempts": attempt}
                break

            models_result = _evaluate_models_completed_proc(
                models_proc,
                req_models,
                attempt=attempt,
            )
            if models_proc.returncode != 0:
                if attempt < _MODELS_MAX_ATTEMPTS and _is_models_timeout_output(
                    models_proc.stdout, models_proc.stderr
                ):
                    continue
                break
            break
        checks["models"] = models_result

        with tempfile.TemporaryDirectory(prefix="agy-smoke-") as td:
            root = Path(td)
            home_dir = root / "home"
            ws_dir = root / "workspace"
            gemini_dir = home_dir / ".gemini"
            agents_dir = ws_dir / ".agents"
            gemini_dir.mkdir(parents=True, exist_ok=True)
            agents_dir.mkdir(parents=True, exist_ok=True)
            prepare_isolated_agy_home(home_dir)

            hook_seen_path = root / "hook-seen.json"
            hook_script_path = root / "smoke_hook.py"
            hook_script_path.write_text(
                (
                    "import json, pathlib, sys\n"
                    "raw = sys.stdin.read()\n"
                    "try:\n"
                    "    payload = json.loads(raw) if raw.strip() else {}\n"
                    "except Exception:\n"
                    "    payload = {}\n"
                    f"pathlib.Path({str(hook_seen_path)!r}).write_text("
                    "json.dumps({'fired': True, 'invocationNum': payload.get('invocationNum'), "
                    "'conversationId': payload.get('conversationId')}), encoding='utf-8')\n"
                    "if int(payload.get('invocationNum', 0) or 0) == 0:\n"
                    "    print(json.dumps({'injectSteps': [{'systemMessage': {'systemMessage': 'AGY smoke PreInvocation ok.'}}], 'terminationBehavior': ''}))\n"
                    "else:\n"
                    "    print('{}')\n"
                ),
                encoding="utf-8",
            )
            hooks_payload = (
                json.dumps(
                    {
                        "agy-smoke-hook": {
                            "PreInvocation": [
                                {
                                    "type": "command",
                                    "command": f"{shlex.quote(sys.executable)} {shlex.quote(str(hook_script_path))}",
                                    "timeout": 5,
                                }
                            ]
                        }
                    },
                    indent=2,
                )
                + "\n"
            )
            (agents_dir / "hooks.json").write_text(hooks_payload, encoding="utf-8")
            global_cfg_dir = gemini_dir / "config"
            global_cfg_dir.mkdir(parents=True, exist_ok=True)
            (global_cfg_dir / "hooks.json").write_text(hooks_payload, encoding="utf-8")

            settings_payload = json.dumps(
                {
                    "trustedWorkspaces": [str(ws_dir)],
                    "permissions": {
                        "deny": ["write_file(*)", "command(*)"],
                        "allow": [f"read_file({ws_dir})"],
                    },
                },
                sort_keys=True,
            )
            run_env = dict(base_env)
            run_env["HOME"] = str(home_dir)
            print_result: dict[str, Any] = {"status": "fail", "error": "print smoke check did not run", "attempts": 0}
            log_result: dict[str, Any] = {
                "status": "warn",
                "experiments_refreshed": False,
                "model_propagated": False,
                "error": "smoke --log-file was not created",
            }
            any_silent_auth_succeeded = False
            has_hard_log_failure = False
            for attempt in range(1, _PRINT_SMOKE_MAX_ATTEMPTS + 1):
                if hook_seen_path.exists():
                    try:
                        hook_seen_path.unlink()
                    except OSError:
                        pass
                log_file = root / f"smoke-cli-attempt{attempt}.log"
                cmd = [
                    resolved_bin,
                    *agy_model_args(model, "low"),
                    "--no-server",
                    "--log-file",
                    str(log_file),
                    "--settings",
                    settings_payload,
                    "--disable-slash-commands",
                    "--output-format",
                    "stream-json",
                    "--print",
                    "Reply with only OK",
                ]
                print_timed_out = False
                last_stdout = ""
                last_stderr = ""
                try:
                    proc = runner(
                        cmd,
                        cwd=str(ws_dir),
                        env=run_env,
                        capture_output=True,
                        text=True,
                        timeout=timeout_s,
                        check=False,
                    )
                    last_stdout = proc.stdout or ""
                    last_stderr = proc.stderr or ""
                    parsed = parse_agy_stream_json(last_stdout.splitlines(), {})
                    if ledger is not None:
                        _record_agy_smoke_token_usage(
                            ledger,
                            model=model,
                            host=resolved_host,
                            parsed_stream=parsed,
                            attempt=attempt,
                        )
                    warnings = [
                        line.strip()
                        for line in last_stderr.splitlines()
                        if line.strip() and _STDERR_WARNING_RE.search(line)
                    ]
                    hook_fired = hook_seen_path.is_file()
                    stream_ok = bool(parsed.get("conversation_id") and parsed.get("assistant_text"))
                    if proc.returncode != 0 or not stream_ok or not hook_fired:
                        p_status = "fail"
                    elif warnings:
                        p_status = "warn"
                    else:
                        p_status = "ok"
                    print_result = {
                        "status": p_status,
                        "returncode": proc.returncode,
                        "model": parsed.get("model", "unknown"),
                        "conversation_id": parsed.get("conversation_id", ""),
                        "stream_ok": stream_ok,
                        "hook_fired": hook_fired,
                        "warnings": warnings[:10],
                        "attempts": attempt,
                        "usage": parsed.get("usage"),
                        "api_calls": int(parsed.get("api_calls") or 0),
                    }
                except subprocess.TimeoutExpired as exc:
                    print_timed_out = True
                    print_result = {"status": "fail", "error": str(exc), "attempts": attempt}
                except (OSError, subprocess.SubprocessError) as exc:
                    print_result = {"status": "fail", "error": str(exc), "attempts": attempt}

                has_hard_log_failure = False
                model_perm_flag = False
                net_induced_flag = False
                if log_file.is_file():
                    try:
                        log_text = log_file.read_text(encoding="utf-8", errors="replace")
                    except OSError as exc:
                        log_result = {"status": "warn", "error": str(exc)}
                    else:
                        exp_ok = AGY_EXPERIMENTS_REFRESHED_MARKER in log_text
                        model_ok = AGY_MODEL_PROPAGATED_MARKER in log_text
                        propagated_labels = AGY_MODEL_PROPAGATED_LABEL_RE.findall(log_text)
                        propagated_model_label = propagated_labels[-1].strip() if propagated_labels else None
                        model_mismatch = bool(
                            model
                            and propagated_model_label
                            and not agy_model_matches_label(model, propagated_model_label)
                        )
                        lines = log_text.splitlines()
                        model_flag_failed = sum(1 for line in lines if AGY_MODEL_FLAG_FAILED_RE.search(line))
                        experiments_failed = bool(AGY_EXPERIMENTS_FAILED_RE.search(log_text))
                        model_permanently_failed = (not model_ok) and (model_flag_failed >= 2)
                        silent_auth_ok = _LOG_SILENT_AUTH_OK_MARKER in log_text
                        if silent_auth_ok:
                            any_silent_auth_succeeded = True
                        auth_failed_lines = (
                            []
                            if silent_auth_ok
                            else [line.strip() for line in lines if _LOG_AUTH_REQUIRED_RE.search(line)]
                        )
                        auth_required = bool(auth_failed_lines)
                        hard_log_errors = [
                            line.strip()
                            for line in lines
                            if _LOG_HARD_ERROR_RE.search(line)
                        ] + auth_failed_lines
                        log_errors = [
                            line.strip()
                            for line in lines
                            if _LOG_HARD_ERROR_RE.search(line)
                            or (not model_ok and AGY_MODEL_ERROR_RE.search(line))
                        ] + auth_failed_lines
                        transient_model_errors = [
                            line.strip()
                            for line in lines
                            if model_ok and AGY_MODEL_ERROR_RE.search(line)
                        ]
                        network_timeouts = [
                            line.strip()
                            for line in lines
                            if AGY_NETWORK_TIMEOUT_RE.search(line)
                        ]
                        eligibility_errors = [
                            line.strip()
                            for line in lines
                            if AGY_ELIGIBILITY_ERROR_RE.search(line)
                        ]
                        network_induced = bool(
                            (network_timeouts or eligibility_errors)
                            and not hard_log_errors
                            and not model_mismatch
                        )
                        model_perm_flag = model_permanently_failed
                        net_induced_flag = network_induced
                        has_hard_log_failure = bool(
                            hard_log_errors
                            or model_mismatch
                            or (log_errors and not network_induced)
                            or (model_permanently_failed and not network_induced)
                        )
                        if has_hard_log_failure:
                            log_status = "fail"
                        elif (
                            not exp_ok
                            or not model_ok
                            or transient_model_errors
                            or network_timeouts
                            or eligibility_errors
                            or experiments_failed
                            or (model_permanently_failed and network_induced)
                        ):
                            log_status = "warn"
                        else:
                            log_status = "ok"
                        log_result = {
                            "status": log_status,
                            "experiments_refreshed": exp_ok,
                            "model_propagated": model_ok,
                            "propagated_model_label": propagated_model_label,
                            "model_mismatch": model_mismatch,
                            "model_flag_failed": model_flag_failed,
                            "experiments_failed": experiments_failed,
                            "model_permanently_failed": model_permanently_failed,
                            "network_induced": network_induced,
                            "auth_required": auth_required,
                            "silent_auth_succeeded": silent_auth_ok,
                            "log_errors": log_errors[:10],
                            "transient_model_errors": transient_model_errors[:10],
                            "network_timeouts": network_timeouts[:10],
                            "eligibility_errors": eligibility_errors[:10],
                        }
                else:
                    log_result = {
                        "status": "warn",
                        "experiments_refreshed": False,
                        "model_propagated": False,
                        "error": "smoke --log-file was not created",
                    }

                should_retry = (
                    attempt < _PRINT_SMOKE_MAX_ATTEMPTS
                    and not has_hard_log_failure
                    and (
                        print_timed_out
                        or (
                            print_result.get("status") == "fail"
                            and (_is_models_timeout_output(last_stdout, last_stderr) or net_induced_flag)
                        )
                        or (model_perm_flag and net_induced_flag)
                    )
                )
                if not should_retry:
                    break
            checks["print_stream_and_hook"] = print_result
            checks["cli_log_markers"] = log_result

        if (
            models_result.get("status") == "warn"
            and models_result.get("returncode") not in (None, 0)
            and _is_models_auth_error_output(models_result.get("error"))
            and print_result.get("returncode") == 0
            and bool(print_result.get("stream_ok"))
            and not has_hard_log_failure
            and not log_result.get("auth_required")
            and any_silent_auth_succeeded
        ):
            retry_attempt = int(models_result.get("attempts") or 0) + 1
            try:
                retry_models_proc = runner(
                    [resolved_bin, "models"],
                    capture_output=True,
                    text=True,
                    env=dict(base_env),
                    timeout=min(45.0, timeout_s),
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError, subprocess.SubprocessError) as exc:
                models_result = {
                    "status": "warn",
                    "error": str(exc),
                    "attempts": retry_attempt,
                    "retried_after_print_auth": True,
                }
            else:
                models_result = _evaluate_models_completed_proc(
                    retry_models_proc,
                    req_models,
                    attempt=retry_attempt,
                    retried_after_print_auth=True,
                )
            checks["models"] = models_result

    failed_checks = sorted(name for name, res in checks.items() if res.get("status") == "fail")
    warn_checks = sorted(name for name, res in checks.items() if res.get("status") == "warn")
    worst = max((_check_status_rank(str(res.get("status") or "fail")) for res in checks.values()), default=0)
    overall = "fail" if worst >= 2 else ("warn" if worst == 1 else "ok")
    if overall == "ok":
        active_count = sum(1 for res in checks.values() if res.get("status") == "ok")
        summary = f"agy {version or 'unknown'}: all {active_count} smoke checks passed"
    else:
        parts: list[str] = []
        if failed_checks:
            parts.append(f"failed={','.join(failed_checks)}")
        if warn_checks:
            parts.append(f"warn={','.join(warn_checks)}")
        summary = f"agy {version or 'unknown'}: " + "; ".join(parts)

    return {
        "ok": overall == "ok",
        "status": overall,
        "host": resolved_host,
        "version": version,
        "ts": ts,
        "checks": checks,
        "failed_checks": failed_checks,
        "warn_checks": warn_checks,
        "summary": summary,
    }


def _normalize_title_key(title: str) -> str:
    return re.sub(r"\s+", " ", (title or "").strip().lower())


def _best_effort_dolt_push(repo_root: Path) -> bool:
    if not (repo_root / ".beads" / "config.yaml").is_file():
        return False
    return _best_effort_bd_dolt_push(repo_root, timeout=25.0)


def summarize_agy_startup_errors(
    records: Sequence[AgyStartupErrorRecord],
    *,
    now: float | None = None,
    window_s: float | None = None,
    recent_limit: int = 10,
) -> dict[str, Any]:
    ref_now = time.time() if now is None else float(now)
    cutoff = (ref_now - float(window_s)) if window_s is not None else None
    filtered = [
        rec for rec in records
        if cutoff is None or rec.created_at >= cutoff
    ]
    filtered.sort(key=lambda r: r.created_at, reverse=True)
    by_kind: dict[str, int] = {}
    by_host: dict[str, int] = {}
    by_version: dict[str, int] = {}
    by_model: dict[str, int] = {}
    unrecovered = 0
    for rec in filtered:
        if not rec.recovered:
            unrecovered += 1
        kind = rec.error_kind or "startup_blocked"
        by_kind[kind] = by_kind.get(kind, 0) + 1
        host = rec.machine or "local"
        by_host[host] = by_host.get(host, 0) + 1
        ver = rec.agy_version or "unknown"
        by_version[ver] = by_version.get(ver, 0) + 1
        if rec.expected_model:
            by_model[rec.expected_model] = by_model.get(rec.expected_model, 0) + 1
    return {
        "total": len(filtered),
        "unrecovered": unrecovered,
        "recovered": len(filtered) - unrecovered,
        "window_s": window_s,
        "by_kind": by_kind,
        "by_host": by_host,
        "by_version": by_version,
        "by_model": by_model,
        "recent": [r.to_dict() for r in filtered[: max(0, int(recent_limit))]],
    }


class AgyWatcher:
    """Poll installed/fleet/upstream AGY versions, run compatibility smoke tests, collect live startup errors, and file deduped dotfiles beads."""

    def __init__(
        self,
        ledger: FactoryLedger,
        *,
        host_name: str = "",
        local_version_fn: Callable[[], str] | None = None,
        local_smoke_fn: Callable[..., dict[str, Any]] | None = None,
        remote_hosts_fn: Callable[[], Sequence[tuple[str, str]]] | None = None,
        remote_smoke_fn: Callable[[str], dict[str, Any]] | None = None,
        startup_errors_fn: Callable[[float], Sequence[AgyStartupErrorRecord]] | None = None,
        upstream_release_fn: Callable[[str], dict[str, Any]] | None = None,
        list_open_beads_fn: Callable[[Path], tuple[list[BeadIssue], str | None]] | None = None,
        create_bead_fn: Callable[..., BeadIssue] | None = None,
        close_bead_fn: Callable[..., dict[str, Any]] | None = None,
        dolt_push_fn: Callable[[Path], bool] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.ledger = ledger
        self.host_name = host_name.strip() or socket.gethostname()
        self.local_version_fn = local_version_fn or probe_agy_version
        self.local_smoke_fn = local_smoke_fn or run_agy_smoke
        self.remote_hosts_fn = remote_hosts_fn
        self.remote_smoke_fn = remote_smoke_fn
        self.startup_errors_fn = startup_errors_fn or (
            lambda since: self.ledger.list_agy_startup_errors(since=since, limit=500)
        )
        self.upstream_release_fn = upstream_release_fn or fetch_upstream_cli_release
        self.list_open_beads_fn = list_open_beads_fn or (lambda repo: list_open_beads(repo, limit=0))
        self.create_bead_fn = create_bead_fn or create_bead
        self.close_bead_fn = close_bead_fn or close_bead
        self.dolt_push_fn = dolt_push_fn or _best_effort_dolt_push
        self.now_fn = now_fn or time.time
        self._last_local_poll_at: float = 0.0
        self._last_upstream_poll_at: float = 0.0

    def _find_open_bead(
        self,
        open_beads: Sequence[BeadIssue],
        *,
        bead_id: str = "",
        title: str = "",
    ) -> BeadIssue | None:
        if bead_id:
            for issue in open_beads:
                if issue.id == bead_id:
                    return issue
        key = _normalize_title_key(title)
        if key:
            for issue in open_beads:
                if _normalize_title_key(issue.title) == key:
                    return issue
        return None

    def _format_smoke_bead(
        self,
        *,
        host: str,
        smoke: Mapping[str, Any],
        auto_spawn: bool,
    ) -> tuple[str, str, str]:
        version = str(smoke.get("version") or "unknown")
        status = str(smoke.get("status") or "fail")
        failed = list(smoke.get("failed_checks") or [])
        warned = list(smoke.get("warn_checks") or [])
        bad = failed or warned or [status]
        title = f"[agy-watch] Fix agy {version} compatibility ({', '.join(bad)}) on {host}"
        description = (
            f"Automated AGY compatibility smoke check reported status `{status}` on host `{host}` "
            f"for installed `agy {version}`.\n\n"
            f"Summary: {smoke.get('summary') or ''}\n\n"
            "Inspect and update the affected dotfiles integration points as needed:\n"
            "- `factory/.config/factory/lib/controller.py`\n"
            "- `factory/.config/factory/lib/herdr_backends.py`\n"
            "- `factory/.config/factory/lib/jev_questions.py`\n"
            "- `factory/.config/factory/lib/osc7577.py`\n"
            "- `agy/.gemini/antigravity-cli/osc7577.py`\n"
            "- `pi/.pi/agent/extensions/agy-worker.ts`\n\n"
            "Smoke output:\n```json\n"
            + json.dumps(dict(smoke), indent=2, sort_keys=True)
            + "\n```\n"
        )
        acceptance = (
            "1. `factory-ctl agy-smoke --json` exits 0 with status `ok`.\n"
            "2. `python3 validate.py` and affected unit tests pass.\n"
            "3. Changes are merged to `main` and synced across fleet via `factory-ctl fleet sync-dotfiles`."
        )
        if auto_spawn:
            acceptance += "\n4. Auto-labeled for Factory proactive lane spawn."
        return title, description, acceptance

    def _format_upstream_bead(
        self,
        *,
        upstream: Mapping[str, Any],
        local_version: str,
    ) -> tuple[str, str, str]:
        ver = str(upstream.get("version") or "unknown")
        rel_date = str(upstream.get("date") or "")
        rel_url = str(upstream.get("url") or "").strip()
        full_url = rel_url if rel_url.startswith(("http://", "https://")) else f"https://antigravity.google{rel_url}"
        highlights = list(upstream.get("highlights") or [])
        title = f"[agy-watch] Prepare dotfiles for upstream agy {ver} (local {local_version or 'unknown'})"
        bullet_lines = "\n".join(f"- {item}" for item in highlights[:10]) or "- (no highlights listed)"
        description = (
            f"Upstream Antigravity CLI release `{ver}` ({rel_date}) is newer than local `{local_version or 'unknown'}`.\n"
            f"Changelog: {full_url}\n\n"
            f"Highlights:\n{bullet_lines}\n\n"
            "Review breaking/changed flags, env vars, settings keys, permission rules, and log markers before upgrading fleet nodes."
        )
        acceptance = (
            "1. Audit upstream CLI release notes against Factory, OSC 7577, and Pi integrations.\n"
            "2. Run `factory-ctl agy-smoke --json` after upgrading a test node and ship any required fixes."
        )
        return title, description, acceptance

    def _format_startup_error_bead(
        self,
        *,
        host: str,
        version: str,
        previous_version: str,
        version_changed_recently: bool,
        error_kind: str,
        records: Sequence[AgyStartupErrorRecord],
        auto_spawn: bool,
    ) -> tuple[str, str, str]:
        ver_label = version or "unknown"
        total = len(records)
        unrecovered = sum(1 for r in records if not r.recovered)
        lanes = sorted({r.lane_id for r in records if r.lane_id})
        roles = sorted({r.role for r in records if r.role})
        expected_models = sorted({r.expected_model for r in records if r.expected_model})
        got_labels = sorted({r.propagated_model_label for r in records if r.propagated_model_label})
        title = f"[agy-watch] Fix agy {ver_label} startup error ({error_kind}) on {host}"
        upgrade_line = (
            f"Yes (`{previous_version or 'unknown'}` -> `{ver_label}` recently detected)"
            if version_changed_recently
            else (f"No (current `{ver_label}`, previous `{previous_version}`)" if previous_version else f"No (current `{ver_label}`)")
        )
        samples: list[dict[str, Any]] = []
        for rec in sorted(records, key=lambda r: r.created_at, reverse=True)[:5]:
            samples.append(
                {
                    "error_id": rec.error_id,
                    "lane_id": rec.lane_id,
                    "issue_id": rec.issue_id,
                    "role": rec.role,
                    "stage": rec.stage,
                    "expected_model": rec.expected_model,
                    "propagated_model_label": rec.propagated_model_label,
                    "recovered": rec.recovered,
                    "attempts": rec.attempts,
                    "model_flag_failed": rec.model_flag_failed,
                    "network_timeouts": rec.network_timeouts,
                    "ccpa_fallback": rec.ccpa_fallback,
                    "log_path": rec.log_path,
                    "excerpt": rec.excerpt,
                    "created_at": rec.created_at,
                }
            )
        description = (
            f"Live Factory AGY startup error telemetry detected `{error_kind}` on host `{host}` "
            f"running `agy {ver_label}`.\n\n"
            f"- Occurrences in window: {total} ({unrecovered} unrecovered, {total - unrecovered} auto-recovered)\n"
            f"- Recent AGY version update: {upgrade_line}\n"
            f"- Affected lanes: {', '.join(lanes[:10]) or 'none (singleton/unknown)'}\n"
            f"- Affected roles: {', '.join(roles) or 'unknown'}\n"
            f"- Expected models: {', '.join(expected_models) or 'unknown'}\n"
            f"- Propagated model labels: {', '.join(got_labels) or 'none'}\n\n"
            "Investigate root cause and patch the affected dotfiles integration points:\n"
            "- `factory/.config/factory/lib/herdr_backends.py`\n"
            "- `factory/.config/factory/lib/controller.py`\n"
            "- `factory/.config/factory/lib/agy_watch.py`\n"
            "- `factory/.config/factory/lib/jev_questions.py`\n"
            "- `agy/.gemini/antigravity-cli/osc7577.py`\n\n"
            "Recent startup error samples:\n```json\n"
            + json.dumps(samples, indent=2, sort_keys=True)
            + "\n```\n"
        )
        acceptance = (
            "1. Root cause of the AGY startup error is identified and fixed (including regression tests).\n"
            "2. `factory-ctl agy-smoke --json`, `python3 validate.py`, and Factory unit tests pass.\n"
            "3. Changes are merged to `main` and synced across fleet via `factory-ctl fleet sync-dotfiles`."
        )
        if auto_spawn:
            acceptance += "\n4. Auto-labeled for Factory proactive lane spawn."
        return title, description, acceptance

    def tick(
        self,
        *,
        cfg_override: AgyWatchConfig | None = None,
        force: bool = False,
        dry_run: bool = False,
        check_upstream: bool | None = None,
        run_smoke_now: bool = False,
        skip_network: bool = False,
    ) -> dict[str, Any]:
        cfg = cfg_override or load_agy_watch_config()
        now = float(self.now_fn())
        env_paused = os.environ.get("FACTORY_AGY_WATCH_PAUSED", "").strip().lower()
        effective_paused = cfg.paused
        if env_paused in ("1", "true", "yes", "on"):
            effective_paused = True
        elif env_paused in ("0", "false", "no", "off"):
            effective_paused = False
        if not force and (not cfg.enabled or effective_paused):
            reason = "env_paused" if (effective_paused and env_paused in ("1", "true", "yes", "on")) else ("paused" if effective_paused else "disabled")
            return {"ok": True, "skipped": True, "reason": reason, "ts": now}

        do_local = force or run_smoke_now or (now - self._last_local_poll_at) >= cfg.local_poll_interval_s
        want_upstream = cfg.check_upstream if check_upstream is None else bool(check_upstream)
        do_upstream = (
            want_upstream
            and not skip_network
            and (force or (now - self._last_upstream_poll_at) >= cfg.upstream_poll_interval_s)
        )
        if not do_local and not do_upstream:
            return {"ok": True, "skipped": True, "reason": "poll_cooldown", "ts": now}

        dotfiles_repo = cfg.resolved_dotfiles_repo()
        open_beads: list[BeadIssue] = []
        beads_err: str | None = None
        if dotfiles_repo.is_dir():
            open_beads, beads_err = self.list_open_beads_fn(dotfiles_repo)

        beads_created: list[dict[str, Any]] = []
        beads_closed: list[dict[str, Any]] = []
        smokes_run: list[dict[str, Any]] = []
        version_changes: list[dict[str, Any]] = []
        startup_error_alerts: list[dict[str, Any]] = []
        errors: list[str] = []
        if beads_err:
            errors.append(f"list_open_beads:{beads_err}")
        dolt_dirty = False
        local_version = ""
        host_versions: dict[str, str] = {}

        if do_local:
            self._last_local_poll_at = now
            local_version = str(self.local_version_fn() or "").strip()
            host_targets: list[tuple[str, str, bool]] = []
            if local_version:
                host_targets.append((self.host_name, local_version, True))
                host_versions[self.host_name] = local_version
            if cfg.check_fleet and not skip_network and self.remote_hosts_fn is not None:
                try:
                    for machine, rver in self.remote_hosts_fn():
                        rver_s = str(rver or "").strip()
                        if machine and machine != self.host_name and rver_s:
                            host_targets.append((machine, rver_s, False))
                            host_versions[machine] = rver_s
                except Exception as exc:
                    errors.append(f"remote_hosts:{exc}")

            for host, version, is_local in host_targets:
                state_fp = f"agy-host-state:{host}"
                prev_state = self.ledger.get_agy_watch_item(state_fp)
                prev_version = prev_state.version if prev_state is not None else ""
                prev_checked = prev_state.last_seen_at if prev_state is not None else 0.0
                version_changed = bool(version and version != prev_version)
                version_upgraded = bool(version and prev_version and version != prev_version)
                prev_changed_at = (
                    prev_state.meta.get("version_changed_at")
                    if prev_state is not None and isinstance(prev_state.meta, Mapping)
                    else None
                )
                version_changed_at = now if version_upgraded else prev_changed_at
                stale = (now - prev_checked) >= cfg.smoke_max_age_s
                if not (force or run_smoke_now or version_changed or stale):
                    continue

                try:
                    if is_local:
                        if self.local_smoke_fn is run_agy_smoke:
                            smoke = self.local_smoke_fn(
                                model=cfg.smoke_model,
                                timeout_s=cfg.smoke_timeout_s,
                                skip_network=skip_network,
                                host_name=host,
                                dotfiles_repo=dotfiles_repo,
                                ledger=None if dry_run else self.ledger,
                            )
                        else:
                            smoke = self.local_smoke_fn(
                                model=cfg.smoke_model,
                                timeout_s=cfg.smoke_timeout_s,
                                skip_network=skip_network,
                                host_name=host,
                                dotfiles_repo=dotfiles_repo,
                            )
                    elif self.remote_smoke_fn is not None:
                        smoke = self.remote_smoke_fn(host)
                    else:
                        continue
                except Exception as exc:
                    errors.append(f"smoke:{host}:{exc}")
                    continue

                if not dry_run and not (is_local and self.local_smoke_fn is run_agy_smoke):
                    smoke_checks = smoke.get("checks")
                    if isinstance(smoke_checks, Mapping):
                        print_check = smoke_checks.get("print_stream_and_hook") or smoke_checks.get("print")
                        if isinstance(print_check, Mapping) and print_check.get("usage"):
                            _record_agy_smoke_token_usage(
                                self.ledger,
                                model=cfg.smoke_model,
                                host=host,
                                parsed_stream=print_check,
                                attempt=int(print_check.get("attempts") or 1),
                            )

                smoke_status = str(smoke.get("status") or "fail")
                smoke_version = str(smoke.get("version") or version)
                host_versions[host] = smoke_version
                if version_upgraded:
                    version_changes.append(
                        {
                            "host": host,
                            "previous_version": prev_version,
                            "version": smoke_version,
                            "ts": now,
                        }
                    )
                    if not dry_run:
                        self.ledger.record_event(
                            "agy_version_changed",
                            {
                                "host": host,
                                "previous_version": prev_version,
                                "version": smoke_version,
                                "ts": now,
                            },
                        )
                smokes_run.append(
                    {
                        "host": host,
                        "version": smoke_version,
                        "version_changed": version_changed,
                        "status": smoke_status,
                        "summary": str(smoke.get("summary") or ""),
                    }
                )
                if not dry_run:
                    self.ledger.upsert_agy_watch_item(
                        state_fp,
                        source_type="agy_host_state",
                        host=host,
                        version=smoke_version,
                        status="ok" if smoke_status == "ok" else smoke_status,
                        repo_root=str(dotfiles_repo),
                        title=f"AGY state on {host}",
                        summary=str(smoke.get("summary") or ""),
                        now=now,
                        meta={
                            "previous_version": prev_version,
                            "version_changed": version_changed,
                            "version_changed_at": version_changed_at,
                            "failed_checks": list(smoke.get("failed_checks") or []),
                            "warn_checks": list(smoke.get("warn_checks") or []),
                        },
                    )

                if smoke_status == "ok":
                    open_smoke_items = self.ledger.list_agy_watch_items(
                        status="open",
                        source_type="agy_local_smoke",
                        host=host,
                    )
                    for item in open_smoke_items:
                        if dry_run:
                            continue
                        can_resolve = True
                        if cfg.auto_close_resolved and item.bead_id and dotfiles_repo.is_dir():
                            if beads_err:
                                can_resolve = False
                            else:
                                matched = self._find_open_bead(open_beads, bead_id=item.bead_id)
                                if matched is not None:
                                    try:
                                        self.close_bead_fn(
                                            dotfiles_repo,
                                            item.bead_id,
                                            reason=f"AGY smoke passed cleanly for agy {smoke_version} on {host}.",
                                            push_dolt=False,
                                        )
                                        beads_closed.append({"host": host, "bead_id": item.bead_id, "version": smoke_version})
                                        dolt_dirty = True
                                    except Exception as exc:
                                        errors.append(f"close_bead:{item.bead_id}:{exc}")
                                        can_resolve = False
                        if can_resolve:
                            self.ledger.mark_agy_watch_resolved(
                                item.fingerprint,
                                now=now,
                                meta_update={"resolved_version": smoke_version},
                            )
                else:
                    issue_fp = f"agy-smoke:{host}:{smoke_version}"
                    existing_item = self.ledger.get_agy_watch_item(issue_fp)
                    auto_spawn = cfg.mode == "auto_fix" and (
                        smoke_status == "fail" or (smoke_status == "warn" and cfg.auto_spawn_on_warn)
                    )
                    title, desc, acc = self._format_smoke_bead(host=host, smoke=smoke, auto_spawn=auto_spawn)
                    open_match = self._find_open_bead(
                        open_beads,
                        bead_id=existing_item.bead_id if existing_item is not None else "",
                        title=title,
                    )
                    bead_id = open_match.id if open_match is not None else (
                        existing_item.bead_id if (beads_err and existing_item is not None and existing_item.status == "open") else ""
                    )
                    if not bead_id and not beads_err and not dry_run and dotfiles_repo.is_dir():
                        labels = ["agy-watch", "agy-compat"]
                        if auto_spawn:
                            labels.append(cfg.auto_spawn_label)
                        try:
                            created = self.create_bead_fn(
                                dotfiles_repo,
                                title,
                                description=desc,
                                priority=1 if smoke_status == "fail" else 2,
                                issue_type="bug",
                                acceptance=acc,
                                labels=labels,
                                actor="factory-agy-watch",
                            )
                            bead_id = created.id
                            open_beads.append(created)
                            beads_created.append(
                                {
                                    "fingerprint": issue_fp,
                                    "bead_id": bead_id,
                                    "host": host,
                                    "version": smoke_version,
                                    "status": smoke_status,
                                    "auto_spawn": auto_spawn,
                                    "title": title,
                                }
                            )
                            dolt_dirty = True
                        except Exception as exc:
                            errors.append(f"create_bead:{issue_fp}:{exc}")
                    if not dry_run:
                        self.ledger.upsert_agy_watch_item(
                            issue_fp,
                            source_type="agy_local_smoke",
                            host=host,
                            version=smoke_version,
                            status="open",
                            bead_id=bead_id,
                            repo_root=str(dotfiles_repo),
                            title=title,
                            summary=str(smoke.get("summary") or ""),
                            now=now,
                            meta={
                                "smoke_status": smoke_status,
                                "auto_spawn": auto_spawn,
                                "failed_checks": list(smoke.get("failed_checks") or []),
                                "warn_checks": list(smoke.get("warn_checks") or []),
                            },
                        )
                        self.ledger.record_event(
                            "agy_watch_signal",
                            {
                                "fingerprint": issue_fp,
                                "host": host,
                                "version": smoke_version,
                                "status": smoke_status,
                                "bead_id": bead_id,
                                "auto_spawn": auto_spawn,
                            },
                        )

            if cfg.collect_startup_errors and self.startup_errors_fn is not None:
                if dotfiles_repo.is_dir() and not beads_err and not dry_run:
                    for open_se in self.ledger.list_agy_watch_items(status="open", source_type="agy_startup_error"):
                        if open_se.bead_id and self._find_open_bead(open_beads, bead_id=open_se.bead_id) is None:
                            self.ledger.mark_agy_watch_resolved(
                                open_se.fingerprint,
                                now=now,
                                meta_update={"resolved_by": "bead_closed"},
                            )
                try:
                    allow_remote_se = bool(cfg.check_fleet and not skip_network)
                    try:
                        raw_startup_errors = list(
                            self.startup_errors_fn(now - cfg.startup_error_window_s, include_remote=allow_remote_se)
                        )
                    except TypeError:
                        raw_startup_errors = list(self.startup_errors_fn(now - cfg.startup_error_window_s))
                except Exception as exc:
                    errors.append(f"startup_errors:{exc}")
                    raw_startup_errors = []

                grouped_errors: dict[tuple[str, str, str], list[AgyStartupErrorRecord]] = {}
                for rec in raw_startup_errors:
                    if rec.created_at < (now - cfg.startup_error_window_s):
                        continue
                    rec_host = (rec.machine or self.host_name).strip() or self.host_name
                    rec_ver = (rec.agy_version or host_versions.get(rec_host) or "unknown").strip() or "unknown"
                    rec_kind = (rec.error_kind or "startup_blocked").strip() or "startup_blocked"
                    grouped_errors.setdefault((rec_host, rec_ver, rec_kind), []).append(rec)

                active_group_fps: set[str] = set()
                for (err_host, err_ver, err_kind), recs in sorted(grouped_errors.items()):
                    issue_fp = f"agy-startup-error:{err_host}:{err_ver}:{err_kind}"
                    existing_item = self.ledger.get_agy_watch_item(issue_fp)
                    active_recs = list(recs)
                    if (
                        existing_item is not None
                        and existing_item.status == "resolved"
                        and existing_item.resolved_at is not None
                    ):
                        active_recs = [r for r in active_recs if r.created_at > existing_item.resolved_at]
                    if not active_recs:
                        continue
                    active_group_fps.add(issue_fp)
                    host_state = self.ledger.get_agy_watch_item(f"agy-host-state:{err_host}")
                    prev_ver = ""
                    ver_changed_at: float | None = None
                    if host_state is not None and isinstance(host_state.meta, Mapping):
                        prev_ver = str(host_state.meta.get("previous_version") or "")
                        raw_vca = host_state.meta.get("version_changed_at")
                        if isinstance(raw_vca, (int, float)):
                            ver_changed_at = float(raw_vca)
                    version_changed_recently = bool(
                        ver_changed_at is not None
                        and (now - ver_changed_at) <= cfg.startup_error_post_upgrade_window_s
                    )
                    burst_threshold = (
                        cfg.startup_error_post_upgrade_burst_threshold
                        if version_changed_recently
                        else cfg.startup_error_burst_threshold
                    )
                    actionable_recs = [r for r in active_recs if not _is_network_transient_startup_error(r)]
                    network_recs = [r for r in active_recs if _is_network_transient_startup_error(r)]
                    if not actionable_recs:
                        net_total = len(network_recs)
                        net_unrecovered = sum(1 for r in network_recs if not r.recovered)
                        if (
                            net_unrecovered < cfg.startup_error_unrecovered_threshold
                            and net_total < burst_threshold
                        ):
                            continue
                        summary_text = (
                            f"agy {err_ver} {err_kind} on {err_host}: "
                            f"{net_total} transient network error(s) ({net_unrecovered} unrecovered)"
                            + (" [post-upgrade]" if version_changed_recently else "")
                        )
                        startup_error_alerts.append(
                            {
                                "fingerprint": issue_fp,
                                "host": err_host,
                                "version": err_ver,
                                "error_kind": err_kind,
                                "total_count": net_total,
                                "unrecovered_count": net_unrecovered,
                                "version_changed_recently": version_changed_recently,
                                "bead_id": "",
                                "auto_spawn": False,
                                "network_transient": True,
                                "summary": summary_text,
                            }
                        )
                        if not dry_run and not (
                            existing_item is not None
                            and existing_item.status == "open"
                            and existing_item.bead_id
                        ):
                            latest_err_at = max(r.created_at for r in network_recs)
                            prev_latest_err_at = (
                                float(existing_item.meta.get("latest_error_at") or 0.0)
                                if existing_item is not None and isinstance(existing_item.meta, Mapping)
                                else 0.0
                            )
                            should_emit_signal = bool(
                                existing_item is None
                                or existing_item.status != "warn"
                                or latest_err_at > prev_latest_err_at
                            )
                            self.ledger.upsert_agy_watch_item(
                                issue_fp,
                                source_type="agy_startup_error",
                                host=err_host,
                                version=err_ver,
                                status="warn",
                                bead_id="",
                                repo_root=str(dotfiles_repo),
                                title=f"Transient network agy {err_ver} {err_kind} on {err_host}",
                                summary=summary_text,
                                now=now,
                                clear_bead_id=bool(existing_item is not None and existing_item.status == "resolved"),
                                meta={
                                    "error_kind": err_kind,
                                    "total_count": net_total,
                                    "unrecovered_count": net_unrecovered,
                                    "network_transient": True,
                                    "previous_version": prev_ver,
                                    "version_changed_recently": version_changed_recently,
                                    "auto_spawn": False,
                                    "latest_error_at": latest_err_at,
                                    "sample_lanes": sorted({r.lane_id for r in network_recs if r.lane_id})[:10],
                                },
                            )
                            if should_emit_signal:
                                self.ledger.record_event(
                                    "agy_watch_signal",
                                    {
                                        "fingerprint": issue_fp,
                                        "source_type": "agy_startup_error",
                                        "host": err_host,
                                        "version": err_ver,
                                        "error_kind": err_kind,
                                        "total_count": net_total,
                                        "unrecovered_count": net_unrecovered,
                                        "version_changed_recently": version_changed_recently,
                                        "network_transient": True,
                                        "status": "warn",
                                        "bead_id": "",
                                        "auto_spawn": False,
                                    },
                                )
                        continue

                    total_count = len(actionable_recs)
                    unrecovered_count = sum(1 for r in actionable_recs if not r.recovered)
                    if (
                        unrecovered_count < cfg.startup_error_unrecovered_threshold
                        and total_count < burst_threshold
                    ):
                        continue

                    auto_spawn = cfg.mode == "auto_fix"
                    title, desc, acc = self._format_startup_error_bead(
                        host=err_host,
                        version=err_ver,
                        previous_version=prev_ver,
                        version_changed_recently=version_changed_recently,
                        error_kind=err_kind,
                        records=actionable_recs,
                        auto_spawn=auto_spawn,
                    )
                    open_match = self._find_open_bead(
                        open_beads,
                        bead_id=existing_item.bead_id if (existing_item is not None and existing_item.status == "open") else "",
                        title=title,
                    )
                    bead_id = open_match.id if open_match is not None else (
                        existing_item.bead_id if (beads_err and existing_item is not None and existing_item.status == "open") else ""
                    )
                    if not bead_id and not beads_err and not dry_run and dotfiles_repo.is_dir():
                        labels = ["agy-watch", "agy-startup-error"]
                        if auto_spawn:
                            labels.append(cfg.auto_spawn_label)
                        try:
                            created = self.create_bead_fn(
                                dotfiles_repo,
                                title,
                                description=desc,
                                priority=1,
                                issue_type="bug",
                                acceptance=acc,
                                labels=labels,
                                actor="factory-agy-watch",
                            )
                            bead_id = created.id
                            open_beads.append(created)
                            beads_created.append(
                                {
                                    "fingerprint": issue_fp,
                                    "source_type": "agy_startup_error",
                                    "bead_id": bead_id,
                                    "host": err_host,
                                    "version": err_ver,
                                    "error_kind": err_kind,
                                    "total_count": total_count,
                                    "unrecovered_count": unrecovered_count,
                                    "version_changed_recently": version_changed_recently,
                                    "status": "fail",
                                    "auto_spawn": auto_spawn,
                                    "title": title,
                                }
                            )
                            dolt_dirty = True
                        except Exception as exc:
                            errors.append(f"create_bead:{issue_fp}:{exc}")
                    summary_text = (
                        f"agy {err_ver} {err_kind} on {err_host}: "
                        f"{total_count} error(s) ({unrecovered_count} unrecovered)"
                        + (" [post-upgrade]" if version_changed_recently else "")
                    )
                    startup_error_alerts.append(
                        {
                            "fingerprint": issue_fp,
                            "host": err_host,
                            "version": err_ver,
                            "error_kind": err_kind,
                            "total_count": total_count,
                            "unrecovered_count": unrecovered_count,
                            "version_changed_recently": version_changed_recently,
                            "bead_id": bead_id,
                            "auto_spawn": auto_spawn,
                            "summary": summary_text,
                        }
                    )
                    if not dry_run:
                        latest_err_at = max(r.created_at for r in actionable_recs)
                        prev_latest_err_at = (
                            float(existing_item.meta.get("latest_error_at") or 0.0)
                            if existing_item is not None and isinstance(existing_item.meta, Mapping)
                            else 0.0
                        )
                        rearming_without_bead = bool(
                            existing_item is not None and existing_item.status == "resolved" and not bead_id
                        )
                        should_emit_signal = bool(
                            existing_item is None
                            or existing_item.status != "open"
                            or latest_err_at > prev_latest_err_at
                            or (bead_id and bead_id != existing_item.bead_id)
                        )
                        self.ledger.upsert_agy_watch_item(
                            issue_fp,
                            source_type="agy_startup_error",
                            host=err_host,
                            version=err_ver,
                            status="open",
                            bead_id=bead_id,
                            repo_root=str(dotfiles_repo),
                            title=title,
                            summary=summary_text,
                            now=now,
                            clear_bead_id=rearming_without_bead,
                            meta={
                                "error_kind": err_kind,
                                "total_count": total_count,
                                "unrecovered_count": unrecovered_count,
                                "previous_version": prev_ver,
                                "version_changed_recently": version_changed_recently,
                                "auto_spawn": auto_spawn,
                                "latest_error_at": latest_err_at,
                                "sample_lanes": sorted({r.lane_id for r in actionable_recs if r.lane_id})[:10],
                            },
                        )
                        if should_emit_signal:
                            self.ledger.record_event(
                                "agy_watch_signal",
                                {
                                    "fingerprint": issue_fp,
                                    "source_type": "agy_startup_error",
                                    "host": err_host,
                                    "version": err_ver,
                                    "error_kind": err_kind,
                                    "total_count": total_count,
                                    "unrecovered_count": unrecovered_count,
                                    "version_changed_recently": version_changed_recently,
                                    "status": "fail",
                                    "bead_id": bead_id,
                                    "auto_spawn": auto_spawn,
                                },
                            )

                if not dry_run:
                    for warn_se in self.ledger.list_agy_watch_items(status="warn", source_type="agy_startup_error"):
                        if warn_se.fingerprint not in active_group_fps:
                            self.ledger.mark_agy_watch_resolved(
                                warn_se.fingerprint,
                                now=now,
                                meta_update={"resolved_by": "window_cleared"},
                            )

        upstream_info: dict[str, Any] | None = None
        if do_upstream:
            self._last_upstream_poll_at = now
            if not local_version:
                local_version = str(self.local_version_fn() or "").strip()
            try:
                upstream = self.upstream_release_fn(cfg.releases_url)
                up_ver = str(upstream.get("version") or "").strip()
                newer = bool(up_ver and is_newer_version(up_ver, local_version))
                upstream_info = {
                    "version": up_ver,
                    "local_version": local_version,
                    "newer": newer,
                    "date": str(upstream.get("date") or ""),
                }
                if newer:
                    up_fp = f"agy-upstream:{up_ver}"
                    existing_up = self.ledger.get_agy_watch_item(up_fp)
                    title, desc, acc = self._format_upstream_bead(upstream=upstream, local_version=local_version)
                    open_match = self._find_open_bead(
                        open_beads,
                        bead_id=existing_up.bead_id if existing_up is not None else "",
                        title=title,
                    )
                    bead_id = open_match.id if open_match is not None else (
                        existing_up.bead_id if (beads_err and existing_up is not None and existing_up.status == "open") else ""
                    )
                    if not bead_id and not beads_err and not dry_run and dotfiles_repo.is_dir():
                        try:
                            created = self.create_bead_fn(
                                dotfiles_repo,
                                title,
                                description=desc,
                                priority=2,
                                issue_type="task",
                                acceptance=acc,
                                labels=("agy-watch", "agy-upstream"),
                                actor="factory-agy-watch",
                            )
                            bead_id = created.id
                            open_beads.append(created)
                            beads_created.append(
                                {
                                    "fingerprint": up_fp,
                                    "bead_id": bead_id,
                                    "version": up_ver,
                                    "status": "upstream",
                                    "auto_spawn": False,
                                    "title": title,
                                }
                            )
                            dolt_dirty = True
                        except Exception as exc:
                            errors.append(f"create_bead:{up_fp}:{exc}")
                    if not dry_run:
                        self.ledger.upsert_agy_watch_item(
                            up_fp,
                            source_type="agy_upstream_release",
                            host=self.host_name,
                            version=up_ver,
                            status="open",
                            bead_id=bead_id,
                            repo_root=str(dotfiles_repo),
                            title=title,
                            summary=f"Upstream agy {up_ver} available (local {local_version or 'unknown'})",
                            now=now,
                            meta={
                                "local_version": local_version,
                                "date": str(upstream.get("date") or ""),
                                "url": str(upstream.get("url") or ""),
                            },
                        )
            except (OSError, ValueError, urllib.error.URLError) as exc:
                errors.append(f"upstream:{exc}")
            if local_version and not dry_run:
                for up_item in self.ledger.list_agy_watch_items(status="open", source_type="agy_upstream_release"):
                    if not up_item.version or is_newer_version(up_item.version, local_version):
                        continue
                    can_resolve = not up_item.bead_id or (
                        dotfiles_repo.is_dir()
                        and not beads_err
                        and self._find_open_bead(open_beads, bead_id=up_item.bead_id) is None
                    )
                    if can_resolve:
                        self.ledger.mark_agy_watch_resolved(
                            up_item.fingerprint,
                            now=now,
                            meta_update={
                                "resolved_version": local_version,
                                "resolved_by": "local_upgraded",
                            },
                        )

        if dolt_dirty and cfg.sync_dolt and not dry_run and dotfiles_repo.is_dir():
            self.dolt_push_fn(dotfiles_repo)

        return {
            "ok": len(errors) == 0,
            "skipped": False,
            "dry_run": dry_run,
            "ts": now,
            "local_version": local_version,
            "smokes_run": smokes_run,
            "version_changes": version_changes,
            "startup_error_alerts": startup_error_alerts,
            "upstream": upstream_info,
            "beads_created": beads_created,
            "beads_closed": beads_closed,
            "errors": errors,
        }
