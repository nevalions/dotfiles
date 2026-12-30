"""Persistent configuration and idempotent cross-repo onboarding for `factory-ctl repo-init`."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Mapping, Sequence

from lib.beads import EXCLUDED_STATUSES, create_bead, list_open_beads

DEFAULT_DOMAIN = "butakov.su"
DEFAULT_ONBOARD_TARGETS: tuple[str, ...] = ("ci-images", "ansible", "kube-lvl47", "new-repo")
DEFAULT_SKIP_REPOS: tuple[str, ...] = ("dotfiles", "ansible", "ci-images", "kube-lvl47")
DEFAULT_ONBOARD_LABELS: tuple[str, ...] = ("auto-factory", "onboarding", "repo-init")
DEFAULT_PRIORITY = 2
PINNED_UBUNTU_CI_IMAGE = (
    "docker.butakov.su/ci/ubuntu-ci@sha256:7bed1c708c896ef0706b1bb517fb98c04ab72cbf9f68b8a5b80427a0ea7bd496"
)

_RFC1123_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_NON_SUBDOMAIN_CHAR_RE = re.compile(r"[^a-z0-9-]+")
_MULTI_HYPHEN_RE = re.compile(r"-{2,}")

_TARGET_KEYWORDS: dict[str, tuple[str, ...]] = {
    "ci-images": (
        "repos.conf",
        "repo-variables",
        "harbor_job_image",
        "forgejo ci",
        "ci variable",
        "ci-images",
        "onboard",
    ),
    "ansible": (
        "gcore",
        "dns",
        "cname",
        "zones.yml",
        "onboard",
    ),
    "kube-lvl47": (
        "harbor-rotator",
        "forgejo-repos",
        "ingressroute",
        "authelia",
        "pull-secret",
        "kube-lvl47",
        "onboard",
    ),
    "new-repo": (
        "ci.yml",
        "wolfi",
        "dockerfile",
        "forgejo workflow",
        "ci/wolfi",
        "onboard",
    ),
}


def normalize_domain(value: str) -> str:
    raw = str(value or "").strip().rstrip(".").lower()
    if not raw:
        raise ValueError("Invalid domain: value must not be empty")
    labels = raw.split(".")
    if len(labels) < 2:
        raise ValueError(f"Invalid domain {value!r}: expected a domain name with at least two labels")
    for label in labels:
        if not _RFC1123_LABEL_RE.match(label):
            raise ValueError(f"Invalid domain {value!r}: label {label!r} is not a valid RFC-1123 label")
    return raw


def normalize_edge_target(edge_target: str, default_domain: str = DEFAULT_DOMAIN) -> str:
    domain = normalize_domain(default_domain)
    raw = str(edge_target or "").strip().rstrip(".").lower()
    if not raw:
        return f"edge.{domain}."
    labels = raw.split(".")
    if len(labels) < 2:
        raise ValueError(f"Invalid edge_target {edge_target!r}: expected a hostname with at least two labels")
    for label in labels:
        if not _RFC1123_LABEL_RE.match(label):
            raise ValueError(f"Invalid edge_target {edge_target!r}: label {label!r} is not a valid RFC-1123 label")
    return f"{raw}."


def _validate_subdomain_label(value: str, *, context: str) -> str:
    cleaned = str(value or "").strip().lower()
    if not cleaned or not _RFC1123_LABEL_RE.match(cleaned):
        raise ValueError(
            f"Invalid {context}: {value!r} (must be a single RFC-1123 DNS label matching "
            "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
        )
    return cleaned


def _parse_bool(value: Any, *, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    raise ValueError(f"Invalid boolean for {field_name}: {value!r}")


def _parse_str_tuple(value: Any, *, field_name: str, lower: bool = False) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"Invalid {field_name}: expected a list of strings")
    items: list[str] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, str):
            raise ValueError(f"Invalid {field_name} entry: {raw!r} (expected string)")
        cleaned = raw.strip()
        if lower:
            cleaned = cleaned.lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
    return tuple(items)


def _validate_targets(targets: tuple[str, ...]) -> tuple[str, ...]:
    if not targets:
        return ()
    valid = set(DEFAULT_ONBOARD_TARGETS)
    ordered: list[str] = []
    for target in targets:
        if target not in valid:
            raise ValueError(
                f"Invalid onboarding target {target!r} (allowed: {', '.join(DEFAULT_ONBOARD_TARGETS)})"
            )
        if target not in ordered:
            ordered.append(target)
    return tuple(t for t in DEFAULT_ONBOARD_TARGETS if t in ordered)


@dataclass(frozen=True)
class RepoInitConfig:
    auto_onboard: bool = True
    default_domain: str = DEFAULT_DOMAIN
    edge_target: str = ""
    onboard_targets: tuple[str, ...] = DEFAULT_ONBOARD_TARGETS
    onboard_repos: dict[str, str | bool] = field(default_factory=dict)
    subdomain_overrides: dict[str, str] = field(default_factory=dict)
    subdomain_strip_prefixes: tuple[str, ...] = ()
    subdomain_strip_suffixes: tuple[str, ...] = ()
    skip_repos: tuple[str, ...] = DEFAULT_SKIP_REPOS
    skip_name_patterns: tuple[str, ...] = ()
    labels: tuple[str, ...] = DEFAULT_ONBOARD_LABELS
    priority: int = DEFAULT_PRIORITY
    auto_fleet_sync: bool = True
    auto_register_proactive: bool = True

    @property
    def effective_edge_target(self) -> str:
        return normalize_edge_target(self.edge_target, self.default_domain)

    def to_dict(self) -> dict[str, Any]:
        return {
            "auto_onboard": bool(self.auto_onboard),
            "default_domain": normalize_domain(self.default_domain),
            "edge_target": self.edge_target,
            "onboard_targets": list(self.onboard_targets),
            "onboard_repos": dict(self.onboard_repos),
            "subdomain_policy": {
                "overrides": dict(self.subdomain_overrides),
                "strip_prefixes": list(self.subdomain_strip_prefixes),
                "strip_suffixes": list(self.subdomain_strip_suffixes),
            },
            "skip_repos": list(self.skip_repos),
            "skip_name_patterns": list(self.skip_name_patterns),
            "labels": list(self.labels),
            "priority": int(self.priority),
            "auto_fleet_sync": bool(self.auto_fleet_sync),
            "auto_register_proactive": bool(self.auto_register_proactive),
        }


def default_repo_init_config_path() -> Path:
    env_path = os.environ.get("FACTORY_REPO_INIT_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")).expanduser()
    return base / "factory" / "repo-init.json"


def _parse_onboard_repos_and_targets(
    data: Mapping[str, Any],
) -> tuple[tuple[str, ...], dict[str, str | bool]]:
    has_targets = "onboard_targets" in data
    raw_targets = data.get("onboard_targets")
    raw_repos = data.get("onboard_repos")
    onboard_repos: dict[str, str | bool] = {}

    if raw_repos is None:
        parsed_targets = (
            _validate_targets(_parse_str_tuple(raw_targets, field_name="onboard_targets", lower=True))
            if has_targets
            else DEFAULT_ONBOARD_TARGETS
        )
        return parsed_targets, onboard_repos

    if isinstance(raw_repos, list):
        list_targets = _validate_targets(_parse_str_tuple(raw_repos, field_name="onboard_repos", lower=True))
        if has_targets:
            parsed_targets = _validate_targets(
                _parse_str_tuple(raw_targets, field_name="onboard_targets", lower=True)
            )
        else:
            parsed_targets = list_targets
        return parsed_targets, onboard_repos

    if not isinstance(raw_repos, Mapping):
        raise ValueError("Invalid onboard_repos: expected an object mapping target->path/bool or a list of targets")

    valid_targets = set(DEFAULT_ONBOARD_TARGETS)
    for k, v in raw_repos.items():
        target = str(k or "").strip().lower()
        if target not in valid_targets:
            raise ValueError(
                f"Invalid onboard_repos key {k!r} (allowed: {', '.join(DEFAULT_ONBOARD_TARGETS)})"
            )
        if isinstance(v, bool):
            onboard_repos[target] = v
        elif isinstance(v, str):
            cleaned = v.strip()
            if not cleaned:
                raise ValueError(f"Invalid onboard_repos path for {target!r}: path must not be empty")
            onboard_repos[target] = cleaned
        else:
            raise ValueError(f"Invalid onboard_repos value for {target!r}: expected path string or boolean")

    if has_targets:
        parsed_targets = _validate_targets(
            _parse_str_tuple(raw_targets, field_name="onboard_targets", lower=True)
        )
    else:
        parsed_targets = DEFAULT_ONBOARD_TARGETS
    return parsed_targets, onboard_repos


def _parse_subdomain_policy(
    data: Mapping[str, Any],
) -> tuple[dict[str, str], tuple[str, ...], tuple[str, ...]]:
    overrides: dict[str, str] = {}
    strip_prefixes: tuple[str, ...] = ()
    strip_suffixes: tuple[str, ...] = ()

    nested = data.get("subdomain_policy")
    if nested is not None:
        if not isinstance(nested, Mapping):
            raise ValueError("Invalid subdomain_policy: expected an object")
        if "overrides" in nested:
            raw_ov = nested["overrides"]
            if not isinstance(raw_ov, Mapping):
                raise ValueError("Invalid subdomain_policy.overrides: expected an object")
            for k, v in raw_ov.items():
                key = str(k or "").strip().lower()
                if key:
                    overrides[key] = _validate_subdomain_label(
                        str(v),
                        context=f"subdomain_policy.overrides[{k!r}]",
                    )
        if "strip_prefixes" in nested:
            strip_prefixes = _parse_str_tuple(
                nested["strip_prefixes"],
                field_name="subdomain_policy.strip_prefixes",
                lower=True,
            )
        if "strip_suffixes" in nested:
            strip_suffixes = _parse_str_tuple(
                nested["strip_suffixes"],
                field_name="subdomain_policy.strip_suffixes",
                lower=True,
            )

    if "subdomain_overrides" in data:
        raw_ov = data["subdomain_overrides"]
        if not isinstance(raw_ov, Mapping):
            raise ValueError("Invalid subdomain_overrides: expected an object")
        for k, v in raw_ov.items():
            key = str(k or "").strip().lower()
            if key:
                overrides[key] = _validate_subdomain_label(
                    str(v),
                    context=f"subdomain_overrides[{k!r}]",
                )
    if "subdomain_strip_prefixes" in data:
        strip_prefixes = _parse_str_tuple(
            data["subdomain_strip_prefixes"],
            field_name="subdomain_strip_prefixes",
            lower=True,
        )
    if "subdomain_strip_suffixes" in data:
        strip_suffixes = _parse_str_tuple(
            data["subdomain_strip_suffixes"],
            field_name="subdomain_strip_suffixes",
            lower=True,
        )

    return overrides, strip_prefixes, strip_suffixes


def load_repo_init_config(
    config_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> RepoInitConfig:
    active_env = os.environ if env is None else env
    explicit_path = config_path is not None
    raw_env_path = str(active_env.get("FACTORY_REPO_INIT_CONFIG") or "").strip()
    if config_path is not None:
        path = Path(config_path).expanduser()
    elif raw_env_path:
        path = Path(raw_env_path).expanduser()
        explicit_path = True
    else:
        base = Path(active_env.get("XDG_CONFIG_HOME") or (Path.home() / ".config")).expanduser()
        path = base / "factory" / "repo-init.json"

    data: dict[str, Any] = {}
    if path.exists():
        if not path.is_file():
            raise ValueError(f"Invalid repo-init config path (not a file): {path}")
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Failed to read repo-init config {path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"Invalid repo-init config {path}: top-level JSON must be an object")
        data = loaded
    elif explicit_path:
        raise ValueError(f"repo-init config file not found: {path}")

    auto_onboard = _parse_bool(data["auto_onboard"], field_name="auto_onboard") if "auto_onboard" in data else True
    auto_fleet_sync = (
        _parse_bool(data["auto_fleet_sync"], field_name="auto_fleet_sync")
        if "auto_fleet_sync" in data
        else True
    )
    auto_register_proactive = (
        _parse_bool(data["auto_register_proactive"], field_name="auto_register_proactive")
        if "auto_register_proactive" in data
        else True
    )
    default_domain = (
        normalize_domain(str(data["default_domain"])) if "default_domain" in data else DEFAULT_DOMAIN
    )
    edge_target = str(data.get("edge_target") or "").strip()
    onboard_targets, onboard_repos = _parse_onboard_repos_and_targets(data)
    overrides, strip_prefixes, strip_suffixes = _parse_subdomain_policy(data)
    skip_repos = (
        _parse_str_tuple(data["skip_repos"], field_name="skip_repos", lower=True)
        if "skip_repos" in data
        else DEFAULT_SKIP_REPOS
    )
    skip_name_patterns = (
        _parse_str_tuple(data["skip_name_patterns"], field_name="skip_name_patterns", lower=False)
        if "skip_name_patterns" in data
        else ()
    )
    for pat in skip_name_patterns:
        try:
            re.compile(pat, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Invalid skip_name_patterns regex {pat!r}: {exc}") from exc

    labels = (
        _parse_str_tuple(data["labels"], field_name="labels", lower=False)
        if "labels" in data
        else DEFAULT_ONBOARD_LABELS
    )
    if "priority" in data:
        raw_prio = data["priority"]
        if isinstance(raw_prio, bool) or not isinstance(raw_prio, int) or not (0 <= raw_prio <= 4):
            raise ValueError(f"Invalid priority {raw_prio!r}: expected integer 0..4")
        priority = raw_prio
    else:
        priority = DEFAULT_PRIORITY

    raw_env_auto = active_env.get("FACTORY_REPO_INIT_AUTO_ONBOARD")
    if raw_env_auto is not None and str(raw_env_auto).strip() != "":
        auto_onboard = _parse_bool(raw_env_auto, field_name="FACTORY_REPO_INIT_AUTO_ONBOARD")
    raw_env_fleet_sync = active_env.get("FACTORY_REPO_INIT_AUTO_FLEET_SYNC")
    if raw_env_fleet_sync is not None and str(raw_env_fleet_sync).strip() != "":
        auto_fleet_sync = _parse_bool(raw_env_fleet_sync, field_name="FACTORY_REPO_INIT_AUTO_FLEET_SYNC")
    raw_env_register = active_env.get("FACTORY_REPO_INIT_AUTO_REGISTER_PROACTIVE")
    if raw_env_register is not None and str(raw_env_register).strip() != "":
        auto_register_proactive = _parse_bool(
            raw_env_register, field_name="FACTORY_REPO_INIT_AUTO_REGISTER_PROACTIVE"
        )
    raw_env_domain = active_env.get("FACTORY_REPO_INIT_DEFAULT_DOMAIN")
    if raw_env_domain is not None and str(raw_env_domain).strip() != "":
        default_domain = normalize_domain(str(raw_env_domain))
    raw_env_edge = active_env.get("FACTORY_REPO_INIT_EDGE_TARGET")
    if raw_env_edge is not None and str(raw_env_edge).strip() != "":
        edge_target = str(raw_env_edge).strip()

    if edge_target:
        edge_target = normalize_edge_target(edge_target, default_domain)

    return RepoInitConfig(
        auto_onboard=auto_onboard,
        default_domain=default_domain,
        edge_target=edge_target,
        onboard_targets=onboard_targets,
        onboard_repos=onboard_repos,
        subdomain_overrides=overrides,
        subdomain_strip_prefixes=strip_prefixes,
        subdomain_strip_suffixes=strip_suffixes,
        skip_repos=skip_repos,
        skip_name_patterns=skip_name_patterns,
        labels=labels,
        priority=priority,
        auto_fleet_sync=auto_fleet_sync,
        auto_register_proactive=auto_register_proactive,
    )


def save_repo_init_config(cfg: RepoInitConfig, config_path: str | Path | None = None) -> Path:
    normalize_domain(cfg.default_domain)
    if cfg.edge_target:
        normalize_edge_target(cfg.edge_target, cfg.default_domain)
    _validate_targets(cfg.onboard_targets)
    if not (0 <= int(cfg.priority) <= 4):
        raise ValueError(f"Invalid priority {cfg.priority!r}: expected integer 0..4")
    path = Path(config_path).expanduser() if config_path is not None else default_repo_init_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def resolve_subdomain(
    name: str,
    cfg: RepoInitConfig,
    *,
    owner: str = "",
    explicit_subdomain: str | None = None,
) -> str:
    if explicit_subdomain is not None:
        return _validate_subdomain_label(explicit_subdomain, context="--subdomain")

    clean_owner = str(owner or "").strip().lower()
    clean_name = str(name or "").strip().lower()
    for key in (f"{clean_owner}/{clean_name}" if clean_owner else "", clean_name):
        if key and key in cfg.subdomain_overrides:
            return _validate_subdomain_label(
                cfg.subdomain_overrides[key],
                context=f"subdomain override for {key!r}",
            )

    candidate = _NON_SUBDOMAIN_CHAR_RE.sub("-", clean_name)
    candidate = _MULTI_HYPHEN_RE.sub("-", candidate).strip("-")
    for prefix in cfg.subdomain_strip_prefixes:
        low_prefix = prefix.strip().lower()
        if low_prefix and candidate.startswith(low_prefix) and len(candidate) > len(low_prefix):
            candidate = candidate[len(low_prefix) :].lstrip("-")
            break
    for suffix in cfg.subdomain_strip_suffixes:
        low_suffix = suffix.strip().lower()
        if low_suffix and candidate.endswith(low_suffix) and len(candidate) > len(low_suffix):
            candidate = candidate[: -len(low_suffix)].rstrip("-")
            break
    candidate = _MULTI_HYPHEN_RE.sub("-", candidate).strip("-")
    return _validate_subdomain_label(candidate, context=f"derived subdomain for {name!r}")


def should_auto_onboard(
    name: str,
    cfg: RepoInitConfig,
    *,
    owner: str = "",
    cli_override: bool | None = None,
) -> tuple[bool, str]:
    if cli_override is True:
        return (True, "cli_onboard")
    if cli_override is False:
        return (False, "cli_no_onboard")
    if not cfg.auto_onboard:
        return (False, "config_disabled")

    clean_owner = str(owner or "").strip().lower()
    clean_name = str(name or "").strip().lower()
    slug = f"{clean_owner}/{clean_name}" if clean_owner else clean_name
    skip_set = {s.lower() for s in cfg.skip_repos}
    if clean_name in skip_set or (clean_owner and slug in skip_set):
        return (False, f"skip_repo:{clean_name}")
    for pat in cfg.skip_name_patterns:
        if re.search(pat, clean_name, re.IGNORECASE) or re.search(pat, slug, re.IGNORECASE):
            return (False, f"skip_pattern:{pat}")
    return (True, "config_auto_onboard")


def should_auto_fleet_sync(
    cfg: RepoInitConfig,
    *,
    cli_override: bool | None = None,
) -> tuple[bool, str]:
    if cli_override is True:
        return (True, "cli_fleet_sync")
    if cli_override is False:
        return (False, "cli_no_fleet_sync")
    if not cfg.auto_fleet_sync:
        return (False, "config_disabled")
    return (True, "config_auto_fleet_sync")


def should_auto_register_proactive(
    cfg: RepoInitConfig,
    *,
    cli_override: bool | None = None,
) -> tuple[bool, str]:
    if cli_override is True:
        return (True, "cli_proactive_register")
    if cli_override is False:
        return (False, "cli_no_proactive_register")
    if not cfg.auto_register_proactive:
        return (False, "config_disabled")
    return (True, "config_auto_register_proactive")


def register_repo_in_proactive(
    name: str,
    *,
    repo_dir: str | Path | None = None,
    config_path: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    from lib.proactive import (
        _repo_matches_entries,
        canonical_repo_entry,
        default_proactive_config_path,
        is_repo_disabled,
        load_proactive_config,
    )

    canon = canonical_repo_entry(name)
    path = Path(config_path).expanduser() if config_path is not None else default_proactive_config_path()
    repo_path_str = str(Path(repo_dir).expanduser()) if repo_dir else ""
    if not canon:
        return {
            "ok": False,
            "dry_run": dry_run,
            "status": "failed",
            "registered": False,
            "already_present": False,
            "config_path": str(path),
            "repo": "",
            "error": "Invalid repository name",
        }
    if not path.exists():
        return {
            "ok": True,
            "dry_run": dry_run,
            "status": "skipped_missing_config",
            "registered": False,
            "already_present": False,
            "config_path": str(path),
            "repo": canon,
            "reason": "proactive_config_not_found",
        }
    if not path.is_file():
        return {
            "ok": False,
            "dry_run": dry_run,
            "status": "failed",
            "registered": False,
            "already_present": False,
            "config_path": str(path),
            "repo": canon,
            "error": f"Invalid proactive config path (not a file): {path}",
        }
    try:
        raw_data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "dry_run": dry_run,
            "status": "failed",
            "registered": False,
            "already_present": False,
            "config_path": str(path),
            "repo": canon,
            "error": f"Failed to read proactive config {path}: {exc}",
        }
    if not isinstance(raw_data, dict):
        return {
            "ok": False,
            "dry_run": dry_run,
            "status": "failed",
            "registered": False,
            "already_present": False,
            "config_path": str(path),
            "repo": canon,
            "error": f"Invalid proactive config {path}: top-level JSON must be an object",
        }

    pcfg = load_proactive_config(path, env={})
    if is_repo_disabled(canon, pcfg.disabled_repos, repo_path=repo_path_str):
        return {
            "ok": True,
            "dry_run": dry_run,
            "status": "skipped_disabled",
            "registered": False,
            "already_present": False,
            "config_path": str(path),
            "repo": canon,
            "reason": "repo_in_disabled_repos",
        }
    if _repo_matches_entries(canon, pcfg.allow_repos, repo_path=repo_path_str):
        return {
            "ok": True,
            "dry_run": dry_run,
            "status": "already_present",
            "registered": False,
            "already_present": True,
            "config_path": str(path),
            "repo": canon,
        }
    if not pcfg.allow_repos and pcfg.mode != "auto_spawn":
        return {
            "ok": True,
            "dry_run": dry_run,
            "status": "skipped_unrestricted",
            "registered": False,
            "already_present": False,
            "config_path": str(path),
            "repo": canon,
            "reason": "allow_repos_unrestricted",
        }

    raw_allow = raw_data.get("allow_repos")
    updated_allow = list(raw_allow) if isinstance(raw_allow, list) else list(pcfg.allow_repos)
    updated_allow.append(canon)
    raw_data["allow_repos"] = updated_allow
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "status": "would_register",
            "registered": False,
            "already_present": False,
            "config_path": str(path),
            "repo": canon,
            "allow_repos": updated_allow,
        }

    tmp = path.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(raw_data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return {
            "ok": False,
            "dry_run": False,
            "status": "failed",
            "registered": False,
            "already_present": False,
            "config_path": str(path),
            "repo": canon,
            "error": f"Failed to write proactive config {path}: {exc}",
        }
    return {
        "ok": True,
        "dry_run": False,
        "status": "registered",
        "registered": True,
        "already_present": False,
        "config_path": str(path),
        "repo": canon,
        "allow_repos": updated_allow,
    }


def resolve_onboard_repo_path(target: str, new_repo_dir: Path, cfg: RepoInitConfig) -> Path | None:
    norm_target = str(target or "").strip().lower()
    if norm_target in cfg.onboard_repos:
        configured = cfg.onboard_repos[norm_target]
        if configured is False:
            return None
        if isinstance(configured, str) and configured.strip():
            return Path(configured).expanduser().resolve()
    if norm_target == "new-repo":
        return Path(new_repo_dir).expanduser().resolve()
    if norm_target == "ci-images":
        return (Path.home() / "code" / "ci-images").resolve()
    if norm_target == "ansible":
        return (Path.home() / "ansible").resolve()
    if norm_target == "kube-lvl47":
        return (Path.home() / "code" / "kube-lvl47").resolve()
    raise ValueError(f"Unknown onboarding target: {target!r}")


def onboard_correlation_key(owner: str, name: str) -> str:
    return f"repo-onboard:{owner.strip()}/{name.strip()}"


def onboard_marker(owner: str, name: str, target: str) -> str:
    return f"{onboard_correlation_key(owner, name)}:{target.strip()}"


def _issue_field(issue: Any, field_name: str, default: str = "") -> str:
    if isinstance(issue, Mapping):
        return str(issue.get(field_name) or default)
    return str(getattr(issue, field_name, default) or default)


def find_existing_onboard_bead(
    open_issues: Sequence[Any],
    *,
    owner: str,
    name: str,
    target: str,
    title: str,
) -> Any | None:
    marker = onboard_marker(owner, name, target).lower()
    target_title_low = str(title or "").strip().lower()
    name_low = str(name or "").strip().lower()
    name_re = re.compile(rf"(?<![a-z0-9._-]){re.escape(name_low)}(?![a-z0-9._-])") if name_low else None
    keywords = _TARGET_KEYWORDS.get(target, ("onboard",))

    for issue in open_issues:
        status = _issue_field(issue, "status").strip().lower()
        if status in EXCLUDED_STATUSES:
            continue
        issue_title = _issue_field(issue, "title")
        issue_desc = _issue_field(issue, "description")
        combined_low = f"{issue_title}\n{issue_desc}".lower()
        issue_title_low = issue_title.strip().lower()

        if marker and marker in combined_low:
            return issue
        if target_title_low and issue_title_low == target_title_low:
            return issue
        if name_re is not None and name_re.search(issue_title_low):
            if any(kw in issue_title_low for kw in keywords):
                return issue
    return None


def _build_single_onboard_spec(
    *,
    target: str,
    owner: str,
    name: str,
    subdomain: str,
    domain: str,
    edge_target: str,
    issue_id: str,
    upstream_ids: Mapping[str, str],
) -> dict[str, str]:
    repo_slug = f"{owner}/{name}"
    fqdn = f"{subdomain}.{domain}"
    corr_key = onboard_correlation_key(owner, name)
    marker = onboard_marker(owner, name, target)
    upstream_line = ""
    if upstream_ids:
        upstream_line = "Upstream beads: " + ", ".join(f"{k}={v}" for k, v in upstream_ids.items())
    origin_line = f"Originating bead: {issue_id}" if issue_id else ""
    header_lines = [
        f"Marker: {marker}",
        f"Correlation: {corr_key}",
        f"Repository: {repo_slug}",
        f"FQDN: {fqdn} -> {edge_target}",
    ]
    if origin_line:
        header_lines.append(origin_line)
    if upstream_line:
        header_lines.append(upstream_line)
    header = "\n".join(header_lines)

    if target == "ci-images":
        title = f"Onboard {name}: add to ci-images repos.conf and Forgejo repo-level CI variables"
        description = (
            f"{header}\n\n"
            "Scope:\n"
            f"- Add {repo_slug} to init/repos.conf.\n"
            "- Run ./init/render-repo-variables.sh and commit/push.\n"
            "- Apply repo-level variables via ./init/env-setup.sh repo-variables (--dry-run, apply, --verify).\n"
            "- Set HARBOR_JOB_IMAGE and HARBOR_FALLBACK_IMAGE strictly repo-level (zero org-level vars).\n"
            "- Remember: ci/python-uv installs /usr/local/bin/uv only and has no /uvx."
        )
    elif target == "ansible":
        title = f"Onboard {name}: add Gcore DNS CNAME {fqdn} -> {edge_target}"
        description = (
            f"{header}\n\n"
            "Scope:\n"
            f"- Add Gcore DNS CNAME {fqdn} -> {edge_target} in dns/zones.yml.\n"
            "- Validate with gcore_dns.py dry-run and verify live DNS resolution after apply."
        )
    elif target == "kube-lvl47":
        title = f"Onboard {name}: harbor-rotator parity, SOPS pull-secret, and Bay Authelia/IngressRoute"
        description = (
            f"{header}\n\n"
            "Scope:\n"
            f"- Add {repo_slug} to both harbor/rotator/manifests/01-configmap.yaml (harbor-rotator-repos) "
            "and harbor/init/forgejo-repos.txt (1:1 parity).\n"
            "- Validate python3 -m unittest -v kube-lvl47/scripts/tests/pullsecret-refs-test.py and ship via scripts/ship.sh.\n"
            "- Run one-shot SYNC_MODE=secrets-only Job from cronjob/harbor-rotator.\n"
            "- Update SOPS harbor-pull-secret.enc.yaml and PULL_ALLOWED_NAMESPACES as needed.\n"
            f"- Respect Bay 64/64 Gateway listener cap: HTTPRoute on web (301 redirect) + Traefik IngressRoute on websecure "
            f"+ cert-manager Certificate for {fqdn}.\n"
            "- Wire authelia-forwardauth (priority: 1000), strip-remote-headers (priority: 2000), and authelia/base/configmap.yaml.\n"
            "- Add Flux/auto-deploy, alerts, and version-checker manifests as applicable."
        )
    elif target == "new-repo":
        title = f"Onboard {name}: add Forgejo CI workflow and Wolfi Dockerfile"
        description = (
            f"{header}\n\n"
            "Scope:\n"
            "- Add .forgejo/workflows/ci.yml:\n"
            "  - Explicit container.credentials (HARBOR_USERNAME / HARBOR_PASSWORD) on every docker.butakov.su/ci/* job.\n"
            "  - Never invoke uvx in ci/python-uv (use uv tool install or uv sync --frozen && uv run).\n"
            f"  - semgrep --jobs 1 pinned to {PINNED_UBUNTU_CI_IMAGE}.\n"
            "  - gitleaks detect --source . --no-banner --redact --verbose with fetch-depth: 0.\n"
            "  - publish job on runs-on: [ubuntu-latest, docker] with DOCKER_HOST=tcp://host.docker.internal:2376.\n"
            "  - concurrency: { cancel-in-progress: false } on version/publish/tag-release; permissions: { contents: write } on tag-release.\n"
            "- Add multi-stage Wolfi Dockerfile:\n"
            "  - Base from Harbor docker.butakov.su/ci/wolfi-python314 and copy uv from pinned Harbor ci/python-uv donor.\n"
            "  - No live apk calls to packages.wolfi.dev (HTTP 403 from runner egress) and no external ghcr.io images.\n"
            "  - Assert zero pip/_vendor/vendor.txt and run as non-root UID 1000."
        )
    else:
        raise ValueError(f"Unknown onboarding target: {target!r}")

    return {
        "target": target,
        "title": title,
        "marker": marker,
        "description": description,
    }


def build_onboard_bead_specs(
    *,
    owner: str,
    name: str,
    repo_dir: Path,
    cfg: RepoInitConfig,
    subdomain: str,
    issue_id: str = "",
    upstream_ids: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    domain = normalize_domain(cfg.default_domain)
    edge_target = cfg.effective_edge_target
    active_upstream = dict(upstream_ids or {})
    specs: list[dict[str, Any]] = []
    for target in cfg.onboard_targets:
        target_path = resolve_onboard_repo_path(target, repo_dir, cfg)
        if target_path is None:
            continue
        spec = _build_single_onboard_spec(
            target=target,
            owner=owner,
            name=name,
            subdomain=subdomain,
            domain=domain,
            edge_target=edge_target,
            issue_id=issue_id,
            upstream_ids=active_upstream,
        )
        spec["repo_path"] = str(target_path)
        specs.append(spec)
    return specs


def run_repo_init_onboarding(
    *,
    owner: str,
    name: str,
    repo_dir: Path,
    cfg: RepoInitConfig,
    subdomain: str,
    issue_id: str = "",
    dry_run: bool = False,
    list_open_fn: Callable[[Path], tuple[list[Any], str | None]] | None = None,
    create_bead_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    domain = normalize_domain(cfg.default_domain)
    edge_target = cfg.effective_edge_target
    fqdn = f"{subdomain}.{domain}"
    corr_key = onboard_correlation_key(owner, name)

    if dry_run:
        specs = build_onboard_bead_specs(
            owner=owner,
            name=name,
            repo_dir=repo_dir,
            cfg=cfg,
            subdomain=subdomain,
            issue_id=issue_id,
        )
        planned_targets = [
            {
                "target": spec["target"],
                "repo_path": spec["repo_path"],
                "status": "planned",
                "title": spec["title"],
                "marker": spec["marker"],
                "description": spec["description"],
            }
            for spec in specs
        ]
        return {
            "enabled": True,
            "dry_run": True,
            "ok": True,
            "correlation_key": corr_key,
            "subdomain": subdomain,
            "domain": domain,
            "fqdn": fqdn,
            "edge_target": edge_target,
            "labels": list(cfg.labels),
            "priority": int(cfg.priority),
            "targets": planned_targets,
            "created_count": 0,
            "existing_count": 0,
            "planned_count": len(planned_targets),
            "failed_targets": [],
            "new_repo_bead_created": False,
        }

    use_default_list = list_open_fn is None
    active_list_fn = list_open_fn if list_open_fn is not None else list_open_beads
    active_create_fn = create_bead_fn if create_bead_fn is not None else create_bead

    upstream_ids: dict[str, str] = {}
    results: list[dict[str, Any]] = []
    failed_targets: list[str] = []
    created_count = 0
    existing_count = 0
    new_repo_bead_created = False

    for target in cfg.onboard_targets:
        target_path = resolve_onboard_repo_path(target, repo_dir, cfg)
        if target_path is None:
            continue
        spec = _build_single_onboard_spec(
            target=target,
            owner=owner,
            name=name,
            subdomain=subdomain,
            domain=domain,
            edge_target=edge_target,
            issue_id=issue_id,
            upstream_ids=upstream_ids,
        )
        entry: dict[str, Any] = {
            "target": target,
            "repo_path": str(target_path),
            "title": spec["title"],
            "marker": spec["marker"],
        }

        if use_default_list and not target_path.is_dir():
            entry["status"] = "failed"
            entry["error"] = f"Target repository directory not found: {target_path}"
            failed_targets.append(target)
            results.append(entry)
            continue

        try:
            open_issues, list_err = active_list_fn(target_path)
        except Exception as exc:
            open_issues, list_err = [], str(exc)

        if list_err:
            entry["status"] = "failed"
            entry["error"] = f"Failed to list open beads in {target_path}: {list_err}"
            failed_targets.append(target)
            results.append(entry)
            continue

        existing = find_existing_onboard_bead(
            open_issues,
            owner=owner,
            name=name,
            target=target,
            title=spec["title"],
        )
        if existing is not None:
            existing_id = _issue_field(existing, "id")
            entry["status"] = "existing"
            entry["bead_id"] = existing_id
            if existing_id:
                upstream_ids[target] = existing_id
            existing_count += 1
            results.append(entry)
            continue

        try:
            created = active_create_fn(
                target_path,
                spec["title"],
                description=spec["description"],
                priority=cfg.priority,
                issue_type="task",
                labels=cfg.labels,
            )
        except Exception as exc:
            entry["status"] = "failed"
            entry["error"] = f"Failed to create bead in {target_path}: {exc}"
            failed_targets.append(target)
            results.append(entry)
            continue

        created_id = _issue_field(created, "id")
        entry["status"] = "created"
        entry["bead_id"] = created_id
        if created_id:
            upstream_ids[target] = created_id
        created_count += 1
        if target == "new-repo":
            new_repo_bead_created = True
        results.append(entry)

    return {
        "enabled": True,
        "dry_run": False,
        "ok": len(failed_targets) == 0,
        "correlation_key": corr_key,
        "subdomain": subdomain,
        "domain": domain,
        "fqdn": fqdn,
        "edge_target": edge_target,
        "labels": list(cfg.labels),
        "priority": int(cfg.priority),
        "targets": results,
        "created_count": created_count,
        "existing_count": existing_count,
        "failed_targets": failed_targets,
        "new_repo_bead_created": new_repo_bead_created,
    }
