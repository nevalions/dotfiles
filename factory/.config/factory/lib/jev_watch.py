"""Daily TypeSafe Jev model-pin, deprecation, and release watcher (propose-only)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable, Mapping
import urllib.error
import urllib.parse
import urllib.request

from .beads import _best_effort_bd_dolt_push, close_bead, create_bead
from . import jev_questions
from .jev_questions import DEFAULT_CONFIG_DIR, load_typesafe_api_key
from .jevgate_single import DEFAULT_MODEL
from .ledger import FactoryLedger

DEFAULT_MODELS_URL = "https://api.typesafe.ai/v1/models"
DEFAULT_DOCS_MODELS_URL = "https://docs.typesafe.ai/go/models.md"
DEFAULT_JEV_WATCH_CONFIG_PATH = (
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "factory" / "jev-watch.json"
)
VALID_JEV_WATCH_MODES = ("propose",)
STATE_LAST_POLL_FP = "jev_watch_state:last_poll"
STATE_ERROR_FP = "jev_watch_state:error"
FINDING_SOURCE_TYPES = ("missing_pin", "deprecation", "upstream_release")

_JEV_SEMVER_RE = re.compile(r"^jev-(\d+)\.(\d+)(?:\.(\d+))?$")
_DOCS_MODEL_ID_RE = re.compile(r"(?<![A-Za-z0-9._-])(jev-\d+\.\d+(?:\.\d+)?)(?![A-Za-z0-9_-]|\.\d)")
_LTS_TEXT_RE = re.compile(r"\b(?:ltsafe|lts|long[\s_-]+term[\s_-]+support)\b", re.IGNORECASE)
_LTS_NEGATED_RE = re.compile(r"\b(?:no|not|non)[\s_-]+(?:ltsafe|lts|long[\s_-]+term[\s_-]+support)\b", re.IGNORECASE)
_DEPRECATED_TEXT_RE = re.compile(r"\b(?:deprecated|retiring|retired|sunset|eol)\b", re.IGNORECASE)
_MD_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")
_MAX_MODELS_BYTES = 2 * 1024 * 1024
_DEPRECATED_STATUSES = frozenset({"deprecated", "retiring", "retired", "sunset", "eol"})
_LTS_TIERS = frozenset({"lts", "ltsafe", "long_term_support", "long-term-support"})
_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV = frozenset({"0", "false", "no", "off"})


def default_dotfiles_repo() -> Path:
    here = Path(__file__).resolve()
    if len(here.parents) >= 5:
        candidate = here.parents[4]
        if (candidate / "validate.py").is_file() and (candidate / "factory").is_dir():
            return candidate
    return (Path.home() / "dotfiles").expanduser()


def resolve_jev_watch_config_path(config_path: Path | None = None) -> Path:
    if config_path is not None:
        return Path(config_path).expanduser()
    env_override = os.environ.get("FACTORY_JEV_WATCH_CONFIG", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "factory" / "jev-watch.json"
    return DEFAULT_JEV_WATCH_CONFIG_PATH


def validate_models_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError(f"Unsupported models_url (expected http(s) URL with host): {cleaned!r}")
    return cleaned


def _clamp_float(raw: Any, default: float, *, minimum: float, maximum: float | None = None) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        val = default
    if not math.isfinite(val):
        val = default
    val = max(minimum, val)
    if maximum is not None:
        val = min(maximum, val)
    return val


@dataclass(frozen=True)
class JevWatchConfig:
    enabled: bool = False
    paused: bool = False
    mode: str = "propose"
    auto_close_resolved: bool = True
    dotfiles_repo: str = ""
    models_url: str = DEFAULT_MODELS_URL
    docs_url: str = DEFAULT_DOCS_MODELS_URL
    check_docs: bool = True
    poll_interval_s: float = 86400.0
    timeout_s: float = 15.0
    sync_dolt: bool = True

    @property
    def effective_paused(self) -> bool:
        env_paused = os.environ.get("FACTORY_JEV_WATCH_PAUSED", "").strip().lower()
        if env_paused in _TRUTHY_ENV:
            return True
        if env_paused in _FALSY_ENV:
            return False
        return bool(self.paused)

    def resolved_dotfiles_repo(self) -> Path:
        raw = self.dotfiles_repo.strip()
        return Path(raw).expanduser() if raw else default_dotfiles_repo()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_jev_watch_config(config_path: Path | None = None) -> JevWatchConfig:
    path = resolve_jev_watch_config_path(config_path)
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            raw = {}
    mode = str(raw.get("mode") or "propose").strip()
    if mode not in VALID_JEV_WATCH_MODES:
        mode = "propose"
    raw_url = str(raw.get("models_url") or DEFAULT_MODELS_URL).strip() or DEFAULT_MODELS_URL
    try:
        models_url = validate_models_url(raw_url)
    except ValueError:
        models_url = DEFAULT_MODELS_URL
    raw_docs_url = str(raw.get("docs_url") or DEFAULT_DOCS_MODELS_URL).strip() or DEFAULT_DOCS_MODELS_URL
    try:
        docs_url = validate_models_url(raw_docs_url)
    except ValueError:
        docs_url = DEFAULT_DOCS_MODELS_URL
    return JevWatchConfig(
        enabled=bool(raw.get("enabled", False)),
        paused=bool(raw.get("paused", False)),
        mode=mode,
        auto_close_resolved=bool(raw.get("auto_close_resolved", True)),
        dotfiles_repo=str(raw.get("dotfiles_repo") or "").strip(),
        models_url=models_url,
        docs_url=docs_url,
        check_docs=bool(raw.get("check_docs", True)),
        poll_interval_s=_clamp_float(raw.get("poll_interval_s", 86400.0), 86400.0, minimum=60.0),
        timeout_s=_clamp_float(raw.get("timeout_s", 15.0), 15.0, minimum=1.0, maximum=120.0),
        sync_dolt=bool(raw.get("sync_dolt", True)),
    )


def save_jev_watch_config(cfg: JevWatchConfig, config_path: Path | None = None) -> Path:
    path = resolve_jev_watch_config_path(config_path)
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


def parse_jev_semver(model_id: str) -> tuple[int, ...] | None:
    if not model_id:
        return None
    m = _JEV_SEMVER_RE.match(str(model_id).strip())
    if not m:
        return None
    patch = int(m.group(3)) if m.group(3) is not None else 0
    return (int(m.group(1)), int(m.group(2)), patch)


def is_newer_jev_version(candidate: str, current: str) -> bool:
    cand_t = parse_jev_semver(candidate)
    curr_t = parse_jev_semver(current)
    if cand_t is None or curr_t is None:
        return False
    return cand_t > curr_t


def _first_nonempty_str(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _record_alias(aliases: dict[str, str], alias: str, target: str) -> None:
    name = alias.strip()
    if not name:
        return
    cleaned_target = target.strip()
    if cleaned_target or name not in aliases:
        aliases[name] = cleaned_target


def parse_typesafe_models_payload(payload: Any) -> dict[str, Any]:
    raw_items: list[Any] = []
    if isinstance(payload, Mapping):
        if isinstance(payload.get("data"), list):
            raw_items = list(payload["data"])
        elif isinstance(payload.get("models"), list):
            raw_items = list(payload["models"])
    elif isinstance(payload, list):
        raw_items = list(payload)

    models: list[str] = []
    seen_models: set[str] = set()
    pinned_set: set[str] = set()
    aliases: dict[str, str] = {}
    deprecated_set: set[str] = set()
    lts_set: set[str] = set()
    metadata_by_id: dict[str, dict[str, Any]] = {}

    for item in raw_items:
        if isinstance(item, str):
            model_id = item.strip()
            if not model_id:
                continue
            if model_id not in seen_models:
                seen_models.add(model_id)
                models.append(model_id)
            if parse_jev_semver(model_id) is not None:
                pinned_set.add(model_id)
            else:
                _record_alias(aliases, model_id, "")
            metadata_by_id.setdefault(
                model_id,
                {
                    "id": model_id,
                    "deprecated": False,
                    "deprecation_date": "",
                    "retirement_date": "",
                    "status": "",
                    "lts": False,
                    "tier": "",
                    "target": "",
                    "aliases": [],
                    "release_date": "",
                    "description": "",
                },
            )
            continue

        if not isinstance(item, Mapping):
            continue
        model_id = _first_nonempty_str(item, ("id", "name"))
        if not model_id:
            continue
        if model_id not in seen_models:
            seen_models.add(model_id)
            models.append(model_id)

        semver = parse_jev_semver(model_id)
        if semver is not None:
            pinned_set.add(model_id)

        target = _first_nonempty_str(item, ("target", "points_to", "model_version", "resolved_model"))
        raw_aliases = item.get("aliases")
        alias_list: list[str] = []
        if isinstance(raw_aliases, (list, tuple)):
            alias_list = [str(a).strip() for a in raw_aliases if isinstance(a, str) and a.strip()]
        elif isinstance(raw_aliases, str) and raw_aliases.strip():
            alias_list = [raw_aliases.strip()]
        for alias_name in alias_list:
            _record_alias(aliases, alias_name, model_id)
        if target or semver is None:
            _record_alias(aliases, model_id, target)

        deprecation_date = _first_nonempty_str(item, ("deprecation_date", "deprecated_at"))
        retirement_date = _first_nonempty_str(item, ("retirement_date", "retires_at", "sunset_date"))
        status_val = _first_nonempty_str(item, ("status",)).lower()
        is_deprecated = bool(
            item.get("deprecated") is True
            or deprecation_date
            or retirement_date
            or status_val in _DEPRECATED_STATUSES
        )
        if is_deprecated:
            deprecated_set.add(model_id)

        tier = _first_nonempty_str(item, ("tier",))
        is_lts = bool(item.get("lts") is True or item.get("ltsafe") is True or tier.lower() in _LTS_TIERS)
        if is_lts:
            lts_set.add(model_id)

        release_date = _first_nonempty_str(item, ("release_date",))
        description = _first_nonempty_str(item, ("description",))

        metadata_by_id[model_id] = {
            "id": model_id,
            "deprecated": is_deprecated,
            "deprecation_date": deprecation_date,
            "retirement_date": retirement_date,
            "status": status_val,
            "lts": is_lts,
            "tier": tier,
            "target": target,
            "aliases": alias_list,
            "release_date": release_date,
            "description": description,
        }

    pinned_ids = sorted(pinned_set, key=lambda m: (parse_jev_semver(m) or (0, 0, 0), m))
    lts_ids = sorted(lts_set, key=lambda m: (parse_jev_semver(m) or (999999, 0, 0), m))
    return {
        "raw_count": len(raw_items),
        "models": models,
        "pinned_ids": pinned_ids,
        "aliases": aliases,
        "deprecated_ids": sorted(deprecated_set),
        "lts_ids": lts_ids,
        "metadata_by_id": metadata_by_id,
    }


def fetch_typesafe_models(
    *,
    models_url: str = DEFAULT_MODELS_URL,
    api_key: str = "",
    env_path: Path | None = None,
    timeout_s: float = 15.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    key = api_key.strip() or load_typesafe_api_key(env_path=env_path)
    if not key:
        raise RuntimeError("TYPESAFE_API_KEY not configured")
    validated_url = validate_models_url(models_url)
    clamped_timeout = _clamp_float(timeout_s, 15.0, minimum=1.0, maximum=120.0)
    req = urllib.request.Request(
        validated_url,
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "User-Agent": "factory-jev-watch/1.0",
        },
        method="GET",
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=clamped_timeout) as resp:
            raw_bytes = resp.read(_MAX_MODELS_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from models endpoint") from None
    except TimeoutError:
        raise RuntimeError("timeout fetching TypeSafe models") from None
    except urllib.error.URLError as exc:
        reason = "timeout" if isinstance(exc.reason, TimeoutError) else str(exc.reason)
        raise RuntimeError(f"transport error fetching TypeSafe models: {reason}") from None
    except OSError as exc:
        raise RuntimeError(f"transport error fetching TypeSafe models: {exc}") from None
    if len(raw_bytes) > _MAX_MODELS_BYTES:
        raise ValueError(f"models response exceeded {_MAX_MODELS_BYTES} bytes")
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError:
        raise ValueError("models response is not valid JSON") from None
    return parse_typesafe_models_payload(data)


def _split_md_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]
    return [cell.replace("\\|", "|").strip() for cell in re.split(r"(?<!\\)\|", stripped)]


def _normalize_md_label(cell: str) -> str:
    cleaned = re.sub(r"[`*_]+", "", cell).strip().rstrip(":").strip().lower()
    return re.sub(r"\s+", " ", cleaned)


def parse_docs_models_markdown(markdown: str) -> dict[str, Any]:
    pinned_set: set[str] = set()
    lts_set: set[str] = set()
    deprecated_set: set[str] = set()

    blocks: list[list[list[str]]] = []
    current_block: list[list[str]] = []
    for line in (markdown or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("|") and "|" in stripped[1:]:
            cells = _split_md_table_row(stripped)
            if cells and all(_MD_SEP_CELL_RE.match(c.replace(" ", "")) for c in cells if c):
                continue
            current_block.append(cells)
        elif current_block:
            blocks.append(current_block)
            current_block = []
    if current_block:
        blocks.append(current_block)

    for rows in blocks:
        model_cols: dict[int, list[str]] = {}
        for row in rows:
            if not row:
                continue
            label = _normalize_md_label(row[0])
            if label != "model id":
                continue
            for idx, cell in enumerate(row[1:], start=1):
                ids = [m for m in _DOCS_MODEL_ID_RE.findall(cell) if parse_jev_semver(m) is not None]
                if ids:
                    model_cols.setdefault(idx, []).extend(ids)
                    pinned_set.update(ids)
                    if _DEPRECATED_TEXT_RE.search(cell):
                        deprecated_set.update(ids)
        if not model_cols:
            continue
        for row in rows:
            if not row:
                continue
            label = _normalize_md_label(row[0])
            if label == "model id":
                continue
            is_lts_row = label in ("long-term support", "long term support", "lts") or "long-term support" in label
            is_dep_row = label in ("status", "lifecycle", "deprecated", "deprecation", "retirement", "sunset", "notes", "support")
            if not (is_lts_row or is_dep_row):
                continue
            for idx, ids in model_cols.items():
                if idx >= len(row):
                    continue
                cell = row[idx]
                if is_lts_row and _LTS_TEXT_RE.search(cell) and not _LTS_NEGATED_RE.search(cell):
                    lts_set.update(ids)
                if is_dep_row and _DEPRECATED_TEXT_RE.search(cell):
                    deprecated_set.update(ids)

    key_fn = lambda m: (parse_jev_semver(m) or (0, 0, 0), m)
    return {
        "pinned_ids": sorted(pinned_set, key=key_fn),
        "lts_ids": sorted(lts_set, key=key_fn),
        "deprecated_ids": sorted(deprecated_set, key=key_fn),
        "source": "docs",
    }


def fetch_typesafe_docs_models(
    *,
    docs_url: str = DEFAULT_DOCS_MODELS_URL,
    timeout_s: float = 15.0,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    validated_url = validate_models_url(docs_url)
    clamped_timeout = _clamp_float(timeout_s, 15.0, minimum=1.0, maximum=120.0)
    req = urllib.request.Request(
        validated_url,
        headers={
            "Accept": "text/markdown, text/plain;q=0.9, */*;q=0.1",
            "User-Agent": "factory-jev-watch/1.0",
        },
        method="GET",
    )
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=clamped_timeout) as resp:
            raw_bytes = resp.read(_MAX_MODELS_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from docs models endpoint") from None
    except TimeoutError:
        raise RuntimeError("timeout fetching TypeSafe docs models") from None
    except urllib.error.URLError as exc:
        reason = "timeout" if isinstance(exc.reason, TimeoutError) else str(exc.reason)
        raise RuntimeError(f"transport error fetching TypeSafe docs models: {reason}") from None
    except OSError as exc:
        raise RuntimeError(f"transport error fetching TypeSafe docs models: {exc}") from None
    if len(raw_bytes) > _MAX_MODELS_BYTES:
        raise ValueError(f"docs models response exceeded {_MAX_MODELS_BYTES} bytes")
    return parse_docs_models_markdown(raw_bytes.decode("utf-8", errors="replace"))


def merge_model_catalogs(
    api_catalog: dict[str, Any],
    docs_catalog: dict[str, Any] | None,
) -> dict[str, Any]:
    api_pinned = [str(m) for m in (api_catalog.get("pinned_ids") or ()) if parse_jev_semver(str(m)) is not None]
    api_lts = [str(m) for m in (api_catalog.get("lts_ids") or ())]
    api_dep = [str(m) for m in (api_catalog.get("deprecated_ids") or ())]
    api_alias_only = len(api_pinned) == 0

    docs_checked = isinstance(docs_catalog, Mapping)
    docs_pinned: list[str] = []
    docs_lts: list[str] = []
    docs_dep: list[str] = []
    docs_source = ""
    if docs_checked and docs_catalog is not None:
        docs_pinned = [str(m) for m in (docs_catalog.get("pinned_ids") or ()) if parse_jev_semver(str(m)) is not None]
        docs_lts = [str(m) for m in (docs_catalog.get("lts_ids") or ())]
        docs_dep = [str(m) for m in (docs_catalog.get("deprecated_ids") or ())]
        docs_source = str(docs_catalog.get("source") or "docs")

    sort_key = lambda m: (parse_jev_semver(m) or (999999, 0, 0), m)
    raw_meta = api_catalog.get("metadata_by_id")
    metadata_by_id = (
        {str(k): dict(v) for k, v in raw_meta.items() if isinstance(v, Mapping)}
        if isinstance(raw_meta, Mapping)
        else {}
    )
    return {
        "raw_count": int(api_catalog.get("raw_count") or 0),
        "models": [str(m) for m in (api_catalog.get("models") or ())],
        "pinned_ids": sorted(set(api_pinned) | set(docs_pinned), key=sort_key),
        "aliases": dict(api_catalog.get("aliases") or {}),
        "deprecated_ids": sorted(set(api_dep) | set(docs_dep), key=sort_key),
        "lts_ids": sorted(set(api_lts) | set(docs_lts), key=sort_key),
        "metadata_by_id": metadata_by_id,
        "docs_checked": docs_checked,
        "docs_source": docs_source,
        "api_alias_only": api_alias_only,
        "alias_only": api_alias_only,
    }


def analyze_jev_models(*, pinned_model: str, payload: dict[str, Any]) -> dict[str, Any]:
    pinned = (pinned_model or "").strip()
    models = [str(m) for m in (payload.get("models") or ())]
    pinned_ids = sorted(
        {str(m) for m in (payload.get("pinned_ids") or ()) if parse_jev_semver(str(m)) is not None},
        key=lambda m: (parse_jev_semver(m) or (0, 0, 0), m),
    )
    lts_pinned_ids = sorted(
        {str(m) for m in (payload.get("lts_ids") or ()) if parse_jev_semver(str(m)) is not None},
        key=lambda m: (parse_jev_semver(m) or (0, 0, 0), m),
    )
    latest_available_pin = pinned_ids[-1] if pinned_ids else None
    latest_lts_pin = lts_pinned_ids[-1] if lts_pinned_ids else None
    alias_targets = dict(payload.get("aliases") or {})
    deprecated_ids = {str(m) for m in (payload.get("deprecated_ids") or ())}
    raw_meta = payload.get("metadata_by_id")
    metadata_by_id = raw_meta if isinstance(raw_meta, Mapping) else {}
    docs_checked = bool(payload.get("docs_checked", False))
    api_alias_only = (
        bool(payload.get("api_alias_only"))
        if "api_alias_only" in payload
        else (bool(models) and not pinned_ids)
    )

    known_ids = set(pinned_ids) | set(models)
    pinned_present: bool | None = None if not pinned_ids else (pinned in known_ids)
    pinned_deprecated = bool(pinned and pinned in deprecated_ids)
    deprecation_info = dict(metadata_by_id.get(pinned) or {}) if pinned_deprecated else None
    newer_available = bool(latest_available_pin and is_newer_jev_version(latest_available_pin, pinned))
    newer_lts_available = bool(latest_lts_pin and is_newer_jev_version(latest_lts_pin, pinned))

    findings: list[dict[str, Any]] = []
    if pinned_present is False:
        catalog_label = "TypeSafe docs models list" if (api_alias_only and docs_checked) else "/v1/models"
        findings.append(
            {
                "fingerprint": f"jev-missing:{pinned}",
                "source_type": "missing_pin",
                "model_id": pinned,
                "priority": 1,
                "title": f"[jev-watch] Pinned Jev model {pinned} missing from {catalog_label}",
                "summary": (
                    f"Configured pin {pinned} was not found in {catalog_label} "
                    f"(latest available: {latest_available_pin or 'none'})."
                ),
                "meta": {
                    "pinned_model": pinned,
                    "latest_available_pin": latest_available_pin,
                    "latest_lts_pin": latest_lts_pin,
                    "model_count": len(models),
                },
            }
        )

    if pinned_deprecated:
        details: list[str] = []
        if deprecation_info:
            if deprecation_info.get("status"):
                details.append(f"status={deprecation_info['status']}")
            if deprecation_info.get("deprecation_date"):
                details.append(f"deprecation_date={deprecation_info['deprecation_date']}")
            if deprecation_info.get("retirement_date"):
                details.append(f"retirement_date={deprecation_info['retirement_date']}")
        detail_suffix = f" ({', '.join(details)})" if details else ""
        findings.append(
            {
                "fingerprint": f"jev-deprecated:{pinned}",
                "source_type": "deprecation",
                "model_id": pinned,
                "priority": 1,
                "title": f"[jev-watch] Pinned Jev model {pinned} is deprecated/retiring",
                "summary": f"Configured pin {pinned} is marked deprecated or retiring{detail_suffix}.",
                "meta": {
                    "pinned_model": pinned,
                    "deprecation_info": deprecation_info,
                    "latest_available_pin": latest_available_pin,
                    "latest_lts_pin": latest_lts_pin,
                },
            }
        )

    upgrade_target: str | None = None
    if newer_lts_available:
        upgrade_target = latest_lts_pin
    elif newer_available:
        upgrade_target = latest_available_pin

    if upgrade_target:
        is_lts = upgrade_target == latest_lts_pin
        tag = " (LTS)" if is_lts else ""
        source_summary = "TypeSafe models docs advertise" if (api_alias_only and docs_checked) else "TypeSafe /v1/models advertises"
        findings.append(
            {
                "fingerprint": f"jev-upgrade:{upgrade_target}",
                "source_type": "upstream_release",
                "model_id": upgrade_target,
                "priority": 2,
                "title": f"[jev-watch] Newer Jev {'LTS ' if is_lts else ''}pin {upgrade_target} available (current {pinned})",
                "summary": f"{source_summary} {upgrade_target}{tag}, newer than pinned {pinned}.",
                "meta": {
                    "pinned_model": pinned,
                    "target_model": upgrade_target,
                    "is_lts": is_lts,
                    "latest_available_pin": latest_available_pin,
                    "latest_lts_pin": latest_lts_pin,
                    "alias_targets": alias_targets,
                },
            }
        )

    if any(int(f["priority"]) == 1 for f in findings):
        status = "fail"
    elif findings:
        status = "warn"
    else:
        status = "ok"

    return {
        "pinned_model": pinned,
        "latest_available_pin": latest_available_pin,
        "latest_lts_pin": latest_lts_pin,
        "alias_targets": alias_targets,
        "pinned_present": pinned_present,
        "pinned_deprecated": pinned_deprecated,
        "newer_available": newer_available,
        "newer_lts_available": newer_lts_available,
        "deprecation_info": deprecation_info,
        "alias_only": api_alias_only,
        "docs_checked": docs_checked,
        "status": status,
        "findings": findings,
    }


def get_configured_pinned_model(jev_config_path: Path | None = None) -> str:
    loader = getattr(jev_questions, "load_jev_config", None)
    if callable(loader):
        try:
            loaded = loader(jev_config_path) if jev_config_path is not None else loader()
            if isinstance(loaded, Mapping):
                model = str(loaded.get("model") or "").strip()
            else:
                model = str(getattr(loaded, "model", "") or "").strip()
            if model:
                return model
        except Exception:
            pass
    if jev_config_path is not None:
        path = Path(jev_config_path).expanduser()
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base_dir = Path(xdg).expanduser() / "factory" if xdg else DEFAULT_CONFIG_DIR
        path = base_dir / "jev.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                model = str(data.get("model") or "").strip()
                if model:
                    return model
        except (OSError, ValueError):
            pass
    return DEFAULT_MODEL


def _best_effort_dolt_push(repo_root: Path) -> bool:
    if not (repo_root / ".beads" / "config.yaml").is_file():
        return False
    return _best_effort_bd_dolt_push(repo_root, timeout=25.0)


def _extract_bead_id(created: Any) -> str:
    if isinstance(created, str):
        return created.strip()
    if isinstance(created, Mapping):
        return str(created.get("id") or "").strip()
    return str(getattr(created, "id", "") or "").strip()


class JevWatcher:
    """Poll TypeSafe /v1/models and file propose-only deduped dotfiles beads."""

    def __init__(
        self,
        ledger: FactoryLedger,
        *,
        config_path: Path | None = None,
        config: JevWatchConfig | None = None,
        pinned_model_fn: Callable[[], str] | None = None,
        models_fetch_fn: Callable[..., dict[str, Any]] | None = None,
        docs_fetch_fn: Callable[..., dict[str, Any]] | None = None,
        bead_create_fn: Callable[..., Any] | None = None,
        bead_close_fn: Callable[..., Any] | None = None,
        dolt_push_fn: Callable[[Path], bool] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.ledger = ledger
        self.config_path = config_path
        self._config = config
        self.pinned_model_fn = pinned_model_fn or get_configured_pinned_model
        self._has_custom_models_fetch = models_fetch_fn is not None
        self.models_fetch_fn = models_fetch_fn or fetch_typesafe_models
        self.docs_fetch_fn = docs_fetch_fn
        self.bead_create_fn = bead_create_fn or create_bead
        self.bead_close_fn = bead_close_fn or close_bead
        self.dolt_push_fn = dolt_push_fn or _best_effort_dolt_push
        self.clock = clock

    def _effective_config(self) -> JevWatchConfig:
        if self._config is not None:
            return self._config
        return load_jev_watch_config(self.config_path)

    def _last_attempt_at(self) -> float:
        last_poll = self.ledger.get_jev_watch_item(STATE_LAST_POLL_FP)
        last_err = self.ledger.get_jev_watch_item(STATE_ERROR_FP)
        poll_ts = float(last_poll["last_seen_at"]) if last_poll is not None else 0.0
        err_ts = float(last_err["last_seen_at"]) if last_err is not None else 0.0
        return max(poll_ts, err_ts)

    def is_poll_due(self, now: float | None = None) -> bool:
        cfg = self._effective_config()
        if not cfg.enabled or cfg.effective_paused:
            return False
        ref = float(self.clock() if now is None else now)
        last_ts = self._last_attempt_at()
        if last_ts <= 0.0:
            return True
        return (ref - last_ts) >= cfg.poll_interval_s

    def _format_finding_bead(self, finding: Mapping[str, Any], pinned_model: str) -> tuple[str, str]:
        description = (
            f"Automated Jev model check reported `{finding['source_type']}` for configured pin "
            f"`{pinned_model}`.\n\n"
            f"{finding['summary']}\n\n"
            "Propose-only finding: do not auto-bump model pins without operator review and "
            "live calibration/smoke verification."
        )
        acceptance = (
            "1. Review TypeSafe model release/deprecation details and validate behavior against live gates.\n"
            "2. If updating the pin, update `jevgate_single.py` / `jev.json` via the repo workflow and run unit tests.\n"
            "3. Confirm `jev-watch` reports status `ok` on the next poll."
        )
        return description, acceptance

    def tick(self, *, force: bool = False) -> dict[str, Any]:
        cfg = self._effective_config()
        now = float(self.clock())
        if not force:
            if not cfg.enabled:
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "disabled",
                    "pinned_model": "",
                    "analysis": None,
                    "created_beads": [],
                    "resolved_items": [],
                    "error": "",
                }
            if cfg.effective_paused:
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "paused",
                    "pinned_model": "",
                    "analysis": None,
                    "created_beads": [],
                    "resolved_items": [],
                    "error": "",
                }
            last_ts = self._last_attempt_at()
            if last_ts > 0.0 and (now - last_ts) < cfg.poll_interval_s:
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "poll_cooldown",
                    "pinned_model": "",
                    "analysis": None,
                    "created_beads": [],
                    "resolved_items": [],
                    "error": "",
                }

        pinned_model = str(self.pinned_model_fn() or DEFAULT_MODEL).strip() or DEFAULT_MODEL
        dotfiles_repo = cfg.resolved_dotfiles_repo()
        try:
            payload = self.models_fetch_fn(models_url=cfg.models_url, timeout_s=cfg.timeout_s)
        except Exception as exc:
            err_msg = str(exc) or type(exc).__name__
            self.ledger.upsert_jev_watch_item(
                fingerprint=STATE_ERROR_FP,
                source_type="state",
                model_id=pinned_model,
                status="error",
                repo_root=str(dotfiles_repo),
                title="Jev watch fetch error",
                summary=err_msg,
                meta={"error": err_msg, "models_url": cfg.models_url},
                now=now,
            )
            return {
                "ok": False,
                "skipped": False,
                "reason": "fetch_error",
                "pinned_model": pinned_model,
                "analysis": None,
                "created_beads": [],
                "resolved_items": [],
                "error": err_msg,
            }

        docs_catalog: dict[str, Any] | None = None
        docs_error = ""
        if cfg.check_docs:
            docs_fn = self.docs_fetch_fn
            if docs_fn is None and not self._has_custom_models_fetch:
                docs_fn = fetch_typesafe_docs_models
            if docs_fn is not None:
                try:
                    docs_catalog = docs_fn(docs_url=cfg.docs_url, timeout_s=cfg.timeout_s)
                except Exception as exc:
                    docs_error = str(exc) or type(exc).__name__

        merged_payload = merge_model_catalogs(payload, docs_catalog) if cfg.check_docs else payload
        analysis = analyze_jev_models(pinned_model=pinned_model, payload=merged_payload)
        if cfg.check_docs:
            analysis["docs_error"] = docs_error
        self.ledger.upsert_jev_watch_item(
            fingerprint=STATE_LAST_POLL_FP,
            source_type="state",
            model_id=pinned_model,
            status=str(analysis["status"]),
            repo_root=str(dotfiles_repo),
            title=f"Jev watch state ({pinned_model})",
            summary=(
                f"status={analysis['status']} pinned={pinned_model} "
                f"latest={analysis['latest_available_pin'] or 'none'} "
                f"lts={analysis['latest_lts_pin'] or 'none'}"
            ),
            meta={
                "latest_available_pin": analysis["latest_available_pin"],
                "latest_lts_pin": analysis["latest_lts_pin"],
                "pinned_present": analysis["pinned_present"],
                "pinned_deprecated": analysis["pinned_deprecated"],
                "newer_available": analysis["newer_available"],
                "newer_lts_available": analysis["newer_lts_available"],
                "alias_only": bool(analysis.get("alias_only", False)),
                "docs_checked": bool(merged_payload.get("docs_checked", False)),
                "docs_error": docs_error,
                "finding_count": len(analysis["findings"]),
                "raw_count": int(merged_payload.get("raw_count") or 0),
            },
            now=now,
        )

        created_beads: list[dict[str, Any]] = []
        resolved_items: list[dict[str, Any]] = []
        errors: list[str] = []
        dolt_dirty = False
        current_fps: set[str] = set()
        record_event = getattr(self.ledger, "record_event", None)

        for finding in analysis["findings"]:
            fp = str(finding["fingerprint"])
            current_fps.add(fp)
            existing = self.ledger.get_jev_watch_item(fp)
            bead_id = (
                str(existing["bead_id"])
                if existing is not None and existing["status"] == "open" and existing["bead_id"]
                else ""
            )
            if not bead_id and dotfiles_repo.is_dir():
                description, acceptance = self._format_finding_bead(finding, pinned_model)
                labels = ("jev-watch", f"jev-{str(finding['source_type']).replace('_', '-')}")
                try:
                    created = self.bead_create_fn(
                        dotfiles_repo,
                        str(finding["title"]),
                        description=description,
                        priority=int(finding["priority"]),
                        issue_type="task" if finding["source_type"] == "upstream_release" else "bug",
                        acceptance=acceptance,
                        labels=labels,
                        actor="factory-jev-watch",
                    )
                    bead_id = _extract_bead_id(created)
                    if bead_id:
                        created_beads.append(
                            {
                                "fingerprint": fp,
                                "bead_id": bead_id,
                                "source_type": finding["source_type"],
                                "model_id": finding["model_id"],
                                "title": finding["title"],
                            }
                        )
                        dolt_dirty = True
                except Exception as exc:
                    errors.append(f"create_bead:{fp}:{exc}")

            self.ledger.upsert_jev_watch_item(
                fingerprint=fp,
                source_type=str(finding["source_type"]),
                model_id=str(finding["model_id"]),
                status="open",
                bead_id=bead_id,
                repo_root=str(dotfiles_repo),
                title=str(finding["title"]),
                summary=str(finding["summary"]),
                meta=dict(finding.get("meta") or {}),
                now=now,
            )
            if callable(record_event):
                record_event(
                    "jev_watch_signal",
                    {
                        "fingerprint": fp,
                        "source_type": finding["source_type"],
                        "model_id": finding["model_id"],
                        "priority": finding["priority"],
                        "bead_id": bead_id,
                    },
                )

        if cfg.auto_close_resolved and bool(merged_payload.get("pinned_ids")):
            for source_type in FINDING_SOURCE_TYPES:
                for item in self.ledger.list_jev_watch_items(status="open", source_type=source_type):
                    fp = str(item["fingerprint"])
                    if fp in current_fps:
                        continue
                    can_resolve = True
                    item_bead_id = str(item.get("bead_id") or "")
                    if item_bead_id and dotfiles_repo.is_dir():
                        try:
                            self.bead_close_fn(
                                dotfiles_repo,
                                item_bead_id,
                                reason=f"Jev watch condition cleared for pinned model {pinned_model}.",
                                push_dolt=False,
                            )
                            dolt_dirty = True
                        except Exception as exc:
                            errors.append(f"close_bead:{item_bead_id}:{exc}")
                            can_resolve = False
                    if can_resolve:
                        resolved = self.ledger.mark_jev_watch_resolved(
                            fp,
                            summary=f"Cleared under pinned model {pinned_model}.",
                            meta={"resolved_pinned_model": pinned_model},
                            now=now,
                        )
                        if resolved:
                            resolved_items.append(
                                {
                                    "fingerprint": fp,
                                    "bead_id": item_bead_id,
                                    "source_type": source_type,
                                    "model_id": item.get("model_id", ""),
                                }
                            )

        if dolt_dirty and cfg.sync_dolt and dotfiles_repo.is_dir():
            try:
                self.dolt_push_fn(dotfiles_repo)
            except Exception as exc:
                errors.append(f"dolt_push:{exc}")

        return {
            "ok": len(errors) == 0,
            "skipped": False,
            "reason": "",
            "pinned_model": pinned_model,
            "analysis": analysis,
            "created_beads": created_beads,
            "resolved_items": resolved_items,
            "error": "; ".join(errors),
        }
