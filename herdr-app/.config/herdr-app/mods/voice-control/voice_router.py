"""Deterministic, Gemini, and OpenCode Go Flash routing for Herdr Voice Control."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

ALLOWED_HERDR_COMMANDS: frozenset[str] = frozenset(
    {
        "space.select",
        "space.next",
        "space.prev",
        "space.new",
        "space.close",
        "space.rename",
        "tab.select",
        "tab.next",
        "tab.prev",
        "tab.new",
        "tab.close",
        "tab.rename",
        "tab.settle",
        "tab.unsettle",
        "pane.split",
        "pane.close",
        "pane.focus",
        "pane.go",
        "pane.zoom",
        "pane.swap",
        "pane.rename",
        "agent.next",
        "agent.prev",
        "agent.select",
        "agent.focus",
        "mod.open",
        "overlay.close",
        "layout.toggle",
        "app.palette",
        "app.settings",
        "app.zoom_in",
        "app.zoom_out",
        "app.zoom_reset",
        "terminal.open",
        "terminal.search",
        "terminal.scroll",
    }
)

ALLOWED_TERMINAL_OPEN_ARGVS: frozenset[str] = frozenset({"lazygit", "k9s", "factory-ctl"})
DESTRUCTIVE_HERDR_COMMANDS: frozenset[str] = frozenset({"space.close", "tab.close", "pane.close"})
ALLOWED_DIRECTIONS: frozenset[str] = frozenset({"left", "right", "up", "down"})
ALLOWED_SPLIT_DIRECTIONS: frozenset[str] = frozenset({"right", "down"})
ALLOWED_INTENTS: frozenset[str] = frozenset({"command", "dictate", "interrupt", "workflow", "noop"})
ALLOWED_ROUTE_MODES: frozenset[str] = frozenset({"auto", "commands", "dictate", "workflow"})

ENV_CANDIDATE_PATHS: tuple[Path, ...] = (
    Path("~/.config/herdr-voice-control/.env"),
    Path("~/.config/factory/.env"),
    Path("~/.hermes/.env"),
)

OPENCODE_GO_URL = "https://opencode.ai/zen/go/v1/chat/completions"
OPENCODE_GO_MODEL = "deepseek-v4.1-flash"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

_NUMBER_WORDS: dict[str, int] = {
    "one": 1,
    "first": 1,
    "1st": 1,
    "two": 2,
    "second": 2,
    "2nd": 2,
    "three": 3,
    "third": 3,
    "3rd": 3,
    "four": 4,
    "fourth": 4,
    "4th": 4,
    "five": 5,
    "fifth": 5,
    "5th": 5,
    "six": 6,
    "sixth": 6,
    "6th": 6,
    "seven": 7,
    "seventh": 7,
    "7th": 7,
    "eight": 8,
    "eighth": 8,
    "8th": 8,
    "nine": 9,
    "ninth": 9,
    "9th": 9,
    "ten": 10,
    "tenth": 10,
    "10th": 10,
    "eleven": 11,
    "twelve": 12,
}

_MOD_ALIASES: dict[str, str] = {
    "hq": "factory-hq",
    "factory hq": "factory-hq",
    "factory-hq": "factory-hq",
    "decisions": "factory-decisions",
    "factory decisions": "factory-decisions",
    "factory-decisions": "factory-decisions",
    "deployments": "factory-deployments",
    "factory deployments": "factory-deployments",
    "factory-deployments": "factory-deployments",
    "releases": "factory-deployments",
    "picker": "picker",
    "voice": "voice-control",
    "voice control": "voice-control",
    "voice-control": "voice-control",
}


def _decision(
    intent: str,
    *,
    command: Optional[str] = None,
    args: Optional[dict[str, Any]] = None,
    terminal: Optional[str] = None,
    text: str = "",
    reason: str = "",
    transcript: Optional[str] = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "intent": intent if intent in ALLOWED_INTENTS else "noop",
        "command": command,
        "args": dict(args or {}),
        "terminal": terminal,
        "text": text,
        "reason": reason,
    }
    if transcript is not None:
        out["transcript"] = transcript
    return out


def _normalize_text(text: str) -> str:
    cleaned = re.sub(r"[^\w\s-]+", " ", str(text or "").strip().lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize_match_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").strip().lower()).strip()


def _parse_positive_int(token: str) -> Optional[int]:
    tok = _normalize_text(token)
    if tok.isdigit():
        val = int(tok)
        return val if val > 0 else None
    return _NUMBER_WORDS.get(tok)


def _strip_leading_articles(text: str) -> str:
    return re.sub(r"^(?:the|a|an|this|current)\s+", "", text.strip(), flags=re.IGNORECASE).strip()


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    expanded = path.expanduser()
    if not expanded.is_file():
        return values
    try:
        raw_lines = expanded.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return values
    for raw in raw_lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _resolve_env_keys(key_names: tuple[str, ...]) -> Optional[str]:
    for key in key_names:
        val = os.environ.get(key, "").strip()
        if val:
            return val
    for path in ENV_CANDIDATE_PATHS:
        parsed = _load_env_file(path)
        for key in key_names:
            val = parsed.get(key, "").strip()
            if val:
                return val
    return None


def resolve_gemini_api_key() -> Optional[str]:
    """Return GEMINI_API_KEY or GOOGLE_API_KEY from env or known .env files."""
    return _resolve_env_keys(("GEMINI_API_KEY", "GOOGLE_API_KEY"))


def resolve_opencode_go_api_key() -> Optional[str]:
    """Return OPENCODE_GO_API_KEY from env or known .env files."""
    return _resolve_env_keys(("OPENCODE_GO_API_KEY",))


def resolve_typesafe_api_key() -> Optional[str]:
    """Return TYPESAFE_API_KEY from env or known .env files."""
    return _resolve_env_keys(("TYPESAFE_API_KEY",))


def load_jevgate() -> Any:
    """Load the local single-file jevgate module cleanly."""
    name = "voice_control_jevgate_single"
    if name in sys.modules:
        return sys.modules[name]
    vendor_path = Path(__file__).resolve().parent / "jevgate_single.py"
    spec = importlib.util.spec_from_file_location(name, vendor_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load vendored jevgate from {vendor_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def get_default_jev_model() -> str:
    """Return the vendored jevgate default model pin."""
    return str(load_jevgate().DEFAULT_MODEL)


DEFAULT_JEV_MODEL: str = get_default_jev_model()


def resolve_jev_model(raw: object) -> str:
    """Normalize a Jev model name, falling back from blank or *-latest aliases."""
    if raw is None:
        return get_default_jev_model()
    cleaned = str(raw).strip()
    if not cleaned or cleaned.lower().endswith("latest"):
        return get_default_jev_model()
    return cleaned


def _match_space(query: str, context: dict[str, Any]) -> Optional[dict[str, Any]]:
    spaces = context.get("spaces") if isinstance(context, dict) else None
    if not isinstance(spaces, list):
        return None
    q_norm = _normalize_match_key(_strip_leading_articles(query))
    if not q_norm:
        return None

    for sp in spaces:
        if not isinstance(sp, dict):
            continue
        for candidate in (sp.get("name"), sp.get("id")):
            if candidate and _normalize_match_key(str(candidate)) == q_norm:
                return sp

    prefix_matches = [
        sp for sp in spaces if isinstance(sp, dict) and _normalize_match_key(str(sp.get("name") or "")).startswith(q_norm)
    ]
    if len(prefix_matches) == 1:
        return prefix_matches[0]

    sub_matches = [
        sp for sp in spaces if isinstance(sp, dict) and q_norm in _normalize_match_key(str(sp.get("name") or ""))
    ]
    if len(sub_matches) == 1:
        return sub_matches[0]
    return None


def _match_tab(query: str, context: dict[str, Any]) -> Optional[dict[str, Any]]:
    tabs = context.get("tabs") if isinstance(context, dict) else None
    if not isinstance(tabs, list):
        return None
    q_norm = _normalize_match_key(_strip_leading_articles(query))
    if not q_norm:
        return None

    for tb in tabs:
        if not isinstance(tb, dict):
            continue
        for candidate in (tb.get("name"), tb.get("id")):
            if candidate and _normalize_match_key(str(candidate)) == q_norm:
                return tb

    sub_matches = [
        tb for tb in tabs if isinstance(tb, dict) and q_norm in _normalize_match_key(str(tb.get("name") or ""))
    ]
    if len(sub_matches) == 1:
        return sub_matches[0]
    return None


def _agent_candidates(agent: dict[str, Any], *, include_space: bool = True) -> list[str]:
    fields = ("name", "space", "terminal", "pane_name", "app") if include_space else ("name", "terminal", "pane_name", "app")
    vals: list[str] = []
    for k in fields:
        v = agent.get(k)
        if v:
            vals.append(str(v))
    return vals


def _match_agent(query: str, context: dict[str, Any], *, include_space: bool = True) -> Optional[dict[str, Any]]:
    agents = context.get("agents") if isinstance(context, dict) else None
    if not isinstance(agents, list):
        return None
    q_norm = _normalize_match_key(_strip_leading_articles(query))
    if not q_norm:
        return None

    for ag in agents:
        if not isinstance(ag, dict):
            continue
        for cand in _agent_candidates(ag, include_space=include_space):
            if _normalize_match_key(cand) == q_norm:
                return ag

    prefix_matches: list[dict[str, Any]] = []
    for ag in agents:
        if not isinstance(ag, dict):
            continue
        if any(_normalize_match_key(c).startswith(q_norm) for c in _agent_candidates(ag, include_space=include_space)):
            prefix_matches.append(ag)
    if len(prefix_matches) == 1:
        return prefix_matches[0]

    sub_matches: list[dict[str, Any]] = []
    for ag in agents:
        if not isinstance(ag, dict):
            continue
        if any(q_norm in _normalize_match_key(c) for c in _agent_candidates(ag, include_space=include_space)):
            sub_matches.append(ag)
    if len(sub_matches) == 1:
        return sub_matches[0]
    return None


def _match_agent_prefix_in_phrase(phrase: str, context: dict[str, Any]) -> tuple[Optional[dict[str, Any]], str]:
    """Match '<agent> [to|that|:] <message>' for ask/tell/send to <agent> ..."""
    agents = context.get("agents") if isinstance(context, dict) else None
    cleaned = phrase.strip()
    if not cleaned:
        return None, ""

    # Try explicit separator first: "to <msg>", ": <msg>", ", <msg>"
    sep_match = re.match(r"^(?P<target>.+?)(?:\s+to\s+|[:,]\s+)(?P<body>.+)$", cleaned, flags=re.IGNORECASE)
    if sep_match:
        ag = _match_agent(sep_match.group("target"), context)
        if ag is not None:
            return ag, sep_match.group("body").strip()

    if isinstance(agents, list):
        words = cleaned.split()
        # Try matching longest leading 1..4 words against agents
        for span in range(min(4, len(words) - 1), 0, -1):
            candidate_target = " ".join(words[:span])
            ag = _match_agent(candidate_target, context)
            if ag is not None:
                remainder = " ".join(words[span:]).strip()
                remainder = re.sub(r"^(?:to|that)\s+", "", remainder, flags=re.IGNORECASE).strip()
                if remainder:
                    return ag, remainder
    return None, cleaned


def _validate_command_and_args(command: Any, args: Any) -> Optional[tuple[str, dict[str, Any]]]:
    if not isinstance(command, str):
        return None
    cmd = command.strip()
    if cmd not in ALLOWED_HERDR_COMMANDS:
        return None
    clean_args = dict(args) if isinstance(args, dict) else {}

    if cmd == "terminal.open":
        argv = clean_args.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
            return None
        prog = os.path.basename(argv[0].strip())
        if prog not in ALLOWED_TERMINAL_OPEN_ARGVS:
            return None
        clean_args["argv"] = [prog, *argv[1:]]
        if "place" in clean_args and clean_args["place"] not in {"tab", "right", "down"}:
            clean_args.pop("place", None)
    elif cmd == "pane.split":
        direction = str(clean_args.get("direction", "")).lower().strip()
        if direction not in ALLOWED_SPLIT_DIRECTIONS:
            return None
        clean_args["direction"] = direction
    elif cmd == "pane.go":
        direction = str(clean_args.get("direction", "")).lower().strip()
        if direction not in ALLOWED_DIRECTIONS:
            return None
        clean_args["direction"] = direction
    elif cmd == "pane.swap":
        direction = clean_args.get("direction")
        target = clean_args.get("target")
        if direction is not None:
            d = str(direction).lower().strip()
            if d not in ALLOWED_DIRECTIONS:
                return None
            clean_args["direction"] = d
        elif not isinstance(target, str) or not target.strip():
            return None
    elif cmd == "mod.open":
        name = clean_args.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        clean_args["name"] = name.strip()
    elif cmd == "layout.toggle":
        node_id = clean_args.get("id")
        if not isinstance(node_id, str) or not node_id.strip():
            return None
        clean_args["id"] = node_id.strip()
    elif cmd == "space.select":
        sp_id = clean_args.get("id")
        idx = clean_args.get("index")
        if (not isinstance(sp_id, str) or not sp_id.strip()) and (not isinstance(idx, int) or idx < 1):
            return None
        if isinstance(sp_id, str):
            clean_args["id"] = sp_id.strip()
    elif cmd == "tab.select":
        tb_id = clean_args.get("id")
        idx = clean_args.get("index")
        if (not isinstance(tb_id, str) or not tb_id.strip()) and (not isinstance(idx, int) or idx < 1):
            return None
        if isinstance(tb_id, str):
            clean_args["id"] = tb_id.strip()
    elif cmd == "agent.select":
        idx = clean_args.get("index")
        if not isinstance(idx, int) or idx < 1:
            return None
    elif cmd == "agent.focus":
        term = clean_args.get("terminal")
        if not isinstance(term, str) or not term.strip():
            return None
        clean_args["terminal"] = term.strip()

    return cmd, clean_args


def _resolve_mod_name(raw: str, context: dict[str, Any]) -> Optional[str]:
    norm = _normalize_text(_strip_leading_articles(raw))
    if not norm:
        return None
    if norm in _MOD_ALIASES:
        return _MOD_ALIASES[norm]
    mods = context.get("mods") if isinstance(context, dict) else None
    if isinstance(mods, list):
        for m in mods:
            if not isinstance(m, str):
                continue
            if _normalize_match_key(m) == _normalize_match_key(norm):
                return m
        hyphen = norm.replace(" ", "-")
        if hyphen in mods:
            return hyphen
    return None


def _match_explicit_dictation(raw_text: str, context: dict[str, Any]) -> Optional[dict[str, Any]]:
    stripped = raw_text.strip()
    if not stripped:
        return None

    m_dict = re.match(r"^(?:dictate|say)\s+(.+)$", stripped, flags=re.IGNORECASE)
    if m_dict:
        body = m_dict.group(1).strip()
        if body:
            return _decision("dictate", text=body, reason="explicit dictation prefix")

    m_target = re.match(r"^(?:ask|tell|send\s+to)\s+(.+)$", stripped, flags=re.IGNORECASE)
    if m_target:
        ag, body = _match_agent_prefix_in_phrase(m_target.group(1), context)
        term = ag.get("terminal") if isinstance(ag, dict) else None
        if body:
            return _decision(
                "dictate",
                terminal=term,
                text=body,
                reason="explicit agent dictation prefix",
            )
    return None


def _match_ui_command(norm: str, raw_text: str, context: dict[str, Any]) -> Optional[dict[str, Any]]:
    # 1. Interrupt / stop agent
    if norm in {
        "stop agent",
        "stop the agent",
        "cancel agent",
        "cancel the agent",
        "interrupt agent",
        "interrupt the agent",
        "abort agent",
        "abort the agent",
        "interrupt",
    }:
        return _decision("interrupt", reason="interrupt phrase")

    m_int = re.match(r"^(?:stop|cancel|interrupt|abort)\s+(.+)$", norm)
    if m_int:
        ag = _match_agent(m_int.group(1), context)
        if ag is not None:
            return _decision("interrupt", terminal=ag.get("terminal"), reason=f"interrupt agent {ag.get('terminal')}")

    # 2. Space navigation
    if norm in {"next space", "space next", "go to next space", "switch to next space"}:
        return _decision("command", command="space.next", reason="space next")
    if norm in {"previous space", "prev space", "last space", "go to previous space", "switch to previous space", "switch to prev space"}:
        return _decision("command", command="space.prev", reason="space prev")
    if norm in {"close space", "close this space"}:
        return _decision("command", command="space.close", reason="space close")

    m_new_space = re.match(r"^(?:new|create|open new)\s+space(?:\s+(.+))?$", raw_text.strip(), flags=re.IGNORECASE)
    if m_new_space:
        name = (m_new_space.group(1) or "").strip()
        args = {"name": name} if name else {}
        return _decision("command", command="space.new", args=args, reason="new space")

    m_ren_space = re.match(r"^rename\s+space(?:\s+to)?\s+(.+)$", raw_text.strip(), flags=re.IGNORECASE)
    if m_ren_space:
        return _decision("command", command="space.rename", args={"name": m_ren_space.group(1).strip()}, reason="rename space")

    m_space_num = re.match(r"^(?:(?:switch to|go to|select|open)\s+)?space\s+([a-z0-9]+)$", norm)
    if m_space_num:
        idx = _parse_positive_int(m_space_num.group(1))
        if idx is not None:
            return _decision("command", command="space.select", args={"index": idx}, reason=f"space {idx}")

    m_space_named = re.match(r"^(?:switch to|go to|select|open)\s+space\s+(.+)$", norm)
    if m_space_named:
        sp = _match_space(m_space_named.group(1), context)
        if sp is not None:
            args = {"id": sp["id"]} if sp.get("id") else {"index": sp.get("index", 1)}
            return _decision("command", command="space.select", args=args, reason=f"space {sp.get('name')}")

    # 3. Tab navigation
    if norm in {"next tab", "tab next", "go to next tab", "switch to next tab"}:
        return _decision("command", command="tab.next", reason="tab next")
    if norm in {"previous tab", "prev tab", "last tab", "go to previous tab", "switch to previous tab", "switch to prev tab"}:
        return _decision("command", command="tab.prev", reason="tab prev")
    if norm in {"close tab", "close this tab"}:
        return _decision("command", command="tab.close", reason="tab close")
    if norm in {"settle tab", "settle this tab"}:
        return _decision("command", command="tab.settle", reason="tab settle")
    if norm in {"unsettle tab", "bring back tab", "restore tab"}:
        return _decision("command", command="tab.unsettle", reason="tab unsettle")

    m_new_tab = re.match(r"^(?:new|create|open new)\s+tab(?:\s+(.+))?$", raw_text.strip(), flags=re.IGNORECASE)
    if m_new_tab:
        name = (m_new_tab.group(1) or "").strip()
        args = {"name": name} if name else {}
        return _decision("command", command="tab.new", args=args, reason="new tab")

    m_ren_tab = re.match(r"^rename\s+tab(?:\s+to)?\s+(.+)$", raw_text.strip(), flags=re.IGNORECASE)
    if m_ren_tab:
        return _decision("command", command="tab.rename", args={"name": m_ren_tab.group(1).strip()}, reason="rename tab")

    m_tab_num = re.match(r"^(?:(?:switch to|go to|select|open)\s+)?tab\s+([a-z0-9]+)$", norm)
    if m_tab_num:
        idx = _parse_positive_int(m_tab_num.group(1))
        if idx is not None:
            return _decision("command", command="tab.select", args={"index": idx}, reason=f"tab {idx}")

    m_tab_named = re.match(r"^(?:switch to|go to|select|open)\s+tab\s+(.+)$", norm)
    if m_tab_named:
        tb = _match_tab(m_tab_named.group(1), context)
        if tb is not None:
            args = {"id": tb["id"]} if tb.get("id") else {"index": tb.get("index", 1)}
            return _decision("command", command="tab.select", args=args, reason=f"tab {tb.get('name')}")

    # 4. Pane control
    if norm in {"split right", "split pane right", "split vertical", "split vertically"}:
        return _decision("command", command="pane.split", args={"direction": "right"}, reason="split right")
    if norm in {"split down", "split pane down", "split horizontal", "split horizontally"}:
        return _decision("command", command="pane.split", args={"direction": "down"}, reason="split down")
    if norm in {"close pane", "close this pane"}:
        return _decision("command", command="pane.close", reason="close pane")
    if norm in {"zoom pane", "toggle zoom", "unzoom pane", "pane zoom", "zoom toggle"}:
        return _decision("command", command="pane.zoom", reason="zoom pane")

    m_pane_go = re.match(r"^(?:focus|go|move focus|pane)\s+(left|right|up|down)$", norm)
    if m_pane_go:
        return _decision("command", command="pane.go", args={"direction": m_pane_go.group(1)}, reason="pane go")

    m_pane_swap = re.match(r"^swap(?:\s+pane)?\s+(left|right|up|down)$", norm)
    if m_pane_swap:
        return _decision("command", command="pane.swap", args={"direction": m_pane_swap.group(1)}, reason="pane swap")

    m_ren_pane = re.match(r"^rename\s+pane(?:\s+to)?\s+(.+)$", raw_text.strip(), flags=re.IGNORECASE)
    if m_ren_pane:
        return _decision("command", command="pane.rename", args={"name": m_ren_pane.group(1).strip()}, reason="rename pane")

    # 5. Agent control
    if norm in {"next agent", "agent next", "go to next agent", "switch to next agent"}:
        return _decision("command", command="agent.next", reason="agent next")
    if norm in {"previous agent", "prev agent", "agent previous", "agent prev", "go to previous agent", "switch to previous agent"}:
        return _decision("command", command="agent.prev", reason="agent prev")

    m_agent_num = re.match(r"^(?:(?:focus|select|go to|switch to)\s+)?agent\s+([a-z0-9]+)$", norm)
    if m_agent_num:
        idx = _parse_positive_int(m_agent_num.group(1))
        if idx is not None:
            return _decision("command", command="agent.select", args={"index": idx}, reason=f"agent {idx}")

    m_focus_agent = re.match(r"^(?:focus|switch to|go to)\s+(?:agent\s+)?(.+)$", norm)
    if m_focus_agent:
        explicit_agent = bool(re.match(r"^(?:focus|switch to|go to)\s+agent\s+", norm))
        target_q = m_focus_agent.group(1).strip()
        if norm.startswith("focus "):
            ag = _match_agent(target_q, context, include_space=explicit_agent)
            if ag is not None and ag.get("terminal"):
                return _decision("command", command="agent.focus", args={"terminal": ag["terminal"]}, reason=f"focus agent {ag['terminal']}")
            sp = _match_space(target_q, context)
            if sp is not None:
                args = {"id": sp["id"]} if sp.get("id") else {"index": sp.get("index", 1)}
                return _decision("command", command="space.select", args=args, reason=f"space {sp.get('name')}")
            ag_fallback = _match_agent(target_q, context, include_space=True)
            if ag_fallback is not None and ag_fallback.get("terminal"):
                return _decision("command", command="agent.focus", args={"terminal": ag_fallback["terminal"]}, reason=f"focus agent {ag_fallback['terminal']}")
        else:
            sp = _match_space(target_q, context)
            if sp is not None:
                args = {"id": sp["id"]} if sp.get("id") else {"index": sp.get("index", 1)}
                return _decision("command", command="space.select", args=args, reason=f"space {sp.get('name')}")
            ag = _match_agent(target_q, context)
            if ag is not None and ag.get("terminal"):
                return _decision("command", command="agent.focus", args={"terminal": ag["terminal"]}, reason=f"focus agent {ag['terminal']}")

    # 6. App / layout / mod / terminal commands
    if norm in {"open palette", "command palette", "show palette", "palette"}:
        return _decision("command", command="app.palette", reason="command palette")
    if norm in {"open settings", "settings", "preferences"}:
        return _decision("command", command="app.settings", reason="settings")
    if norm in {"toggle sidebar", "hide sidebar", "show sidebar", "sidebar"}:
        return _decision("command", command="layout.toggle", args={"id": "sidebar"}, reason="toggle sidebar")
    if norm in {"close overlay", "dismiss overlay", "close modal", "close dialog"}:
        return _decision("command", command="overlay.close", reason="close overlay")
    if norm in {"zoom in", "increase zoom", "bigger"}:
        return _decision("command", command="app.zoom_in", reason="zoom in")
    if norm in {"zoom out", "decrease zoom", "smaller"}:
        return _decision("command", command="app.zoom_out", reason="zoom out")
    if norm in {"zoom reset", "reset zoom", "normal size"}:
        return _decision("command", command="app.zoom_reset", reason="zoom reset")

    if norm in {"open lazygit", "launch lazygit", "start lazygit", "lazygit"}:
        return _decision("command", command="terminal.open", args={"argv": ["lazygit"]}, reason="open lazygit")
    if norm in {"open k9s", "launch k9s", "start k9s", "k9s"}:
        return _decision("command", command="terminal.open", args={"argv": ["k9s"]}, reason="open k9s")
    if norm in {"open factory control", "open factory-ctl", "launch factory-ctl", "open factory ctl"}:
        return _decision("command", command="terminal.open", args={"argv": ["factory-ctl"]}, reason="open factory-ctl")
    if norm in {"search terminal", "find in terminal", "terminal search"}:
        return _decision("command", command="terminal.search", reason="terminal search")
    if norm in {"scroll up", "page up"}:
        return _decision("command", command="terminal.scroll", args={"pages": -0.5}, reason="scroll up")
    if norm in {"scroll down", "page down"}:
        return _decision("command", command="terminal.scroll", args={"pages": 0.5}, reason="scroll down")
    if norm in {"scroll top", "scroll to top"}:
        return _decision("command", command="terminal.scroll", args={"to": "top"}, reason="scroll top")
    if norm in {"scroll bottom", "scroll to bottom"}:
        return _decision("command", command="terminal.scroll", args={"to": "bottom"}, reason="scroll bottom")

    m_mod = re.match(r"^(?:open|show|toggle)\s+(?:mod\s+)?(.+)$", norm)
    if m_mod:
        mod_name = _resolve_mod_name(m_mod.group(1), context)
        if mod_name:
            return _decision("command", command="mod.open", args={"name": mod_name}, reason=f"open mod {mod_name}")
    direct_mod = _resolve_mod_name(norm, context)
    if direct_mod and norm in _MOD_ALIASES:
        return _decision("command", command="mod.open", args={"name": direct_mod}, reason=f"open mod {direct_mod}")

    return None


_WORKFLOW_PREFIX_RE = re.compile(
    r"^(?:(?:run\s+)?(?:agent\s+)?workflow|computer\s+use|herdr\s+agent)\s*[:,-]?\s+(.+)$",
    flags=re.IGNORECASE,
)
_COMPOUND_SPLIT_RE = re.compile(r"\s+(?:and\s+then|then)\s+", flags=re.IGNORECASE)
_WORKFLOW_GOAL_RE = re.compile(
    r"^(?:"
    r"(?:spawn|start|launch|create)\s+(?:a\s+)?(?:new\s+)?(?:factory|factories|lane|bead)\b"
    r"|(?:deploy|recheck|skip|fix)\s+(?:the\s+)?(?:release|deployment)\b"
    r"|(?:approve|decide|resolve)\s+(?:the\s+)?(?:decision|alert)\b"
    r"|sync\s+dotfiles\b"
    r"|(?:run|tick|pause|resume)\s+proactive\b"
    r")",
    flags=re.IGNORECASE,
)


def _is_compound_herdr_workflow(norm: str, raw_text: str, ctx: dict[str, Any]) -> bool:
    parts = _COMPOUND_SPLIT_RE.split(norm, maxsplit=1)
    if len(parts) != 2:
        return False
    first_clause = re.sub(r"^first\s+", "", parts[0].strip())
    second_clause = parts[1].strip()
    if not first_clause or not second_clause:
        return False
    return (
        _match_ui_command(first_clause, first_clause, ctx) is not None
        or _WORKFLOW_GOAL_RE.search(first_clause) is not None
        or _match_ui_command(second_clause, second_clause, ctx) is not None
        or _WORKFLOW_GOAL_RE.search(second_clause) is not None
    )


def _match_workflow_prefix(raw_text: str) -> Optional[dict[str, Any]]:
    m = _WORKFLOW_PREFIX_RE.match(raw_text.strip())
    if m:
        body = m.group(1).strip()
        if body:
            return _decision("workflow", text=body, reason="explicit workflow prefix")
    return None


def _match_workflow_goal(norm: str, raw_text: str, ctx: dict[str, Any]) -> Optional[dict[str, Any]]:
    if _is_compound_herdr_workflow(norm, raw_text, ctx):
        return _decision("workflow", text=raw_text.strip(), reason="compound multi-stage workflow")
    if _WORKFLOW_GOAL_RE.search(norm):
        return _decision("workflow", text=raw_text.strip(), reason="factory workflow goal")
    return None


def parse_deterministic_command(
    transcript: str,
    context: Optional[dict[str, Any]] = None,
    route_mode: str = "auto",
) -> dict[str, Any]:
    """Deterministically route a transcript into command, workflow, dictate, interrupt, or noop."""
    ctx = context if isinstance(context, dict) else {}
    mode = str(route_mode or "auto").strip().lower()
    if mode not in ALLOWED_ROUTE_MODES:
        mode = "auto"

    raw = str(transcript or "").strip()
    norm = _normalize_text(raw)
    if not raw or not norm:
        return _decision("noop", text="", reason="empty transcript")

    if mode == "dictate":
        return _decision("dictate", text=raw, reason="route_mode=dictate")

    if mode == "workflow":
        pref = _match_workflow_prefix(raw)
        if pref is not None:
            return pref
        return _decision("workflow", text=raw, reason="route_mode=workflow")

    if mode == "auto":
        explicit = _match_explicit_dictation(raw, ctx)
        if explicit is not None:
            return explicit
        pref = _match_workflow_prefix(raw)
        if pref is not None:
            return pref
        if _is_compound_herdr_workflow(norm, raw, ctx):
            return _decision("workflow", text=raw, reason="compound multi-stage workflow")

    matched = _match_ui_command(norm, raw, ctx)
    if matched is not None:
        if matched["intent"] == "command":
            validated = _validate_command_and_args(matched["command"], matched["args"])
            if validated is None:
                return _decision("noop", reason="rejected by command allowlist")
            matched["command"], matched["args"] = validated
        return matched

    if mode == "auto":
        wf = _match_workflow_goal(norm, raw, ctx)
        if wf is not None:
            return wf

    if mode == "commands":
        return _decision("noop", reason="unmatched in commands mode")

    return _decision("dictate", text=raw, reason="fallback dictate in auto mode")


def _has_socks_proxy_for_url(url: str) -> bool:
    """Return True when an active proxy env var uses SOCKS for the target URL."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return False
    no_proxy = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    for item in no_proxy.split(","):
        token = item.strip().lower()
        if not token:
            continue
        if token == "*" or host == token or (token.startswith(".") and host.endswith(token)):
            return False
    for key in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        val = (os.environ.get(key) or "").strip().lower()
        if val.startswith("socks"):
            return True
    return False


