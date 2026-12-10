"""Antigravity skill discovery, configuration, and observation-route probes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_SKILLS_CONFIG_PATH = (
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "factory" / "skills.json"
)

DEFAULT_SKILLS_THRESHOLDS: dict[str, Any] = {
    "min_sample_size": 3,
    "min_pass_delta_pp": 5.0,
    "max_token_overhead_pct": 25.0,
    "max_latency_overhead_pct": 25.0,
    "quality_floor_pass_rate": 0.8,
}

_WORKSPACE_SKILL_SUBDIRS: tuple[str, ...] = (
    ".agents/skills",
    ".agent/skills",
    "_agents/skills",
    "_agent/skills",
)

_IGNORED_DIGEST_NAMES = frozenset({".DS_Store", "__pycache__", ".git"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def load_skills_config(config_path: Path | str | None = None) -> dict[str, Any]:
    """Load skills.json merged with conservative defaults."""
    path = Path(config_path) if config_path is not None else DEFAULT_SKILLS_CONFIG_PATH
    cfg: dict[str, Any] = {
        "schema_version": 1,
        "enabled": False,
        "retention_days": 30,
        "thresholds": dict(DEFAULT_SKILLS_THRESHOLDS),
    }
    if not path.is_file():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    if isinstance(raw.get("schema_version"), int):
        cfg["schema_version"] = raw["schema_version"]
    if isinstance(raw.get("enabled"), bool):
        cfg["enabled"] = raw["enabled"]
    if isinstance(raw.get("retention_days"), int) and raw["retention_days"] > 0:
        cfg["retention_days"] = raw["retention_days"]
    raw_thresholds = raw.get("thresholds")
    if isinstance(raw_thresholds, dict):
        for key, default_val in DEFAULT_SKILLS_THRESHOLDS.items():
            val = raw_thresholds.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                cfg["thresholds"][key] = type(default_val)(val)
    return cfg


def is_skill_telemetry_enabled(
    config_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when passive live skill telemetry is explicitly enabled."""
    environ = env if env is not None else os.environ
    override = str(environ.get("FACTORY_SKILL_TELEMETRY", "")).strip().lower()
    if override in _TRUTHY:
        return True
    if override in _FALSY:
        return False
    return bool(load_skills_config(config_path).get("enabled", False))


