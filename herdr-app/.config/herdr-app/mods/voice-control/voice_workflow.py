"""Multi-stage Herdr-App computer-use workflow engine powered by DeepSeek Flash and TypeSafe Jev."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import voice_router

DEFAULT_MAX_STEPS = 8
MIN_MAX_STEPS = 2
MAX_MAX_STEPS = 15
DEFAULT_STEP_TIMEOUT_SEC = 30.0
WORKFLOW_CONFIRM_TTL_SEC = 60.0
MAX_OBSERVATION_CHARS = 3600

OPENCODE_GO_CHAT_URL = "https://opencode.ai/zen/go/v1/chat/completions"
KIMI_CODING_CHAT_URL = "https://api.kimi.com/coding/v1/chat/completions"
DEEPSEEK_CHAT_URL = "https://api.deepseek.com/v1/chat/completions"

FLASH_PROVIDER_SPECS: tuple[dict[str, str], ...] = (
    {
        "name": "opencode-go",
        "model": "deepseek-v4.1-flash",
        "api_key_env": "OPENCODE_GO_API_KEY",
        "base_url_env": "OPENCODE_GO_BASE_URL",
        "default_url": OPENCODE_GO_CHAT_URL,
        "reasoning_effort": "none",
    },
    {
        "name": "kimi-coding",
        "model": "kimi-for-coding",
        "api_key_env": "KIMI_API_KEY",
        "base_url_env": "KIMI_BASE_URL",
        "default_url": KIMI_CODING_CHAT_URL,
        "reasoning_effort": "",
    },
    {
        "name": "deepseek",
        "model": "deepseek-flash",
        "api_key_env": "DEEPSEEK_API_KEY",
        "base_url_env": "DEEPSEEK_BASE_URL",
        "default_url": DEEPSEEK_CHAT_URL,
        "reasoning_effort": "",
    },
)

ALLOWED_WORKFLOW_ACTIONS: frozenset[str] = frozenset(
    {
        "observe.herdr",
        "observe.terminal",
        "observe.factory",
        "observe.decisions",
        "observe.releases",
        "observe.repo",
        "herdr.do",
        "terminal.send",
        "terminal.interrupt",
        "factory.spawn",
        "factory.up",
        "factory.decide",
        "factory.release",
        "factory.proactive",
        "factory.fleet_sync",
        "ask_user",
        "done",
        "fail",
    }
)

OBSERVE_ACTIONS: frozenset[str] = frozenset(
    {
        "observe.herdr",
        "observe.terminal",
        "observe.factory",
        "observe.decisions",
        "observe.releases",
        "observe.repo",
    }
)

CONTROL_ACTIONS: frozenset[str] = frozenset({"ask_user", "done", "fail"})

ALLOWED_SPAWN_MODES: frozenset[str] = frozenset({"auto", "local-only", "commit-only", "pr", "deliver"})
ALLOWED_SPAWN_LANES: frozenset[str] = frozenset({"auto", "2", "3"})
ALLOWED_RELEASE_SUBCOMMANDS: frozenset[str] = frozenset({"deploy", "fix", "recheck", "skip", "tick", "up"})
ALLOWED_RELEASE_TARGETS: frozenset[str] = frozenset({"auto", "app", "kube"})
ALLOWED_PROACTIVE_SUBCOMMANDS: frozenset[str] = frozenset({"up", "tick", "pause", "resume", "status"})
ALLOWED_DECIDE_AGENTS: frozenset[str] = frozenset({"ceo", "proactive"})

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_SAFE_MACHINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SAFE_OPTION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SAFE_TERMINAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_SAFE_REMOTE_PATH_RE = re.compile(r"^[~A-Za-z0-9/][A-Za-z0-9._/~-]*$")

_ALLOWED_TERMINAL_OPEN_SUBCMDS: dict[str, tuple[tuple[str, ...], ...]] = {
    "lazygit": ((),),
    "k9s": ((),),
    "factory-ctl": (
        (),
        ("watch",),
        ("beads-watch",),
        ("decide", "--watch"),
        ("deployments", "--watch"),
    ),
}


def _truncate(text: str, limit: int = MAX_OBSERVATION_CHARS) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 16)].rstrip() + "\n...[truncated]"


def _normalize_chat_url(base_or_full: str, default_url: str) -> str:
    raw = str(base_or_full or "").strip().rstrip("/")
    if not raw:
        return default_url
    if raw.endswith("/chat/completions"):
        return raw
    if raw == "https://api.deepseek.com":
        return f"{raw}/v1/chat/completions"
    return f"{raw}/chat/completions"


def _resolve_provider_url(spec: dict[str, str]) -> str:
    env_val = voice_router._resolve_env_keys((spec["base_url_env"],))
    return _normalize_chat_url(env_val or "", spec["default_url"])


def has_flash_provider_key() -> bool:
    for spec in FLASH_PROVIDER_SPECS:
        if voice_router._resolve_env_keys((spec["api_key_env"],)):
            return True
    return False


def _is_http_400(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 400:
        return True
    msg = str(exc)
    return "HTTP 400" in msg or " 400:" in msg


def _extract_json_dict(raw_content: Any) -> dict[str, Any]:
    if isinstance(raw_content, dict):
        return raw_content
    text = str(raw_content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    text = text.strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("Flash workflow response did not contain a JSON object")


def _discover_known_repos(
    context: Optional[dict[str, Any]] = None,
    factory_snapshot: Optional[dict[str, Any]] = None,
) -> dict[str, str]:
    """Return mapping of normalized repo aliases -> absolute local repo paths."""
    repos: dict[str, str] = {}

    def _register(path_like: Any, alias_override: Optional[str] = None) -> None:
        raw = str(path_like or "").strip()
        if not raw:
            return
        try:
            p = Path(raw).expanduser()
        except Exception:
            return
        if not p.is_dir():
            return
        cur = p
        git_root: Optional[Path] = None
        for _ in range(5):
            if (cur / ".git").exists():
                git_root = cur
                break
            if cur.parent == cur:
                break
            cur = cur.parent
        if git_root is None:
            return
        resolved = str(git_root.resolve())
        name_key = voice_router._normalize_match_key(git_root.name)
        if name_key and name_key not in repos:
            repos[name_key] = resolved
        if alias_override:
            ov_key = voice_router._normalize_match_key(alias_override)
            if ov_key and ov_key not in repos:
                repos[ov_key] = resolved

    if isinstance(factory_snapshot, dict):
        auto_repos = factory_snapshot.get("autospawn_repos")
        if isinstance(auto_repos, list):
            for entry in auto_repos:
                if isinstance(entry, dict):
                    _register(entry.get("path") or entry.get("repo"), entry.get("name"))
                elif isinstance(entry, str):
                    _register(entry)
        lanes = factory_snapshot.get("lanes")
        if isinstance(lanes, list):
            for lane in lanes:
                if isinstance(lane, dict):
                    _register(lane.get("repo_root") or lane.get("repo"))

    if isinstance(context, dict):
        for sp in context.get("spaces") or []:
            if isinstance(sp, dict):
                _register(sp.get("folder"), sp.get("name"))
        for ag in context.get("agents") or []:
            if isinstance(ag, dict):
                _register(ag.get("cwd"))

    deploy_targets_path = Path("~/.config/factory/deploy-targets.json").expanduser()
    if deploy_targets_path.is_file():
        try:
            dt = json.loads(deploy_targets_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(dt, dict):
                targets = dt.get("repos") if isinstance(dt.get("repos"), dict) else dt
                if isinstance(targets, dict):
                    for k, v in targets.items():
                        if isinstance(v, dict):
                            _register(v.get("repo") or v.get("path"), str(k))
        except (OSError, json.JSONDecodeError):
            pass

    proactive_cfg = Path("~/.config/factory/proactive.json").expanduser()
    if proactive_cfg.is_file():
        try:
            pc = json.loads(proactive_cfg.read_text(encoding="utf-8", errors="replace"))
            if isinstance(pc, dict):
                for entry in pc.get("repos") or []:
                    if isinstance(entry, dict):
                        _register(entry.get("path") or entry.get("repo"), entry.get("name"))
                    elif isinstance(entry, str):
                        _register(entry)
        except (OSError, json.JSONDecodeError):
            pass

    home = Path.home()
    for base in (home, home / "projects", home / "code", home / "work", home / "src"):
        if not base.is_dir():
            continue
        try:
            for child in base.iterdir():
                if child.name.startswith(".") or not child.is_dir():
                    continue
                if (child / ".git").exists():
                    _register(child)
        except OSError:
            continue

    return repos


def resolve_repo_path(
    repo_hint: str,
    context: Optional[dict[str, Any]] = None,
    factory_snapshot: Optional[dict[str, Any]] = None,
    *,
    allow_remote_string: bool = False,
) -> Optional[str]:
    """Resolve a repo name/path hint to a verified local git repo root (or safe remote path)."""
    hint = str(repo_hint or "").strip()
    if not hint:
        return None
    if "\x00" in hint or "\n" in hint or "\r" in hint or hint.startswith("-"):
        return None

    known = _discover_known_repos(context=context, factory_snapshot=factory_snapshot)
    direct = Path(hint).expanduser()
    if direct.is_dir():
        cur = direct
        for _ in range(5):
            if (cur / ".git").exists():
                resolved_direct = str(cur.resolve())
                home_str = str(Path.home().resolve())
                if resolved_direct in known.values() or resolved_direct.startswith(home_str + os.sep) or resolved_direct == home_str:
                    return resolved_direct
                return None
            if cur.parent == cur:
                break
            cur = cur.parent

    q = voice_router._normalize_match_key(hint)
    if q in known:
        return known[q]
    for alias, path in known.items():
        if q and (q in alias or alias in q):
            return path
    if allow_remote_string and _SAFE_REMOTE_PATH_RE.match(hint) and ".." not in hint.split("/"):
        return hint
    return None


def _summarize_factory_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    """Produce a compact, token-budgeted summary of factory-ctl hq-snapshot."""
    if not isinstance(raw, dict):
        return {}
    lanes_out: list[dict[str, Any]] = []
    for lane in (raw.get("lanes") or [])[:12]:
        if not isinstance(lane, dict):
            continue
        lanes_out.append(
            {
                "id": lane.get("lane_id") or lane.get("id") or "",
                "issue": lane.get("issue_id") or "",
                "repo": Path(str(lane.get("repo_root") or lane.get("repo") or "")).name,
                "state": lane.get("state") or lane.get("status") or "",
                "title": str(lane.get("title") or "")[:90],
                "machine": lane.get("machine") or "",
            }
        )

    decisions_out: list[dict[str, Any]] = []
    for dec in (raw.get("decisions") or [])[:10]:
        if not isinstance(dec, dict):
            continue
        decisions_out.append(
            {
                "id": dec.get("id") or dec.get("alert_id") or "",
                "lane": dec.get("lane_id") or "",
                "title": str(dec.get("title") or dec.get("summary") or "")[:100],
                "options": dec.get("options") or [],
            }
        )

    releases_out: list[dict[str, Any]] = []
    for rel in (raw.get("releases") or raw.get("deployments") or [])[:10]:
        if not isinstance(rel, dict):
            continue
        releases_out.append(
            {
                "id": rel.get("id") or rel.get("release_id") or "",
                "repo": rel.get("repo") or rel.get("repo_name") or "",
                "state": rel.get("state") or rel.get("status") or "",
                "sha": str(rel.get("sha") or rel.get("commit_sha") or "")[:10],
                "error": str(rel.get("error") or rel.get("last_error") or "")[:100],
            }
        )

    beads_out: list[dict[str, Any]] = []
    for b in (raw.get("beads") or [])[:12]:
        if not isinstance(b, dict):
            continue
        beads_out.append(
            {
                "id": b.get("id") or "",
                "repo": b.get("repo_name") or Path(str(b.get("repo") or "")).name,
                "status": b.get("status") or "",
                "priority": b.get("priority"),
                "title": str(b.get("title") or "")[:90],
            }
        )

    repos_out: list[str] = []
    for r in (raw.get("autospawn_repos") or [])[:20]:
        if isinstance(r, dict):
            p = str(r.get("path") or r.get("repo") or "").strip()
            if p:
                repos_out.append(p)
        elif isinstance(r, str) and r.strip():
            repos_out.append(r.strip())

    fleet_machines: list[str] = []
    fleet = raw.get("fleet")
    if isinstance(fleet, dict):
        for m in (fleet.get("machines") or fleet.get("nodes") or [])[:10]:
            if isinstance(m, dict) and m.get("name"):
                fleet_machines.append(str(m["name"]))
            elif isinstance(m, str):
                fleet_machines.append(m)

    return {
        "kpis": raw.get("kpis") if isinstance(raw.get("kpis"), dict) else {},
        "lanes": lanes_out,
        "decisions": decisions_out,
        "releases": releases_out,
        "beads": beads_out,
        "autospawn_repos": repos_out,
        "fleet_machines": fleet_machines,
        "proactive": raw.get("proactive") if isinstance(raw.get("proactive"), dict) else {},
    }


def validate_workflow_action(
    raw_step: dict[str, Any],
    context: Optional[dict[str, Any]] = None,
    *,
    target_info: Optional[dict[str, str]] = None,
    factory_snapshot: Optional[dict[str, Any]] = None,
) -> tuple[bool, Optional[dict[str, Any]], str]:
    """Strictly validate a Flash-proposed workflow action against allowlists."""
    if not isinstance(raw_step, dict):
        return False, None, "Step must be a JSON object"
    action = str(raw_step.get("action") or "").strip()
    if action not in ALLOWED_WORKFLOW_ACTIONS:
        return False, None, f"Unsupported or blocked action: {action!r}"
    args = raw_step.get("args") if isinstance(raw_step.get("args"), dict) else {}
    reason = str(raw_step.get("reason") or "").strip()
    ctx = context if isinstance(context, dict) else {}
    default_term = str((target_info or {}).get("terminal") or "").strip()

    if action == "observe.herdr":
        return True, {"action": action, "args": {}, "reason": reason or "Inspect Herdr UI"}, ""

    if action == "observe.terminal":
        term = str(args.get("terminal") or default_term).strip()
        if not term or not _SAFE_TERMINAL_RE.match(term):
            return False, None, "observe.terminal requires a valid terminal address"
        try:
            lines = int(args.get("lines", 80))
        except (TypeError, ValueError):
            lines = 80
        lines = max(1, min(200, lines))
        return True, {"action": action, "args": {"terminal": term, "lines": lines}, "reason": reason or f"Read terminal {term}"}, ""

    if action == "observe.factory":
        clean = {
            "include_beads": bool(args.get("include_beads", False)),
            "local": bool(args.get("local", False)),
        }
        return True, {"action": action, "args": clean, "reason": reason or "Inspect Factory HQ snapshot"}, ""

    if action == "observe.decisions":
        clean = {"local": bool(args.get("local", False))}
        return True, {"action": action, "args": clean, "reason": reason or "Inspect pending Factory decisions"}, ""

    if action == "observe.releases":
        clean = {
            "active_only": bool(args.get("active_only", True)),
            "local": bool(args.get("local", False)),
        }
        return True, {"action": action, "args": clean, "reason": reason or "Inspect tracked releases"}, ""

    if action == "observe.repo":
        repo_hint = str(args.get("repo") or "").strip()
        if not repo_hint:
            return False, None, "observe.repo requires a repo name or path"
        resolved = resolve_repo_path(repo_hint, ctx, factory_snapshot)
        if not resolved:
            return False, None, f"Could not resolve local git repo for {repo_hint!r}"
        clean = {"repo": resolved, "include_beads": bool(args.get("include_beads", True))}
        return True, {"action": action, "args": clean, "reason": reason or f"Inspect repo {Path(resolved).name}"}, ""

    if action == "herdr.do":
        cmd = str(args.get("command") or "").strip()
        cmd_args = dict(args.get("args") or {}) if isinstance(args.get("args"), dict) else {}
        if cmd == "space.select" and "name" in cmd_args and "id" not in cmd_args and "index" not in cmd_args:
            sp = voice_router._match_space(str(cmd_args["name"]), ctx)
            if sp is not None:
                cmd_args = {"id": sp["id"]} if sp.get("id") else {"index": sp.get("index", 1)}
        elif cmd == "tab.select" and "name" in cmd_args and "id" not in cmd_args and "index" not in cmd_args:
            tb = voice_router._match_tab(str(cmd_args["name"]), ctx)
            if tb is not None:
                cmd_args = {"id": tb["id"]} if tb.get("id") else {"index": tb.get("index", 1)}
        elif cmd == "mod.open" and "name" in cmd_args:
            resolved_mod = voice_router._resolve_mod_name(str(cmd_args["name"]), ctx)
            if resolved_mod:
                cmd_args["name"] = resolved_mod
        validated = voice_router._validate_command_and_args(cmd, cmd_args)
        if validated is None:
            return False, None, f"Invalid herdr.do command or args: {cmd!r}"
        clean_cmd, clean_args = validated
        if clean_cmd == "terminal.open":
            argv = clean_args.get("argv") if isinstance(clean_args.get("argv"), list) else []
            if not argv:
                return False, None, "terminal.open requires argv"
            base_tool = Path(str(argv[0])).name
            rest = tuple(str(a) for a in argv[1:])
            allowed_rests = _ALLOWED_TERMINAL_OPEN_SUBCMDS.get(base_tool, ())
            if rest not in allowed_rests:
                return False, None, f"Blocked terminal.open arguments for {base_tool}: {list(rest)!r}"
        return True, {"action": action, "args": {"command": clean_cmd, "args": clean_args}, "reason": reason or clean_cmd}, ""

    if action == "terminal.send":
        term = str(args.get("terminal") or default_term).strip()
        text = str(args.get("text") or "").strip()
        if not term or not _SAFE_TERMINAL_RE.match(term):
            return False, None, "terminal.send requires a valid target terminal"
        if not text:
            return False, None, "terminal.send requires non-empty text"
        return True, {"action": action, "args": {"terminal": term, "text": text}, "reason": reason or f"Send message to {term}"}, ""

    if action == "terminal.interrupt":
        term = str(args.get("terminal") or default_term).strip()
        if term and not _SAFE_TERMINAL_RE.match(term):
            return False, None, f"Invalid terminal address: {term!r}"
        clean = {"terminal": term} if term else {}
        return True, {"action": action, "args": clean, "reason": reason or f"Interrupt {term or 'focused agent'}"}, ""

    if action == "factory.spawn":
        on_machine = str(args.get("on") or "").strip()
        if on_machine and not _SAFE_MACHINE_RE.match(on_machine):
            return False, None, f"Invalid target machine: {on_machine!r}"
        repo_hint = str(args.get("repo") or "").strip()
        if not repo_hint:
            return False, None, "factory.spawn requires a target repo"
        resolved_repo = resolve_repo_path(
            repo_hint,
            ctx,
            factory_snapshot,
            allow_remote_string=bool(on_machine),
        )
        if not resolved_repo:
            return False, None, f"Unknown or non-git repo for factory.spawn: {repo_hint!r}"
        new_title = str(args.get("new_title") or args.get("new") or args.get("title") or "").strip()
        issue = str(args.get("issue") or "").strip()
        if not new_title and not issue:
            return False, None, "factory.spawn requires either new_title or issue"
        if issue and not _SAFE_TOKEN_RE.match(issue):
            return False, None, f"Invalid bead issue id: {issue!r}"
        clean: dict[str, Any] = {"repo": resolved_repo}
        if new_title:
            clean["new_title"] = new_title[:200]
        else:
            clean["issue"] = issue
        note = str(args.get("note") or "").strip()
        if note:
            clean["note"] = note[:1200]
        if "priority" in args and args["priority"] is not None:
            try:
                prio = int(args["priority"])
                if 0 <= prio <= 4:
                    clean["priority"] = prio
            except (TypeError, ValueError):
                pass
        labels_raw = args.get("labels")
        if isinstance(labels_raw, list):
            clean_labels = [str(lb).strip() for lb in labels_raw if isinstance(lb, str) and _SAFE_TOKEN_RE.match(lb.strip())]
            if clean_labels:
                clean["labels"] = clean_labels[:8]
        mode = str(args.get("mode") or "").strip().lower()
        if mode in ALLOWED_SPAWN_MODES:
            clean["mode"] = mode
        lanes = str(args.get("lanes") or "").strip().lower()
        if lanes in ALLOWED_SPAWN_LANES:
            clean["lanes"] = lanes
        if bool(args.get("no_focus", False)):
            clean["no_focus"] = True
        if on_machine:
            clean["on"] = on_machine
        label = new_title or issue
        return True, {"action": action, "args": clean, "reason": reason or f"Spawn factory in {Path(resolved_repo).name}: {label}"}, ""

    if action == "factory.up":
        on_machine = str(args.get("on") or "").strip()
        if on_machine and not _SAFE_MACHINE_RE.match(on_machine):
            return False, None, f"Invalid target machine: {on_machine!r}"
        clean = {
            "with_proactive": bool(args.get("with_proactive", False)),
            "with_decisions": bool(args.get("with_decisions", False)),
            "with_deployments": bool(args.get("with_deployments", False)),
        }
        if on_machine:
            clean["on"] = on_machine
        return True, {"action": action, "args": clean, "reason": reason or "Ensure Factory HQ is up"}, ""

    if action == "factory.decide":
        target = str(args.get("target") or "").strip()
        if not target or not _SAFE_TOKEN_RE.match(target):
            return False, None, "factory.decide requires a valid alert or lane target id"
        option = str(args.get("option") or "").strip()
        if option and not _SAFE_OPTION_RE.match(option):
            return False, None, f"Invalid decision option: {option!r}"
        note = str(args.get("note") or "").strip()
        if not option and not note:
            return False, None, "factory.decide requires option or note"
        clean = {"target": target}
        if option:
            clean["option"] = option
        if note:
            clean["note"] = note[:600]
        target_agent = str(args.get("target_agent") or "").strip().lower()
        if target_agent in ALLOWED_DECIDE_AGENTS:
            clean["target_agent"] = target_agent
        on_machine = str(args.get("on") or "").strip()
        if on_machine:
            if not _SAFE_MACHINE_RE.match(on_machine):
                return False, None, f"Invalid target machine: {on_machine!r}"
            clean["on"] = on_machine
        return True, {"action": action, "args": clean, "reason": reason or f"Record decision on {target}"}, ""

    if action == "factory.release":
        sub = str(args.get("subcommand") or "").strip().lower()
        if sub not in ALLOWED_RELEASE_SUBCOMMANDS:
            return False, None, f"Unsupported factory.release subcommand: {sub!r}"
        clean = {"subcommand": sub}
        if sub in {"deploy", "fix", "recheck", "skip"}:
            rel = str(args.get("release") or "").strip()
            if not rel or not _SAFE_TOKEN_RE.match(rel):
                return False, None, f"factory.release {sub} requires a valid release id"
            clean["release"] = rel
        if sub == "fix":
            note = str(args.get("note") or "").strip()
            if note:
                clean["note"] = note[:600]
            rel_target = str(args.get("target") or "").strip().lower()
            if rel_target in ALLOWED_RELEASE_TARGETS:
                clean["target"] = rel_target
            if bool(args.get("no_focus", False)):
                clean["no_focus"] = True
        elif sub == "skip":
            skip_reason = str(args.get("reason") or "").strip()
            if skip_reason:
                clean["reason"] = skip_reason[:300]
        return True, {"action": action, "args": clean, "reason": reason or f"factory-ctl release {sub}"}, ""

    if action == "factory.proactive":
        sub = str(args.get("subcommand") or "").strip().lower()
        if sub not in ALLOWED_PROACTIVE_SUBCOMMANDS:
            return False, None, f"Unsupported factory.proactive subcommand: {sub!r}"
        return True, {"action": action, "args": {"subcommand": sub}, "reason": reason or f"factory-ctl proactive {sub}"}, ""

    if action == "factory.fleet_sync":
        return True, {"action": action, "args": {}, "reason": reason or "Sync dotfiles across fleet"}, ""

    if action == "ask_user":
        question = str(args.get("question") or raw_step.get("question") or "").strip()
        if not question:
            return False, None, "ask_user requires a question"
        raw_opts = args.get("options") if isinstance(args.get("options"), list) else []
        options = [str(o).strip()[:80] for o in raw_opts if str(o).strip()][:4]
        return True, {"action": action, "args": {"question": question[:400], "options": options}, "reason": reason or "Clarification needed"}, ""

    if action == "done":
        summary = str(args.get("summary") or raw_step.get("summary") or reason or "Workflow complete").strip()
        tts = str(args.get("tts") or raw_step.get("tts") or summary[:120]).strip()
        return True, {"action": action, "args": {"summary": summary[:600], "tts": tts[:160]}, "reason": reason or summary[:120]}, ""

    if action == "fail":
        fail_reason = str(args.get("reason") or raw_step.get("reason") or "Workflow blocked").strip()
        return True, {"action": action, "args": {"reason": fail_reason[:500]}, "reason": fail_reason[:120]}, ""

    return False, None, f"Unhandled action: {action!r}"


def format_step_summary(step: dict[str, Any]) -> str:
    """Short human-readable summary of a validated workflow step."""
    action = str(step.get("action") or "")
    args = step.get("args") if isinstance(step.get("args"), dict) else {}
    if action == "herdr.do":
        cmd = str(args.get("command") or "")
        sub = args.get("args") or {}
        if sub:
            return f"{cmd} {json.dumps(sub, separators=(',', ':'))}"
        return cmd
    if action == "factory.spawn":
        repo_name = Path(str(args.get("repo") or "")).name or str(args.get("repo") or "")
        what = args.get("new_title") or args.get("issue") or ""
        on = f" on {args['on']}" if args.get("on") else ""
        return f"spawn factory in {repo_name}{on}: {what}".strip()
    if action == "factory.decide":
        opt = f" option {args['option']}" if args.get("option") else ""
        return f"decide {args.get('target', '')}{opt}".strip()
    if action == "factory.release":
        sub = args.get("subcommand", "")
        rel = f" {args['release']}" if args.get("release") else ""
        return f"release {sub}{rel}".strip()
    if action == "factory.proactive":
        return f"proactive {args.get('subcommand', '')}".strip()
    if action == "factory.up":
        return "factory-ctl up"
    if action == "factory.fleet_sync":
        return "fleet sync-dotfiles"
    if action == "terminal.send":
        return f"send to {args.get('terminal', 'agent')}: {str(args.get('text', ''))[:80]}"
    if action == "terminal.interrupt":
        return f"interrupt {args.get('terminal') or 'focused agent'}"
    if action == "observe.terminal":
        return f"read {args.get('terminal', 'terminal')} ({args.get('lines', 80)} lines)"
    if action == "observe.repo":
        return f"inspect repo {Path(str(args.get('repo') or '')).name}"
    if action.startswith("observe."):
        return action.replace(".", " ")
    if action == "ask_user":
        return str(args.get("question") or "Question for operator")
    if action == "done":
        return str(args.get("summary") or "Done")
    if action == "fail":
        return str(args.get("reason") or "Failed")
    return action


def is_always_confirm_step(step: dict[str, Any]) -> bool:
    action = str(step.get("action") or "")
    args = step.get("args") if isinstance(step.get("args"), dict) else {}
    if action == "terminal.interrupt":
        return True
    if action == "herdr.do" and args.get("command") in voice_router.DESTRUCTIVE_HERDR_COMMANDS:
        return True
    if action == "factory.decide":
        return True
    if action == "factory.release" and args.get("subcommand") in {"deploy", "skip"}:
        return True
    return False


def is_auto_safe_step(step: dict[str, Any]) -> bool:
    action = str(step.get("action") or "")
    args = step.get("args") if isinstance(step.get("args"), dict) else {}
    if action in OBSERVE_ACTIONS or action in CONTROL_ACTIONS:
        return True
    if action == "herdr.do" and args.get("command") not in voice_router.DESTRUCTIVE_HERDR_COMMANDS:
        return True
    if action == "factory.up":
        return True
    if action == "factory.proactive" and args.get("subcommand") in {"status", "up", "tick", "resume"}:
        return True
    if action == "factory.release" and args.get("subcommand") in {"tick", "recheck", "up"}:
        return True
    return False


def evaluate_step_with_jev(
    goal: str,
    step: dict[str, Any],
    *,
    user_answers: Optional[list[dict[str, str]]] = None,
    confirm_destructive: bool = True,
    jev_enabled: bool = True,
    api_key: Optional[str] = None,
    model: str | None = None,
    intent_gate: float = 0.70,
    destructive_gate: float = 0.85,
    jev_client: Any = None,
) -> dict[str, Any]:
    """Apply Smart Jev Gating to a validated workflow step."""
    if is_auto_safe_step(step):
        return {
            "needs_confirm": False,
            "gate": "auto_safe",
            "reason": "read-only or non-destructive navigation",
            "explicit": None,
            "risk": None,
        }

    always_confirm = is_always_confirm_step(step)
    if always_confirm and confirm_destructive:
        return {
            "needs_confirm": True,
            "gate": "always_confirm",
            "reason": "destructive, decision, or deployment step requires confirmation",
            "explicit": None,
            "risk": None,
        }

    # Smart Jev evaluation for mutating steps (factory.spawn, release fix, terminal.send, etc.)
    # and for always-confirm steps when Safe: Direct (confirm_destructive=False) is active.
    if jev_enabled:
        jg = voice_router.load_jevgate()
        resolved_key = api_key if api_key is not None else voice_router.resolve_typesafe_api_key()
        if jg is not None and (jev_client is not None or resolved_key):
            try:
                client = jev_client or jg.Jev(
                    resolved_key,
                    model=voice_router.resolve_jev_model(model),
                    post=voice_router._jev_post_adapter,
                    breaker=jg.shared_breaker("voice-control-jev"),
                )
                state_obj = {
                    "operator_goal": goal,
                    "operator_answers": user_answers or [],
                    "proposed_step": {
                        "action": step.get("action"),
                        "args": step.get("args"),
                        "summary": format_step_summary(step),
                        "reason": step.get("reason", ""),
                    },
                    "high_impact_category": always_confirm,
                }
                rendered = jg.trim(
                    json.dumps(state_obj, ensure_ascii=False, separators=(",", ":")),
                    budget_tokens=jg.STATE_TOKEN_LIMIT,
                    reserve_tokens=jg.QUESTION_RESERVE_TOKENS,
                )
                questions = {
                    "is_explicitly_requested": jg.noul(
                        "The operator's stated goal (or follow-up answers) directly requests or clearly intends "
                        "this specific action and target (e.g. spawning this factory on this repo, fixing this release, "
                        "or sending this instruction to this agent)."
                    ),
                    "is_ambiguous_or_risky": jg.noul(
                        "Executing this step right now is ambiguous (unclear target repo/agent/scope) or carries "
                        "unexpected or destructive side effects beyond what the operator explicitly asked for."
                    ),
                }
                verdict = client.ask(rendered, questions, schema_version=1)
                if verdict.ok:
                    exp_ans = verdict["is_explicitly_requested"]
                    risk_ans = verdict["is_ambiguous_or_risky"]
                    exp_val = exp_ans.at(destructive_gate if always_confirm else intent_gate)
                    risk_val = risk_ans.at(intent_gate)
                    exp_p = round(float(exp_ans.p), 3) if isinstance(exp_ans, jg.Noul) else None
                    risk_p = round(float(risk_ans.p), 3) if isinstance(risk_ans, jg.Noul) else None

                    if risk_val is True:
                        return {
                            "needs_confirm": True,
                            "gate": "jev_risk_confirm",
                            "reason": "Jev flagged ambiguity or elevated risk",
                            "explicit": exp_p,
                            "risk": risk_p,
                        }
                    if exp_val is True and risk_val is False:
                        return {
                            "needs_confirm": False,
                            "gate": "jev_auto_allow",
                            "reason": "Jev confirmed explicit operator intent with low risk",
                            "explicit": exp_p,
                            "risk": risk_p,
                        }
                    return {
                        "needs_confirm": bool(confirm_destructive or always_confirm),
                        "gate": "jev_uncertain_confirm" if (confirm_destructive or always_confirm) else "jev_direct_allow",
                        "reason": "Jev did not confirm unambiguous explicit intent",
                        "explicit": exp_p,
                        "risk": risk_p,
                    }
            except Exception:
                pass

    # Deterministic fallback when Jev is disabled, unavailable, or errored.
    action = str(step.get("action") or "")
    args = step.get("args") if isinstance(step.get("args"), dict) else {}
    if always_confirm:
        return {
            "needs_confirm": bool(confirm_destructive),
            "gate": "fallback_destructive",
            "reason": "high-impact action (Jev unavailable)",
            "explicit": None,
            "risk": None,
        }
    if action == "factory.proactive" and args.get("subcommand") == "pause":
        return {
            "needs_confirm": bool(confirm_destructive),
            "gate": "fallback_pause_confirm",
            "reason": "pausing proactive coordinator",
            "explicit": None,
            "risk": None,
        }
    return {
        "needs_confirm": False,
        "gate": "fallback_allow",
        "reason": "allowlisted workflow step (Jev unavailable)",
        "explicit": None,
        "risk": None,
    }


def _build_workflow_system_prompt() -> str:
    return (
        "You are the Herdr-App Computer-Use Workflow Agent.\n"
        "You operate Herdr-App (spaces, tabs, panes, agents, mods) and the Workday Herdr Agent Factory (`factory-ctl`) "
        "in bounded multi-stage loops to accomplish the operator's spoken or typed goal.\n\n"
        "Return ONLY one strict JSON object representing the NEXT single step:\n"
        '{"action": "<action>", "args": { ... }, "reason": "<brief reason>", "plan_hint": ["step 1", "step 2"]}\n'
        "(`plan_hint` is optional, helpful on the first step to preview planned stages.)\n\n"
        "Available actions:\n"
        "OBSERVE (read-only, fast, auto-run):\n"
        '- "observe.herdr": {} -> refresh spaces, tabs, panes, agents, focus\n'
        '- "observe.terminal": {"terminal": "<addr>", "lines": 80} -> read a terminal/agent screen\n'
        '- "observe.factory": {"include_beads": false, "local": false} -> inspect lanes, decisions, releases, repos, fleet\n'
        '- "observe.decisions": {"local": false} -> list pending operator decisions\n'
        '- "observe.releases": {"active_only": true, "local": false} -> list tracked post-merge releases\n'
        '- "observe.repo": {"repo": "<name_or_path>", "include_beads": true} -> verify repo path, git status, and open beads\n\n'
        "HERDR-APP UI:\n"
        '- "herdr.do": {"command": "<herdr cmd>", "args": {...}}\n'
        "  Allowed commands: space.{select,next,prev,new,close,rename}, tab.{select,next,prev,new,close,rename,settle,unsettle}, "
        "pane.{split,close,focus,go,zoom,swap,rename}, agent.{next,prev,select,focus}, mod.open, overlay.close, "
        "layout.toggle, app.{palette,settings,zoom_in,zoom_out,zoom_reset}, terminal.{open,search,scroll}.\n"
        "  terminal.open argv[0] MUST be one of: lazygit, k9s, factory-ctl.\n\n"
        "AGENT / TERMINAL:\n"
        '- "terminal.send": {"terminal": "<addr>", "text": "<message>"} -> send instructions to a live agent/terminal\n'
        '- "terminal.interrupt": {"terminal": "<addr>"} -> interrupt a running agent\n\n'
        "FACTORY WORKFLOWS:\n"
        '- "factory.spawn": {"repo": "<name_or_path>", "new_title": "<title>", "note": "<details>", "priority": 2, '
        '"labels": ["..."], "mode": "auto|local-only|commit-only|pr|deliver", "lanes": "auto|2|3", "no_focus": false, "on": "<machine>"}\n'
        '  (Or pass "issue": "<bead-id>" instead of "new_title" to spawn an existing bead.)\n'
        '- "factory.up": {"with_proactive": false, "with_decisions": false, "with_deployments": false, "on": "<machine>"}\n'
        '- "factory.decide": {"target": "<alert_or_lane_id>", "option": "<key>", "note": "<text>", "target_agent": "ceo|proactive"}\n'
        '- "factory.release": {"subcommand": "deploy|fix|recheck|skip|tick|up", "release": "<id>", "note": "<text>", "reason": "<text>", "target": "auto|app|kube"}\n'
        '- "factory.proactive": {"subcommand": "up|tick|pause|resume|status"}\n'
        '- "factory.fleet_sync": {} -> pull ~/dotfiles and re-apply stowed packages across fleet\n\n'
        "CONTROL:\n"
        '- "ask_user": {"question": "<short question>", "options": ["opt1", "opt2"]} -> pause ONLY if target repo or critical intent is genuinely ambiguous\n'
        '- "done": {"summary": "<concise summary of what was done>", "tts": "<short spoken summary>"}\n'
        '- "fail": {"reason": "<concise blocker>"}\n\n'
        "Rules:\n"
        "1. Prefer inspecting first (`observe.factory`, `observe.repo`, `observe.terminal`) when you don't yet know an ID, repo path, or failure reason.\n"
        "2. When asked to implement a feature or fix a bug in a repository, resolve the repo (using known_repos or observe.repo) and spawn a Factory lane via `factory.spawn` with a clear `new_title` and detailed `note`.\n"
        "3. Never invent repo paths, release IDs, alert IDs, or terminal addresses — use observed values or `ask_user`.\n"
        "4. Stop with `done` as soon as the operator's goal has been achieved; do not repeat steps that already succeeded.\n"
    )


def call_flash_workflow_step(
    *,
    run_id: str,
    goal: str,
    context: dict[str, Any],
    target_info: dict[str, str],
    steps_history: list[dict[str, Any]],
    user_answers: list[dict[str, str]],
    known_repos: dict[str, str],
    remaining_steps: int,
    http_post: Optional[Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]] = None,
    timeout: float = DEFAULT_STEP_TIMEOUT_SEC,
) -> tuple[dict[str, Any], str]:
    """Call the Flash LLM fallback chain (OpenCode Go DeepSeek Flash -> Kimi -> DeepSeek) for next step."""
    compact_history: list[dict[str, Any]] = []
    for st in steps_history[-8:]:
        compact_history.append(
            {
                "step": st.get("index"),
                "action": st.get("action"),
                "args": st.get("args"),
                "status": st.get("status"),
                "output": _truncate(str(st.get("output") or ""), 1200),
            }
        )

    user_payload = {
        "goal": goal,
        "remaining_steps": remaining_steps,
        "focused_target": target_info,
        "herdr_context": voice_router._summarize_context_for_prompt(context),
        "known_repos": dict(list(known_repos.items())[:25]),
        "user_answers": user_answers[-6:],
        "completed_steps": compact_history,
    }

    messages = [
        {"role": "system", "content": _build_workflow_system_prompt()},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
    ]

    poster = http_post or (lambda url, body, hdrs: voice_router._default_http_post(url, body, hdrs, timeout=timeout))
    errors: list[str] = []

    for spec in FLASH_PROVIDER_SPECS:
        api_key = voice_router._resolve_env_keys((spec["api_key_env"],))
        if not api_key and http_post is None:
            continue
        if not api_key:
            api_key = "test-key"
        url = _resolve_provider_url(spec)
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        if spec["name"] == "opencode-go":
            headers["User-Agent"] = "opencode/1.0"
            headers["x-opencode-session"] = f"voice-wf-{run_id}"

        body: dict[str, Any] = {
            "model": spec["model"],
            "temperature": 0.1,
            "max_tokens": 700,
            "messages": messages,
        }
        if spec.get("reasoning_effort"):
            body["reasoning_effort"] = spec["reasoning_effort"]

        provider_label = f"{spec['name']}/{spec['model']}"
        try:
            try:
                resp = poster(url, body, headers)
            except Exception as exc:
                if "reasoning_effort" in body and _is_http_400(exc):
                    body_no_re = dict(body)
                    body_no_re.pop("reasoning_effort", None)
                    resp = poster(url, body_no_re, headers)
                else:
                    raise

            choices = resp.get("choices") or []
            if not choices:
                raise ValueError("empty choices")
            content = ((choices[0].get("message") or {}).get("content")) or ""
            parsed = _extract_json_dict(content)
            return parsed, provider_label
        except Exception as exc:
            errors.append(f"{provider_label}: {exc}")
            if http_post is not None:
                # Avoid trying unconfigured fallback providers on injected test errors unless key exists
                break
            continue

    if not errors:
        raise RuntimeError(
            "No Flash LLM API key configured (set OPENCODE_GO_API_KEY, KIMI_API_KEY, or DEEPSEEK_API_KEY)"
        )
    raise RuntimeError("; ".join(errors[:3]))


def _run_subprocess(argv: list[str], *, cwd: Optional[str] = None, timeout: float = 30.0) -> tuple[bool, str]:
    binary = argv[0]
    if not shutil.which(binary):
        return False, f"{binary} CLI not found in PATH"
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"{binary} timed out after {int(timeout)}s"
    except OSError as exc:
        return False, str(exc)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        return False, _truncate(err or out or f"{binary} exited {proc.returncode}")
    return True, _truncate(out or err or "ok")


def execute_workflow_step(
    step: dict[str, Any],
    *,
    collect_context_fn: Callable[[], dict[str, Any]],
    timeout: float = DEFAULT_STEP_TIMEOUT_SEC,
) -> tuple[bool, str, dict[str, Any]]:
    """Execute a validated workflow step. Returns (ok, output_text, side_data)."""
    action = str(step.get("action") or "")
    args = step.get("args") if isinstance(step.get("args"), dict) else {}

    if action == "observe.herdr":
        ctx = collect_context_fn()
        summary = voice_router._summarize_context_for_prompt(ctx)
        return True, _truncate(json.dumps(summary, ensure_ascii=False)), {"context": ctx}

    if action == "observe.terminal":
        term = str(args.get("terminal") or "").strip()
        lines = int(args.get("lines", 80))
        ok, out = _run_subprocess(["hc", "read", "--lines", str(lines), "--", term], timeout=min(timeout, 12.0))
        return ok, out, {}

    if action == "observe.factory":
        argv = ["factory-ctl", "hq-snapshot", "--no-stats", "--no-skills", "--active-only", "--cached", "--no-sync-tokens"]
        if not args.get("include_beads", False):
            argv.append("--no-beads")
        if args.get("local", False):
            argv.append("--local")
        ok, out = _run_subprocess(argv, timeout=min(timeout, 20.0))
        if not ok:
            return False, out, {}
        try:
            raw = json.loads(out)
            compact = _summarize_factory_snapshot(raw)
            return True, _truncate(json.dumps(compact, ensure_ascii=False)), {"factory_snapshot": raw}
        except json.JSONDecodeError:
            return True, out, {}

    if action == "observe.decisions":
        argv = ["factory-ctl", "decide", "--list", "--json"]
        if args.get("local", False):
            argv.append("--local")
        ok, out = _run_subprocess(argv, timeout=min(timeout, 15.0))
        return ok, out, {}

    if action == "observe.releases":
        argv = ["factory-ctl", "deployments", "--list", "--json"]
        if args.get("active_only", True):
            argv.append("--active-only")
        if args.get("local", False):
            argv.append("--local")
        ok, out = _run_subprocess(argv, timeout=min(timeout, 15.0))
        return ok, out, {}

    if action == "observe.repo":
        repo = str(args.get("repo") or "").strip()
        info: dict[str, Any] = {"repo": repo, "name": Path(repo).name}
        ok_git, git_out = _run_subprocess(["git", "-C", repo, "status", "-sb"], timeout=8.0)
        info["git_status"] = git_out if ok_git else f"error: {git_out}"
        if args.get("include_beads", True) and (Path(repo) / ".beads").exists() and shutil.which("bd"):
            ok_bd, bd_out = _run_subprocess(["bd", "list", "--json", "--limit", "15"], cwd=repo, timeout=10.0)
            if ok_bd:
                try:
                    parsed_beads = json.loads(bd_out)
                    if isinstance(parsed_beads, list):
                        info["beads"] = [
                            {
                                "id": b.get("id"),
                                "status": b.get("status"),
                                "priority": b.get("priority"),
                                "title": str(b.get("title") or "")[:90],
                            }
                            for b in parsed_beads[:15]
                            if isinstance(b, dict)
                        ]
                except json.JSONDecodeError:
                    info["beads_raw"] = _truncate(bd_out, 800)
            else:
                info["beads_error"] = bd_out
        return True, _truncate(json.dumps(info, ensure_ascii=False)), {}

    if action == "herdr.do":
        cmd = str(args.get("command") or "")
        cmd_args = args.get("args") if isinstance(args.get("args"), dict) else {}
        ok, out = _run_subprocess(["herdr-app", "do", cmd, json.dumps(cmd_args)], timeout=8.0)
        return ok, out if out != "ok" else f"{cmd} {json.dumps(cmd_args)}".strip(), {}

    if action == "terminal.send":
        term = str(args.get("terminal") or "").strip()
        text = str(args.get("text") or "").strip()
        ok, out = _run_subprocess(["hc", "send", "--", term, text], timeout=10.0)
        return ok, (f"Sent to {term}: {text}" if ok else out), {}

    if action == "terminal.interrupt":
        term = str(args.get("terminal") or "").strip()
        argv = ["hc", "interrupt"] + (["--", term] if term else [])
        ok, out = _run_subprocess(argv, timeout=12.0)
        return ok, (f"Interrupted {term or 'focused'}" if ok else out), {}

    if action == "factory.spawn":
        argv = ["factory-ctl"]
        if args.get("on"):
            argv.append(f"--on={args['on']}")
        argv.extend(["spawn", f"--repo={args['repo']}", "--no-fzf"])
        if args.get("new_title"):
            argv.append(f"--new={args['new_title']}")
        if args.get("note"):
            argv.append(f"--note={args['note']}")
        if "priority" in args:
            argv.append(f"--priority={args['priority']}")
        for lb in args.get("labels") or []:
            argv.append(f"--label={lb}")
        if args.get("mode"):
            argv.append(f"--mode={args['mode']}")
        if args.get("lanes"):
            argv.append(f"--lanes={args['lanes']}")
        if args.get("no_focus"):
            argv.append("--no-focus")
        if args.get("issue") and not args.get("new_title"):
            argv.extend(["--", str(args["issue"])])
        ok, out = _run_subprocess(argv, timeout=max(timeout, 45.0))
        return ok, out, {}

    if action == "factory.up":
        argv = ["factory-ctl"]
        if args.get("on"):
            argv.append(f"--on={args['on']}")
        argv.append("up")
        if args.get("with_proactive"):
            argv.append("--with-proactive")
        if args.get("with_decisions"):
            argv.append("--with-decisions")
        if args.get("with_deployments"):
            argv.append("--with-deployments")
        ok, out = _run_subprocess(argv, timeout=max(timeout, 30.0))
        return ok, out, {}

    if action == "factory.decide":
        argv = ["factory-ctl"]
        if args.get("on"):
            argv.append(f"--on={args['on']}")
        argv.append("decide")
        if args.get("option"):
            argv.append(f"--option={args['option']}")
        if args.get("note"):
            argv.append(f"--note={args['note']}")
        if args.get("target_agent"):
            argv.append(f"--target-agent={args['target_agent']}")
        argv.extend(["--json", "--", str(args["target"])])
        ok, out = _run_subprocess(argv, timeout=min(timeout, 25.0))
        return ok, out, {}

    if action == "factory.release":
        sub = str(args["subcommand"])
        argv = ["factory-ctl", "release", sub]
        if sub == "fix":
            if args.get("target"):
                argv.append(f"--target={args['target']}")
            if args.get("note"):
                argv.append(f"--note={args['note']}")
            if args.get("no_focus"):
                argv.append("--no-focus")
            argv.extend(["--json", "--", str(args["release"])])
        elif sub == "skip":
            if args.get("reason"):
                argv.append(f"--reason={args['reason']}")
            argv.extend(["--", str(args["release"])])
        elif sub in {"deploy", "recheck"}:
            argv.extend(["--", str(args["release"])])
        ok, out = _run_subprocess(argv, timeout=max(timeout, 45.0))
        return ok, out, {}

    if action == "factory.proactive":
        argv = ["factory-ctl", "proactive", str(args["subcommand"])]
        ok, out = _run_subprocess(argv, timeout=min(timeout, 25.0))
        return ok, out, {}

    if action == "factory.fleet_sync":
        ok, out = _run_subprocess(["factory-ctl", "fleet", "sync-dotfiles"], timeout=max(timeout, 60.0))
        return ok, out, {}

    return False, f"Unsupported workflow action: {action}", {}


def create_workflow_state(
    goal: str,
    *,
    target_info: Optional[dict[str, str]] = None,
    max_steps: int = DEFAULT_MAX_STEPS,
) -> dict[str, Any]:
    now = time.time()
    clamped_max = max(MIN_MAX_STEPS, min(MAX_MAX_STEPS, int(max_steps)))
    return {
        "id": f"wf_{uuid.uuid4().hex[:10]}",
        "goal": str(goal or "").strip(),
        "status": "planning",
        "step_index": 0,
        "max_steps": clamped_max,
        "provider": "",
        "plan_hint": [],
        "steps": [],
        "user_answers": [],
        "pending_step": None,
        "question": "",
        "question_options": [],
        "summary": "",
        "tts": "",
        "error": "",
        "target": dict(target_info or {}),
        "started_at": now,
        "updated_at": now,
    }


def is_workflow_active(wf: Any) -> bool:
    if not isinstance(wf, dict):
        return False
    return str(wf.get("status") or "") in {"planning", "running", "confirming", "awaiting_answer"}


def run_workflow_loop(
    wf: dict[str, Any],
    *,
    cfg: dict[str, Any],
    initial_context: dict[str, Any],
    target_info: dict[str, str],
    collect_context_fn: Callable[[], dict[str, Any]],
    on_update: Optional[Callable[[dict[str, Any]], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    http_post: Optional[Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]] = None,
    jev_client: Any = None,
    executor_fn: Optional[Callable[[dict[str, Any]], tuple[bool, str, dict[str, Any]]]] = None,
    approved_pending_step: bool = False,
) -> dict[str, Any]:
    """Advance a workflow state until done, failed, cancelled, confirming, or awaiting_answer."""
    ctx = dict(initial_context or {})
    factory_snapshot: Optional[dict[str, Any]] = None
    max_steps = max(MIN_MAX_STEPS, min(MAX_MAX_STEPS, int(wf.get("max_steps") or cfg.get("workflow_max_steps", DEFAULT_MAX_STEPS))))
    step_timeout = float(cfg.get("workflow_step_timeout_sec", DEFAULT_STEP_TIMEOUT_SEC))
    confirm_destructive = bool(cfg.get("confirm_destructive", True))
    jev_enabled = bool(cfg.get("jev_enabled", True))
    jev_model = voice_router.resolve_jev_model(cfg.get("jev_model"))
    intent_gate = float(cfg.get("jev_intent_gate", 0.70))
    destructive_gate = float(cfg.get("jev_destructive_gate", 0.85))

    def _emit() -> None:
        wf["updated_at"] = time.time()
        if on_update is not None:
            on_update(wf)

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def _run_step(step: dict[str, Any], step_rec: dict[str, Any]) -> None:
        nonlocal ctx, factory_snapshot
        step_rec["status"] = "running"
        wf["status"] = "running"
        _emit()
        t0 = time.monotonic()
        if executor_fn is not None:
            ok, out, side = executor_fn(step)
        else:
            ok, out, side = execute_workflow_step(step, collect_context_fn=collect_context_fn, timeout=step_timeout)
        step_rec["duration_ms"] = int((time.monotonic() - t0) * 1000)
        step_rec["output"] = _truncate(out, 1600)
        step_rec["status"] = "done" if ok else "error"
        if isinstance(side, dict):
            if isinstance(side.get("context"), dict):
                ctx = side["context"]
            if isinstance(side.get("factory_snapshot"), dict):
                factory_snapshot = side["factory_snapshot"]
        _emit()

    # If resuming after operator confirmed a paused step, execute that pending step first.
    if approved_pending_step and isinstance(wf.get("pending_step"), dict):
        pending = wf["pending_step"]
        wf["pending_step"] = None
        steps = list(wf.get("steps") or [])
        step_rec = steps[-1] if steps and steps[-1].get("status") == "confirming" else None
        if step_rec is None:
            step_rec = {
                "index": len(steps) + 1,
                "action": pending.get("action"),
                "args": pending.get("args") or {},
                "summary": format_step_summary(pending),
                "reason": pending.get("reason", ""),
                "status": "running",
                "jev": {"gate": "operator_confirmed"},
                "output": "",
                "duration_ms": 0,
            }
            steps.append(step_rec)
            wf["steps"] = steps
        else:
            jev_info = dict(step_rec.get("jev") or {})
            jev_info["confirmed"] = True
            step_rec["jev"] = jev_info
        wf["step_index"] = int(step_rec["index"])
        _run_step(pending, step_rec)
        if _is_cancelled():
            wf["status"] = "cancelled"
            wf["summary"] = "Workflow cancelled"
            _emit()
            return wf

    consecutive_invalid = 0
    last_sig: Optional[str] = None
    duplicate_count = 0

    while len(wf.get("steps") or []) < max_steps:
        if _is_cancelled():
            wf["status"] = "cancelled"
            wf["summary"] = "Workflow cancelled"
            _emit()
            return wf

        wf["status"] = "planning"
        wf["question"] = ""
        wf["question_options"] = []
        _emit()

        known_repos = _discover_known_repos(context=ctx, factory_snapshot=factory_snapshot)
        remaining = max_steps - len(wf.get("steps") or [])
        try:
            raw_step, provider = call_flash_workflow_step(
                run_id=str(wf.get("id") or "run"),
                goal=str(wf.get("goal") or ""),
                context=ctx,
                target_info=target_info,
                steps_history=list(wf.get("steps") or []),
                user_answers=list(wf.get("user_answers") or []),
                known_repos=known_repos,
                remaining_steps=remaining,
                http_post=http_post,
                timeout=step_timeout,
            )
            wf["provider"] = provider
        except Exception as exc:
            wf["status"] = "failed"
            wf["error"] = f"Flash planner error: {exc}"
            wf["summary"] = wf["error"]
            _emit()
            return wf

        if _is_cancelled():
            wf["status"] = "cancelled"
            wf["summary"] = "Workflow cancelled"
            _emit()
            return wf

        raw_hint = raw_step.get("plan_hint")
        if isinstance(raw_hint, list) and not wf.get("plan_hint"):
            wf["plan_hint"] = [str(item).strip()[:100] for item in raw_hint if str(item).strip()][:6]

        valid, step, err_msg = validate_workflow_action(
            raw_step,
            ctx,
            target_info=target_info,
            factory_snapshot=factory_snapshot,
        )
        if not valid or step is None:
            consecutive_invalid += 1
            steps = list(wf.get("steps") or [])
            steps.append(
                {
                    "index": len(steps) + 1,
                    "action": str(raw_step.get("action") or "invalid"),
                    "args": {},
                    "summary": f"Blocked invalid step: {err_msg}",
                    "reason": err_msg,
                    "status": "error",
                    "jev": {"gate": "allowlist_blocked"},
                    "output": err_msg,
                    "duration_ms": 0,
                }
            )
            wf["steps"] = steps
            wf["step_index"] = len(steps)
            _emit()
            if consecutive_invalid >= 2:
                wf["status"] = "failed"
                wf["error"] = err_msg
                wf["summary"] = f"Blocked: {err_msg}"
                _emit()
                return wf
            continue

        consecutive_invalid = 0
        action = step["action"]

        if action == "done":
            wf["status"] = "completed"
            wf["summary"] = str(step["args"].get("summary") or "Workflow completed")
            wf["tts"] = str(step["args"].get("tts") or wf["summary"][:120])
            wf["error"] = ""
            _emit()
            return wf

        if action == "fail":
            wf["status"] = "failed"
            wf["error"] = str(step["args"].get("reason") or "Workflow failed")
            wf["summary"] = wf["error"]
            wf["tts"] = "Workflow failed"
            _emit()
            return wf

        if action == "ask_user":
            wf["status"] = "awaiting_answer"
            wf["question"] = str(step["args"].get("question") or "")
            wf["question_options"] = list(step["args"].get("options") or [])
            wf["tts"] = wf["question"][:140]
            _emit()
            return wf

        # Duplicate-action loop breaker
        sig = json.dumps({"a": action, "args": step["args"]}, sort_keys=True)
        if sig == last_sig:
            duplicate_count += 1
            if duplicate_count >= 2:
                wf["status"] = "failed"
                wf["error"] = f"Stopped repeated action loop: {action}"
                wf["summary"] = wf["error"]
                _emit()
                return wf
        else:
            last_sig = sig
            duplicate_count = 0

        jev_gate = evaluate_step_with_jev(
            str(wf.get("goal") or ""),
            step,
            user_answers=list(wf.get("user_answers") or []),
            confirm_destructive=confirm_destructive,
            jev_enabled=jev_enabled,
            model=jev_model,
            intent_gate=intent_gate,
            destructive_gate=destructive_gate,
            jev_client=jev_client,
        )

        steps = list(wf.get("steps") or [])
        step_rec: dict[str, Any] = {
            "index": len(steps) + 1,
            "action": action,
            "args": dict(step["args"]),
            "summary": format_step_summary(step),
            "reason": str(step.get("reason") or ""),
            "status": "confirming" if jev_gate["needs_confirm"] else "running",
            "jev": jev_gate,
            "output": "",
            "duration_ms": 0,
        }
        steps.append(step_rec)
        wf["steps"] = steps
        wf["step_index"] = len(steps)

        if jev_gate["needs_confirm"]:
            wf["status"] = "confirming"
            wf["pending_step"] = step
            wf["tts"] = f"Confirm {step_rec['summary']}?"
            _emit()
            return wf

        _run_step(step, step_rec)

    wf["status"] = "completed"
    last_out = ""
    if wf.get("steps"):
        last_out = str(wf["steps"][-1].get("summary") or "")
    wf["summary"] = f"Reached step limit ({max_steps}). Last step: {last_out}".strip()
    wf["tts"] = "Workflow reached step limit"
    _emit()
    return wf