def _curl_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "")


def _default_http_post(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float = 20.0) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    if _has_socks_proxy_for_url(url) and shutil.which("curl"):
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", prefix="herdr-voice-http-", suffix=".json", delete=False) as tf:
                tf.write(body)
                tmp_path = Path(tf.name)
            os.chmod(tmp_path, 0o600)
            cfg_lines = [
                f'url = "{_curl_escape(url)}"',
                'request = "POST"',
                f'data-binary = "@{_curl_escape(str(tmp_path))}"',
            ]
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
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        if proc.returncode != 0:
            raise RuntimeError(f"curl HTTP POST failed ({proc.returncode}): {proc.stderr.strip()[:200]}")
        out_text = proc.stdout or ""
        body_text, _, code_str = out_text.rpartition("\n")
        try:
            status_code = int(code_str.strip())
        except ValueError as exc:
            raise RuntimeError(f"unexpected curl HTTP response: {out_text[:200]}") from exc
        if status_code >= 400:
            raise RuntimeError(f"HTTP {status_code}: {body_text.strip()[:240]}")
        raw = body_text
    else:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("HTTP response JSON must be an object")
    return parsed


def _strip_json_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _summarize_context_for_prompt(context: Optional[dict[str, Any]]) -> dict[str, Any]:
    ctx = context if isinstance(context, dict) else {}
    return {
        "spaces": [
            {"id": s.get("id"), "name": s.get("name"), "index": s.get("index"), "focused": bool(s.get("focused"))}
            for s in (ctx.get("spaces") or [])
            if isinstance(s, dict)
        ],
        "tabs": [
            {"id": t.get("id"), "name": t.get("name"), "index": t.get("index"), "focused": bool(t.get("focused"))}
            for t in (ctx.get("tabs") or [])
            if isinstance(t, dict)
        ],
        "agents": [
            {
                "terminal": a.get("terminal"),
                "name": a.get("name"),
                "space": a.get("space"),
                "index": a.get("index"),
                "focused": bool(a.get("focused")),
            }
            for a in (ctx.get("agents") or [])
            if isinstance(a, dict)
        ],
        "focused": ctx.get("focused") or {},
        "mods": list(ctx.get("mods") or []),
        "allowed_commands": sorted(ALLOWED_HERDR_COMMANDS),
        "allowed_terminal_open_argv0": sorted(ALLOWED_TERMINAL_OPEN_ARGVS),
    }