def _unquote_yaml_scalar(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and ((text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")):
        return text[1:-1]
    return text


def _parse_simple_yaml_mapping(text: str) -> dict[str, Any]:
    """Parse flat or lightly-nested YAML key/value pairs without third-party libs."""
    result: dict[str, Any] = {}
    lines = text.splitlines()
    idx = 0
    current_section: str | None = None
    while idx < len(lines):
        raw_line = lines[idx]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            current_section = None
        if ":" not in stripped:
            idx += 1
            continue
        key, _, rest = stripped.partition(":")
        key = key.strip()
        val_raw = rest.strip()
        if val_raw in ("|", ">", "|-", ">-"):
            block_lines: list[str] = []
            idx += 1
            while idx < len(lines):
                nxt = lines[idx]
                if nxt.strip() == "":
                    block_lines.append("")
                    idx += 1
                    continue
                nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                if nxt_indent <= indent:
                    break
                block_lines.append(nxt.strip())
                idx += 1
            joiner = "\n" if val_raw.startswith("|") else " "
            val_text = joiner.join(block_lines).strip()
            if current_section and indent > 0 and isinstance(result.get(current_section), dict):
                result[current_section][key] = val_text
            else:
                result[key] = val_text
            continue
        if val_raw == "":
            if indent == 0:
                result[key] = {}
                current_section = key
            idx += 1
            continue
        parsed_val: Any
        low = val_raw.lower()
        if low == "true":
            parsed_val = True
        elif low == "false":
            parsed_val = False
        else:
            parsed_val = _unquote_yaml_scalar(val_raw)
            if not val_raw.startswith(('"', "'")):
                nxt_parts: list[str] = []
                look = idx + 1
                while look < len(lines):
                    nxt = lines[look]
                    nxt_strip = nxt.strip()
                    if not nxt_strip or nxt_strip.startswith("#"):
                        break
                    nxt_indent = len(nxt) - len(nxt.lstrip(" "))
                    if nxt_indent <= indent or re.match(r"^[A-Za-z0-9_.-]+\s*:", nxt_strip):
                        break
                    nxt_parts.append(nxt_strip)
                    look += 1
                if nxt_parts:
                    parsed_val = f"{parsed_val} {' '.join(nxt_parts)}".strip()
                    idx = look - 1
        if current_section and indent > 0 and isinstance(result.get(current_section), dict):
            result[current_section][key] = parsed_val
        else:
            result[key] = parsed_val
        idx += 1
    return result


def parse_skill_frontmatter(skill_md_text: str) -> tuple[dict[str, Any], str]:
    """Extract YAML frontmatter mapping and markdown body from SKILL.md text."""
    lines = skill_md_text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, skill_md_text
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, skill_md_text
    fm_text = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return _parse_simple_yaml_mapping(fm_text), body


def _parse_openai_yaml(skill_dir: Path) -> dict[str, Any]:
    yaml_path = skill_dir / "agents" / "openai.yaml"
    if not yaml_path.is_file():
        return {}
    try:
        return _parse_simple_yaml_mapping(yaml_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {}


def _determine_invocation_eligibility(frontmatter: Mapping[str, Any], openai_meta: Mapping[str, Any]) -> str:
    if frontmatter.get("disable-model-invocation") is True:
        return "explicit_only"
    if frontmatter.get("user-invocable") is False and frontmatter.get("disable-model-invocation") is True:
        return "explicit_only"
    policy_val = str(frontmatter.get("invocation_policy", "")).strip().lower()
    if policy_val in {"explicit", "explicit_only", "manual"}:
        return "explicit_only"
    policy_section = openai_meta.get("policy")
    if isinstance(policy_section, Mapping):
        if policy_section.get("allow_implicit_invocation") is False:
            return "explicit_only"
    if openai_meta.get("allow_implicit_invocation") is False:
        return "explicit_only"
    return "automatic"


def compute_skill_revision(skill_dir: Path) -> str:
    """Compute a deterministic 16-char SHA-256 digest over SKILL.md and skill assets."""
    real_root = Path(os.path.realpath(skill_dir))
    hasher = hashlib.sha256()
    files: list[tuple[str, Path]] = []
    if real_root.is_dir():
        for root, dirnames, filenames in os.walk(real_root):
            dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIGEST_NAMES)
            for fname in sorted(filenames):
                if fname in _IGNORED_DIGEST_NAMES or fname.endswith(".pyc"):
                    continue
                full = Path(root) / fname
                if full.is_file():
                    rel = full.relative_to(real_root).as_posix()
                    files.append((rel, full))
    files.sort(key=lambda item: item[0])
    for rel, full in files:
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        try:
            hasher.update(full.read_bytes())
        except OSError:
            hasher.update(b"<unreadable>")
        hasher.update(b"\0")
    return hasher.hexdigest()[:16]


def _find_repo_boundary(start: Path) -> Path:
    cur = start.resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return cur


def _load_skill_entry(skill_md: Path, *, tier: str, source_root: Path) -> dict[str, Any] | None:
    if not skill_md.is_file():
        return None
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    frontmatter, body = parse_skill_frontmatter(text)
    skill_dir = skill_md.parent
    openai_meta = _parse_openai_yaml(skill_dir)
    raw_name = str(frontmatter.get("name") or skill_dir.name).strip()
    description = str(frontmatter.get("description") or "").strip()
    real_md = os.path.realpath(skill_md)
    real_dir = os.path.realpath(skill_dir)
    revision = compute_skill_revision(Path(real_dir))
    eligibility = _determine_invocation_eligibility(frontmatter, openai_meta)
    return {
        "skill_id": raw_name,
        "name": raw_name,
        "description": description,
        "tier": tier,
        "invocation_eligibility": eligibility,
        "skill_revision": revision,
        "skill_md_path": str(skill_md),
        "realpath": real_md,
        "skill_dir_realpath": real_dir,
        "source_root": str(source_root),
        "body_bytes": len(body.encode("utf-8")),
        "frontmatter": dict(frontmatter),
        "has_openai_yaml": bool(openai_meta),
    }


def _iter_skills_json_dirs(skills_json: Path) -> list[Path]:
    if not skills_json.is_file():
        return []
    try:
        raw = json.loads(skills_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries: list[Any] = []
    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        for key in ("skills", "paths", "directories"):
            if isinstance(raw.get(key), list):
                entries.extend(raw[key])
    out: list[Path] = []
    base = skills_json.parent.parent
    for item in entries:
        raw_path = item.get("path") if isinstance(item, dict) else item
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        p = Path(raw_path.strip())
        if not p.is_absolute():
            p = base / p
        if p.is_file() and p.name == "SKILL.md":
            out.append(p)
        elif p.is_dir():
            if (p / "SKILL.md").is_file():
                out.append(p / "SKILL.md")
            else:
                for child in sorted(p.iterdir()):
                    if child.is_dir() and (child / "SKILL.md").is_file():
                        out.append(child / "SKILL.md")
    return out


def discover_agy_skills(
    cwd: Path | str,
    *,
    home_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
    include_builtin: bool = True,
) -> dict[str, Any]:
    """Discover AGY skills in exact Antigravity precedence order.

    Same-name builtin directories are grouped as variants of the one builtin
    skill (sorted winner plus a variants list) instead of reported collisions.
    """
    cwd_path = Path(cwd).resolve()
    home = Path(home_dir).resolve() if home_dir is not None else Path.home().resolve()
    boundary = Path(repo_root).resolve() if repo_root is not None else _find_repo_boundary(cwd_path)

    walk_dirs: list[Path] = []
    cur = cwd_path
    while True:
        walk_dirs.append(cur)
        if cur == boundary or cur.parent == cur:
            break
        cur = cur.parent

    candidates: list[tuple[str, Path, Path]] = []
    for directory in walk_dirs:
        for rel_sub in _WORKSPACE_SKILL_SUBDIRS:
            root = directory / rel_sub
            if root.is_dir():
                for child in sorted(root.iterdir()):
                    if child.is_dir() and (child / "SKILL.md").is_file():
                        candidates.append(("workspace", root, child / "SKILL.md"))
        for skill_md in _iter_skills_json_dirs(directory / ".agents" / "skills.json"):
            candidates.append(("workspace", directory / ".agents", skill_md))

    global_agents = home / ".agents" / "skills"
    if global_agents.is_dir():
        for child in sorted(global_agents.iterdir()):
            if child.is_dir() and (child / "SKILL.md").is_file():
                candidates.append(("global", global_agents, child / "SKILL.md"))

    gemini_skills = home / ".gemini" / "config" / "skills"
    if gemini_skills.is_dir():
        for child in sorted(gemini_skills.iterdir()):
            if child.is_dir() and (child / "SKILL.md").is_file():
                candidates.append(("global", gemini_skills, child / "SKILL.md"))

    gemini_plugins = home / ".gemini" / "config" / "plugins"
    if gemini_plugins.is_dir():
        for plugin_dir in sorted(gemini_plugins.iterdir()):
            skills_root = plugin_dir / "skills"
            if skills_root.is_dir():
                for child in sorted(skills_root.iterdir()):
                    if child.is_dir() and (child / "SKILL.md").is_file():
                        candidates.append(("plugin", skills_root, child / "SKILL.md"))

    if include_builtin:
        builtin_root = home / ".gemini" / "antigravity-cli" / "builtin" / "skills"
        if builtin_root.is_dir():
            for child in sorted(builtin_root.iterdir()):
                if child.is_dir() and (child / "SKILL.md").is_file():
                    candidates.append(("builtin", builtin_root, child / "SKILL.md"))

    active_by_id: dict[str, dict[str, Any]] = {}
    by_realpath: dict[str, dict[str, Any]] = {}
    seen_shadow_realpaths: set[str] = set()
    active_skills: list[dict[str, Any]] = []
    shadowed_skills: list[dict[str, Any]] = []
    collisions: list[dict[str, Any]] = []

    for tier, source_root, skill_md in candidates:
        entry = _load_skill_entry(skill_md, tier=tier, source_root=source_root)
        if entry is None:
            continue
        realpath = entry["realpath"]
        skill_id = entry["skill_id"]
        if realpath in by_realpath:
            existing_same = by_realpath[realpath]
            aliases = existing_same.setdefault("symlink_aliases", [])
            if str(skill_md) not in aliases and str(skill_md) != existing_same["skill_md_path"]:
                aliases.append(str(skill_md))
            continue
        if realpath in seen_shadow_realpaths:
            continue
        if skill_id in active_by_id:
            seen_shadow_realpaths.add(realpath)
            winner = active_by_id[skill_id]
            shadow_record = dict(entry)
            shadow_record["shadowed_by"] = {
                "skill_id": winner["skill_id"],
                "tier": winner["tier"],
                "realpath": winner["realpath"],
                "skill_revision": winner["skill_revision"],
            }
            if winner["tier"] == "builtin" and entry["tier"] == "builtin":
                shadow_record["variant_of"] = skill_id
                winner["variants"].append(
                    {
                        "variant_id": Path(entry["skill_dir_realpath"]).name,
                        "skill_id": skill_id,
                        "tier": entry["tier"],
                        "skill_md_path": entry["skill_md_path"],
                        "realpath": entry["realpath"],
                        "skill_revision": entry["skill_revision"],
                    }
                )
                shadowed_skills.append(shadow_record)
                continue
            shadowed_skills.append(shadow_record)
            collisions.append(
                {
                    "skill_id": skill_id,
                    "winner_tier": winner["tier"],
                    "winner_realpath": winner["realpath"],
                    "winner_revision": winner["skill_revision"],
                    "shadowed_tier": entry["tier"],
                    "shadowed_realpath": entry["realpath"],
                    "shadowed_revision": entry["skill_revision"],
                }
            )
            continue
        entry["symlink_aliases"] = []
        entry["variants"] = []
        active_by_id[skill_id] = entry
        by_realpath[realpath] = entry
        active_skills.append(entry)

    return {
        "schema_version": 1,
        "cwd": str(cwd_path),
        "repo_root": str(boundary),
        "catalog_size": len(active_skills),
        "active_skills": active_skills,
        "shadowed_skills": shadowed_skills,
        "collisions": collisions,
        "by_realpath": by_realpath,
        "by_skill_id": active_by_id,
    }


def probe_skill_visibility(
    *,
    runner: Callable[[Path, Path, Sequence[dict[str, str]]], str | None] | None = None,
    crowded_count: int = 32,
) -> dict[str, Any]:
    """Probe installed vs visible skills using an isolated synthetic workspace."""
    with tempfile.TemporaryDirectory(prefix="agy-skill-vis-") as tmp:
        root = Path(tmp)
        home_dir = root / "home"
        ws_dir = root / "workspace"
        skills_dir = ws_dir / ".agents" / "skills"
        skills_dir.mkdir(parents=True, exist_ok=True)
        (ws_dir / ".git").mkdir(exist_ok=True)

        probes: list[dict[str, str]] = [
            {
                "skill_id": "vis-probe-start",
                "start_marker": "START_TRIG_9F1A",
                "end_marker": "END_TRIG_9F1A",
                "description": "START_TRIG_9F1A synthetic visibility probe at description start. "
                + ("filler " * 18)
                + "END_TRIG_9F1A",
            },
            {
                "skill_id": "vis-probe-end",
                "start_marker": "START_TRIG_7C2B",
                "end_marker": "END_TRIG_7C2B",
                "description": ("filler " * 28) + "START_TRIG_7C2B END_TRIG_7C2B",
            },
        ]
        for idx in range(max(0, crowded_count)):
            probes.append(
                {
                    "skill_id": f"vis-crowd-{idx:02d}",
                    "start_marker": f"CROWD_START_{idx:02d}",
                    "end_marker": f"CROWD_END_{idx:02d}",
                    "description": f"CROWD_START_{idx:02d} crowded catalog filler {idx} CROWD_END_{idx:02d}",
                }
            )
        for item in probes:
            sdir = skills_dir / item["skill_id"]
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "SKILL.md").write_text(
                f"---\nname: {item['skill_id']}\ndescription: {item['description']}\n---\n\n# {item['skill_id']}\n",
                encoding="utf-8",
            )

        inventory = discover_agy_skills(ws_dir, home_dir=home_dir, repo_root=ws_dir, include_builtin=False)
        catalog_size = inventory["catalog_size"]

        if runner is None:
            return {
                "schema_version": 1,
                "visibility_status": "unknown",
                "reason": "prompt_boundary_not_directly_observable",
                "catalog_size": catalog_size,
                "full_count": None,
                "partial_count": None,
                "missing_count": None,
            }

        observed_text = runner(home_dir, ws_dir, probes)
        if not isinstance(observed_text, str) or not observed_text.strip():
            return {
                "schema_version": 1,
                "visibility_status": "unknown",
                "reason": "empty_or_unavailable_prompt_snapshot",
                "catalog_size": catalog_size,
                "full_count": None,
                "partial_count": None,
                "missing_count": None,
            }

        full_count = 0
        partial_count = 0
        missing_count = 0
        for item in probes:
            has_start = item["start_marker"] in observed_text
            has_end = item["end_marker"] in observed_text
            if has_start and has_end:
                full_count += 1
            elif has_start or has_end:
                partial_count += 1
            else:
                missing_count += 1

        return {
            "schema_version": 1,
            "visibility_status": "observed",
            "reason": "synthetic_markers_checked",
            "catalog_size": catalog_size,
            "full_count": full_count,
            "partial_count": partial_count,
            "missing_count": missing_count,
        }


def probe_agy_observation_routes(
    *,
    route_probes: Mapping[str, Callable[[], str]] | None = None,
) -> dict[str, Any]:
    """Document and optionally probe AGY skill observation routes."""
    default_routes: dict[str, dict[str, str]] = {
        "direct_read_file": {
            "status": "observed",
            "signal": "PLANNER_RESPONSE.tool_calls[read_file] paired with GENERIC status=DONE",
        },
        "shell_run_command": {
            "status": "not_loaded",
            "signal": "run_command shell reads are never promoted to confirmed loaded",
        },
        "headless_stream_json": {
            "status": "observed",
            "signal": "agy --print --output-format stream-json tool_call + result events",
        },
        "linked_subagent": {
            "status": "observed",
            "signal": "invoke_subagent GENERIC result containing conversationId",
        },
        "unlinked_subagent": {
            "status": "unobserved",
            "signal": "missing conversationId in invoke_subagent result",
        },
        "remote_agent": {
            "status": "unobserved",
            "signal": "opaque remote execution without local transcript linkage",
        },
    }
    routes: dict[str, dict[str, str]] = {}
    for route_name, meta in default_routes.items():
        entry = dict(meta)
        if route_probes and route_name in route_probes:
            try:
                probed_status = str(route_probes[route_name]()).strip().lower()
                if probed_status in {"observed", "unobserved", "not_loaded", "blocked"}:
                    entry["status"] = probed_status
            except Exception:
                entry["status"] = "unobserved"
        routes[route_name] = entry
    return {
        "schema_version": 1,
        "routes": routes,
    }
