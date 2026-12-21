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

from .artifacts import apply_agy_proxy_env
from .beads import BeadIssue, _best_effort_bd_dolt_push, close_bead, create_bead, list_open_beads
from .capabilities import probe_agy_version
from .experiments import load_experiments_config
from .herdr_backends import (
    AGY_EXPERIMENTS_REFRESHED_MARKER,
    AGY_MODEL_ERROR_RE,
    AGY_MODEL_PROPAGATED_MARKER,
    AGY_NETWORK_TIMEOUT_RE,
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
from .ledger import FactoryLedger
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
    r"(?:warning:|not supported|not recognized|ignoring the flag|deprecated|failed to construct executor|plan model not specified|tls\s+handshake\s+timeout)",
    re.IGNORECASE,
)
_LOG_HARD_ERROR_RE = re.compile(
    r"(?:--effort is not supported|plan model not specified|failed to construct executor|failed to parse hooks\.json)",
    re.IGNORECASE,
)
_MODELS_TIMEOUT_RE = re.compile(r"(?:timed?\s*out|timeout)", re.IGNORECASE)
_MODELS_MAX_ATTEMPTS = 2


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
    """Build a subprocess env for run_agy_smoke without inherited ANTIGRAVITY_* vars."""
    source = os.environ if env is None else env
    cleaned = {k: v for k, v in source.items() if not k.startswith("ANTIGRAVITY_")}
    if apply_proxy:
        cleaned = apply_agy_proxy_env(cleaned, zshrc_local_path=Path.home() / ".zshrc.local")
        cleaned = {k: v for k, v in cleaned.items() if not k.startswith("ANTIGRAVITY_")}
    return cleaned


def _is_models_timeout_output(stdout: str | None, stderr: str | None) -> bool:
    combined = f"{stderr or ''}\n{stdout or ''}"
    return bool(_MODELS_TIMEOUT_RE.search(combined))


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

            if models_proc.returncode != 0:
                models_result = {
                    "status": "warn",
                    "returncode": models_proc.returncode,
                    "error": (models_proc.stderr or models_proc.stdout or "").strip()[:300],
                    "attempts": attempt,
                }
                if attempt < _MODELS_MAX_ATTEMPTS and _is_models_timeout_output(
                    models_proc.stdout, models_proc.stderr
                ):
                    continue
                break

            available_models = parse_agy_models_output(models_proc.stdout or "")
            missing_models = sorted(m for m in req_models if m not in available_models)
            models_result = {
                "status": "fail" if missing_models else "ok",
                "model_count": len(available_models),
                "required_models": list(req_models),
                "missing_models": missing_models,
                "attempts": attempt,
            }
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

            real_agy_cli = Path.home() / ".gemini" / "antigravity-cli"
            iso_agy_cli = gemini_dir / "antigravity-cli"
            if real_agy_cli.is_dir() and not iso_agy_cli.exists():
                try:
                    os.symlink(str(real_agy_cli), str(iso_agy_cli))
                except OSError:
                    pass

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

            log_file = root / "smoke-cli.log"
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
            run_env = dict(base_env)
            run_env["HOME"] = str(home_dir)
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
                stdout = proc.stdout or ""
                stderr = proc.stderr or ""
                parsed = parse_agy_stream_json(stdout.splitlines(), {})
                warnings = [
                    line.strip()
                    for line in stderr.splitlines()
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
                checks["print_stream_and_hook"] = {
                    "status": p_status,
                    "returncode": proc.returncode,
                    "model": parsed.get("model", "unknown"),
                    "conversation_id": parsed.get("conversation_id", ""),
                    "stream_ok": stream_ok,
                    "hook_fired": hook_fired,
                    "warnings": warnings[:10],
                }
            except (OSError, subprocess.SubprocessError) as exc:
                checks["print_stream_and_hook"] = {"status": "fail", "error": str(exc)}

            if log_file.is_file():
                try:
                    log_text = log_file.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    checks["cli_log_markers"] = {"status": "warn", "error": str(exc)}
                else:
                    exp_ok = AGY_EXPERIMENTS_REFRESHED_MARKER in log_text
                    model_ok = AGY_MODEL_PROPAGATED_MARKER in log_text
                    lines = log_text.splitlines()
                    log_errors = [
                        line.strip()
                        for line in lines
                        if _LOG_HARD_ERROR_RE.search(line)
                        or (not model_ok and AGY_MODEL_ERROR_RE.search(line))
                    ]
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
                    if log_errors:
                        log_status = "fail"
                    elif not exp_ok or not model_ok or transient_model_errors or network_timeouts:
                        log_status = "warn"
                    else:
                        log_status = "ok"
                    checks["cli_log_markers"] = {
                        "status": log_status,
                        "experiments_refreshed": exp_ok,
                        "model_propagated": model_ok,
                        "log_errors": log_errors[:10],
                        "transient_model_errors": transient_model_errors[:10],
                        "network_timeouts": network_timeouts[:10],
                    }
            else:
                checks["cli_log_markers"] = {
                    "status": "warn",
                    "experiments_refreshed": False,
                    "model_propagated": False,
                    "error": "smoke --log-file was not created",
                }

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


class AgyWatcher:
    """Poll installed/fleet/upstream AGY versions, run compatibility smoke tests, and file deduped dotfiles beads."""

    def __init__(
        self,
        ledger: FactoryLedger,
        *,
        host_name: str = "",
        local_version_fn: Callable[[], str] | None = None,
        local_smoke_fn: Callable[..., dict[str, Any]] | None = None,
        remote_hosts_fn: Callable[[], Sequence[tuple[str, str]]] | None = None,
        remote_smoke_fn: Callable[[str], dict[str, Any]] | None = None,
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
        errors: list[str] = []
        if beads_err:
            errors.append(f"list_open_beads:{beads_err}")
        dolt_dirty = False
        local_version = ""

        if do_local:
            self._last_local_poll_at = now
            local_version = str(self.local_version_fn() or "").strip()
            host_targets: list[tuple[str, str, bool]] = []
            if local_version:
                host_targets.append((self.host_name, local_version, True))
            if cfg.check_fleet and not skip_network and self.remote_hosts_fn is not None:
                try:
                    for machine, rver in self.remote_hosts_fn():
                        rver_s = str(rver or "").strip()
                        if machine and machine != self.host_name and rver_s:
                            host_targets.append((machine, rver_s, False))
                except Exception as exc:
                    errors.append(f"remote_hosts:{exc}")

            for host, version, is_local in host_targets:
                state_fp = f"agy-host-state:{host}"
                prev_state = self.ledger.get_agy_watch_item(state_fp)
                prev_version = prev_state.version if prev_state is not None else ""
                prev_checked = prev_state.last_seen_at if prev_state is not None else 0.0
                version_changed = bool(version and version != prev_version)
                stale = (now - prev_checked) >= cfg.smoke_max_age_s
                if not (force or run_smoke_now or version_changed or stale):
                    continue

                try:
                    if is_local:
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

                smoke_status = str(smoke.get("status") or "fail")
                smoke_version = str(smoke.get("version") or version)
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

        if dolt_dirty and cfg.sync_dolt and not dry_run and dotfiles_repo.is_dir():
            self.dolt_push_fn(dotfiles_repo)

        return {
            "ok": len(errors) == 0,
            "skipped": False,
            "dry_run": dry_run,
            "ts": now,
            "local_version": local_version,
            "smokes_run": smokes_run,
            "upstream": upstream_info,
            "beads_created": beads_created,
            "beads_closed": beads_closed,
            "errors": errors,
        }