def _apply_llm_decision(
    raw_obj: dict[str, Any],
    transcript: str,
    context: dict[str, Any],
    route_mode: str,
    source_label: str,
) -> dict[str, Any]:
    mode = route_mode if route_mode in ALLOWED_ROUTE_MODES else "auto"
    if mode == "dictate":
        out_text = str(raw_obj.get("text") or transcript).strip()
        return _decision("dictate", text=out_text, reason=f"{source_label} dictate mode", transcript=transcript)

    if mode == "workflow":
        out_text = str(raw_obj.get("text") or transcript).strip()
        return _decision("workflow", text=out_text, reason=f"{source_label} workflow mode", transcript=transcript)

    intent = str(raw_obj.get("intent") or "").strip().lower()
    terminal = raw_obj.get("terminal")
    terminal_str = str(terminal).strip() if isinstance(terminal, str) and terminal.strip() else None
    text = str(raw_obj.get("text") or "").strip()
    reason = str(raw_obj.get("reason") or source_label).strip()

    if intent == "interrupt":
        return _decision("interrupt", terminal=terminal_str, text="", reason=reason, transcript=transcript)

    if intent == "workflow" and mode == "auto":
        return _decision("workflow", terminal=terminal_str, text=text or transcript, reason=reason, transcript=transcript)

    if intent == "command":
        cmd_name = raw_obj.get("command")
        cmd_args = dict(raw_obj.get("args")) if isinstance(raw_obj.get("args"), dict) else {}
        if cmd_name == "space.select" and not cmd_args.get("id") and not cmd_args.get("index") and cmd_args.get("name"):
            sp = _match_space(str(cmd_args["name"]), context)
            if sp is not None:
                cmd_args = {"id": sp["id"]} if sp.get("id") else {"index": sp.get("index", 1)}
        elif cmd_name == "tab.select" and not cmd_args.get("id") and not cmd_args.get("index") and cmd_args.get("name"):
            tb = _match_tab(str(cmd_args["name"]), context)
            if tb is not None:
                cmd_args = {"id": tb["id"]} if tb.get("id") else {"index": tb.get("index", 1)}
        validated = _validate_command_and_args(cmd_name, cmd_args)
        if validated is not None:
            cmd, args = validated
            return _decision(
                "command",
                command=cmd,
                args=args,
                terminal=terminal_str,
                text="",
                reason=reason,
                transcript=transcript,
            )

    if intent == "dictate" and mode == "auto":
        det = parse_deterministic_command(transcript, context, route_mode=mode)
        if det["intent"] in {"command", "interrupt", "workflow"}:
            det["transcript"] = transcript
            return det
        out_text = text or transcript
        if out_text:
            return _decision(
                "dictate",
                terminal=terminal_str or det.get("terminal"),
                text=out_text,
                reason=reason,
                transcript=transcript,
            )

    fallback = parse_deterministic_command(transcript, context, route_mode=mode)
    fallback["transcript"] = transcript
    return fallback


def transcribe_and_route_gemini(
    wav_bytes: bytes,
    context: Optional[dict[str, Any]],
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    route_mode: str = "auto",
    http_post: Optional[Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Transcribe WAV audio and route via Gemini generateContent API with allowlist validation."""
    if not api_key or not api_key.strip():
        raise ValueError("Gemini API key is required")
    if not wav_bytes:
        return _decision("noop", reason="empty audio", transcript="")

    ctx = context if isinstance(context, dict) else {}
    mode = route_mode if route_mode in ALLOWED_ROUTE_MODES else "auto"
    summary = _summarize_context_for_prompt(ctx)

    prompt = (
        "You are a voice-command router for Herdr terminal multiplexer.\n"
        f"Current route_mode={mode}. Live context:\n{json.dumps(summary)}\n\n"
        "Listen to the audio. Return ONLY a JSON object with keys:\n"
        '{"transcript": string, "intent": "command"|"dictate"|"interrupt"|"workflow"|"noop", '
        '"command": string|null, "args": object, "terminal": string|null, "text": string, "reason": string}.\n'
        "Rules:\n"
        "- command MUST be in allowed_commands or null.\n"
        "- For terminal.open, argv[0] MUST be in allowed_terminal_open_argv0.\n"
        "- If route_mode=='dictate', always use intent='dictate' with full text.\n"
        "- If route_mode=='workflow', always use intent='workflow' with full text.\n"
        "- If route_mode=='commands' and audio is not a UI command/interrupt, use intent='noop'.\n"
        "- In route_mode=='auto', use intent='workflow' for multi-stage goals, spawning factories, "
        "fixing releases/decisions, or chaining multiple Herdr/Factory steps.\n"
        "- If user says dictate/say/ask/tell/send to <agent>, use intent='dictate' and set terminal when matched."
    )

    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inlineData": {
                            "mimeType": "audio/wav",
                            "data": base64.b64encode(wav_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.1,
        },
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key.strip(),
    }
    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    poster = http_post or _default_http_post
    resp = poster(url, payload, headers)

    text_out = ""
    candidates = resp.get("candidates") if isinstance(resp, dict) else None
    if isinstance(candidates, list) and candidates:
        content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
        parts = content.get("parts") if isinstance(content, dict) else None
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    text_out = part["text"]
                    break

    if not text_out:
        return _decision("noop", reason="empty Gemini response", transcript="")

    try:
        parsed = json.loads(_strip_json_fences(text_out))
    except json.JSONDecodeError:
        transcript = text_out.strip()
        det = parse_deterministic_command(transcript, ctx, route_mode=mode)
        det["transcript"] = transcript
        return det

    if not isinstance(parsed, dict):
        return _decision("noop", reason="invalid Gemini JSON shape", transcript="")

    transcript = str(parsed.get("transcript") or parsed.get("text") or "").strip()
    if not transcript:
        return _decision("noop", reason="empty Gemini transcript", transcript="")

    return _apply_llm_decision(parsed, transcript, ctx, mode, "gemini")


def route_text_with_flash(
    transcript: str,
    context: Optional[dict[str, Any]],
    route_mode: str = "auto",
    http_post: Optional[Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]] = None,
) -> Optional[dict[str, Any]]:
    """Optional text-only LLM fallback using OpenCode Go deepseek-v4.1-flash."""
    raw = str(transcript or "").strip()
    mode = route_mode if route_mode in ALLOWED_ROUTE_MODES else "auto"
    if not raw or mode == "dictate":
        return None
    api_key = resolve_opencode_go_api_key()
    if not api_key:
        return None

    ctx = context if isinstance(context, dict) else {}
    summary = _summarize_context_for_prompt(ctx)
    payload = {
        "model": OPENCODE_GO_MODEL,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": (
                    "Route Herdr voice transcript to JSON: "
                    '{"intent":"command"|"dictate"|"interrupt"|"workflow"|"noop","command":string|null,'
                    '"args":object,"terminal":string|null,"text":string,"reason":string}. '
                    "Use intent='workflow' for multi-stage goals, building features, fixing bugs/releases, "
                    "spawning factories, or inspecting+acting across Herdr and Factory. "
                    f"Context: {json.dumps(summary)}"
                ),
            },
            {"role": "user", "content": raw},
        ],
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "opencode/1.0",
        "x-opencode-session": "herdr-voice-router",
    }
    poster = http_post or _default_http_post
    try:
        resp = poster(OPENCODE_GO_URL, payload, headers)
        choices = resp.get("choices") if isinstance(resp, dict) else None
        if not isinstance(choices, list) or not choices:
            return None
        content = choices[0].get("message", {}).get("content", "")
        if not isinstance(content, str) or not content.strip():
            return None
        parsed = json.loads(_strip_json_fences(content))
        if not isinstance(parsed, dict):
            return None
        return _apply_llm_decision(parsed, raw, ctx, mode, "flash")
    except (urllib.error.URLError, ValueError, json.JSONDecodeError, OSError):
        return None


_HERDR_COMMAND_DESCRIPTIONS: dict[str, str] = {
    "space.select": "Select or switch to a specific workspace/space by name or index",
    "space.next": "Switch to the next workspace/space",
    "space.prev": "Switch to the previous workspace/space",
    "space.new": "Create or open a new workspace/space",
    "space.close": "Close or delete the current workspace/space",
    "space.rename": "Rename the current workspace/space",
    "tab.select": "Select or switch to a specific tab by name or index",
    "tab.next": "Switch to the next tab",
    "tab.prev": "Switch to the previous tab",
    "tab.new": "Create or open a new tab",
    "tab.close": "Close the current tab",
    "tab.rename": "Rename the current tab",
    "tab.settle": "Settle or park the current tab",
    "tab.unsettle": "Unsettle or restore a settled tab",
    "pane.split": "Split the current pane right (side-by-side) or down (stacked)",
    "pane.close": "Close the current pane",
    "pane.focus": "Focus a pane",
    "pane.go": "Move pane focus left, right, up, or down",
    "pane.zoom": "Toggle zoom/maximize on the current pane",
    "pane.swap": "Swap the current pane with an adjacent pane",
    "pane.rename": "Rename the current pane",
    "agent.next": "Switch focus to the next coding agent",
    "agent.prev": "Switch focus to the previous coding agent",
    "agent.select": "Select a coding agent by 1-based index",
    "agent.focus": "Focus a specific named coding agent",
    "mod.open": "Open a Herdr mod/panel (picker, factory-hq, factory-decisions, factory-deployments, voice-control)",
    "overlay.close": "Close or dismiss the current overlay or modal dialog",
    "layout.toggle": "Toggle a layout panel such as the sidebar",
    "app.palette": "Open the command palette",
    "app.settings": "Open Herdr settings or preferences",
    "app.zoom_in": "Zoom in / increase UI size",
    "app.zoom_out": "Zoom out / decrease UI size",
    "app.zoom_reset": "Reset UI zoom to default",
    "terminal.open": "Launch an allowed terminal tool: lazygit, k9s, or factory-ctl",
    "terminal.search": "Search inside the active terminal",
    "terminal.scroll": "Scroll the active terminal up, down, to top, or to bottom",
}

_CONFIRM_PHRASES: frozenset[str] = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "confirm",
        "confirmed",
        "do it",
        "go ahead",
        "proceed",
        "ok",
        "okay",
        "sure",
        "affirmative",
        "execute",
        "approve",
        "yes please",
        "confirm it",
        "confirm that",
        "yes do it",
        "yes go ahead",
        "yeah go ahead",
        "yes confirm",
        "yeah do it",
        "ok do it",
        "okay do it",
    }
)

_CANCEL_PHRASES: frozenset[str] = frozenset(
    {
        "no",
        "nope",
        "nah",
        "cancel",
        "abort",
        "stop",
        "dont",
        "don t",
        "do not",
        "never mind",
        "nevermind",
        "reject",
        "deny",
        "no thanks",
        "skip",
        "negative",
        "cancel it",
        "cancel that",
        "abort that",
        "stop that",
        "no cancel",
        "no stop",
        "no don t",
        "no dont",
    }
)


def _jev_post_adapter(
    url: str,
    payload: dict[str, Any],
    api_key: str,
    timeout_s: float,
) -> dict[str, Any]:
    """Post JSON to Jev via _default_http_post (SOCKS-safe) and map errors to Jev exceptions."""
    jg = load_jevgate()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    try:
        return _default_http_post(url, payload, headers, timeout=timeout_s)
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read().decode("utf-8", "replace")
        except Exception:
            text = ""
        raise jg.JevHttpError(exc.code, text) from None
    except (TimeoutError, subprocess.TimeoutExpired):
        raise jg.JevTransportError("timeout") from None
    except urllib.error.URLError as exc:
        reason = (
            "timeout"
            if isinstance(exc.reason, TimeoutError) or "timed out" in str(exc.reason).lower()
            else "transport"
        )
        raise jg.JevTransportError(reason) from None
    except OSError:
        raise jg.JevTransportError("transport") from None
    except RuntimeError as exc:
        msg = str(exc)
        m_http = re.match(r"^HTTP\s+(\d{3}):\s*(.*)$", msg, flags=re.DOTALL)
        if m_http:
            raise jg.JevHttpError(int(m_http.group(1)), m_http.group(2)) from None
        if msg.startswith("curl HTTP POST failed (28)") or "timed out" in msg.lower():
            raise jg.JevTransportError("timeout") from None
        raise jg.JevTransportError("transport") from None


def _extract_positive_int_from_text(raw_text: str) -> Optional[int]:
    for tok in _normalize_text(raw_text).split():
        val = _parse_positive_int(tok)
        if val is not None:
            return val
    return None


def _extract_named_arg_from_text(raw_text: str) -> str:
    m = re.search(r"\b(?:to|as|called|named)\s+(.+?)$", raw_text.strip(), flags=re.IGNORECASE)
    if not m:
        return ""
    return m.group(1).strip().strip("\"'`.,!?")


def _build_jev_state_and_maps(
    transcript: str,
    context: Optional[dict[str, Any]],
    route_mode: str,
    max_options: int,
) -> tuple[
    dict[str, Any],
    dict[str, tuple[str, dict[str, Any]]],
    dict[str, tuple[str, dict[str, Any]]],
    dict[str, tuple[str, dict[str, Any]]],
    dict[str, str],
]:
    ctx = context if isinstance(context, dict) else {}
    spaces_in = [s for s in (ctx.get("spaces") or []) if isinstance(s, dict)]
    tabs_in = [t for t in (ctx.get("tabs") or []) if isinstance(t, dict)]
    agents_in = [a for a in (ctx.get("agents") or []) if isinstance(a, dict)]
    mods_in = [str(m).strip() for m in (ctx.get("mods") or []) if isinstance(m, str) and m.strip()]

    spaces_clean = [
        {
            "id": s.get("id"),
            "name": s.get("name"),
            "index": s.get("index"),
            "focused": bool(s.get("focused")),
        }
        for s in spaces_in
    ]
    tabs_clean = [
        {
            "id": t.get("id"),
            "name": t.get("name"),
            "index": t.get("index"),
            "focused": bool(t.get("focused")),
        }
        for t in tabs_in
    ]
    agents_clean = [
        {
            "terminal": a.get("terminal"),
            "name": a.get("name"),
            "space": a.get("space"),
            "index": a.get("index"),
            "focused": bool(a.get("focused")),
        }
        for a in agents_in
    ]
    state_obj = {
        "transcript": transcript,
        "route_mode": route_mode,
        "focused": ctx.get("focused") if isinstance(ctx.get("focused"), dict) else {},
        "spaces": spaces_clean,
        "tabs": tabs_clean,
        "agents": agents_clean,
        "mods": mods_in,
    }

    space_opts: dict[str, tuple[str, dict[str, Any]]] = {}
    for idx, sp in enumerate(spaces_clean[:max_options], start=1):
        sp_id = str(sp.get("id") or "").strip()
        sp_name = str(sp.get("name") or "").strip()
        key = sp_id if (sp_id and sp_id not in space_opts) else f"space_{idx}"
        desc = f"{sp_name or key} (index {sp.get('index', idx)}, id {sp_id or key})"
        space_opts[key] = (desc, sp)

    tab_opts: dict[str, tuple[str, dict[str, Any]]] = {}
    for idx, tb in enumerate(tabs_clean[:max_options], start=1):
        tb_id = str(tb.get("id") or "").strip()
        tb_name = str(tb.get("name") or "").strip()
        key = tb_id if (tb_id and tb_id not in tab_opts) else f"tab_{idx}"
        desc = f"{tb_name or key} (index {tb.get('index', idx)}, id {tb_id or key})"
        tab_opts[key] = (desc, tb)

    agent_opts: dict[str, tuple[str, dict[str, Any]]] = {}
    for idx, ag in enumerate(agents_clean[:max_options], start=1):
        term = str(ag.get("terminal") or "").strip()
        ag_name = str(ag.get("name") or "").strip()
        ag_space = str(ag.get("space") or "").strip()
        key = term if (term and term not in agent_opts) else f"agent_{idx}"
        desc = f"{ag_name or key} in space {ag_space or 'unknown'} (terminal {term or key}, index {ag.get('index', idx)})"
        agent_opts[key] = (desc, ag)

    alias_by_mod: dict[str, list[str]] = {}
    for alias, canonical in _MOD_ALIASES.items():
        if alias != canonical:
            alias_by_mod.setdefault(canonical, []).append(alias)
    mod_opts: dict[str, str] = {}
    for mod_name in mods_in[:max_options]:
        if mod_name in mod_opts:
            continue
        aliases = alias_by_mod.get(mod_name, [])
        mod_opts[mod_name] = f"{mod_name} (aliases: {', '.join(aliases)})" if aliases else mod_name

    return state_obj, space_opts, tab_opts, agent_opts, mod_opts


def _build_jev_meta(verdict: Any, jg: Any) -> dict[str, Any]:
    probs: dict[str, Any] = {}
    for qname, ans in verdict.answers.items():
        if isinstance(ans, jg.Noul):
            probs[qname] = round(ans.p, 4)
        elif isinstance(ans, jg.Choice):
            probs[qname] = {
                "option": ans.option,
                "p": round(ans.p, 4),
                "confidence": round(ans.confidence, 4),
            }
        elif isinstance(ans, jg.Unsure):
            probs[qname] = {"unsure": ans.reason}
    return {
        "model": verdict.meta.get("model"),
        "model_version": verdict.meta.get("model_version"),
        "latency_ms": verdict.meta.get("latency_ms"),
        "input_tokens": verdict.meta.get("input_tokens"),
        "cost_usd": verdict.meta.get("cost_usd"),
        "unsure": verdict.meta.get("unsure"),
        "probabilities": probs,
    }


def _resolve_matched_agent_terminal(verdict: Any, agent_opts: dict[str, tuple[str, dict[str, Any]]]) -> Optional[str]:
    names_ag = verdict.answers.get("names_specific_agent")
    target_ag = verdict.answers.get("target_agent")
    if names_ag is None or target_ag is None or names_ag.at(0.70) is not True:
        return None
    ag_key = target_ag.at(0.70)
    if ag_key and ag_key in agent_opts:
        term = str(agent_opts[ag_key][1].get("terminal") or "").strip()
        if term:
            return term
    return None


def route_text_with_jev(
    transcript: str,
    context: Optional[dict[str, Any]],
    *,
    route_mode: str = "auto",
    api_key: Optional[str] = None,
    model: str | None = None,
    intent_gate: float = 0.70,
    destructive_gate: float = 0.85,
    jev_client: Any = None,
) -> Optional[dict[str, Any]]:
    """Route an unmatched transcript via TypeSafe Jev Decision API (one parallel ask call)."""
    raw = str(transcript or "").strip()
    mode = str(route_mode or "auto").strip().lower()
    if mode not in ALLOWED_ROUTE_MODES:
        mode = "auto"
    if not raw or mode == "dictate":
        return None

    jg = load_jevgate()
    if jev_client is None:
        resolved_key = api_key.strip() if isinstance(api_key, str) else resolve_typesafe_api_key()
        if not resolved_key:
            return None
        try:
            client = jg.Jev(
                resolved_key,
                model=resolve_jev_model(model),
                post=_jev_post_adapter,
                breaker=jg.shared_breaker("voice-control-jev"),
            )
        except jg.JevConfigError:
            return None
    else:
        client = jev_client

    ctx = context if isinstance(context, dict) else {}
    state_obj, space_opts, tab_opts, agent_opts, mod_opts = _build_jev_state_and_maps(
        raw,
        ctx,
        mode,
        jg.MAX_CHOICE_OPTIONS,
    )
    rendered_state = json.dumps(state_obj, ensure_ascii=False, sort_keys=True)
    rendered_state, _ = jg.trim(
        rendered_state,
        budget_tokens=jg.STATE_TOKEN_LIMIT,
        reserve_tokens=jg.QUESTION_RESERVE_TOKENS,
    )

    cmd_criteria = {cmd: _HERDR_COMMAND_DESCRIPTIONS.get(cmd, cmd) for cmd in sorted(ALLOWED_HERDR_COMMANDS)}
    questions: dict[str, Any] = {
        "is_ui_command": jg.noul(
            "Is `transcript` asking to control the Herdr terminal UI — such as switching, creating, renaming, "
            "or closing workspaces/spaces, tabs, or panes, focusing agents, opening mods/overlays, toggling the "
            "sidebar, zooming, palette, settings, or terminal tools like lazygit/k9s/factory-ctl/search/scroll — "
            "even when phrased politely like 'can you ...' or 'please ...'?"
        ),
        "is_agent_interrupt": jg.noul(
            "Is `transcript` asking to stop, cancel, abort, or interrupt a running coding agent rather than "
            "closing a UI workspace/space/tab/pane or dictating a coding task?"
        ),
        "is_dictation_to_agent": jg.noul(
            "Is `transcript` a simple single-pane message or prose prompt meant to be typed directly into the "
            "focused coding agent terminal, rather than a UI command, an interrupt, or a multi-stage workflow/"
            "factory orchestration request?"
        ),
        "is_multi_step_workflow": jg.noul(
            "Is `transcript` a multi-stage agentic workflow, factory orchestration, or goal-oriented job for "
            "Herdr-App + Agent Factory — such as spawning a new factory, delegating a feature or bugfix, "
            "checking deployments/decisions/terminals and acting on them, or chaining multiple Herdr steps — "
            "rather than a single 1-step UI command or simple single-pane dictation?"
        ),
        "ui_command": jg.choice(
            "Which Herdr UI command does `transcript` request?",
            cmd_criteria,
        ),
        "direction": jg.choice(
            "Which cardinal direction does `transcript` specify for pane navigation or swap?",
            {"left": "Left", "right": "Right", "up": "Up", "down": "Down"},
        ),
        "split_direction": jg.choice(
            "Which pane split direction does `transcript` specify?",
            {
                "right": "Split right (side-by-side / vertical split)",
                "down": "Split down (stacked / horizontal split)",
            },
        ),
        "terminal_tool": jg.choice(
            "Which allowed terminal tool does `transcript` ask to open?",
            {
                "factory-ctl": "Open factory-ctl / Agent Factory control",
                "k9s": "Open k9s Kubernetes UI",
                "lazygit": "Open lazygit Git TUI",
            },
        ),
        "scroll_action": jg.choice(
            "Which terminal scroll action does `transcript` request?",
            {
                "up": "Scroll up half a page",
                "down": "Scroll down half a page",
                "top": "Scroll to top of terminal buffer",
                "bottom": "Scroll to bottom of terminal buffer",
            },
        ),
        "is_explicit_destructive_intent": jg.noul(
            "Does `transcript` explicitly and unambiguously ask to close a space, tab, or pane, or stop/interrupt/"
            "abort a coding agent, with no ambiguity or indirect phrasing?"
        ),
    }

    if space_opts:
        questions["names_specific_space"] = jg.noul(
            "Does `transcript` name or refer to a specific workspace/space in `spaces`?"
        )
        questions["target_space"] = jg.choice(
            "Which space in `spaces` does `transcript` refer to?",
            {k: desc for k, (desc, _) in space_opts.items()},
        )
    if tab_opts:
        questions["names_specific_tab"] = jg.noul(
            "Does `transcript` name or refer to a specific tab in `tabs`?"
        )
        questions["target_tab"] = jg.choice(
            "Which tab in `tabs` does `transcript` refer to?",
            {k: desc for k, (desc, _) in tab_opts.items()},
        )
    if agent_opts:
        questions["names_specific_agent"] = jg.noul(
            "Does `transcript` name or refer to a specific coding agent or terminal in `agents`?"
        )
        questions["target_agent"] = jg.choice(
            "Which agent in `agents` does `transcript` refer to?",
            {k: desc for k, (desc, _) in agent_opts.items()},
        )
    if mod_opts:
        questions["names_specific_mod"] = jg.noul(
            "Does `transcript` name or refer to a specific Herdr mod in `mods`?"
        )
        questions["target_mod"] = jg.choice(
            "Which mod in `mods` does `transcript` refer to?",
            mod_opts,
        )

    verdict = client.ask(rendered_state, questions, schema_version=1)
    if not verdict.ok:
        return None

    jev_meta = _build_jev_meta(verdict, jg)
    is_cmd = verdict["is_ui_command"].at(intent_gate)
    is_int = verdict["is_agent_interrupt"].at(intent_gate)
    is_dict = verdict["is_dictation_to_agent"].at(intent_gate)
    wf_ans = verdict.answers.get("is_multi_step_workflow") if hasattr(verdict, "answers") else None
    is_wf = wf_ans.at(intent_gate) if wf_ans is not None else None

    true_intents = [
        name
        for name, flag in (
            ("command", is_cmd),
            ("interrupt", is_int),
            ("dictate", is_dict),
            ("workflow", is_wf),
        )
        if flag is True
    ]
    if len(true_intents) != 1:
        return None
    chosen = true_intents[0]

    matched_terminal = _resolve_matched_agent_terminal(verdict, agent_opts)
    explicit_destructive = verdict["is_explicit_destructive_intent"].at(destructive_gate) is True

    if chosen == "workflow":
        if mode == "commands":
            return None
        dec = _decision(
            "workflow",
            terminal=matched_terminal,
            text=raw,
            reason="jev multi-step workflow",
            transcript=raw,
        )
        dec["router"] = "jev"
        dec["needs_confirm"] = False
        dec["jev_meta"] = jev_meta
        return dec

    if chosen == "interrupt":
        dec = _decision(
            "interrupt",
            terminal=matched_terminal,
            text="",
            reason="jev interrupt",
            transcript=raw,
        )
        dec["router"] = "jev"
        dec["needs_confirm"] = not explicit_destructive
        dec["jev_meta"] = jev_meta
        return dec

    if chosen == "dictate":
        if mode == "commands":
            return None
        dec = _decision(
            "dictate",
            terminal=matched_terminal,
            text=raw,
            reason="jev dictate",
            transcript=raw,
        )
        dec["router"] = "jev"
        dec["needs_confirm"] = False
        dec["jev_meta"] = jev_meta
        return dec

    cmd = verdict["ui_command"].at(intent_gate)
    if cmd is None:
        return None

    args: dict[str, Any] = {}
    if cmd == "pane.split":
        split_dir = verdict["split_direction"].at(intent_gate)
        if split_dir:
            args["direction"] = split_dir
    elif cmd in {"pane.go", "pane.swap"}:
        dir_val = verdict["direction"].at(intent_gate)
        if dir_val:
            args["direction"] = dir_val
    elif cmd == "terminal.open":
        tool = verdict["terminal_tool"].at(intent_gate)
        if tool:
            args["argv"] = [tool]
    elif cmd == "terminal.scroll":
        scroll_act = verdict["scroll_action"].at(intent_gate)
        if scroll_act == "up":
            args["pages"] = -0.5
        elif scroll_act == "down":
            args["pages"] = 0.5
        elif scroll_act == "top":
            args["to"] = "top"
        elif scroll_act == "bottom":
            args["to"] = "bottom"
        else:
            return None
    elif cmd == "layout.toggle":
        args["id"] = "sidebar"
    elif cmd == "mod.open":
        names_mod = verdict.answers.get("names_specific_mod")
        target_mod = verdict.answers.get("target_mod")
        if names_mod is not None and target_mod is not None and names_mod.at(0.70) is True:
            mod_opt = target_mod.at(0.70)
            if mod_opt:
                args["name"] = mod_opt
        if not args.get("name"):
            resolved_mod = _resolve_mod_name(raw, ctx)
            if resolved_mod:
                args["name"] = resolved_mod
    elif cmd == "space.select":
        names_sp = verdict.answers.get("names_specific_space")
        target_sp = verdict.answers.get("target_space")
        if names_sp is not None and target_sp is not None and names_sp.at(0.70) is True:
            sp_key = target_sp.at(0.70)
            if sp_key and sp_key in space_opts:
                sp = space_opts[sp_key][1]
                args = {"id": sp["id"]} if sp.get("id") else {"index": sp.get("index", 1)}
        if not args:
            idx = _extract_positive_int_from_text(raw)
            if idx is not None:
                args["index"] = idx
    elif cmd == "tab.select":
        names_tb = verdict.answers.get("names_specific_tab")
        target_tb = verdict.answers.get("target_tab")
        if names_tb is not None and target_tb is not None and names_tb.at(0.70) is True:
            tb_key = target_tb.at(0.70)
            if tb_key and tb_key in tab_opts:
                tb = tab_opts[tb_key][1]
                args = {"id": tb["id"]} if tb.get("id") else {"index": tb.get("index", 1)}
        if not args:
            idx = _extract_positive_int_from_text(raw)
            if idx is not None:
                args["index"] = idx
    elif cmd == "agent.select":
        names_ag = verdict.answers.get("names_specific_agent")
        target_ag = verdict.answers.get("target_agent")
        if names_ag is not None and target_ag is not None and names_ag.at(0.70) is True:
            ag_key = target_ag.at(0.70)
            if ag_key and ag_key in agent_opts:
                ag_idx = agent_opts[ag_key][1].get("index")
                if isinstance(ag_idx, int) and ag_idx >= 1:
                    args["index"] = ag_idx
        if not args:
            idx = _extract_positive_int_from_text(raw)
            if idx is not None:
                args["index"] = idx
    elif cmd == "agent.focus":
        if matched_terminal:
            args["terminal"] = matched_terminal
    elif cmd in {"space.new", "tab.new", "space.rename", "tab.rename", "pane.rename"}:
        named = _extract_named_arg_from_text(raw)
        if named:
            args["name"] = named

    validated = _validate_command_and_args(cmd, args)
    if validated is None:
        return None
    clean_cmd, clean_args = validated

    needs_confirm = (not explicit_destructive) if clean_cmd in DESTRUCTIVE_HERDR_COMMANDS else False
    dec = _decision(
        "command",
        command=clean_cmd,
        args=clean_args,
        terminal=None,
        text="",
        reason=f"jev {clean_cmd}",
        transcript=raw,
    )
    dec["router"] = "jev"
    dec["needs_confirm"] = needs_confirm
    dec["jev_meta"] = jev_meta
    return dec


def classify_confirm_reply(
    transcript: str,
    *,
    api_key: Optional[str] = None,
    model: str | None = None,
    jev_client: Any = None,
) -> str:
    """Classify a confirmation reply into 'confirm', 'cancel', or 'unclear'."""
    raw = str(transcript or "").strip()
    norm = _normalize_text(raw)
    if not norm:
        return "unclear"

    if norm in _CONFIRM_PHRASES:
        return "confirm"
    if norm in _CANCEL_PHRASES:
        return "cancel"

    jg = load_jevgate()
    if jev_client is None:
        resolved_key = api_key.strip() if isinstance(api_key, str) else resolve_typesafe_api_key()
        if not resolved_key:
            return "unclear"
        try:
            client = jg.Jev(
                resolved_key,
                model=resolve_jev_model(model),
                post=_jev_post_adapter,
                breaker=jg.shared_breaker("voice-control-jev"),
            )
        except jg.JevConfigError:
            return "unclear"
    else:
        client = jev_client

    state_str = json.dumps({"reply": raw}, ensure_ascii=False, sort_keys=True)
    questions = {
        "is_confirming": jg.noul(
            "Is `reply` a clear affirmative confirmation to proceed with a pending destructive action "
            "(such as yes, go ahead, do it, confirmed)?"
        ),
        "is_canceling": jg.noul(
            "Is `reply` a clear refusal or cancellation of a pending destructive action "
            "(such as no, cancel, stop, abort, never mind, don't do it)?"
        ),
    }
    verdict = client.ask(state_str, questions, schema_version=1)
    if not verdict.ok:
        return "unclear"

    conf = verdict["is_confirming"].at(0.75)
    canc = verdict["is_canceling"].at(0.75)
    if conf is True and canc is False:
        return "confirm"
    if canc is True and conf is False:
        return "cancel"
    return "unclear"
