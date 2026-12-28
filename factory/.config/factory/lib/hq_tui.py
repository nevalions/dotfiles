"""Interactive stdlib curses TUI for factory-ctl beads-watch (Dash / Beads / Stats / Lanes / Graphs / Releases)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import curses
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
import os
import re
from pathlib import Path
import shutil
import textwrap
import threading
import time
from typing import Any, Callable, Sequence

from .artifacts import FACTORY_DIR_NAME, read_json
from .controller import parse_decision_options
from .hq_snapshot import (
    build_config_snapshot,
    build_lane_decision_states,
    build_pending_decisions,
    build_recent_decisions,
    load_decision_events,
    merge_decision_events,
)
from .beads import (
    BeadDetail,
    BeadIssue,
    canonical_repo_name,
    format_epoch_timestamp,
    format_iso_timestamp,
    format_updated_date,
    get_bead_detail,
    summarize_bd_error,
)
from .dashboard import (
    LANE_FILTER_MODES,
    LANE_SORT_MODES,
    PIPELINE_STAGES,
    STAGE_SHORT,
    AttentionItem,
    attention_key,
    clamp_segments,
    collect_attention,
    describe_lane_status,
    filter_and_sort_lanes,
    is_lane_active,
    is_lane_slot_active,
    lane_pane_statuses,
    render_dashboard,
    summarize_lane_statuses,
)
from .experiments import load_experiments_config
from .fleet import (
    DEFAULT_MAX_LANES,
    FleetConfig,
    RemoteHostSnapshot,
    _alert_from_dict,
    _bead_from_dict,
    _event_from_dict,
    _lane_from_dict,
    _progress_from_dict,
    _release_from_dict,
    enrich_fleet_agents,
    format_agent_summary_line,
    load_fleet_config,
    merge_beads_snapshots,
    resolve_fleet_max_lanes,
    split_machine_key,
    summarize_fleet_agents,
)
from .kube_watch import load_kube_watch_config
from .graphs import render_graphs_segments
from .jev_questions import DEFAULT_CALIBRATION_LOG
from .ledger import (
    AlertRecord,
    EventRecord,
    FactoryLedger,
    LaneRecord,
    ProactiveProposalRecord,
    ReleaseRecord,
    SkillAttemptTotalRecord,
    SkillEvaluationRecord,
    SkillObservationRecord,
    TokenUsageRecord,
    extract_alert_bead_refs,
)
from .proactive import (
    ProactiveConfig,
    build_autospawn_repos,
    load_proactive_config,
    save_proactive_config,
    update_proactive_repo_policy,
)
from .progress import ProgressSnapshot, _fmt_age, resolve_lane_progress
from .releases import ReleaseWatcher, ReleasesConfig, load_releases_config
from .skills_report import SORT_MODES as SKILL_SORT_MODES
from .skills_report import compute_skills_report, render_skills_segments
from .stats import BREAKDOWN_DIMENSIONS, compute_stats, parse_since, render_compact_kpis
from .stats_view import render_stats_segments
from .telemetry import DEFAULT_AGY_BRAIN_DIR
from .tui_kit import empty_state, fact_grid, grid, page_header, summary_segments, toolbar

TABS: tuple[str, ...] = ("dash", "beads", "stats", "lanes", "graphs", "releases", "skills", "decisions", "repos", "config", "agents")
TAB_KEYS: dict[str, str] = {
    "0": "dash",
    "1": "beads",
    "2": "stats",
    "3": "lanes",
    "4": "graphs",
    "5": "releases",
    "6": "skills",
    "7": "decisions",
    "8": "repos",
    "9": "config",
    "A": "agents",
}
TAB_KEY_BY_ID: dict[str, str] = {tab_id: key for key, tab_id in TAB_KEYS.items()}
TAB_LABELS: dict[str, tuple[str, str, str]] = {
    "dash": ("Dash", "Dash", "D"),
    "beads": ("Beads", "Bds", "B"),
    "stats": ("Stats", "Sts", "S"),
    "lanes": ("Lanes", "Lns", "L"),
    "graphs": ("Graphs", "Grf", "G"),
    "releases": ("Releases", "Rel", "R"),
    "skills": ("Skills", "Skl", "K"),
    "decisions": ("Decisions", "Dec", "X"),
    "repos": ("Repos", "Rps", "P"),
    "config": ("Config", "Cfg", "C"),
    "agents": ("Agents", "Agnt", "A"),
}
AGENTS_FILTER_MODES: tuple[str, ...] = ("all", "working", "factory", "personal", "blocked")
REPO_FILTER_MODES: tuple[str, ...] = ("all", "enabled", "prioritized", "disabled")
EVENT_FEED_WINDOW_SECONDS = 7 * 86400
EVENT_FEED_LIMIT = 40
SINCE_OPTIONS: tuple[str, ...] = ("all", "24h", "7d", "30d", "today")
GROUP_BY_OPTIONS: tuple[str, ...] = BREAKDOWN_DIMENSIONS
SKILL_SOURCE_FILTERS: tuple[str, ...] = ("all", "live", "eval", "fixture")
VALID_STYLES: frozenset[str] = frozenset(
    {
        "normal",
        "header",
        "tab_active",
        "tab_inactive",
        "tab_key",
        "key",
        "selected",
        "muted",
        "detail",
        "accent",
        "error",
        "warn",
        "ok",
        "divider",
    }
)


@dataclass(frozen=True)
class RenderedLine:
    """Single styled line produced by the pure TUI layout engine."""

    text: str
    style: str = "normal"
    segments: tuple[tuple[str, str], ...] = ()


def _empty_beads_snapshot() -> dict[str, Any]:
    return {
        "repos_scanned": 0,
        "repos_with_beads": 0,
        "repo_paths": [],
        "issues": [],
        "status_counts": {},
        "errors": {},
    }


@dataclass
class HqTuiState:
    """Mutable UI state for the interactive HQ TUI."""

    active_tab: str = "beads"
    beads_snapshot: dict[str, Any] = field(default_factory=_empty_beads_snapshot)
    selected_key: tuple[str, str] | None = None
    expanded_keys: set[tuple[str, str]] = field(default_factory=set)
    detail_cache: dict[tuple[str, str], BeadDetail] = field(default_factory=dict)
    detail_errors: dict[tuple[str, str], str] = field(default_factory=dict)
    detail_loading: set[tuple[str, str]] = field(default_factory=set)
    beads_scroll: int = 0
    search_query: str = ""
    search_mode: bool = False
    status_filter: str | None = None
    repo_filter: str | None = None

    stats_report: dict[str, Any] | None = None
    since_index: int = 0
    group_by_index: int = 0
    stats_scroll: int = 0
    graphs_scroll: int = 0

    lanes: list[LaneRecord] = field(default_factory=list)
    wiki_lock: dict[str, Any] | None = None
    wiki_queue: dict[str, Any] | None = None
    active_gates: dict[str, bool] = field(default_factory=dict)
    selected_lane_id: str | None = None
    expanded_lanes: set[str] = field(default_factory=set)
    lane_events_cache: dict[str, list[EventRecord]] = field(default_factory=dict)
    lane_events_loading: set[str] = field(default_factory=set)
    lane_progress: dict[str, ProgressSnapshot] = field(default_factory=dict)
    lanes_scroll: int = 0
    lanes_filter: str = "all"
    lanes_sort_index: int = 0
    lanes_repo_filter: str | None = None
    lanes_search_query: str = ""
    lanes_search_mode: bool = False
    lanes_show_kpis: bool = True

    releases: list[ReleaseRecord] = field(default_factory=list)
    selected_release_id: str | None = None
    expanded_releases: set[str] = field(default_factory=set)
    releases_scroll: int = 0
    pending_release_action: tuple[str, str] | None = None

    dash_selected: int = 0
    dash_scroll: int = 0
    expanded_attention: set[str] = field(default_factory=set)
    pending_alert_action: tuple[str, str] | None = None
    decision_mode: bool = False
    decision_target_alert_id: str = ""
    decision_target_lane_id: str = ""
    decision_title: str = ""
    decision_body: str = ""
    decision_options: list[tuple[str, str]] = field(default_factory=list)
    decision_selected_option: int | None = None
    decision_input: str = ""
    decision_scroll: int = 0
    pending_decision_action: tuple[str, str, str, str] | None = None
    spawn_mode: bool = False
    spawn_kind: str = "existing"
    spawn_can_toggle_existing: bool = False
    spawn_source_label: str = ""
    spawn_issue_id: str = ""
    spawn_issue_title: str = ""
    spawn_repo_options: list[tuple[str, str, str]] = field(default_factory=list)
    spawn_repo_index: int = 0
    spawn_repo_query: str = ""
    spawn_existing_repo_index: int = 0
    spawn_title: str = ""
    spawn_priority: int = 2
    spawn_alert_context: str = ""
    spawn_note: str = ""
    spawn_field: str = "note"
    pending_spawn_action: tuple[str, list[str]] | None = None
    decisions_selected: int = 0
    decisions_scroll: int = 0
    remote_decisions: list[dict[str, Any]] | None = None
    remote_recent_decisions: list[dict[str, Any]] | None = None
    proactive_config: ProactiveConfig = field(default_factory=ProactiveConfig)
    remote_autospawn_repos: list[dict[str, Any]] | None = None
    repos_selected: int = 0
    repos_scroll: int = 0
    repos_filter: str = "all"
    pending_repo_action: tuple[str, str] | None = None
    config_snapshot: dict[str, Any] | None = None
    config_selected: int = 0
    config_scroll: int = 0
    pending_config_action: list[str] | None = None
    hq_machine: str = ""
    recent_events: list[EventRecord] = field(default_factory=list)
    decision_events: list[EventRecord] = field(default_factory=list)
    remote_lane_decisions: dict[str, dict[str, Any]] | None = None
    open_alerts: list[AlertRecord] = field(default_factory=list)
    proactive_proposals: list[ProactiveProposalRecord] = field(default_factory=list)
    fleet_hosts: list[dict[str, Any]] = field(default_factory=list)
    agent_statuses: dict[str, str] = field(default_factory=dict)
    live_agents: list[dict[str, Any]] = field(default_factory=list)
    agent_summary: dict[str, Any] = field(default_factory=dict)
    agents_filter: str = "all"
    agents_cursor: int = 0
    agents_scroll: int = 0
    ceo_blocked: bool = False
    ceo_permission: bool = False
    ceo_detail: str = ""
    permission_blocks: list[dict[str, Any]] = field(default_factory=list)
    max_lanes: int = DEFAULT_MAX_LANES

    skills_report: dict[str, Any] | None = None
    skills_selected_index: int = 0
    skills_expanded: set[str] = field(default_factory=set)
    skills_scroll: int = 0
    skills_follow_index: int = -1
    skills_sort_index: int = 0
    skills_source_filter: str = "all"
    skills_search_query: str = ""
    skills_search_mode: bool = False

    last_refreshed_at: datetime | None = None
    refresh_in_flight: bool = False
    status_message: str = ""
    limit: int | None = None


def bead_key(issue: BeadIssue) -> tuple[str, str]:
    """Return the canonical `(repo_path, issue_id)` key for a bead."""
    return (issue.repo_path or issue.repo, issue.id)


def clamp_text(text: str, width: int) -> str:
    """Sanitize control newlines/tabs and clamp `text` to at most `max(1, width)` chars."""
    max_w = max(1, width)
    clean = str(text or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if len(clean) <= max_w:
        return clean
    if max_w <= 3:
        return clean[:max_w]
    return clean[: max_w - 3] + "..."


def wrap_lines(text: str, width: int) -> list[str]:
    """Wrap multi-line `text` to `max(1, width)` columns."""
    max_w = max(1, width)
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    for para in raw.split("\n"):
        stripped = para.rstrip()
        if not stripped:
            if out and out[-1] != "":
                out.append("")
            continue
        wrapped = textwrap.wrap(
            stripped,
            width=max_w,
            break_long_words=True,
            break_on_hyphens=True,
        )
        out.extend(wrapped or [""])
    while out and out[-1] == "":
        out.pop()
    return out or ["(none)"]


def _dl(line: Sequence[tuple[str, str]], style: str = "normal") -> RenderedLine:
    """Wrap a tui_kit segmented line as a RenderedLine."""
    segs = tuple(line)
    return RenderedLine("".join(t for t, _ in segs), style, segs)


def _ago(seconds: float | None) -> str:
    """Format an elapsed duration as a compact `45s` / `5m` / `2h` / `3d` age."""
    if seconds is None:
        return "-"
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    if total < 86400:
        return f"{total // 3600}h"
    if total < 365 * 86400:
        return f"{total // 86400}d"
    return f"{total // (365 * 86400)}y"


def _iso_age(ts: str, now: float) -> str:
    raw = (ts or "").strip()
    if not raw:
        return "-"
    try:
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError:
        return "-"
    return _ago(now - dt.timestamp())


def _keep_span_visible(scroll: int, span: tuple[int, int] | None, list_height: int, total: int) -> int:
    """Clamp `scroll` so the selected `(start, end)` stream span stays inside the viewport."""
    max_scroll = max(0, total - list_height)
    scroll = max(0, min(scroll, max_scroll))
    if span is not None:
        sel_start, sel_end = span
        if sel_start < scroll:
            scroll = sel_start
        elif sel_end >= scroll + list_height:
            scroll = sel_end - list_height + 1 if (sel_end - sel_start + 1) <= list_height else sel_start
        scroll = max(0, min(scroll, max_scroll))
    return scroll


def _range_label(first: int, last: int, total: int) -> str:
    return f"{first}-{last} of {total}" if total else "0 of 0"


BEAD_STATUS_STYLE: dict[str, str] = {
    "blocked": "error",
    "in_progress": "header",
    "open": "normal",
    "deferred": "muted",
    "closed": "accent",
}
RELEASE_STATUS_GLYPH: dict[str, tuple[str, str]] = {
    "await_deploy_approval": ("▲", "warn"),
    "ci_failed": ("✗", "error"),
    "deploy_failed": ("✗", "error"),
    "rollout_failed": ("✗", "error"),
    "deployed": ("✓", "accent"),
    "ci_green": ("✓", "accent"),
    "skipped": ("◌", "muted"),
}


def filter_beads(state: HqTuiState) -> list[BeadIssue]:
    """Return beads matching active status, repo, and search filters."""
    issues: list[BeadIssue] = sorted(
        state.beads_snapshot.get("issues") or [],
        key=lambda issue: (*issue.sort_key(), issue.repo),
    )
    if state.limit is not None and state.limit > 0:
        issues = issues[: state.limit]

    status_f = (state.status_filter or "").strip().lower()
    repo_f = (state.repo_filter or "").strip()
    query = (state.search_query or "").strip().lower()

    filtered: list[BeadIssue] = []
    for issue in issues:
        if status_f and issue.status.strip().lower() != status_f:
            continue
        if repo_f and issue.repo != repo_f and issue.repo_path != repo_f:
            continue
        if query:
            haystack = " ".join(
                (issue.repo, issue.id, issue.status, issue.title, issue.description)
            ).lower()
            if query not in haystack:
                continue
        filtered.append(issue)
    return filtered


def _is_lane_active(lane: LaneRecord) -> bool:
    return lane.status not in ("DONE", "CLEANED", "CANCELLED")


def match_lane_for_bead(issue: BeadIssue, lanes: Sequence[LaneRecord]) -> LaneRecord | None:
    """Find the best matching `LaneRecord` for `issue`, preferring exact repo match and active lanes."""
    if not lanes:
        return None
    exact_matches: list[LaneRecord] = []
    name_matches: list[LaneRecord] = []
    canon_matches: list[LaneRecord] = []
    issue_canon = canonical_repo_name(issue.repo, issue.repo_path, issue.machine)
    for ln in lanes:
        if ln.issue_id != issue.id:
            continue
        if issue.repo_path and ln.repo_root == issue.repo_path:
            exact_matches.append(ln)
        elif issue.repo and ln.repo_name == issue.repo:
            name_matches.append(ln)
        elif issue_canon and canonical_repo_name(ln.repo_name, ln.repo_root, ln.machine) == issue_canon:
            canon_matches.append(ln)

    candidates = exact_matches or name_matches or canon_matches
    if not candidates:
        return None
    candidates.sort(key=lambda ln: (0 if _is_lane_active(ln) else 1, -ln.updated_at, ln.lane_id))
    return candidates[0]


def sync_beads_selection(state: HqTuiState) -> list[BeadIssue]:
    """Ensure `state.selected_key` points to a valid visible bead when any exist."""
    visible = filter_beads(state)
    if not visible:
        state.selected_key = None
        state.beads_scroll = 0
        return visible
    keys = [bead_key(issue) for issue in visible]
    if state.selected_key not in keys:
        state.selected_key = keys[0]
    return visible


def sync_lanes_selection(state: HqTuiState) -> list[LaneRecord]:
    """Ensure `state.selected_lane_id` points to a valid visible lane when any exist."""
    sort_by = LANE_SORT_MODES[state.lanes_sort_index % len(LANE_SORT_MODES)]
    lanes = filter_and_sort_lanes(
        state.lanes,
        filter_mode=state.lanes_filter,
        sort_by=sort_by,
        search_query=state.lanes_search_query,
        repo_filter=state.lanes_repo_filter,
        progress=state.lane_progress,
        agent_statuses=state.agent_statuses,
    )
    if not lanes:
        state.selected_lane_id = None
        state.lanes_scroll = 0
        return lanes
    ids = [ln.lane_id for ln in lanes]
    if state.selected_lane_id not in ids:
        state.selected_lane_id = ids[0]
    return lanes


def dashboard_attention(state: HqTuiState) -> list[AttentionItem]:
    """Return the dashboard attention queue derived from the current state."""
    return collect_attention(
        lanes=state.lanes,
        releases=state.releases,
        progress=state.lane_progress,
        alerts=state.open_alerts,
        proactive_proposals=state.proactive_proposals,
        agent_statuses=state.agent_statuses,
        beads_errors=state.beads_snapshot.get("errors") or None,
        ceo_blocked=state.ceo_blocked,
        ceo_detail=state.ceo_detail,
    )


def _format_refreshed_time(dt: datetime | None, tz: tzinfo | None) -> str:
    if dt is None:
        return "--:--:--"
    if tz is not None and dt.tzinfo is not None:
        local_dt = dt.astimezone(tz)
    elif tz is not None:
        local_dt = dt.replace(tzinfo=tz)
    else:
        local_dt = dt
    return local_dt.strftime("%H:%M:%S")


def _render_tab_bar(state: HqTuiState, width: int, *, tz: tzinfo | None = None) -> RenderedLine:
    pending_rel = sum(
        1 for rel in state.releases if rel.status in ("await_deploy_approval", "ci_failed", "deploy_failed", "rollout_failed")
    )
    rel_badge = f"({pending_rel})" if pending_rel else ""
    attention = dashboard_attention(state)
    alerts = sum(1 for it in attention if it.severity == "alert")
    dash_badge = f"▲{alerts}" if alerts else (f"⏱{len(attention)}" if attention else "")
    pending_dec = len(pending_decisions_list(state))
    dec_badge = f"▲{pending_dec}" if pending_dec else ""
    all_repos = autospawn_repos_list(state, filtered=False)
    en_repos = sum(1 for r in all_repos if r.get("enabled"))
    repos_badge = f"{en_repos}/{len(all_repos)}" if (all_repos and en_repos < len(all_repos)) else ""
    rel_style = "error" if any(rel.status.endswith("_failed") for rel in state.releases) else "warn"
    badges: dict[str, tuple[str, str]] = {
        "dash": (dash_badge, "error" if alerts else "warn"),
        "releases": (rel_badge.strip("()"), rel_style),
        "decisions": (dec_badge, "error"),
        "repos": (repos_badge, "muted"),
    }

    sync_segs: list[tuple[str, str]] = [("⟳ sync ", "accent")] if state.refresh_in_flight else []
    clock = _format_refreshed_time(state.last_refreshed_at, tz)
    right_segs: list[tuple[str, str]] = [*sync_segs, (clock, "muted")] if clock else sync_segs
    right_len = sum(len(t) for t, _ in right_segs)

    def build(label_tier: int, sep: str, gap: str) -> list[tuple[str, str]]:
        segs: list[tuple[str, str]] = []
        for idx, tab_id in enumerate(TABS):
            key = TAB_KEY_BY_ID.get(tab_id, str(idx))
            badge, badge_style = badges.get(tab_id, ("", "normal"))
            if idx and sep:
                segs.append((sep, "divider"))
            if state.active_tab == tab_id:
                block = f" {key} {TAB_LABELS[tab_id][0]}"
                if badge:
                    block += f" {badge}"
                segs.append((f"{block} ", "tab_active"))
                continue
            segs.append((f"{gap}{key}", "tab_key"))
            segs.append((gap + TAB_LABELS[tab_id][label_tier], "tab_inactive"))
            if badge:
                segs.append((f"{gap}{badge}", badge_style))
            segs.append((gap, "normal"))
        return [s for s in segs if s[0]]

    tiers = ((0, "│", " "), (0, "", " "), (1, "", " "), (1, " ", ""), (2, " ", ""), (2, "", ""))
    left: list[tuple[str, str]] = []
    for label_tier, sep, gap in tiers:
        left = build(label_tier, sep, gap)
        if sum(len(t) for t, _ in left) + right_len + 1 <= width:
            break
    left_len = sum(len(t) for t, _ in left)
    if right_segs and left_len + right_len + 1 <= width:
        segs = [*left, (" " * (width - left_len - right_len), "normal"), *right_segs]
    else:
        segs = left
    clamped = tuple(clamp_segments(tuple(segs), max(1, width)))
    return RenderedLine("".join(t for t, _ in clamped), "header", clamped)


def _hint_segments(hint: str, width: int) -> RenderedLine:
    """Render a `key:label  key:label` footer hint with highlighted keys and muted labels."""
    segs: list[tuple[str, str]] = []
    for token in re.split(r"(\s+)", hint):
        if not token:
            continue
        if token.isspace():
            segs.append((token, "normal"))
            continue
        cut = token.find(":", 1)
        if cut > 0:
            segs.append((token[:cut], "key"))
            segs.append((" " + token[cut + 1 :], "muted"))
        else:
            segs.append((token, "key"))
    clamped = tuple(clamp_segments(tuple(segs), max(1, width)))
    return RenderedLine("".join(t for t, _ in clamped), "muted", clamped)


def _render_footer(state: HqTuiState, width: int) -> RenderedLine:
    if state.decision_mode:
        hint = "1-9:opt  Up/Down:select  Type:note/custom  Enter:submit  PgUp/PgDn:scroll  Esc:cancel"
        if width < 82:
            hint = "1-9/Up/Dn:opt  Type:note  Enter:send  Esc:cancel"
        if state.status_message:
            hint = f"{state.status_message} | {hint}"
        return RenderedLine(clamp_text(hint, width), "accent")
    if state.spawn_mode:
        if state.spawn_kind == "new":
            if state.spawn_field == "repo":
                hint = "Tab:next field  Type:filter  Left/Right:match  Ctrl+U:clear  Ctrl+T:toggle  Enter:start  Esc:cancel"
                if width < 96:
                    hint = "Tab:field  Type:filter  L/R:repo  ^U:clr  ^T:mode  Enter:start  Esc:cancel"
            else:
                hint = "Tab:next field  Left/Right:repo/prio  Ctrl+T:toggle  Enter:start  Esc:cancel"
                if width < 82:
                    hint = "Tab:field  L/R:repo/prio  ^T:mode  Enter:start  Esc:cancel"
        else:
            hint = "Type:annotation  Ctrl+T:new bead  Enter:start  Esc:cancel"
            if width < 72:
                hint = "Type:note  ^T:new  Enter:start  Esc:cancel"
        if state.status_message:
            hint = f"{state.status_message} | {hint}"
        return RenderedLine(clamp_text(hint, width), "accent")
    if state.search_mode and state.active_tab == "beads":
        prompt = f"Search: /{state.search_query}_  (Enter=keep, Esc=clear)"
        return RenderedLine(clamp_text(prompt, width), "accent")
    if state.skills_search_mode and state.active_tab == "skills":
        prompt = f"Search skills: /{state.skills_search_query}_  (Enter=keep, Esc=clear)"
        return RenderedLine(clamp_text(prompt, width), "accent")
    if state.lanes_search_mode and state.active_tab == "lanes":
        prompt = f"Search lanes: /{state.lanes_search_query}_  (Enter=keep, Esc=clear)"
        return RenderedLine(clamp_text(prompt, width), "accent")
    if state.status_message:
        return RenderedLine(clamp_text(state.status_message, width), "accent")

    if state.active_tab == "dash":
        if width >= 100:
            hint = "j/k:attention  d:decide  s:spawn  n:new  Enter:jump  a:ack  PgUp/PgDn:scroll  w:window  r:refresh  0-6/Tab:view  q:quit"
        elif width >= 66:
            hint = "j/k:attn d:dec s:spn n:new Enter:jump a:ack w:win r:ref 0-6:tab q:quit"
        else:
            hint = "j/k d s n Enter a w r 0-6 q"
    elif state.active_tab == "beads":
        if width >= 96:
            hint = "j/k:nav  s:spawn  n:new  Enter/Space:details  /:search  f:status  R:repo  c:clear  r:refresh  0-6/Tab:view  q:quit"
        elif width >= 58:
            hint = "j/k:nav s:spn n:new Enter:detail /:find f:st R:repo r:ref 0-6:tab q:quit"
        else:
            hint = "j/k s n Enter / f R r 0-6 q"
    elif state.active_tab == "stats":
        if width >= 88:
            hint = "j/k:scroll  PgUp/PgDn:page  w:window  b:group-by  r:refresh  0-6/Tab:view  q:quit"
        elif width >= 52:
            hint = "j/k:scroll w:win b:group r:ref 0-6:tab q:quit"
        else:
            hint = "j/k w b r 0-6 q"
    elif state.active_tab == "graphs":
        if width >= 84:
            hint = "j/k:scroll  PgUp/PgDn:page  w:window  r:refresh  0-6/Tab:view  q:quit"
        elif width >= 48:
            hint = "j/k:scroll w:win r:ref 0-6:tab q:quit"
        else:
            hint = "j/k w r 0-6 q"
    elif state.active_tab == "releases":
        if width >= 94:
            hint = "j/k:nav  Enter/Space:details  d:deploy  s:skip  c:recheck  r:refresh  0-6/Tab:view  q:quit"
        elif width >= 56:
            hint = "j/k Enter d:dep s:skip c:rechk r:ref 0-6:tab q:quit"
        else:
            hint = "j/k Enter d s c r 0-6 q"
    elif state.active_tab == "skills":
        if width >= 96:
            hint = "j/k:nav  Enter:expand  s:sort  f:source  /:search  c:clear  w:win  r:refresh  0-6/Tab:view  q:quit"
        elif width >= 56:
            hint = "j/k Enter s:sort f:src /:find w:win r:ref 0-6:tab q:quit"
        else:
            hint = "j/k Enter s f / w r 0-6 q"
    elif state.active_tab == "decisions":
        if width >= 96:
            hint = "j/k:select  d/Enter:decide  a:ack  o:lane  PgUp/PgDn:scroll  r:refresh  0-8/Tab:view  q:quit"
        elif width >= 58:
            hint = "j/k:sel d/Enter:decide a:ack o:lane r:ref 0-8:tab q:quit"
        else:
            hint = "j/k d/Enter a o r 0-8 q"
    elif state.active_tab == "repos":
        if width >= 104:
            hint = "j/k:nav  Space/t:toggle  u/d:priority  T:top  x:clear  X:reset  f:filter  r:refresh  0-9/Tab:view  q:quit"
        elif width >= 62:
            hint = "j/k Space:toggle u/d:prio T:top x:clr f:flt r:ref 0-9 q"
        else:
            hint = "j/k Space u/d T x f r 0-9 q"
    elif state.active_tab == "config":
        if width >= 100:
            hint = "j/k:nav  Space/t:toggle/cycle  +/-:adjust  x:reset  r:refresh  0-9,A/Tab:view  q:quit"
        elif width >= 58:
            hint = "j/k Space:toggle +/-:adj x:rst r:ref 0-9,A q"
        else:
            hint = "j/k Space +/- x r 0-9,A q"
    elif state.active_tab == "agents":
        if width >= 96:
            hint = "j/k:nav  f:filter  PgUp/PgDn:page  r:refresh  0-9,A/Tab:view  q:quit"
        elif width >= 54:
            hint = "j/k:nav f:filter r:ref 0-9,A:tab q:quit"
        else:
            hint = "j/k f r 0-9,A q"
    else:
        if width >= 100:
            hint = "j/k:nav  d:decide  Enter/Space:details  s:sort  f:filter  R:repo  /:search  c:clear  r:refresh  0-7/Tab:view  q:quit"
        elif width >= 66:
            hint = "j/k:nav d:decide Enter:detail s:sort f:flt R:repo /:find r:ref 0-7:tab q:quit"
        else:
            hint = "j/k d Enter s f R / r 0-7 q"
    hint = re.sub(r"\b0-[6789]\b(?!,A)", "0-9,A", hint)
    return _hint_segments(hint, width)


def _detail_text_block(label: str, text: str, width: int, style: str = "detail") -> list[RenderedLine]:
    out = [RenderedLine(clamp_text(f"    {label}", width), "muted")]
    for line in wrap_lines(text, max(10, width - 6)):
        out.append(RenderedLine(clamp_text(f"      {line}", width), style))
    return out


def _build_bead_dropdown_lines(
    state: HqTuiState,
    issue: BeadIssue,
    width: int,
    *,
    tz: tzinfo | None = None,
) -> list[RenderedLine]:
    key = bead_key(issue)
    if key in state.detail_errors and key not in state.detail_cache:
        return [RenderedLine(clamp_text(f"    Detail error: {state.detail_errors[key]}", width), "error")]
    if key not in state.detail_cache:
        return [RenderedLine(clamp_text("    Loading bead details…", width), "muted")]

    detail = state.detail_cache[key]
    facts: list[tuple[str, str, str]] = [
        ("Type", f"{detail.issue_type} · P{detail.priority} · {detail.status}", "detail"),
        ("Owner", f"{detail.owner or '-'} · assignee {detail.assignee or '-'}", "detail"),
        (
            "Created",
            f"{format_updated_date(detail.created_at, tz=tz)} · updated {format_updated_date(detail.updated_at, tz=tz)}",
            "detail",
        ),
    ]
    if detail.labels:
        facts.append(("Labels", ", ".join(detail.labels), "detail"))
    lane = match_lane_for_bead(issue, state.lanes)
    if lane is not None:
        facts.append(
            (
                "Lane",
                f"{lane.lane_id} · {lane.stage} · {lane.status} · {lane.builder_model} · R{lane.repair_rounds} · {lane.branch}",
                "header",
            )
        )
        if lane.blocker_summary:
            facts.append(("Blocker", lane.blocker_summary, "error"))
    if not (detail.dependencies or detail.dependents):
        facts.append(("Deps", f"{detail.dependency_count} deps · {detail.dependent_count} dependents", "detail"))

    out = [_dl(ln) for ln in fact_grid(facts, width)]
    out.extend(_detail_text_block("Description", detail.description, width))
    for label, text in (("Notes", detail.notes), ("Acceptance", detail.acceptance_criteria), ("Design", detail.design)):
        if text.strip():
            out.extend(_detail_text_block(label, text, width))
    if detail.dependencies or detail.dependents:
        dep_lines = [f"- {dep}" for dep in detail.dependencies] + [f"- dependent: {d}" for d in detail.dependents]
        out.extend(_detail_text_block("Dependencies", "\n".join(dep_lines), width))
    return out


BEAD_COLUMNS = (
    ("", 1, "<", 1),
    ("REPO", 12, "<", 5),
    ("ID", 14, "<", 2),
    ("STATUS", 11, "<", 3),
    ("P", 2, "<", 4),
    ("LANE", 5, "<", 7),
    ("UPDATED", 7, ">", 8),
    ("CREATED", 7, ">", 6),
    ("TITLE", 60, "<", 0),
)


def _bead_row_cells(
    issue: BeadIssue,
    *,
    is_selected: bool,
    is_expanded: bool,
    linked_lane: LaneRecord | None,
    now: float,
) -> list[tuple[str, str]]:
    marker = "▾" if is_expanded else ("›" if is_selected else " ")
    status = issue.status or "-"
    prio = f"P{issue.priority}"[:2]
    return [
        (marker, "header"),
        (issue.repo or "-", "muted"),
        (issue.id or "-", "normal"),
        (status, BEAD_STATUS_STYLE.get(status, "normal")),
        (prio, "warn" if issue.priority in (0, 1) else "muted"),
        (STAGE_SHORT.get(linked_lane.stage, linked_lane.stage[:5]) if linked_lane is not None else "", "header"),
        (_iso_age(issue.updated_at, now), "muted"),
        (_iso_age(issue.created_at, now), "muted"),
        (issue.title or "", "normal"),
    ]


def render_beads_view(
    state: HqTuiState,
    width: int,
    height: int,
    *,
    tz: tzinfo | None = None,
) -> list[RenderedLine]:
    """Render the `Beads` tab body within `(width, height)`."""
    w = max(1, width)
    h = max(1, height)
    now = time.time()
    snapshot = state.beads_snapshot
    all_issues: list[BeadIssue] = list(snapshot.get("issues") or [])
    visible = sync_beads_selection(state)
    repos_scanned = int(snapshot.get("repos_scanned") or 0)
    repos_with_beads = int(snapshot.get("repos_with_beads") or 0)
    status_counts: dict[str, int] = dict(snapshot.get("status_counts") or {})
    errors: dict[str, str] = dict(snapshot.get("errors") or {})

    open_label = f"{len(visible)}/{len(all_issues)} open" if len(visible) != len(all_issues) else f"{len(all_issues)} open"
    summary = summary_segments(
        [
            (open_label, "normal"),
            (f"{repos_with_beads}/{repos_scanned} repos", "muted"),
            *[(f"{k} {v}", BEAD_STATUS_STYLE.get(k, "muted")) for k, v in sorted(status_counts.items())],
        ]
    )
    lines: list[RenderedLine] = [_dl(page_header("BEADS", w, summary), "header")]
    chips = [
        ("f", "status", state.status_filter or "all", bool(state.status_filter)),
        ("R", "repo", state.repo_filter or "all", bool(state.repo_filter)),
        ("/", "search", state.search_query or "-", bool(state.search_query)),
    ]
    if state.status_filter or state.repo_filter or state.search_query:
        chips.append(("c", "clear", "", False))
    toolbar_idx = len(lines)
    lines.append(_dl(toolbar(chips, w), "muted"))
    if errors and h >= 6:
        err_summary = "; ".join(f"{repo}: {summarize_bd_error(msg)}" for repo, msg in sorted(errors.items()))
        lines.append(RenderedLine(clamp_text(f"  ✗ {len(errors)} repo error(s): {err_summary}", w), "error"))

    cells = [
        _bead_row_cells(
            issue,
            is_selected=bead_key(issue) == state.selected_key,
            is_expanded=bead_key(issue) in state.expanded_keys,
            linked_lane=match_lane_for_bead(issue, state.lanes),
            now=now,
        )
        for issue in visible
    ]
    header_line, row_lines = grid(BEAD_COLUMNS, cells, w, flex_min=28)
    lines.append(_dl(header_line, "muted"))

    list_height = max(1, h - len(lines))
    if not visible:
        msg = "No beads match the active filters — press c to clear" if all_issues else "No open beads found — press r to refresh"
        lines.append(_dl(empty_state(msg, w)))
        return lines[:h]

    stream: list[RenderedLine] = []
    spans: list[tuple[int, int]] = []
    selected_span: tuple[int, int] | None = None
    for issue, row_line in zip(visible, row_lines):
        key = bead_key(issue)
        is_selected = key == state.selected_key
        start_idx = len(stream)
        stream.append(_dl(row_line, "selected" if is_selected else "normal"))
        if key in state.expanded_keys:
            stream.extend(_build_bead_dropdown_lines(state, issue, w, tz=tz))
        spans.append((start_idx, len(stream) - 1))
        if is_selected:
            selected_span = spans[-1]

    scroll = _keep_span_visible(state.beads_scroll, selected_span, list_height, len(stream))
    state.beads_scroll = scroll
    vis = [i + 1 for i, (s, e) in enumerate(spans) if e >= scroll and s < scroll + list_height]
    if vis:
        lines[toolbar_idx] = _dl(toolbar(chips, w, _range_label(vis[0], vis[-1], len(visible))), "muted")
    lines.extend(stream[scroll : scroll + list_height])
    return lines[:h]


def _loading_page(title: str, chips: Sequence[tuple[str, str, str, bool]], message: str, w: int, h: int) -> list[RenderedLine]:
    return [
        _dl(page_header(title, w), "header"),
        _dl(toolbar(chips, w), "muted"),
        _dl(empty_state(message, w)),
    ][:h]


def render_stats_view(state: HqTuiState, width: int, height: int) -> list[RenderedLine]:
    """Render the `Stats` tab body within `(width, height)`."""
    w = max(1, width)
    h = max(1, height)
    since_label = SINCE_OPTIONS[state.since_index % len(SINCE_OPTIONS)]
    group_by = GROUP_BY_OPTIONS[state.group_by_index % len(GROUP_BY_OPTIONS)]

    if state.stats_report is None:
        chips = [("w", "window", since_label, since_label != "all"), ("b", "group", group_by, False)]
        return _loading_page("PIPELINE STATS", chips, "Loading pipeline stats… (press r to refresh)", w, h)

    body = [
        RenderedLine("".join(t for t, _ in ln), "normal", tuple(ln)) if ln else RenderedLine("", "normal")
        for ln in render_stats_segments(state.stats_report, w, group_by=group_by, since_label=since_label)
    ]
    max_scroll = max(0, len(body) - h)
    scroll = max(0, min(state.stats_scroll, max_scroll))
    state.stats_scroll = scroll
    return body[scroll : scroll + h]


def render_graphs_view(
    state: HqTuiState,
    width: int,
    height: int,
    *,
    tz: tzinfo | None = None,
) -> list[RenderedLine]:
    """Render the `Graphs` tab body within `(width, height)`."""
    w = max(1, width)
    h = max(1, height)
    since_label = SINCE_OPTIONS[state.since_index % len(SINCE_OPTIONS)]
    repo_label = (state.stats_report.get("filters") or {}).get("repo") if state.stats_report is not None else None
    if state.stats_report is None:
        chips = [("w", "window", since_label, since_label != "all")]
        return _loading_page("PIPELINE GRAPHS", chips, "Loading pipeline graphs… (press r to refresh)", w, h)

    body = [
        RenderedLine("".join(t for t, _ in ln), "normal", tuple(ln)) if ln else RenderedLine("", "normal")
        for ln in render_graphs_segments(state.stats_report, w, since_label=since_label, repo_label=repo_label, tz=tz)
    ]
    max_scroll = max(0, len(body) - h)
    scroll = max(0, min(state.graphs_scroll, max_scroll))
    state.graphs_scroll = scroll
    return body[scroll : scroll + h]


def _skills_selectable_keys(state: HqTuiState, width: int = 100) -> list[tuple[str, str]]:
    if state.skills_report is None:
        return []
    sort_by = SKILL_SORT_MODES[state.skills_sort_index % len(SKILL_SORT_MODES)]
    _, selectable = render_skills_segments(
        state.skills_report,
        width,
        selected_index=state.skills_selected_index,
        expanded_keys=frozenset(state.skills_expanded),
        sort_by=sort_by,
        source_filter=state.skills_source_filter,
        search_query=state.skills_search_query,
    )
    return selectable


def render_skills_view(state: HqTuiState, width: int, height: int) -> list[RenderedLine]:
    """Render the `Skills` tab body within `(width, height)`."""
    w = max(1, width)
    h = max(1, height)
    since_label = SINCE_OPTIONS[state.since_index % len(SINCE_OPTIONS)]
    if state.skills_report is None:
        chips = [
            ("w", "window", since_label, since_label != "all"),
            ("f", "source", state.skills_source_filter, state.skills_source_filter != "all"),
        ]
        return _loading_page("SKILLS TELEMETRY & EVAL", chips, "Loading skills report (read-only)…", w, h)

    sort_by = SKILL_SORT_MODES[state.skills_sort_index % len(SKILL_SORT_MODES)]
    seg_lines, selectable = render_skills_segments(
        state.skills_report,
        w,
        selected_index=state.skills_selected_index,
        expanded_keys=frozenset(state.skills_expanded),
        sort_by=sort_by,
        source_filter=state.skills_source_filter,
        search_query=state.skills_search_query,
        since_label=since_label,
    )
    if selectable:
        state.skills_selected_index = max(0, min(state.skills_selected_index, len(selectable) - 1))
    else:
        state.skills_selected_index = 0

    body: list[RenderedLine] = []
    selected_line: int | None = None
    for ln in seg_lines:
        if not ln:
            body.append(RenderedLine("", "normal"))
            continue
        is_sel = all(st == "selected" for _, st in ln)
        if is_sel:
            selected_line = len(body)
        body.append(RenderedLine("".join(t for t, _ in ln), "selected" if is_sel else "normal", tuple(ln)))
    follow = selected_line is not None and state.skills_follow_index != state.skills_selected_index
    span = (selected_line, selected_line) if follow and selected_line is not None else None
    scroll = _keep_span_visible(state.skills_scroll, span, h, len(body))
    state.skills_scroll = scroll
    state.skills_follow_index = state.skills_selected_index
    return body[scroll : scroll + h]


def _seg_line(segs: Sequence[tuple[str, str]], width: int, style: str = "normal") -> RenderedLine:
    clamped = tuple(clamp_segments(segs, max(1, width)))
    return RenderedLine("".join(t for t, _ in clamped), style, clamped)


def _pane_glyphs_text(lane: LaneRecord, agent_statuses: Mapping[str, str] | None) -> tuple[str, str]:
    panes = lane_pane_statuses(lane, agent_statuses or {})
    if not panes:
        return (f"{lane.lane_count}p", "muted")
    glyph_map = {"working": "●", "idle": "◌", "blocked": "▲", "done": "✓"}
    glyphs = "".join(glyph_map.get(st, "?") for _role, st in panes)
    style = "error" if "▲" in glyphs else "header" if "●" in glyphs else "muted"
    return (f"{glyphs}({lane.lane_count})" if len(glyphs) < 3 else glyphs, style)


LANE_COLUMNS = (
    ("", 1, "<", 1),
    ("LANE", 18, "<", 2),
    ("STAGE", 5, "<", 3),
    ("STATUS", 14, "<", 1),
    ("PANES", 5, "<", 7),
    ("MODEL", 14, "<", 9),
    ("REP", 3, ">", 6),
    ("UPDATED", 7, ">", 5),
    ("ELAPSED", 7, ">", 8),
    ("DECISION / PROGRESS / BLOCKER", 80, "<", 0),
)
_DECISION_TONE_STYLE = {"warn": "warn", "accent": "accent", "header": "header"}


def _lane_row_cells(
    lane: LaneRecord,
    *,
    is_selected: bool,
    is_expanded: bool,
    now_ts: float,
    progress: ProgressSnapshot | None = None,
    agent_statuses: Mapping[str, str] | None = None,
    decision: Mapping[str, Any] | None = None,
) -> list[tuple[str, str]]:
    marker = "▾" if is_expanded else ("›" if is_selected else " ")
    meta = describe_lane_status(lane, progress=progress, agent_statuses=agent_statuses, now=now_ts)
    pane_txt, pane_style = _pane_glyphs_text(lane, agent_statuses)
    blocker = (lane.blocker_summary or "").replace("\r", " ").replace("\n", " ")
    tail = blocker or (progress.compact_summary(40, now=now_ts) if progress is not None else "") or lane.repo_name
    tail_style = meta.tui_style if blocker else "detail"
    if decision:
        dec_label = str(decision.get("label") or "")
        dec_age = _ago(now_ts - float(decision.get("decided_at") or now_ts))
        tail = f"{dec_label} {dec_age} · {tail}" if tail else f"{dec_label} {dec_age}"
        tail_style = _DECISION_TONE_STYLE.get(str(decision.get("tone") or ""), "detail")
    return [
        (marker, "header"),
        (lane.lane_id, "normal"),
        (STAGE_SHORT.get(lane.stage, lane.stage[:5]), "muted"),
        (f"{meta.icon} {meta.label}", meta.tui_style),
        (pane_txt, pane_style),
        (lane.builder_model, "muted"),
        (f"R{lane.repair_rounds}", "warn" if lane.repair_rounds >= 3 else "muted"),
        (_ago(now_ts - (lane.updated_at or lane.created_at)), "muted"),
        (_ago((lane.completed_at or now_ts) - lane.created_at), "muted"),
        (tail, tail_style),
    ]


def _build_lane_dropdown_lines(
    state: HqTuiState,
    lane: LaneRecord,
    width: int,
    *,
    tz: tzinfo | None = None,
    now_ts: float | None = None,
) -> list[RenderedLine]:
    ref_now = time.time() if now_ts is None else now_ts
    findings_str = ", ".join(f"{k}:{v}" for k, v in sorted(lane.finding_counts.items())) if lane.finding_counts else "none"
    ts_val = (
        f"{format_epoch_timestamp(lane.created_at, tz=tz, compact=False)} · "
        f"updated {format_epoch_timestamp(lane.updated_at, tz=tz, compact=False)}"
    )
    if lane.completed_at:
        ts_val += f" · completed {format_epoch_timestamp(lane.completed_at, tz=tz, compact=False)}"
    progress = state.lane_progress.get(lane.lane_id)
    if progress is None and _is_lane_active(lane) and not lane.machine:
        progress = resolve_lane_progress(lane.worktree_path, lane_id=lane.lane_id)
    meta = describe_lane_status(lane, progress=progress, agent_statuses=state.agent_statuses, now=ref_now)
    facts: list[tuple[str, str, str]] = [
        ("Status", f"{meta.icon} {meta.label} ({lane.status}) · stage {lane.stage}", meta.tui_style),
        ("Lane", f"{lane.lane_id} · issue {lane.issue_id} · repo {lane.repo_name}", "detail"),
        ("Created", ts_val, "detail"),
        ("Repo root", lane.repo_root, "detail"),
        ("Worktree", lane.worktree_path, "detail"),
        ("Branch", f"{lane.branch} -> {lane.base_branch}", "detail"),
        ("Delivery", f"{lane.delivery_mode} ({lane.delivery_style}) · model {lane.builder_model} · panes {lane.lane_count}", "detail"),
        ("Repairs", f"{lane.repair_rounds} · findings {findings_str} · candidate {lane.last_candidate_sha or '-'}", "detail"),
    ]
    if lane.blocker_summary:
        facts.append(("Blocker", lane.blocker_summary, "error"))
    dec = lane_decisions_map(state, now=ref_now).get(lane.lane_id)
    if dec:
        dec_bits = [str(dec.get("label") or "")]
        if dec.get("option"):
            dec_bits.append(f"Opt {dec['option']}")
        if dec.get("decision"):
            dec_bits.append(str(dec["decision"]))
        dec_bits.append(f"{_ago(ref_now - float(dec.get('decided_at') or ref_now))} ago via {dec.get('via') or '-'} · {dec.get('decision_id') or '-'}")
        facts.append(("Decision", " · ".join(b for b in dec_bits if b), _DECISION_TONE_STYLE.get(str(dec.get("tone") or ""), "detail")))

    sub_rows: list[tuple[str, str]] = []
    if progress is not None:
        age_lbl = _fmt_age(progress.age_seconds(now=ref_now))
        ttl_lbl = _fmt_age(progress.heartbeat_ttl_s)
        if progress.is_stalled(now=ref_now):
            p_style, p_state = "warn", f"STALLED ({age_lbl} > {ttl_lbl})"
        elif progress.is_failed:
            p_style, p_state = "error", f"FAILED ({progress.failed})"
        elif progress.is_done:
            p_style, p_state = "accent", "DONE"
        else:
            p_style, p_state = "header", f"RUNNING (hb {age_lbl} ago / TTL {ttl_lbl})"
        cur_part = (
            f" · current {progress.current_target} [{progress.phase}]"
            if progress.current_target
            else (f" · phase {progress.phase}" if progress.phase else "")
        )
        facts.append(("Progress", f"{progress.count_label()} · {p_state}{cur_part}", p_style))
        if progress.current_wave:
            facts.append(("Wave", progress.current_wave, "detail"))
        if progress.log_path:
            facts.append(("Log", progress.log_path, "muted"))
        if progress.items:
            important = [it for it in progress.items if it.get("state") in ("running", "failed")]
            done_items = [it for it in progress.items if it.get("state") not in ("running", "failed")]
            icon_map = {"done": "✓", "running": "●", "failed": "✗", "pending": "◌"}
            for it in (done_items[-4:] + important)[-6:]:
                st = str(it.get("state") or "running")
                tag = "rebooted" if it.get("rebooted") else ("protected" if it.get("protected") else "")
                extra = " · ".join(
                    x for x in (tag, str(it.get("soak") or ""), str(it.get("io_settle") or ""), str(it.get("detail") or "")) if x
                )
                row_txt = f"{icon_map.get(st, '◌')} {it.get('target', '-')} [{it.get('phase', '-')}]" + (f" — {extra}" if extra else "")
                sub_rows.append((row_txt, "error" if st == "failed" else ("header" if st == "running" else "detail")))

    lw = min(12, max(len(lbl) for lbl, _, _ in [*facts, ("Events", "", "")]))
    out = [_dl(ln) for ln in fact_grid(facts, width, label_w=lw)]
    out.extend(RenderedLine(clamp_text(f"      {txt}", width), st) for txt, st in sub_rows)

    events = state.lane_events_cache.get(lane.lane_id)
    if lane.lane_id in state.lane_events_loading and events is None:
        out.extend(_dl(ln) for ln in fact_grid([("Events", "loading…", "muted")], width, label_w=lw))
    elif events:
        out.extend(_dl(ln) for ln in fact_grid([("Events", f"{min(5, len(events))} most recent", "muted")], width, label_w=lw))
        for ev in list(reversed(events))[:5]:
            dt = datetime.fromtimestamp(ev.created_at, tz=tz) if tz is not None else datetime.fromtimestamp(ev.created_at)
            payload_str = ", ".join(f"{k}={v}" for k, v in sorted(ev.payload.items()))
            segs = (
                (f"      {dt.strftime('%H:%M:%S')} ", "muted"),
                (ev.kind, "header"),
                (f"  {payload_str}" if payload_str else "", "detail"),
            )
            out.append(_dl(clamp_segments(segs, width)))
    else:
        out.extend(_dl(ln) for ln in fact_grid([("Events", "none recorded", "muted")], width, label_w=lw))
    return out


def render_lanes_view(
    state: HqTuiState,
    width: int,
    height: int,
    *,
    tz: tzinfo | None = None,
) -> list[RenderedLine]:
    """Render the `Lanes` tab body within `(width, height)`."""
    w = max(1, width)
    h = max(1, height)
    now_ts = time.time()
    lanes = sync_lanes_selection(state)
    summary = summarize_lane_statuses(
        state.lanes,
        progress=state.lane_progress,
        agent_statuses=state.agent_statuses,
        now=now_ts,
    )
    done_n = max(0, summary["done"] - summary["ready"])
    lane_decs = lane_decisions_map(state, now=now_ts)
    dec_queued = sum(1 for d in lane_decs.values() if d.get("state") == "queued")
    dec_sent = sum(1 for d in lane_decs.values() if d.get("state") == "with_agent")
    dec_work = sum(1 for d in lane_decs.values() if d.get("state") == "in_work")
    head_summary = summary_segments(
        [
            (f"{summary['active']}/{state.max_lanes} active", "normal"),
            (f"▲{summary['attention']} needs you" if summary["attention"] else "", "error"),
            (f"◌{dec_queued} dec queued" if dec_queued else "", "warn"),
            (f"✓{dec_sent} dec sent" if dec_sent else "", "accent"),
            (f"▶{dec_work} dec in work" if dec_work else "", "header"),
            (f"◌{summary['waiting']} waiting" if summary["waiting"] else "", "warn"),
            (f"●{summary['working']} working" if summary["working"] else "", "header"),
            (f"◌{summary['idle']} idle" if summary["idle"] else "", "normal"),
            (f"⏸{summary['held']} held" if summary.get("held") else "", "warn"),
            (f"✓{summary['ready']} ready" if summary["ready"] else "", "accent"),
            (f"{done_n} done" if done_n else "", "muted"),
        ]
    )
    lines: list[RenderedLine] = [_dl(page_header("LANES", w, head_summary), "header")]

    sort_mode = LANE_SORT_MODES[state.lanes_sort_index % len(LANE_SORT_MODES)]
    filter_mode = state.lanes_filter if state.lanes_filter in LANE_FILTER_MODES else "all"
    chips = [
        ("f", "filter", filter_mode, filter_mode != "all"),
        ("s", "sort", sort_mode, sort_mode != LANE_SORT_MODES[0]),
        ("R", "repo", state.lanes_repo_filter or "all", bool(state.lanes_repo_filter)),
        ("/", "search", state.lanes_search_query or "-", bool(state.lanes_search_query)),
    ]
    if filter_mode != "all" or state.lanes_repo_filter or state.lanes_search_query:
        chips.append(("c", "clear", "", False))
    toolbar_idx = len(lines)
    lines.append(_dl(toolbar(chips, w, _range_label(1 if lanes else 0, len(lanes), len(lanes))), "muted"))

    occ = summary["stage_occupancy"]
    info_segs: list[tuple[str, str]] = [(" ", "normal")]
    for idx, st in enumerate(PIPELINE_STAGES):
        cnt = occ.get(st, 0)
        info_segs.append(((" · " if idx else ""), "muted"))
        info_segs.append((f"{STAGE_SHORT[st]} {cnt}", "header" if cnt else "muted"))
    wiki_holder = state.wiki_lock["holder"] if state.wiki_lock else "free"
    info_segs.extend([("   wiki ", "muted"), (str(wiki_holder), "warn" if state.wiki_lock else "normal")])
    if state.wiki_queue:
        q_pend = int(state.wiki_queue.get("pending") or 0) + int(state.wiki_queue.get("pending_relay") or 0)
        q_fail = int(state.wiki_queue.get("failed") or 0)
        if q_pend > 0 or q_fail > 0:
            info_segs.append((f" q {q_pend}p/{q_fail}f", "error" if q_fail else "warn"))
    gates_on = [k for k, v in sorted(state.active_gates.items()) if v]
    info_segs.extend([("   jev ", "muted"), (", ".join(gates_on) or "none", "accent" if gates_on else "muted")])
    if h >= 8:
        lines.append(_seg_line(info_segs, w, "muted"))

    if state.lanes_show_kpis and state.stats_report is not None and h >= 10:
        lines.append(RenderedLine(clamp_text(" " + render_compact_kpis(state.stats_report), w), "muted"))

    progress_map: dict[str, ProgressSnapshot | None] = {}
    cells: list[list[tuple[str, str]]] = []
    for ln in lanes:
        ln_prog = state.lane_progress.get(ln.lane_id)
        if ln_prog is None and _is_lane_active(ln) and not ln.machine:
            ln_prog = resolve_lane_progress(ln.worktree_path, lane_id=ln.lane_id)
        progress_map[ln.lane_id] = ln_prog
        cells.append(
            _lane_row_cells(
                ln,
                is_selected=ln.lane_id == state.selected_lane_id,
                is_expanded=ln.lane_id in state.expanded_lanes,
                now_ts=now_ts,
                progress=ln_prog,
                agent_statuses=state.agent_statuses,
                decision=lane_decs.get(ln.lane_id),
            )
        )
    header_line, row_lines = grid(LANE_COLUMNS, cells, w, flex_min=30 if w >= 100 else 20)
    lines.append(_dl(header_line, "muted"))

    list_height = max(1, h - len(lines))
    if not state.lanes:
        lines.append(_dl(empty_state("No factory lanes recorded yet — factory-ctl spawn --new \"<title>\" starts one", w)))
        return lines[:h]
    if not lanes:
        lines.append(_dl(empty_state(f"No lanes match filter {filter_mode} — press c to clear", w)))
        return lines[:h]

    stream: list[RenderedLine] = []
    lane_spans: list[tuple[int, int]] = []
    selected_span: tuple[int, int] | None = None
    for ln, row_line in zip(lanes, row_lines):
        is_selected = ln.lane_id == state.selected_lane_id
        start_idx = len(stream)
        row_style = "selected" if is_selected else "normal"
        stream.append(_dl(row_line, row_style))
        if ln.lane_id in state.expanded_lanes:
            stream.extend(_build_lane_dropdown_lines(state, ln, w, tz=tz, now_ts=now_ts))
        lane_spans.append((start_idx, len(stream) - 1))
        if is_selected:
            selected_span = lane_spans[-1]

    scroll = _keep_span_visible(state.lanes_scroll, selected_span, list_height, len(stream))
    state.lanes_scroll = scroll
    vis_indices = [idx + 1 for idx, (s_i, e_i) in enumerate(lane_spans) if e_i >= scroll and s_i < scroll + list_height]
    if vis_indices:
        lines[toolbar_idx] = _dl(toolbar(chips, w, _range_label(vis_indices[0], vis_indices[-1], len(lanes))), "muted")
    lines.extend(stream[scroll : scroll + list_height])
    return lines[:h]


def sync_releases_selection(state: HqTuiState) -> list[ReleaseRecord]:
    rels = list(state.releases)
    if not rels:
        state.selected_release_id = None
        state.releases_scroll = 0
        return []
    ids = [r.release_id for r in rels]
    if state.selected_release_id not in ids:
        state.selected_release_id = ids[0]
    return rels


def _move_releases_cursor(state: HqTuiState, delta: int | None, *, to_end: bool = False) -> None:
    rels = sync_releases_selection(state)
    if not rels:
        return
    ids = [r.release_id for r in rels]
    if delta is None:
        state.selected_release_id = ids[-1] if to_end else ids[0]
        return
    cur_idx = ids.index(state.selected_release_id) if state.selected_release_id in ids else 0
    nxt = max(0, min(len(ids) - 1, cur_idx + delta))
    state.selected_release_id = ids[nxt]


def _build_release_dropdown_lines(rel: ReleaseRecord, width: int) -> list[RenderedLine]:
    facts: list[tuple[str, str, str]] = [
        ("Release", f"{rel.release_id} · {rel.repo_slug}", "detail"),
        ("Commit", f"{rel.commit_sha[:12]} ({rel.base_branch}) · tag {rel.tag or '-'} · CI {rel.ci_state}", "detail"),
    ]
    if rel.pr_url:
        facts.append(("PR", rel.pr_url, "detail"))
    if rel.stages:
        stage_parts = []
        for idx, st in enumerate(rel.stages):
            mark = "●" if idx == rel.current_stage_idx else ("✓" if idx < rel.current_stage_idx else "◌")
            stage_parts.append(f"{mark} {st.get('name', '?')} ({st.get('cluster', 'bay')})")
        facts.append(("Stages", " → ".join(stage_parts), "detail"))
    if rel.risk_flags:
        facts.append(("Risk flags", ", ".join(rel.risk_flags), "warn"))
    if rel.kube_pr_url:
        facts.append(("kube PR", rel.kube_pr_url, "detail"))
    if rel.rollout_detail:
        facts.append(("Detail", rel.rollout_detail, "detail"))
    if rel.error_summary:
        facts.append(("Error", rel.error_summary, "error"))
    if rel.rollback_cmd and rel.status in ("rollout_failed", "deploy_failed"):
        facts.append(("Rollback", rel.rollback_cmd, "warn"))
    if rel.status == "await_deploy_approval":
        facts.append(("Action", "press d to deploy via bump-image.sh · s to skip", "accent"))
    elif rel.status in ("ci_failed", "deploy_failed", "rollout_failed"):
        facts.append(("Action", "press c to recheck · d to retry deploy · s to skip", "accent"))
    return [_dl(ln) for ln in fact_grid(facts, width)]


RELEASE_COLUMNS = (
    ("", 1, "<", 1),
    ("RELEASE", 18, "<", 6),
    ("REPO", 14, "<", 2),
    ("TAG", 10, "<", 3),
    ("STATUS", 23, "<", 1),
    ("STAGE", 14, "<", 5),
    ("UPD", 4, ">", 7),
    ("DETAIL", 80, "<", 0),
)


def _release_row_cells(rel: ReleaseRecord, *, is_selected: bool, is_expanded: bool, now: float) -> list[tuple[str, str]]:
    marker = "▾" if is_expanded else ("›" if is_selected else " ")
    glyph, st_style = RELEASE_STATUS_GLYPH.get(rel.status, ("●", "header"))
    st = rel.current_stage
    stg_s = f"{st.get('name', '?')} {rel.current_stage_idx + 1}/{len(rel.stages)}" if st and rel.stages else "-"
    risk_s = f"!{','.join(rel.risk_flags)} " if rel.risk_flags and rel.status == "await_deploy_approval" else ""
    detail_s = (rel.error_summary or rel.rollout_detail or "").replace("\n", " ")
    return [
        (marker, "header"),
        (rel.release_id, "muted"),
        (rel.repo_name, "normal"),
        (rel.tag or rel.commit_sha[:8], "normal"),
        (f"{glyph} {rel.status}", st_style),
        (stg_s, "muted"),
        (_ago(now - (rel.updated_at or rel.created_at)), "muted"),
        (f"{risk_s}{detail_s}", "warn" if risk_s else ("error" if rel.error_summary else "detail")),
    ]


def render_releases_view(
    state: HqTuiState,
    width: int,
    height: int,
    *,
    tz: tzinfo | None = None,
) -> list[RenderedLine]:
    """Render the Releases tab (post-merge CI, deploy approvals, rollout verification)."""
    w = max(1, width)
    h = max(1, height)
    now = time.time()
    rels = sync_releases_selection(state)
    await_cnt = sum(1 for r in rels if r.status == "await_deploy_approval")
    fail_cnt = sum(1 for r in rels if r.status in ("ci_failed", "deploy_failed", "rollout_failed"))
    active_cnt = sum(1 for r in rels if r.status not in ("ci_green", "deployed", "skipped"))
    done_cnt = sum(1 for r in rels if r.status in ("ci_green", "deployed"))
    head_summary = summary_segments(
        [
            (f"{len(rels)} total", "normal"),
            (f"●{active_cnt} active" if active_cnt else "", "header"),
            (f"▲{await_cnt} awaiting deploy" if await_cnt else "", "warn"),
            (f"✗{fail_cnt} failed" if fail_cnt else "", "error"),
            (f"✓{done_cnt} done" if done_cnt else "", "accent"),
        ]
    )
    lines: list[RenderedLine] = [_dl(page_header("RELEASES", w, head_summary), "header")]
    if not rels:
        lines.append(_dl(empty_state("No tracked releases yet — factory-ctl release track <repo> starts one", w)))
        return lines[:h]

    cells = [
        _release_row_cells(
            rel,
            is_selected=rel.release_id == state.selected_release_id,
            is_expanded=rel.release_id in state.expanded_releases,
            now=now,
        )
        for rel in rels
    ]
    header_line, row_lines = grid(RELEASE_COLUMNS, cells, w, flex_min=16)
    lines.append(_dl(header_line, "muted"))
    list_height = max(1, h - len(lines))

    stream: list[RenderedLine] = []
    selected_span: tuple[int, int] | None = None
    for rel, row_line in zip(rels, row_lines):
        is_sel = rel.release_id == state.selected_release_id
        start_idx = len(stream)
        stream.append(_dl(row_line, "selected" if is_sel else "normal"))
        if rel.release_id in state.expanded_releases:
            stream.extend(_build_release_dropdown_lines(rel, w))
        if is_sel:
            selected_span = (start_idx, len(stream) - 1)

    scroll = _keep_span_visible(state.releases_scroll, selected_span, list_height, len(stream))
    state.releases_scroll = scroll
    lines.extend(stream[scroll : scroll + list_height])
    return lines[:h]


def render_dash_view(
    state: HqTuiState,
    width: int,
    height: int,
    *,
    tz: tzinfo | None = None,
) -> list[RenderedLine]:
    """Render the `Dash` tab body: attention queue, KPIs, pipeline, backlog, releases, activity."""
    w = max(1, width)
    h = max(1, height)
    since_label = SINCE_OPTIONS[state.since_index % len(SINCE_OPTIONS)]
    frame = render_dashboard(
        width=w,
        height=h,
        lanes=state.lanes,
        releases=state.releases,
        progress=state.lane_progress,
        beads_snapshot=state.beads_snapshot,
        stats_report=state.stats_report,
        events=state.recent_events,
        active_gates=state.active_gates,
        wiki_lock=state.wiki_lock,
        wiki_queue=state.wiki_queue,
        agent_statuses=state.agent_statuses,
        alerts=state.open_alerts,
        proactive_proposals=state.proactive_proposals,
        fleet_hosts=state.fleet_hosts or None,
        ceo_blocked=state.ceo_blocked,
        ceo_detail=state.ceo_detail,
        since_label=since_label,
        selected_attention=state.dash_selected,
        expanded_attention=frozenset(state.expanded_attention),
        max_lanes=state.max_lanes,
        tz=tz,
    )
    if frame.attention:
        state.dash_selected = max(0, min(state.dash_selected, len(frame.attention) - 1))
    else:
        state.dash_selected = 0
    body = [
        RenderedLine("".join(t for t, _ in ln), "normal", tuple(ln)) if ln else RenderedLine("", "normal")
        for ln in frame.lines
    ]
    ag_summary = state.agent_summary if state.agent_summary else summarize_fleet_agents(state.live_agents)
    if int(ag_summary.get("online") or 0) > 0 and body:
        ag_line = format_agent_summary_line(ag_summary)
        working_names: list[str] = []
        for ag in state.live_agents:
            if str(ag.get("status") or "").strip().lower() == "working":
                lbl = str(ag.get("name") or ag.get("address") or "").strip()
                mach = str(ag.get("machine") or "local").strip()
                if lbl:
                    working_names.append(f"{lbl}@{mach}" if mach != "local" else lbl)
                if len(working_names) >= 4:
                    break
        if working_names:
            ag_line += " [" + ", ".join(working_names) + "]"
        ag_style = "error" if int(ag_summary.get("blocked") or 0) > 0 else ("accent" if int(ag_summary.get("working") or 0) > 0 else "muted")
        body.insert(1, RenderedLine(clamp_text(ag_line, w), ag_style))
        if frame.selected_line is not None and frame.selected_line >= 1:
            sel_line = frame.selected_line + 1
        else:
            sel_line = frame.selected_line
    else:
        sel_line = frame.selected_line
    max_scroll = max(0, len(body) - h)
    scroll = max(0, min(state.dash_scroll, max_scroll))
    if sel_line is not None and sel_line < scroll:
        scroll = sel_line
    elif sel_line is not None and sel_line >= scroll + h:
        scroll = min(max_scroll, sel_line - h + 1)
    state.dash_scroll = scroll
    return body[scroll : scroll + h]


def _open_decision_modal(
    state: HqTuiState,
    *,
    alert_id: str = "",
    lane_id: str = "",
    title: str = "",
    body: str = "",
) -> None:
    matched_alert: AlertRecord | None = None
    if alert_id:
        matched_alert = next((a for a in state.open_alerts if a.alert_id == alert_id), None)
    elif lane_id:
        _, raw_lid = split_machine_key(lane_id)
        matched_alert = next((a for a in state.open_alerts if a.lane_id in (lane_id, raw_lid)), None)

    eff_alert_id = matched_alert.alert_id if matched_alert is not None else alert_id
    eff_lane_id = lane_id or (matched_alert.lane_id or "" if matched_alert is not None else "")
    eff_title = (matched_alert.title if matched_alert is not None else "") or title or eff_lane_id or eff_alert_id or "Decision"
    eff_body = (matched_alert.body or "").replace("\\n", "\n") if matched_alert is not None else body.replace("\\n", "\n")

    if not eff_body and eff_lane_id:
        matched_lane = next((ln for ln in state.lanes if ln.lane_id == eff_lane_id), None)
        if matched_lane is not None:
            parts: list[str] = []
            if matched_lane.blocker_summary:
                parts.append(matched_lane.blocker_summary)
            if not matched_lane.machine:
                fdir = Path(matched_lane.worktree_path) / FACTORY_DIR_NAME
                blk = read_json(fdir / "blocker.json")
                if isinstance(blk, dict):
                    for k in ("summary", "reason", "failure"):
                        if blk.get(k):
                            parts.append(str(blk[k]))
                            break
                    raw_opts = blk.get("options")
                    if isinstance(raw_opts, list) and raw_opts:
                        parts.append("\n".join(f"{i + 1}) {o}" for i, o in enumerate(raw_opts)))
                    if blk.get("recommended"):
                        parts.append(f"Recommended: {blk['recommended']}")
                iq = read_json(fdir / "intake_questions.json")
                if isinstance(iq, dict) and iq.get("questions"):
                    parts.append("\n".join(f"{i + 1}) {q}" for i, q in enumerate(iq["questions"])))
            eff_body = "\n".join(p for p in parts if p).strip()

    options = parse_decision_options(eff_body)
    state.decision_mode = True
    state.decision_target_alert_id = eff_alert_id
    state.decision_target_lane_id = eff_lane_id
    state.decision_title = eff_title
    state.decision_body = eff_body
    state.decision_options = options
    state.decision_selected_option = 0 if options else None
    state.decision_input = ""
    state.decision_scroll = 0
    state.status_message = ""


def render_decision_modal(state: HqTuiState, width: int, height: int) -> list[RenderedLine]:
    w = max(20, width)
    h = max(4, height)
    target_bits = [b for b in (state.decision_target_alert_id, state.decision_target_lane_id) if b]
    head_summary = summary_segments([(" · ".join(target_bits), "muted")]) if target_bits else []
    header_lines: list[RenderedLine] = [
        _dl(page_header("OPERATOR DECISION", w, head_summary), "header"),
        RenderedLine(clamp_text(f" ▲ {state.decision_title}", w), "error"),
    ]

    bottom_lines: list[RenderedLine] = []
    if state.decision_options:
        bottom_lines.append(
            _dl(page_header("OPTIONS", w, [("1-9", "key"), (" or ", "muted"), ("↑/↓", "key"), (" select · ↑ past 1 = custom only", "muted")]), "header")
        )
        for idx, (opt_key, opt_label) in enumerate(state.decision_options):
            is_sel = state.decision_selected_option == idx
            prefix = " › " if is_sel else "   "
            bottom_lines.append(RenderedLine(clamp_text(f"{prefix}[{opt_key}] {opt_label}", w), "selected" if is_sel else "normal"))
    else:
        bottom_lines.append(RenderedLine("─" * w, "divider"))
    sel_preview = ""
    if state.decision_selected_option is not None and 0 <= state.decision_selected_option < len(state.decision_options):
        ok, _ol = state.decision_options[state.decision_selected_option]
        sel_preview = f"[Option {ok}] "
    bottom_lines.append(
        _dl(
            clamp_segments(((" Decision: ", "muted"), (f"{sel_preview}{state.decision_input}", "accent"), ("_", "key")), w),
            "accent",
        )
    )

    body_budget = max(1, h - len(header_lines) - len(bottom_lines))
    wrapped_body: list[RenderedLine] = []
    for raw_ln in (state.decision_body or "(no additional alert details)").splitlines():
        low_ln = raw_ln.strip().lower()
        if low_ln.startswith("recommended:"):
            style = "accent"
        elif low_ln.startswith(("auto-deploy paused:", "hold:", "risk flags:")):
            style = "warn"
        else:
            style = "detail"
        for wl in wrap_lines(raw_ln, max(10, w - 4)):
            wrapped_body.append(RenderedLine(clamp_text(f"   {wl}", w), style))
    max_scroll = max(0, len(wrapped_body) - body_budget)
    scroll = max(0, min(state.decision_scroll, max_scroll))
    state.decision_scroll = scroll
    visible_body = wrapped_body[scroll : scroll + body_budget]
    while len(visible_body) < body_budget:
        visible_body.append(RenderedLine("", "normal"))
    return [*header_lines, *visible_body, *bottom_lines][:h]


_SPAWN_NEW_FIELDS: tuple[str, ...] = ("title", "repo", "priority", "note")

_HQ_DOTFILES_ALERT_SOURCES: frozenset[str] = frozenset(
    {
        "ceo_blocked",
        "ceo_permission",
        "proactive_permission",
        "proactive_timeout",
        "proactive_fallback",
        "proactive_undelivered",
        "honcho_not_configured",
        "agy_watch",
        "agy_host_error",
        "agy_model_error",
        "agy_eligibility_error",
        "startup_blocked",
    }
)


def _spawn_option_canonical_name(label: str, repo_path: str, machine: str) -> str:
    clean_lbl = label[len(machine) + 1 :] if (machine and label.startswith(f"{machine}:")) else label
    return canonical_repo_name(clean_lbl, repo_path, machine)


def _filtered_spawn_repo_indices(state: HqTuiState) -> list[int]:
    options = state.spawn_repo_options
    q = state.spawn_repo_query.strip().lower()
    if not q:
        return list(range(len(options)))
    return [i for i, (lbl, path, _mach) in enumerate(options) if q in f"{lbl} {path}".lower()]


def _lookup_repo_in_options(
    options: Sequence[tuple[str, str, str]],
    repo_name: str,
    *,
    preferred_machine: str = "",
) -> tuple[str, str, str]:
    target = canonical_repo_name(repo_name, "", preferred_machine).lower()
    if not target:
        return ("", "", "")
    matches: list[tuple[str, str, str]] = []
    for opt_lbl, opt_p, opt_m in options:
        opt_canon = _spawn_option_canonical_name(opt_lbl, opt_p, opt_m)
        if opt_canon.lower() == target:
            matches.append((opt_canon, opt_p, opt_m))
    if not matches:
        return ("", "", "")
    pref = preferred_machine.strip()
    if pref == "local":
        pref = ""
    if pref:
        for row in matches:
            if row[2] == pref:
                return row
    for row in matches:
        if not row[2]:
            return row
    return matches[0]


def _infer_repo_from_text(
    options: Sequence[tuple[str, str, str]],
    *,
    primary_text: str,
    secondary_text: str,
    preferred_machine: str = "",
) -> tuple[str, str, str]:
    if not options:
        return ("", "", "")
    canon_entries: list[tuple[str, str, str, str]] = [
        (_spawn_option_canonical_name(opt_lbl, opt_p, opt_m), opt_lbl, opt_p, opt_m)
        for opt_lbl, opt_p, opt_m in options
    ]
    unique_repos: dict[str, str] = {}
    for canon, _opt_lbl, _opt_p, _opt_m in canon_entries:
        if canon and len(canon) >= 3:
            key = canon.lower()
            if key not in unique_repos:
                unique_repos[key] = canon

    for raw in (primary_text, secondary_text):
        text = (raw or "").strip()
        if not text:
            continue
        best_qual: tuple[int, int, str, str, str] | None = None
        for canon, _opt_lbl, opt_p, opt_m in canon_entries:
            if not opt_m or not canon:
                continue
            for sep in ("/", ":"):
                pat = re.compile(
                    rf"(?:^|(?<![A-Za-z0-9_-])){re.escape(f'{opt_m}{sep}{canon}')}(?=$|(?![A-Za-z0-9_-]))",
                    re.IGNORECASE,
                )
                match = pat.search(text)
                if match is None:
                    continue
                cand = (match.start(), -len(canon), canon, opt_p, opt_m)
                if best_qual is None or cand[:2] < best_qual[:2]:
                    best_qual = cand
        if best_qual is not None:
            return (best_qual[2], best_qual[3], best_qual[4])

        best_plain: tuple[int, int, str] | None = None
        for canon in unique_repos.values():
            pat = re.compile(
                rf"(?:^|(?<![A-Za-z0-9_-])){re.escape(canon)}(?=$|(?![A-Za-z0-9_-]))",
                re.IGNORECASE,
            )
            match = pat.search(text)
            if match is None:
                continue
            cand_plain = (match.start(), -len(canon), canon)
            if best_plain is None or cand_plain[:2] < best_plain[:2]:
                best_plain = cand_plain
        if best_plain is not None:
            resolved = _lookup_repo_in_options(
                options,
                best_plain[2],
                preferred_machine=preferred_machine,
            )
            if resolved[1]:
                return resolved

    return ("", "", "")


def _split_repo_path_and_machine(raw_path: str, machine_hint: str = "") -> tuple[str, str]:
    raw_s = (raw_path or "").strip()
    m_hint = (machine_hint or "").strip()
    if m_hint == "local":
        m_hint = ""
    if not raw_s:
        return (m_hint, "")
    if ":" in raw_s and not raw_s.startswith("/"):
        m_split, clean_p = split_machine_key(raw_s)
        eff_machine = m_hint or ("" if m_split == "local" else m_split)
        return (eff_machine, clean_p.strip())
    return (m_hint, raw_s)


def _collect_spawn_repo_options(state: HqTuiState) -> list[tuple[str, str, str]]:
    """Collect deduplicated `(label, repo_path, machine)` options from state inventory."""
    options: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(label_hint: str, raw_path: str, machine_hint: str = "") -> None:
        eff_machine, eff_path = _split_repo_path_and_machine(raw_path, machine_hint)
        if not eff_path:
            return
        key = (eff_machine, eff_path)
        if key in seen:
            return
        seen.add(key)
        name = canonical_repo_name(label_hint, eff_path, eff_machine) or Path(eff_path).name or eff_path
        label = f"{eff_machine}:{name}" if eff_machine else name
        options.append((label, eff_path, eff_machine))

    raw_autospawn = getattr(state, "autospawn_repos", None)
    repo_rows = list(raw_autospawn) if isinstance(raw_autospawn, (list, tuple)) else autospawn_repos_list(state, filtered=False)
    for row in repo_rows:
        if not isinstance(row, dict):
            continue
        rname = str(row.get("repo") or "")
        for rp in row.get("repo_paths") or ():
            _add(rname, str(rp or ""), "")
        if row.get("repo_path"):
            _add(rname, str(row.get("repo_path") or ""), str(row.get("machine") or ""))

    for rp in state.beads_snapshot.get("repo_paths") or ():
        _add("", str(rp or ""), "")

    for issue in state.beads_snapshot.get("issues") or ():
        _add(
            str(getattr(issue, "repo", "") or ""),
            str(getattr(issue, "repo_path", "") or ""),
            str(getattr(issue, "machine", "") or ""),
        )

    for ln in state.lanes:
        _add(ln.repo_name, ln.repo_root, ln.machine)

    for al in state.open_alerts:
        _add(al.repo, al.repo_path, al.machine)

    for pr in state.proactive_proposals:
        _add(pr.repo, pr.repo_path, pr.machine)

    for rel in state.releases:
        _add(rel.repo_name, rel.repo_root, rel.machine)

    options.sort(key=lambda item: (1 if item[2] else 0, item[0].lower(), item[1]))
    return options


def _open_spawn_modal(
    state: HqTuiState,
    *,
    mode: str,
    source_label: str,
    issue_id: str = "",
    issue_title: str = "",
    repo: str = "",
    repo_path: str = "",
    machine: str = "",
    title: str = "",
    priority: int = 2,
    alert_context: str = "",
    allow_default_repo: bool = True,
) -> None:
    eff_machine, eff_repo_path = _split_repo_path_and_machine(repo_path, machine)
    options = _collect_spawn_repo_options(state)
    selected_idx = 0 if (allow_default_repo and options) else -1
    if eff_repo_path:
        match_idx = next(
            (i for i, (_lbl, opt_p, opt_m) in enumerate(options) if opt_p == eff_repo_path and opt_m == eff_machine),
            None,
        )
        if match_idx is None and not eff_machine:
            match_idx = next((i for i, (_lbl, opt_p, _opt_m) in enumerate(options) if opt_p == eff_repo_path), None)
        if match_idx is None:
            name = canonical_repo_name(repo, eff_repo_path, eff_machine) or Path(eff_repo_path).name or eff_repo_path
            label = f"{eff_machine}:{name}" if eff_machine else name
            options.append((label, eff_repo_path, eff_machine))
            selected_idx = len(options) - 1
        else:
            selected_idx = match_idx
    elif repo:
        target_canon = canonical_repo_name(repo, "", eff_machine)
        match_idx = next(
            (
                i
                for i, (opt_lbl, opt_p, opt_m) in enumerate(options)
                if canonical_repo_name(
                    opt_lbl[len(opt_m) + 1 :] if (opt_m and opt_lbl.startswith(f"{opt_m}:")) else opt_lbl,
                    opt_p,
                    opt_m,
                )
                == target_canon
                and opt_m == eff_machine
            ),
            None,
        )
        if match_idx is None and not eff_machine:
            match_idx = next(
                (
                    i
                    for i, (opt_lbl, opt_p, opt_m) in enumerate(options)
                    if canonical_repo_name(
                        opt_lbl[len(opt_m) + 1 :] if (opt_m and opt_lbl.startswith(f"{opt_m}:")) else opt_lbl,
                        opt_p,
                        opt_m,
                    )
                    == target_canon
                ),
                None,
            )
        selected_idx = match_idx if match_idx is not None else -1

    eff_mode = "existing" if mode == "existing" else "new"
    state.spawn_mode = True
    state.spawn_kind = eff_mode
    state.spawn_can_toggle_existing = bool(issue_id.strip() and eff_repo_path)
    state.spawn_source_label = source_label
    state.spawn_issue_id = issue_id.strip()
    state.spawn_issue_title = issue_title.strip()
    state.spawn_repo_options = options
    state.spawn_repo_index = selected_idx
    state.spawn_repo_query = ""
    state.spawn_existing_repo_index = selected_idx
    state.spawn_title = title
    state.spawn_priority = max(0, min(4, int(priority)))
    state.spawn_alert_context = alert_context
    state.spawn_note = ""
    if selected_idx < 0:
        state.spawn_field = "repo"
    else:
        state.spawn_field = "note" if (eff_mode == "existing" or title.strip()) else "title"
    state.status_message = ""


def _build_spawn_argv(state: HqTuiState) -> tuple[str, list[str], str | None]:
    """Validate modal inputs and build `(target_machine, sub_argv, error_msg)`."""
    selected_repo_path = ""
    selected_machine = ""
    if 0 <= state.spawn_repo_index < len(state.spawn_repo_options):
        _lbl, selected_repo_path, selected_machine = state.spawn_repo_options[state.spawn_repo_index]

    target_machine = (selected_machine or state.hq_machine or "").strip()
    repo_path = selected_repo_path.strip()
    if not repo_path:
        return (target_machine, [], "Select a target repository before starting work")

    if state.spawn_kind == "existing":
        issue_id = state.spawn_issue_id.strip()
        if not issue_id:
            return (target_machine, [], "Missing bead ID for existing-bead spawn")
        sub_argv = ["--repo", repo_path, issue_id]
    else:
        title = state.spawn_title.strip()
        if not title:
            return (target_machine, [], "Enter a bead title before starting new work")
        prio = max(0, min(4, int(state.spawn_priority)))
        sub_argv = ["--repo", repo_path]
        sub_argv.extend([f"--new={title}"] if title.startswith("-") else ["--new", title])
        sub_argv.extend(["--priority", str(prio)])
        ctx = state.spawn_alert_context.strip()
        if ctx:
            sub_argv.extend([f"--body={ctx}"] if ctx.startswith("-") else ["--body", ctx])

    note = state.spawn_note.strip()
    if note:
        sub_argv.extend([f"--note={note}"] if note.startswith("-") else ["--note", note])
    sub_argv.append("--no-focus")
    return (target_machine, sub_argv, None)


def render_spawn_modal(state: HqTuiState, width: int, height: int) -> list[RenderedLine]:
    w = max(20, width)
    h = max(4, height)
    head_summary = summary_segments([(state.spawn_source_label, "muted")]) if state.spawn_source_label else []
    top_lines: list[RenderedLine] = [
        _dl(page_header("START FACTORY WORK", w, head_summary), "header"),
    ]
    if state.spawn_kind == "existing":
        mode_segs: list[tuple[str, str]] = [
            (" Mode: ", "muted"),
            (f"Existing bead {state.spawn_issue_id}", "accent"),
        ]
        if state.spawn_can_toggle_existing:
            mode_segs.append(("  (Ctrl+T -> New bead)", "muted"))
        top_lines.append(_dl(clamp_segments(tuple(mode_segs), w), "normal"))
        if state.spawn_issue_title:
            top_lines.append(RenderedLine(clamp_text(f" Issue: {state.spawn_issue_title}", w), "detail"))
    else:
        mode_segs = [
            (" Mode: ", "muted"),
            ("New bead", "accent"),
        ]
        if state.spawn_can_toggle_existing:
            mode_segs.append((f"  (Ctrl+T -> Existing bead {state.spawn_issue_id})", "muted"))
        top_lines.append(_dl(clamp_segments(tuple(mode_segs), w), "normal"))

    repo_label = "(select repository)" if state.spawn_repo_index < 0 else "(none)"
    if 0 <= state.spawn_repo_index < len(state.spawn_repo_options):
        opt_lbl, opt_path, _opt_mach = state.spawn_repo_options[state.spawn_repo_index]
        repo_label = f"{opt_lbl} ({opt_path})" if opt_lbl and opt_lbl != opt_path else opt_path
    repo_active = state.spawn_kind == "new" and state.spawn_field == "repo"
    repo_segs: list[tuple[str, str]] = [
        (" › " if repo_active else "   ", "key" if repo_active else "muted"),
        ("Target Repo: ", "muted"),
        (repo_label, "accent" if repo_active else "normal"),
    ]
    if state.spawn_repo_query:
        matched_count = len(_filtered_spawn_repo_indices(state))
        total_count = len(state.spawn_repo_options)
        repo_segs.append(
            (f"  [{state.spawn_repo_query}_] {matched_count}/{total_count}", "key" if repo_active else "muted")
        )
    elif repo_active and len(state.spawn_repo_options) > 1:
        repo_segs.append(("  (←/→, type to filter)", "muted"))
    top_lines.append(_dl(clamp_segments(tuple(repo_segs), w), "normal"))

    if state.spawn_kind == "new":
        title_active = state.spawn_field == "title"
        title_segs: list[tuple[str, str]] = [
            (" › " if title_active else "   ", "key" if title_active else "muted"),
            ("Title: ", "muted"),
            (state.spawn_title, "accent" if title_active else "normal"),
        ]
        if title_active:
            title_segs.append(("_", "key"))
        top_lines.append(_dl(clamp_segments(tuple(title_segs), w), "normal"))

        prio_active = state.spawn_field == "priority"
        prio_val = max(0, min(4, int(state.spawn_priority)))
        prio_segs: list[tuple[str, str]] = [
            (" › " if prio_active else "   ", "key" if prio_active else "muted"),
            ("Priority: ", "muted"),
            (f"P{prio_val}", "accent" if prio_active else ("warn" if prio_val in (0, 1) else "normal")),
        ]
        if prio_active:
            prio_segs.append(("  (←/→ or 0-4)", "muted"))
        top_lines.append(_dl(clamp_segments(tuple(prio_segs), w), "normal"))

    note_active = state.spawn_field == "note" or state.spawn_kind == "existing"
    note_segs: list[tuple[str, str]] = [
        (" › " if note_active else "   ", "key" if note_active else "muted"),
        ("Annotation / Note: ", "muted"),
        (state.spawn_note, "accent" if note_active else "normal"),
    ]
    if note_active:
        note_segs.append(("_", "key"))
    bottom_lines: list[RenderedLine] = [
        RenderedLine("─" * w, "divider"),
        _dl(clamp_segments(tuple(note_segs), w), "accent" if note_active else "normal"),
        RenderedLine(
            clamp_text(" Tab next field · ←/→ repo/prio · Ctrl+T toggle existing/new · Enter start · Esc cancel", w),
            "muted",
        ),
    ]

    body_budget = max(0, h - len(top_lines) - len(bottom_lines))
    middle_lines: list[RenderedLine] = []
    if body_budget > 0 and state.spawn_alert_context.strip():
        middle_lines.append(RenderedLine(clamp_text("   Alert Context:", w), "muted"))
        for raw_ln in state.spawn_alert_context.replace("\\n", "\n").splitlines():
            for wl in wrap_lines(raw_ln, max(10, w - 5)):
                if len(middle_lines) >= body_budget:
                    break
                middle_lines.append(RenderedLine(clamp_text(f"     {wl}", w), "detail"))
            if len(middle_lines) >= body_budget:
                break
    while len(middle_lines) < body_budget:
        middle_lines.append(RenderedLine("", "normal"))
    return [*top_lines, *middle_lines[:body_budget], *bottom_lines][:h]


def pending_decisions_list(state: HqTuiState) -> list[dict[str, Any]]:
    if state.remote_decisions is not None:
        return list(state.remote_decisions)
    rel_cfg = state.config_snapshot.get("releases") if isinstance(state.config_snapshot, dict) else None
    return build_pending_decisions(
        alerts=state.open_alerts,
        lanes=state.lanes,
        releases=state.releases,
        releases_cfg=rel_cfg,
    )


def recent_decisions_list(state: HqTuiState) -> list[dict[str, Any]]:
    if state.remote_recent_decisions is not None:
        return list(state.remote_recent_decisions)
    return build_recent_decisions(merge_decision_events(state.decision_events, state.recent_events), limit=6)


def lane_decisions_map(state: HqTuiState, *, now: float | None = None) -> dict[str, dict[str, Any]]:
    if state.remote_lane_decisions is not None:
        return dict(state.remote_lane_decisions)
    return build_lane_decision_states(merge_decision_events(state.decision_events, state.recent_events), state.lanes, now=now)


PENDING_DECISION_COLUMNS = (
    ("", 1, "<", 1),
    ("#", 2, ">", 3),
    ("AGE", 4, ">", 4),
    ("TARGET", 22, "<", 2),
    ("LANE", 16, "<", 6),
    ("OPTS", 4, ">", 5),
    ("TITLE", 80, "<", 0),
)


def render_decisions_view(
    state: HqTuiState,
    width: int,
    height: int,
    *,
    tz: tzinfo | None = None,
) -> list[RenderedLine]:
    w = max(20, width)
    h = max(4, height)
    now = time.time()
    lines: list[RenderedLine] = []

    lane_sum = summarize_lane_statuses(
        state.lanes,
        progress=state.lane_progress,
        agent_statuses=state.agent_statuses,
        now=now,
    )
    active_n = int(lane_sum.get("active", 0))
    attn_n = int(lane_sum.get("attention", 0))
    wait_n = int(lane_sum.get("waiting", 0))
    work_n = int(lane_sum.get("working", 0))
    held_n = int(lane_sum.get("held", 0))
    items = pending_decisions_list(state)
    if items:
        state.decisions_selected = max(0, min(state.decisions_selected, len(items) - 1))
    else:
        state.decisions_selected = 0

    title = f"DECISIONS [HQ:{state.hq_machine}]" if state.hq_machine else "DECISIONS"
    perm_n = len(state.permission_blocks)
    head_summary = summary_segments(
        [
            (f"🔑{perm_n} perm" if perm_n else "", "warn"),
            (f"▲{len(items)} pending" if items else "✓ all clear", "error" if items else "accent"),
            (
                "🔑 CEO PERM" if state.ceo_permission else ("▲ CEO BLOCKED" if state.ceo_blocked else "● CEO ok"),
                "warn" if state.ceo_permission else ("error" if state.ceo_blocked else "accent"),
            ),
            (f"{active_n}/{state.max_lanes} active", "normal"),
            (f"▲{attn_n} attn" if attn_n else "", "error"),
            (f"⏸{held_n} held" if held_n else "", "warn"),
            (f"●{work_n} working" if work_n else "", "header"),
            (f"◌{wait_n} waiting" if wait_n else "", "warn"),
        ]
    )
    lines.append(_dl(page_header(title, w, head_summary), "header"))

    if state.fleet_hosts:
        fleet_segs: list[tuple[str, str]] = [(" fleet ", "muted")]
        for idx, host in enumerate(state.fleet_hosts):
            if idx:
                fleet_segs.append((" · ", "muted"))
            m = str(host.get("machine") or "?")
            ok = bool(host.get("ok"))
            act = int(host.get("active_lanes") or 0)
            hld = int(host.get("held_lanes") or 0)
            iss = int(host.get("open_alerts") or 0) + int(host.get("blocked_lanes") or 0)
            hld_tag = f" ⏸{hld}" if hld > 0 else ""
            if not ok:
                fleet_segs.append((f"{m} ✗ offline", "error"))
            elif iss > 0:
                fleet_segs.append((f"{m} {act}L{hld_tag} ▲{iss}", "error"))
            else:
                fleet_segs.append((f"{m} {act}L{hld_tag}", "header" if act else ("warn" if hld else "muted")))
        lines.append(_seg_line(fleet_segs, w))

    lines.append(_dl(page_header(f"PENDING HUMAN DECISIONS ({len(items)})", w), "header"))
    if not items:
        lines.append(_dl(empty_state("✓ All clear — no operator decisions pending (auto-refreshing; press r to refresh)", w)))
    else:
        cells: list[list[tuple[str, str]]] = []
        for idx, item in enumerate(items):
            is_sel = idx == state.decisions_selected
            tid = str(item.get("alert_id") or item.get("lane_id") or item.get("target") or "?")
            lane_tag = str(item["lane_id"]) if item.get("lane_id") and item["lane_id"] != tid else ""
            opts = item.get("options") or []
            age = _ago(now - float(item.get("created_at") or now)) if item.get("created_at") else ""
            cells.append(
                [
                    ("›" if is_sel else "▲", "header" if is_sel else "error"),
                    (f"{idx + 1}.", "muted"),
                    (age, "muted"),
                    (tid, "normal"),
                    (lane_tag, "muted"),
                    (str(len(opts)) if opts else "", "muted"),
                    (str(item.get("title") or "").strip(), "warn"),
                ]
            )
        header_line, row_lines = grid(PENDING_DECISION_COLUMNS, cells, w)
        lines.append(_dl(header_line, "muted"))
        for idx, row_line in enumerate(row_lines):
            is_sel = idx == state.decisions_selected
            lines.append(_dl(row_line, "selected" if is_sel else "normal"))

        sel = items[state.decisions_selected]
        sel_id = str(sel.get("alert_id") or sel.get("lane_id") or sel.get("target") or "")
        sel_meta = " · ".join(str(b) for b in (sel.get("repo"), sel.get("lane_status"), sel.get("lane_stage")) if b)
        lines.append(_dl(page_header(f"SELECTED: {sel_id}", w, [(sel_meta, "muted")] if sel_meta else []), "header"))
        for wl in wrap_lines(str(sel.get("title") or ""), max(10, w - 4)):
            lines.append(RenderedLine(clamp_text(f"   {wl}", w), "warn"))
        for raw_ln in str(sel.get("body") or "(no details)").splitlines():
            style = "accent" if raw_ln.strip().lower().startswith("recommended:") else "detail"
            for wl in wrap_lines(raw_ln, max(10, w - 4)):
                lines.append(RenderedLine(clamp_text(f"   {wl}", w), style))
        sel_opts = sel.get("options") or []
        if sel_opts:
            lines.append(
                _seg_line(
                    [("   Options ", "muted"), ("d", "key"), ("/", "muted"), ("Enter", "key"), (" to pick & add an optional note", "muted")],
                    w,
                )
            )
            rec_key = sel.get("recommended_key")
            for opt in sel_opts:
                okey = str(opt.get("key") or "")
                olbl = str(opt.get("label") or "")
                is_rec = bool(rec_key) and okey == str(rec_key)
                mark = "★ " if is_rec else "  "
                for widx, wl in enumerate(wrap_lines(olbl, max(10, w - 11))):
                    lead = f"   {mark}[{okey}] " if widx == 0 else "         "
                    lines.append(RenderedLine(clamp_text(f"{lead}{wl}", w), "accent" if is_rec else "normal"))
        else:
            lines.append(
                _seg_line(
                    [("   Press ", "muted"), ("d", "key"), ("/", "muted"), ("Enter", "key"), (" to type a decision for CEO, or ", "muted"), ("a", "key"), (" to ack.", "muted")],
                    w,
                )
            )

    active_lanes = [ln for ln in state.lanes if is_lane_active(ln) or ln.status == "HELD"]
    active_lanes.sort(
        key=lambda ln: (
            describe_lane_status(
                ln,
                progress=state.lane_progress.get(ln.lane_id),
                panes=lane_pane_statuses(ln, state.agent_statuses),
                now=now,
            ).urgency,
            -(ln.updated_at or ln.created_at or 0.0),
        )
    )
    lines.append(_dl(page_header("LIVE LANES & WATCHERS", w, [(f"{len(active_lanes)} active/held", "muted")]), "header"))
    if not active_lanes:
        lines.append(_dl(empty_state("No active lanes — the CEO spawns lanes from ready beads", w)))
    else:
        lane_cells: list[list[tuple[str, str]]] = []
        for ln in active_lanes[:8]:
            panes_st = lane_pane_statuses(ln, state.agent_statuses)
            meta = describe_lane_status(ln, progress=state.lane_progress.get(ln.lane_id), panes=panes_st, now=now)
            note = (ln.blocker_summary or "").splitlines()[0] if ln.blocker_summary else ""
            lane_cells.append(
                [
                    (" ", "normal"),
                    (ln.lane_id, "normal"),
                    (STAGE_SHORT.get(ln.stage, ln.stage)[:5], "muted"),
                    (f"{meta.icon} {meta.label}", meta.tui_style),
                    (_ago(now - (ln.updated_at or ln.created_at or now)), "muted"),
                    (note, "detail"),
                ]
            )
        _hdr, lane_rows = grid(
            (("", 1, "<", 1), ("LANE", 28, "<", 2), ("STAGE", 5, "<", 4), ("STATUS", 14, "<", 1), ("UPD", 4, ">", 3), ("NOTE", 80, "<", 0)),
            lane_cells,
            w,
            flex_min=12,
        )
        lines.extend(_dl(row) for row in lane_rows)

    recent_decs = recent_decisions_list(state)
    if recent_decs:
        lines.append(_dl(page_header(f"RECENT DECISIONS ({len(recent_decs)})", w), "header"))
        for rd in recent_decs[:5]:
            ts_str = format_epoch_timestamp(rd.get("created_at"), tz=tz, compact=True) if rd.get("created_at") else ""
            tgt = str(rd.get("lane_id") or rd.get("alert_id") or rd.get("decision_id") or "?")
            delivered = bool(rd.get("delivered"))
            via = str(rd.get("delivery_via") or "")
            badge = f"✓ {via}" if delivered else f"◌ {via}"
            opt_s = f"[Opt {rd['option']}] " if rd.get("option") else ""
            dec_s = str(rd.get("decision") or "").splitlines()[0] if rd.get("decision") else ""
            segs = (
                (f"  {ts_str:<11} ", "muted"),
                (f"{badge[:12]:<12} ", "accent" if delivered else "warn"),
                (f"{tgt[:24]:<24} ", "normal"),
                (f"{opt_s}{dec_s}", "detail"),
            )
            lines.append(_seg_line(segs, w))

    max_scroll = max(0, len(lines) - h)
    scroll = max(0, min(state.decisions_scroll, max_scroll))
    state.decisions_scroll = scroll
    visible = lines[scroll : scroll + h]
    while len(visible) < h:
        visible.append(RenderedLine("", "normal"))
    return visible[:h]


def autospawn_repos_list(state: HqTuiState, *, filtered: bool = True) -> list[dict[str, Any]]:
    """Return the unified autospawn repository list, optionally filtered by `state.repos_filter`."""
    if state.remote_autospawn_repos is not None:
        rows = list(state.remote_autospawn_repos)
    else:
        rows = build_autospawn_repos(
            state.proactive_config,
            beads_snapshot=state.beads_snapshot,
            lanes=state.lanes,
            releases=state.releases,
        )
    if not filtered:
        return rows
    flt = (state.repos_filter or "all").strip().lower()
    if flt == "enabled":
        return [r for r in rows if r.get("enabled")]
    if flt == "disabled":
        return [r for r in rows if not r.get("enabled")]
    if flt == "prioritized":
        return [r for r in rows if r.get("priority_rank") is not None]
    return rows


def render_repos_view(state: HqTuiState, width: int, height: int) -> list[RenderedLine]:
    """Render the interactive Repos tab (`[8] Repos`) for autospawn toggling & prioritization."""
    w = max(1, width)
    h = max(1, height)
    all_rows = autospawn_repos_list(state, filtered=False)
    rows = autospawn_repos_list(state, filtered=True)
    pcfg = state.proactive_config
    en_count = sum(1 for r in all_rows if r.get("enabled"))
    dis_count = len(all_rows) - en_count
    prio_count = sum(1 for r in all_rows if r.get("priority_rank") is not None)
    if not pcfg.enabled:
        engine = ("autospawn OFF", "muted")
    elif pcfg.paused:
        engine = ("⏸ autospawn PAUSED", "warn")
    else:
        engine = (f"● autospawn ON ({pcfg.mode})", "accent")

    head_summary = summary_segments(
        [
            engine,
            (f"{en_count}/{len(all_rows)} enabled", "normal"),
            (f"{prio_count} prioritized" if prio_count else "", "accent"),
            (f"{dis_count} disabled" if dis_count else "", "muted"),
        ]
    )
    lines: list[RenderedLine] = [_dl(page_header("REPOS", w, head_summary), "header")]
    lines.append(
        _dl(
            toolbar(
                [("f", "filter", state.repos_filter or "all", (state.repos_filter or "all") != "all")],
                w,
                "order: P0 criticals → ranked #1..#N → other enabled",
            ),
            "muted",
        )
    )

    if not rows:
        empty_msg = (
            "No repositories discovered yet — repos appear once beads, lanes or releases reference them"
            if not all_rows
            else f"No repositories match filter {state.repos_filter} — press f to cycle"
        )
        lines.append(_dl(empty_state(empty_msg, w)))
        while len(lines) < h:
            lines.append(RenderedLine("", "normal"))
        return lines[:h]

    state.repos_selected = max(0, min(state.repos_selected, len(rows) - 1))
    cells: list[list[tuple[str, str]]] = []
    for idx, row in enumerate(rows):
        enabled = bool(row.get("enabled"))
        rank = row.get("priority_rank")
        p0_n = int(row.get("p0_beads") or 0)
        wip_n = int(row.get("active_lanes") or 0)
        held_n = int(row.get("held_lanes") or 0)
        cells.append(
            [
                ("›" if idx == state.repos_selected else " ", "header"),
                ("● ON" if enabled else "◌ OFF", "accent" if enabled else "muted"),
                (f"#{rank}" if rank is not None else "-", "accent" if rank is not None else "muted"),
                (str(row.get("repo") or "?"), "normal" if enabled else "muted"),
                (str(int(row.get("open_beads") or 0)), "normal"),
                (str(p0_n) if p0_n else "-", "warn" if p0_n else "muted"),
                (str(wip_n) if wip_n else "-", "header" if wip_n else "muted"),
                (str(held_n) if held_n else "-", "warn" if held_n else "muted"),
                (",".join(str(m) for m in (row.get("machines") or ())) or "configured", "muted"),
            ]
        )
    header_line, row_lines = grid(
        (
            ("", 1, "<", 1),
            ("STATE", 5, "<", 1),
            ("RANK", 4, ">", 2),
            ("REPO", 22, "<", 1),
            ("OPEN", 4, ">", 3),
            ("P0", 3, ">", 4),
            ("WIP", 3, ">", 5),
            ("HELD", 4, ">", 6),
            ("MACHINES", 40, "<", 0),
        ),
        cells,
        w,
        flex_min=8,
    )
    lines.append(_dl(header_line, "muted"))

    body_h = max(1, h - len(lines))
    scroll = max(0, min(state.repos_scroll, max(0, len(rows) - body_h)))
    if state.repos_selected < scroll:
        scroll = state.repos_selected
    elif state.repos_selected >= scroll + body_h:
        scroll = state.repos_selected - body_h + 1
    state.repos_scroll = scroll

    for idx in range(scroll, min(len(rows), scroll + body_h)):
        lines.append(_dl(row_lines[idx], "selected" if idx == state.repos_selected else "normal"))
    while len(lines) < h:
        lines.append(RenderedLine("", "normal"))
    return lines[:h]


def _effective_config_snapshot(state: HqTuiState) -> dict[str, Any]:
    if isinstance(state.config_snapshot, dict):
        return state.config_snapshot
    return build_config_snapshot(
        proactive_cfg=state.proactive_config,
        fleet_cfg=FleetConfig(max_lanes=state.max_lanes),
        kube_watch_cfg=None,
        releases_cfg=ReleasesConfig(),
        gates=state.active_gates,
        fleet_hosts=state.fleet_hosts,
        lanes=state.lanes,
    )


def config_items_list(state: HqTuiState) -> list[dict[str, Any]]:
    """Build flat navigable rows for the `[9] Config` TUI tab."""
    cfg = _effective_config_snapshot(state)
    p = cfg.get("proactive") or {}
    fl = cfg.get("fleet") or {}
    kw = cfg.get("kube_watch")
    rel_cfg = cfg.get("releases") or {}
    gates = cfg.get("gates") or {}
    hosts = cfg.get("hosts") or []
    items: list[dict[str, Any]] = []

    p_en = bool(p.get("enabled", False))
    p_pa = bool(p.get("paused", False))
    p_work = bool(p.get("auto_spawn_work", False))
    p_work_p = int(p.get("auto_spawn_work_max_priority") if p.get("auto_spawn_work_max_priority") is not None else 2)
    p_mode = str(p.get("mode") or "propose_and_labeled")
    p_ms = str(p.get("master_spawn_policy") or "when_no_workers")
    p_max_auto = int(p.get("max_auto_lanes") if p.get("max_auto_lanes") is not None else 2)
    p_w_auto = p.get("worker_max_auto_lanes")
    p_w_work = p.get("worker_max_work_lanes")

    modes = ("propose", "propose_and_labeled", "auto_spawn")
    next_mode = modes[(modes.index(p_mode) + 1) % len(modes)] if p_mode in modes else "propose_and_labeled"
    prev_mode = modes[(modes.index(p_mode) - 1) % len(modes)] if p_mode in modes else "propose_and_labeled"
    ms_opts = ("never", "when_no_workers", "always")
    next_ms = ms_opts[(ms_opts.index(p_ms) + 1) % len(ms_opts)] if p_ms in ms_opts else "when_no_workers"
    prev_ms = ms_opts[(ms_opts.index(p_ms) - 1) % len(ms_opts)] if p_ms in ms_opts else "when_no_workers"

    items.extend(
        [
            {
                "section": "Proactive",
                "label": "Proactive enabled",
                "value": "ON" if p_en else "OFF",
                "toggle_argv": ["proactive", "--enabled", "false" if p_en else "true"],
            },
            {
                "section": "Proactive",
                "label": "Proactive paused",
                "value": "PAUSED" if p_pa else "RUNNING",
                "toggle_argv": ["proactive", "--paused", "false" if p_pa else "true"],
            },
            {
                "section": "Proactive",
                "label": "Autospawn work",
                "value": "ON" if p_work else "OFF",
                "toggle_argv": ["proactive", "--auto-spawn-work", "false" if p_work else "true"],
            },
            {
                "section": "Proactive",
                "label": "Work max priority",
                "value": f"<= P{p_work_p}",
                "toggle_argv": ["proactive", "--work-max-priority", str((p_work_p + 1) % 5)],
                "inc_argv": ["proactive", "--work-max-priority", str(min(4, p_work_p + 1))],
                "dec_argv": ["proactive", "--work-max-priority", str(max(0, p_work_p - 1))],
            },
            {
                "section": "Proactive",
                "label": "Proactive mode",
                "value": p_mode,
                "toggle_argv": ["proactive", "--mode", next_mode],
                "inc_argv": ["proactive", "--mode", next_mode],
                "dec_argv": ["proactive", "--mode", prev_mode],
            },
            {
                "section": "Proactive",
                "label": "Master spawn policy",
                "value": p_ms,
                "toggle_argv": ["proactive", "--master-spawn", next_ms],
                "inc_argv": ["proactive", "--master-spawn", next_ms],
                "dec_argv": ["proactive", "--master-spawn", prev_ms],
            },
            {
                "section": "Proactive",
                "label": "Fleet max auto lanes",
                "value": str(p_max_auto),
                "inc_argv": ["proactive", "--max-auto-lanes", str(min(20, p_max_auto + 1))],
                "dec_argv": ["proactive", "--max-auto-lanes", str(max(0, p_max_auto - 1))],
            },
            {
                "section": "Proactive",
                "label": "Default worker auto lanes",
                "value": "unlimited" if p_w_auto is None else str(p_w_auto),
                "inc_argv": ["proactive", "--worker-max-lanes", str(1 if p_w_auto is None else min(16, int(p_w_auto) + 1))],
                "dec_argv": ["proactive", "--worker-max-lanes", str(1 if p_w_auto is None else max(0, int(p_w_auto) - 1))],
                "reset_argv": ["proactive", "--worker-max-lanes", "-1"] if p_w_auto is not None else None,
            },
            {
                "section": "Proactive",
                "label": "Default worker work lanes",
                "value": "inherit" if p_w_work is None else str(p_w_work),
                "inc_argv": ["proactive", "--worker-work-lanes", str(1 if p_w_work is None else min(16, int(p_w_work) + 1))],
                "dec_argv": ["proactive", "--worker-work-lanes", str(0 if p_w_work is None else max(0, int(p_w_work) - 1))],
                "reset_argv": ["proactive", "--worker-work-lanes", "-1"] if p_w_work is not None else None,
            },
        ]
    )

    r_dev = bool(rel_cfg.get("auto_deploy_dev", False))
    r_prod = bool(rel_cfg.get("auto_deploy_prod", False))
    r_bypass = bool(rel_cfg.get("bypass_risk_gates", False))
    items.extend(
        [
            {
                "section": "Release Auto-Deploy",
                "label": "Auto-deploy Dev",
                "value": "ON" if r_dev else "OFF",
                "toggle_argv": ["releases", "--dev", "false" if r_dev else "true"],
            },
            {
                "section": "Release Auto-Deploy",
                "label": "Auto-deploy Prod",
                "value": "ON" if r_prod else "OFF",
                "toggle_argv": ["releases", "--prod", "false" if r_prod else "true"],
            },
            {
                "section": "Release Auto-Deploy",
                "label": "Bypass risk gates (db/env/hold)",
                "value": "ON" if r_bypass else "OFF",
                "toggle_argv": ["releases", "--bypass-risk", "false" if r_bypass else "true"],
            },
        ]
    )

    for h in hosts:
        hname = str(h.get("host") or "")
        if not hname:
            continue
        is_local = bool(h.get("is_local"))
        online = bool(h.get("online"))
        role_tag = str(h.get("role") or "worker").upper()
        sec = f"Host {hname} ({role_tag})"
        h_max = h.get("max_lanes")
        h_auto = h.get("auto_lanes")
        h_auto_ov = h.get("auto_lanes_override")
        h_work = h.get("work_lanes")
        h_work_ov = h.get("work_lanes_override")
        h_held = h.get("max_held_lanes")
        h_held_ov = h.get("max_held_lanes_override")
        can_fleet = is_local or online

        items.append(
            {
                "section": sec,
                "label": f"{hname}: Total lanes (fleet.json)",
                "value": "?" if h_max is None else str(h_max),
                "inc_argv": ["host", hname, "--max-lanes", str(min(16, int(h_max or 2) + 1))] if can_fleet else None,
                "dec_argv": ["host", hname, "--max-lanes", str(max(1, int(h_max or 2) - 1))] if can_fleet else None,
            }
        )
        items.append(
            {
                "section": sec,
                "label": f"{hname}: Auto lanes",
                "value": f"{'unlimited' if h_auto is None else h_auto}{'' if is_local else (' (custom)' if h_auto_ov is not None else ' (def)')}",
                "inc_argv": ["host", hname, "--auto-lanes", str(1 if h_auto is None else min(16, int(h_auto) + 1))],
                "dec_argv": ["host", hname, "--auto-lanes", str(1 if h_auto is None else max(0, int(h_auto) - 1))],
                "reset_argv": ["host", hname, "--auto-lanes", "-1"] if (not is_local and h_auto_ov is not None) else None,
            }
        )
        items.append(
            {
                "section": sec,
                "label": f"{hname}: Work autospawn lanes",
                "value": f"{'unlimited' if h_work is None else h_work}{' (custom)' if h_work_ov is not None else ' (inherit)'}",
                "inc_argv": ["host", hname, "--work-lanes", str(1 if h_work is None else min(16, int(h_work) + 1))],
                "dec_argv": ["host", hname, "--work-lanes", str(0 if h_work is None else max(0, int(h_work) - 1))],
                "reset_argv": ["host", hname, "--work-lanes", "-1"] if h_work_ov is not None else None,
            }
        )
        held_val = "off" if h_held_ov == 0 else ("auto" if h_held is None else str(h_held))
        items.append(
            {
                "section": sec,
                "label": f"{hname}: Held lanes cap",
                "value": f"{held_val}{' (custom)' if h_held_ov is not None else ' (auto)'}",
                "inc_argv": ["host", hname, "--max-held-lanes", str(min(16, int(h_held_ov if h_held_ov is not None else (h_held or 1)) + 1))] if can_fleet else None,
                "dec_argv": ["host", hname, "--max-held-lanes", str(max(0, int(h_held_ov if h_held_ov is not None else (h_held or 2)) - 1))] if can_fleet else None,
                "reset_argv": ["host", hname, "--max-held-lanes", "-1"] if (can_fleet and h_held_ov is not None) else None,
            }
        )

    fl_disc = bool(fl.get("auto_discover_hc", True))
    items.append(
        {
            "section": "HQ Fleet",
            "label": "Auto-discover hc machines",
            "value": "ON" if fl_disc else "OFF",
            "toggle_argv": ["fleet", "--auto-discover", "false" if fl_disc else "true"],
        }
    )

    if isinstance(kw, dict):
        kw_modes = ("propose", "propose_and_renovate", "auto_safe")
        cur_kwm = str(kw.get("mode") or "propose")
        next_kwm = kw_modes[(kw_modes.index(cur_kwm) + 1) % len(kw_modes)] if cur_kwm in kw_modes else "propose"
        for lbl, key_name, flag in (
            ("Kube-Watch enabled", "enabled", "--enabled"),
            ("Kube-Watch paused", "paused", "--paused"),
            ("Watch alerts", "watch_alerts", "--watch-alerts"),
            ("Watch Renovate", "watch_renovate", "--watch-renovate"),
            ("Watch CVEs", "watch_cves", "--watch-cves"),
            ("Auto-close resolved alerts", "auto_close_resolved_alerts", "--auto-close"),
        ):
            cur_v = bool(kw.get(key_name, False))
            items.append(
                {
                    "section": "Kube-Watch",
                    "label": lbl,
                    "value": "ON" if cur_v else "OFF",
                    "toggle_argv": ["kube-watch", flag, "false" if cur_v else "true"],
                }
            )
        items.append(
            {
                "section": "Kube-Watch",
                "label": "Kube-Watch mode",
                "value": cur_kwm,
                "toggle_argv": ["kube-watch", "--mode", next_kwm],
                "inc_argv": ["kube-watch", "--mode", next_kwm],
            }
        )

    for gname in sorted(gates.keys()):
        gon = bool(gates[gname])
        items.append(
            {
                "section": "Jev Gates",
                "label": f"Gate: {gname}",
                "value": "ON" if gon else "OFF",
                "toggle_argv": ["gate", gname, "toggle"],
            }
        )

    return items


def _config_value_style(val: str) -> str:
    if val in ("ON", "RUNNING"):
        return "accent"
    if val == "PAUSED":
        return "warn"
    if val == "OFF":
        return "muted"
    return "normal"


def render_config_view(state: HqTuiState, width: int, height: int) -> list[RenderedLine]:
    """Render the interactive `[9] Config` tab for HQ, proactive, per-host lanes, kube-watch, and gates."""
    w = max(1, width)
    h = max(1, height)
    cfg = _effective_config_snapshot(state)
    p = cfg.get("proactive") or {}
    rel_cfg = cfg.get("releases") or {}
    items = config_items_list(state)
    work_on = bool(p.get("auto_spawn_work"))
    r_dev = bool(rel_cfg.get("auto_deploy_dev"))
    r_prod = bool(rel_cfg.get("auto_deploy_prod"))
    rel_summary = (
        ("auto-deploy dev+prod", "warn")
        if (r_dev and r_prod)
        else ("auto-deploy prod", "warn")
        if r_prod
        else ("auto-deploy dev", "accent")
        if r_dev
        else ("auto-deploy OFF", "muted")
    )
    if not p.get("enabled"):
        engine = ("proactive OFF", "muted")
    elif p.get("paused"):
        engine = ("⏸ proactive PAUSED", "warn")
    else:
        engine = (f"● proactive ON ({p.get('mode', 'propose_and_labeled')})", "accent")
    head_summary = summary_segments(
        [
            engine,
            (f"work autospawn ON <=P{p.get('auto_spawn_work_max_priority', 2)}" if work_on else "work autospawn OFF", "accent" if work_on else "muted"),
            rel_summary,
            (f"{len(cfg.get('hosts') or [])} host{'' if len(cfg.get('hosts') or []) == 1 else 's'}", "normal"),
        ]
    )
    lines: list[RenderedLine] = [
        _dl(page_header("CONFIG", w, head_summary), "header"),
        _dl(
            toolbar(
                [("Space/t", "toggle/cycle", "", False), ("+/-", "adjust", "", False), ("x", "reset to default", "", False)],
                w,
            ),
            "muted",
        ),
    ]
    if not items:
        lines.append(_dl(empty_state("No configuration loaded — press r to refresh", w)))
        while len(lines) < h:
            lines.append(RenderedLine("", "normal"))
        return lines[:h]

    state.config_selected = max(0, min(state.config_selected, len(items) - 1))
    label_w = max(18, min(36, max(len(str(it.get("label") or "")) for it in items)))
    value_w = max(8, min(24, max(len(str(it.get("value") or "")) for it in items)))
    label_w = max(12, min(label_w, w - value_w - 12))
    display_rows: list[tuple[int | None, RenderedLine]] = []
    last_sec = ""
    selected_line_idx = 0
    for idx, item in enumerate(items):
        sec = str(item.get("section") or "")
        if sec != last_sec:
            display_rows.append((None, _dl(page_header(sec, w), "header")))
            last_sec = sec
        selected = idx == state.config_selected
        if selected:
            selected_line_idx = len(display_rows)
        val_s = str(item.get("value") or "")
        affords = [
            k
            for k, present in (
                ("space", bool(item.get("toggle_argv"))),
                ("+/-", bool(item.get("inc_argv") or item.get("dec_argv"))),
                ("x", bool(item.get("reset_argv"))),
            )
            if present
        ]
        label = str(item.get("label") or "")
        label = label if len(label) <= label_w else label[: label_w - 1] + "…"
        segs = (
            ("› " if selected else "  ", "header"),
            (f"{label:<{label_w}}  ", "normal"),
            (f"{val_s:<{value_w}}  ", _config_value_style(val_s)),
            (" ".join(affords) if affords else "read-only", "muted"),
        )
        display_rows.append((idx, _seg_line(segs, w, "selected" if selected else "normal")))

    body_h = max(1, h - len(lines))
    scroll = max(0, min(state.config_scroll, max(0, len(display_rows) - body_h)))
    if selected_line_idx < scroll:
        scroll = max(0, selected_line_idx - 1)
    elif selected_line_idx >= scroll + body_h:
        scroll = selected_line_idx - body_h + 1
    state.config_scroll = scroll
    for _, rline in display_rows[scroll : scroll + body_h]:
        lines.append(rline)
    while len(lines) < h:
        lines.append(RenderedLine("", "normal"))
    return lines[:h]


def _agent_urgency_rank(ag: Mapping[str, Any]) -> int:
    st = str(ag.get("status") or "").strip().lower()
    sk = str(ag.get("status_kind") or "").strip().lower()
    if st in ("blocked", "error"):
        return 5 if sk == "permission" else 4
    if st == "working":
        return 3
    if st == "done":
        return 2
    return 1


def filtered_sorted_agents(state: HqTuiState) -> list[dict[str, Any]]:
    flt = state.agents_filter if state.agents_filter in AGENTS_FILTER_MODES else "all"
    items: list[dict[str, Any]] = []
    for ag in state.live_agents:
        if not isinstance(ag, dict):
            continue
        st = str(ag.get("status") or "").strip().lower()
        orig = str(ag.get("origin") or "personal").strip().lower()
        if flt == "working" and st != "working":
            continue
        if flt == "blocked" and st not in ("blocked", "error"):
            continue
        if flt in ("factory", "personal") and orig != flt:
            continue
        items.append(ag)
    items.sort(
        key=lambda a: (
            -_agent_urgency_rank(a),
            "" if str(a.get("machine") or "local") == "local" else str(a.get("machine") or ""),
            str(a.get("name") or ""),
            str(a.get("address") or ""),
        )
    )
    return items


def render_agents_view(
    state: HqTuiState,
    width: int,
    height: int,
) -> list[RenderedLine]:
    """Render the `Agents` tab listing live online/working agents across localhost and fleet."""
    w = max(1, width)
    h = max(1, height)
    summary = state.agent_summary if state.agent_summary else summarize_fleet_agents(state.live_agents)
    working_n = int(summary.get("working") or 0)
    online_n = int(summary.get("online") or 0)
    blocked_n = int(summary.get("blocked") or 0)
    hosts_n = int(summary.get("hosts_online") or 0)
    hdr_items: list[tuple[str, str]] = [
        (f"{working_n} working", "accent" if working_n else "muted"),
        (f"{online_n} online", "normal"),
        (f"{hosts_n} host" if hosts_n == 1 else f"{hosts_n} hosts", "muted"),
    ]
    if blocked_n:
        hdr_items.append((f"{blocked_n} blocked", "error"))
    hdr_segs = summary_segments(hdr_items)
    lines: list[RenderedLine] = [
        _seg_line(page_header("AGENTS", w, hdr_segs), w, "header"),
    ]
    if h >= 2:
        lines.append(RenderedLine(clamp_text(format_agent_summary_line(summary), w), "muted"))
    if h >= 3:
        flt = state.agents_filter if state.agents_filter in AGENTS_FILTER_MODES else "all"
        tb_segs = toolbar((("f", "filter", flt, flt != "all"), ("", "sort", "urgency", False)), w)
        lines.append(_seg_line(tb_segs, w, "normal"))

    items = filtered_sorted_agents(state)
    if items:
        state.agents_cursor = max(0, min(state.agents_cursor, len(items) - 1))
    else:
        state.agents_cursor = 0

    body_h = max(0, h - len(lines))
    if body_h <= 0:
        return lines[:h]
    if not items:
        empty_msg = "No matching agents" if online_n > 0 else "No live agents online"
        lines.append(_seg_line(empty_state(f"{empty_msg} — f: filter · r: refresh", w, "muted"), w, "muted"))
        while len(lines) < h:
            lines.append(RenderedLine("", "normal"))
        return lines[:h]

    display_rows: list[RenderedLine] = []
    for idx, ag in enumerate(items):
        selected = idx == state.agents_cursor
        st_raw = str(ag.get("status") or "live").strip().lower()
        sk_raw = str(ag.get("status_kind") or "").strip().lower()
        if st_raw in ("blocked", "error"):
            st_lbl = "PERM" if sk_raw == "permission" else "BLOCK"
            st_style = "error"
        elif st_raw == "working":
            st_lbl = "WORK"
            st_style = "accent"
        elif st_raw == "done":
            st_lbl = "DONE"
            st_style = "ok"
        else:
            st_lbl = "IDLE"
            st_style = "muted"
        origin = "fac" if str(ag.get("origin") or "").lower() == "factory" else "usr"
        mach = str(ag.get("machine") or "local")
        name = str(ag.get("name") or ag.get("address") or "")
        if ag.get("parent"):
            name = f"└ {name}"
        kind = str(ag.get("kind") or "")
        ctx = str(ag.get("lane_id") or "")
        if ctx and ag.get("stage"):
            ctx = f"{ctx} ({ag.get('stage')})"
        elif not ctx:
            ctx = str(ag.get("space") or ag.get("cwd") or "")
        if w >= 88:
            segs: tuple[tuple[str, str], ...] = (
                ("› " if selected else "  ", "header"),
                (f"{st_lbl:<5} ", st_style),
                (f"{origin:<3} ", "accent" if origin == "fac" else "muted"),
                (f"{kind[:8]:<8} ", "muted"),
                (f"{mach[:12]:<12} ", "normal"),
                (f"{name[:20]:<20} ", "normal"),
                (ctx, "detail"),
            )
        elif w >= 50:
            segs = (
                ("› " if selected else "  ", "header"),
                (f"{st_lbl:<5} ", st_style),
                (f"{origin:<3} ", "accent" if origin == "fac" else "muted"),
                (f"{name[:16]:<16} ", "normal"),
                (mach, "muted"),
            )
        else:
            segs = (
                ("›" if selected else " ", "header"),
                (f"{st_lbl[:4]} ", st_style),
                (name, "normal"),
            )
        display_rows.append(_seg_line(segs, w, "selected" if selected else "normal"))

    scroll = max(0, min(state.agents_scroll, max(0, len(display_rows) - body_h)))
    if state.agents_cursor < scroll:
        scroll = state.agents_cursor
    elif state.agents_cursor >= scroll + body_h:
        scroll = state.agents_cursor - body_h + 1
    state.agents_scroll = scroll
    lines.extend(display_rows[scroll : scroll + body_h])
    while len(lines) < h:
        lines.append(RenderedLine("", "normal"))
    return lines[:h]


def render_hq_tui_frame(
    state: HqTuiState,
    width: int,
    height: int,
    *,
    tz: tzinfo | None = None,
) -> list[RenderedLine]:
    """Render a complete TUI frame guaranteed to fit within `(width, height)`."""
    w = max(1, width)
    h = max(1, height)
    if w < 20 or h < 5:
        tiny_lines = [
            RenderedLine(clamp_text("HQ TUI", w), "header"),
            RenderedLine(clamp_text(f"Pane {w}x{h} too small", w), "muted"),
            RenderedLine(clamp_text("Need >=20x5", w), "muted"),
        ]
        return tiny_lines[:h]

    tab_line = _render_tab_bar(state, w, tz=tz)
    footer_line = _render_footer(state, w)
    body_height = max(1, h - 2)

    if state.decision_mode:
        body = render_decision_modal(state, w, body_height)
    elif state.spawn_mode:
        body = render_spawn_modal(state, w, body_height)
    elif state.active_tab == "dash":
        body = render_dash_view(state, w, body_height, tz=tz)
    elif state.active_tab == "stats":
        body = render_stats_view(state, w, body_height)
    elif state.active_tab == "lanes":
        body = render_lanes_view(state, w, body_height, tz=tz)
    elif state.active_tab == "graphs":
        body = render_graphs_view(state, w, body_height, tz=tz)
    elif state.active_tab == "releases":
        body = render_releases_view(state, w, body_height, tz=tz)
    elif state.active_tab == "skills":
        body = render_skills_view(state, w, body_height)
    elif state.active_tab == "decisions":
        body = render_decisions_view(state, w, body_height, tz=tz)
    elif state.active_tab == "repos":
        body = render_repos_view(state, w, body_height)
    elif state.active_tab == "config":
        body = render_config_view(state, w, body_height)
    elif state.active_tab == "agents":
        body = render_agents_view(state, w, body_height)
    else:
        body = render_beads_view(state, w, body_height, tz=tz)

    while len(body) < body_height:
        body.append(RenderedLine("", "normal"))

    frame = [tab_line, *body[:body_height], footer_line]
    out: list[RenderedLine] = []
    for line in frame[:h]:
        style = line.style if line.style in VALID_STYLES else "normal"
        if style == "selected":
            base = "".join(t for t, _ in clamp_segments(line.segments, w)) if line.segments else clamp_text(line.text, w)
            padded = base + " " * max(0, w - len(base))
            out.append(RenderedLine(padded, style, ((padded, "selected"),)))
        elif line.segments:
            segs = tuple((t, s if s in VALID_STYLES else "normal") for t, s in clamp_segments(line.segments, w))
            out.append(RenderedLine("".join(t for t, _ in segs), style, segs))
        else:
            out.append(RenderedLine(clamp_text(line.text, w), style))
    return out


def _normalize_key(key: int | str) -> str:
    if isinstance(key, str):
        return key
    key_map = {
        curses.KEY_DOWN: "KEY_DOWN",
        curses.KEY_UP: "KEY_UP",
        curses.KEY_LEFT: "KEY_LEFT",
        curses.KEY_RIGHT: "KEY_RIGHT",
        curses.KEY_NPAGE: "KEY_NPAGE",
        curses.KEY_PPAGE: "KEY_PPAGE",
        curses.KEY_HOME: "KEY_HOME",
        curses.KEY_END: "KEY_END",
        curses.KEY_ENTER: "KEY_ENTER",
        curses.KEY_BACKSPACE: "KEY_BACKSPACE",
        curses.KEY_BTAB: "KEY_BTAB",
        curses.KEY_RESIZE: "KEY_RESIZE",
        10: "\n",
        13: "\r",
        9: "\t",
        27: "\x1b",
        4: "\x04",
        21: "\x15",
        8: "\x7f",
        127: "\x7f",
    }
    if key in key_map:
        return key_map[key]
    if 0 <= key <= 0x10FFFF:
        return chr(key)
    return ""


_ESC_FINAL_KEYS: dict[str, int] = {
    "A": curses.KEY_UP,
    "B": curses.KEY_DOWN,
    "C": curses.KEY_RIGHT,
    "D": curses.KEY_LEFT,
    "H": curses.KEY_HOME,
    "F": curses.KEY_END,
    "Z": curses.KEY_BTAB,
}
_ESC_TILDE_KEYS: dict[str, int] = {
    "1": curses.KEY_HOME,
    "7": curses.KEY_HOME,
    "4": curses.KEY_END,
    "8": curses.KEY_END,
    "5": curses.KEY_PPAGE,
    "6": curses.KEY_NPAGE,
}


def decode_escape_sequence(seq: str) -> int | None:
    """Map a raw terminal escape sequence (without the leading ESC) to a curses key code.

    Covers both CSI (`[C`) and SS3 (`OC`) cursor forms, xterm modifiers (`[1;5C`),
    and `~` keys (`[5~`), which curses misses when the terminal ignores keypad
    application mode or its terminfo does not match the emulator.
    """
    if len(seq) < 2 or seq[0] not in "[O":
        return None
    body, final = seq[1:-1], seq[-1]
    if final == "~":
        return _ESC_TILDE_KEYS.get(body.split(";", 1)[0])
    if final in _ESC_FINAL_KEYS and all(ch.isdigit() or ch == ";" for ch in body):
        return _ESC_FINAL_KEYS[final]
    return None


def read_key(stdscr: Any, *, restore_timeout_ms: int = 150) -> int:
    """`getch()` that also decodes raw arrow/navigation escape sequences; a lone ESC stays 27."""
    ch = stdscr.getch()
    if ch != 27:
        return ch
    seq = ""
    stdscr.timeout(30)
    try:
        while len(seq) < 8:
            nxt = stdscr.getch()
            if nxt == -1:
                break
            if not (0 <= nxt <= 127):
                curses.ungetch(nxt)
                break
            seq += chr(nxt)
            if len(seq) == 1 and seq not in "[O":
                break
            if len(seq) >= 2 and (seq[-1].isalpha() or seq[-1] == "~"):
                break
    finally:
        stdscr.timeout(restore_timeout_ms)
    if not seq:
        return 27
    decoded = decode_escape_sequence(seq)
    if decoded is not None:
        return decoded
    for extra in reversed(seq):
        curses.ungetch(ord(extra))
    return 27


def _move_beads_cursor(state: HqTuiState, delta: int | None, *, to_end: bool = False) -> None:
    visible = sync_beads_selection(state)
    if not visible:
        return
    keys = [bead_key(issue) for issue in visible]
    if delta is None:
        state.selected_key = keys[-1] if to_end else keys[0]
        return
    cur = keys.index(state.selected_key) if state.selected_key in keys else 0
    nxt = max(0, min(len(keys) - 1, cur + delta))
    state.selected_key = keys[nxt]


def _move_lanes_cursor(state: HqTuiState, delta: int | None, *, to_end: bool = False) -> None:
    lanes = sync_lanes_selection(state)
    if not lanes:
        return
    ids = [ln.lane_id for ln in lanes]
    if delta is None:
        state.selected_lane_id = ids[-1] if to_end else ids[0]
        return
    cur = ids.index(state.selected_lane_id) if state.selected_lane_id in ids else 0
    nxt = max(0, min(len(ids) - 1, cur + delta))
    state.selected_lane_id = ids[nxt]


def _toggle_attention_expand(state: HqTuiState, item: AttentionItem) -> None:
    key = attention_key(item)
    if key in state.expanded_attention:
        state.expanded_attention.remove(key)
    else:
        state.expanded_attention.add(key)


def _jump_to_attention(state: HqTuiState, item: AttentionItem) -> set[str]:
    """Switch to the tab owning `item`, select and expand it, and return follow-up actions."""
    actions: set[str] = set()
    if item.kind == "lane" and any(ln.lane_id == item.target_id for ln in state.lanes):
        state.active_tab = "lanes"
        state.selected_lane_id = item.target_id
        state.expanded_lanes.add(item.target_id)
        if item.target_id not in state.lane_events_cache:
            state.lane_events_loading.add(item.target_id)
            actions.add("fetch_lane_events")
    elif item.kind == "release" and any(r.release_id == item.target_id for r in state.releases):
        state.active_tab = "releases"
        state.selected_release_id = item.target_id
        state.expanded_releases.add(item.target_id)
    elif item.kind == "ceo":
        state.active_tab = "dash"
        _toggle_attention_expand(state, item)
        state.status_message = item.detail or "Switch to the ceo pane in factory-hq to respond"
    elif item.kind == "alert":
        state.active_tab = "dash"
        _toggle_attention_expand(state, item)
        state.status_message = item.detail or item.label or "Human attention required"
    elif item.kind == "proactive":
        matched = False
        for issue in state.beads_snapshot.get("issues") or ():
            if getattr(issue, "id", None) == item.target_id:
                state.active_tab = "beads"
                state.selected_key = bead_key(issue)
                state.expanded_keys.add(state.selected_key)
                actions.add("fetch_bead_detail")
                matched = True
                break
        if not matched:
            state.active_tab = "dash"
            _toggle_attention_expand(state, item)
        state.status_message = item.detail or item.label or "Proactive proposal"
    elif item.kind == "beads":
        state.active_tab = "dash"
        _toggle_attention_expand(state, item)
        state.status_message = item.detail or item.label or "Beads scan error"
    else:
        state.active_tab = item.tab if item.tab in TABS else "beads"
    return actions


def _resolve_beads_scan_target(state: HqTuiState, item: AttentionItem) -> tuple[str, str, str, list[str]]:
    raw_errors = state.beads_snapshot.get("errors") or {}
    if isinstance(raw_errors, dict) and raw_errors:
        affected_keys = sorted(str(k).strip() for k in raw_errors.keys() if str(k).strip())
    else:
        affected_keys = [tok.strip() for tok in (item.detail or "").split(",") if tok.strip()]

    if len(affected_keys) != 1:
        return ("", "", "", affected_keys)

    key = affected_keys[0]
    err_machine = ""
    err_path = ""
    err_repo = ""
    if key.startswith("/"):
        err_path = key
    elif ":" in key:
        m_part, _, rest = key.partition(":")
        m_clean = m_part.strip()
        err_machine = "" if m_clean == "local" else m_clean
        rest = rest.strip()
        if rest.startswith("/"):
            err_path = rest
        else:
            err_repo = rest
    else:
        err_repo = key

    options = _collect_spawn_repo_options(state)
    if err_path:
        for opt_lbl, opt_p, opt_m in options:
            if opt_p == err_path and opt_m == err_machine:
                return (canonical_repo_name(opt_lbl, opt_p, opt_m), opt_p, opt_m, affected_keys)
    elif err_repo:
        target_canon = canonical_repo_name(err_repo, "", err_machine)
        for opt_lbl, opt_p, opt_m in options:
            clean_lbl = opt_lbl[len(opt_m) + 1 :] if (opt_m and opt_lbl.startswith(f"{opt_m}:")) else opt_lbl
            opt_canon = canonical_repo_name(clean_lbl, opt_p, opt_m)
            if opt_canon == target_canon and opt_m == err_machine:
                return (opt_canon, opt_p, opt_m, affected_keys)

    return ("", "", "", affected_keys)


def _open_spawn_from_attention(state: HqTuiState, item: AttentionItem) -> None:
    """Resolve `item` on Dash into an existing-bead or new-bead spawn modal."""
    if item.kind == "beads":
        raw_errors = state.beads_snapshot.get("errors") or {}
        if isinstance(raw_errors, dict) and raw_errors:
            err_lines = [f"{k}: {raw_errors[k]}" for k in sorted(raw_errors.keys())]
            alert_context = "\n".join(err_lines)
        else:
            alert_context = (item.detail or item.label or "").strip()
        remediation_hint = "Run: factory-ctl fleet sync-beads --dry-run (or --bootstrap)"
        alert_context = f"{alert_context}\n\n{remediation_hint}" if alert_context else remediation_hint
        repo, repo_path, machine, affected_keys = _resolve_beads_scan_target(state, item)
        if repo_path and len(affected_keys) == 1:
            _open_spawn_modal(
                state,
                mode="new",
                source_label=f"Beads scan: {affected_keys[0]}",
                repo=repo,
                repo_path=repo_path,
                machine=machine,
                title=f"Fix beads scan error in {affected_keys[0]}",
                alert_context=alert_context,
                allow_default_repo=False,
            )
            return
        state.expanded_attention.add(attention_key(item))
        affected_desc = ", ".join(affected_keys) if affected_keys else (item.detail or "unknown")
        state.status_message = (
            f"Beads scan affects {affected_desc}; cannot auto-target single repo. "
            "Run: factory-ctl fleet sync-beads --dry-run (or --bootstrap)"
        )
        return

    issues = list(state.beads_snapshot.get("issues") or ())

    def _find_issue(issue_id: str, repo_hint: str = "", machine_hint: str = "") -> BeadIssue | None:
        if not issue_id:
            return None
        canon_hint = canonical_repo_name(repo_hint, "", machine_hint) if repo_hint else ""
        fallback: BeadIssue | None = None
        for iss in issues:
            if iss.id != issue_id:
                continue
            if canon_hint and canonical_repo_name(iss.repo, iss.repo_path, iss.machine) == canon_hint:
                return iss
            if fallback is None:
                fallback = iss
        return fallback

    def _from_lane(ln: LaneRecord, alert: AlertRecord | None = None) -> None:
        issue_id = (ln.issue_id or (alert.issue_id if alert else "") or "").strip()
        repo = (ln.repo_name or (alert.repo if alert else "") or "").strip()
        repo_path = (ln.repo_root or (alert.repo_path if alert else "") or "").strip()
        machine = (ln.machine or (alert.machine if alert else "") or "").strip()
        matched_iss = _find_issue(issue_id, repo, machine)
        if matched_iss is not None:
            repo_path = repo_path or matched_iss.repo_path
            repo = repo or matched_iss.repo
            machine = machine or matched_iss.machine
        issue_title = ((matched_iss.title if matched_iss else "") or (alert.title if alert else "") or item.label).strip()
        ctx = ((alert.body if alert and alert.body else "") or item.detail or ln.blocker_summary or "").replace("\\n", "\n").strip()
        if issue_id and repo_path:
            _open_spawn_modal(
                state,
                mode="existing",
                source_label=f"Lane: {ln.lane_id}",
                issue_id=issue_id,
                issue_title=issue_title,
                repo=repo,
                repo_path=repo_path,
                machine=machine,
                title=issue_title,
                priority=matched_iss.priority if matched_iss is not None else 2,
                alert_context=ctx,
                allow_default_repo=False,
            )
        else:
            _open_spawn_modal(
                state,
                mode="new",
                source_label=f"Lane: {ln.lane_id}",
                repo=repo,
                repo_path=repo_path,
                machine=machine,
                title=issue_title,
                alert_context=ctx,
                allow_default_repo=False,
            )

    if item.kind in ("alert", "permission"):
        _, raw_target_id = split_machine_key(item.target_id)
        target_ids = {t for t in (item.target_id, raw_target_id) if t}
        matched_alert = next((a for a in state.open_alerts if a.alert_id in target_ids), None)
        if matched_alert is None and item.kind == "permission":
            matched_lane = next((ln for ln in state.lanes if ln.lane_id in target_ids), None)
            lane_alert = next((a for a in state.open_alerts if a.lane_id in target_ids), None)
            if matched_lane is not None:
                _from_lane(matched_lane, lane_alert)
                return
            matched_alert = lane_alert

        if matched_alert is not None:
            issue_id = (matched_alert.issue_id or "").strip()
            repo = (matched_alert.repo or "").strip()
            repo_path = (matched_alert.repo_path or "").strip()
            machine = (matched_alert.machine or "").strip()
            issue_title = ""
            prio = 2
            ref_ids, ref_repo = extract_alert_bead_refs(matched_alert.body, title=matched_alert.title)
            if not issue_id and ref_ids:
                issue_id = ref_ids[0]

            if matched_alert.lane_id:
                _, raw_lid = split_machine_key(matched_alert.lane_id)
                lane_ids = {t for t in (matched_alert.lane_id, raw_lid) if t}
                ln = next((l for l in state.lanes if l.lane_id in lane_ids), None)
                if ln is not None:
                    issue_id = issue_id or (ln.issue_id or "").strip()
                    repo = repo or (ln.repo_name or "").strip()
                    repo_path = repo_path or (ln.repo_root or "").strip()
                    machine = machine or (ln.machine or "").strip()

            prop = next(
                (
                    p
                    for p in state.proactive_proposals
                    if (matched_alert.alert_id and p.alert_id == matched_alert.alert_id)
                    or (matched_alert.dedupe_key and p.dedupe_key == matched_alert.dedupe_key)
                    or (issue_id and p.issue_id == issue_id)
                ),
                None,
            )
            if prop is not None:
                issue_id = issue_id or (prop.issue_id or "").strip()
                repo = repo or (prop.repo or "").strip()
                repo_path = repo_path or (prop.repo_path or "").strip()
                machine = machine or (prop.machine or "").strip()
                issue_title = issue_title or (prop.title or "").strip()
                prio = prop.priority

            if not repo and ref_repo:
                repo = ref_repo

            matched_iss = _find_issue(issue_id, repo, machine)
            if matched_iss is not None:
                repo = repo or matched_iss.repo
                repo_path = repo_path or matched_iss.repo_path
                machine = machine or matched_iss.machine
                issue_title = issue_title or matched_iss.title
                prio = matched_iss.priority

            if not repo_path and not repo:
                options = _collect_spawn_repo_options(state)
                inferred_repo, inferred_path, inferred_machine = _infer_repo_from_text(
                    options,
                    primary_text=f"{matched_alert.title or ''} {item.label or ''}",
                    secondary_text=f"{matched_alert.body or ''} {item.detail or ''}",
                    preferred_machine=machine,
                )
                if not inferred_path and (matched_alert.source or "").strip().lower() in _HQ_DOTFILES_ALERT_SOURCES:
                    inferred_repo, inferred_path, inferred_machine = _lookup_repo_in_options(options, "dotfiles")
                if inferred_path:
                    repo = inferred_repo
                    repo_path = inferred_path
                    machine = inferred_machine

            title_str = (matched_alert.title or item.label or "").strip()
            body_str = (matched_alert.body or "").replace("\\n", "\n").strip()
            if body_str and body_str != title_str:
                alert_ctx = f"{title_str}\n\n{body_str}" if title_str else body_str
            else:
                alert_ctx = body_str or title_str or item.detail

            if issue_id and repo_path:
                _open_spawn_modal(
                    state,
                    mode="existing",
                    source_label=f"Alert: {matched_alert.alert_id}",
                    issue_id=issue_id,
                    issue_title=issue_title or title_str,
                    repo=repo,
                    repo_path=repo_path,
                    machine=machine,
                    title=issue_title or title_str,
                    priority=prio,
                    alert_context=alert_ctx,
                    allow_default_repo=False,
                )
            else:
                _open_spawn_modal(
                    state,
                    mode="new",
                    source_label=f"Alert: {matched_alert.alert_id}",
                    repo=repo,
                    repo_path=repo_path,
                    machine=machine,
                    title=title_str,
                    priority=prio,
                    alert_context=alert_ctx,
                    allow_default_repo=False,
                )
            return

        options = _collect_spawn_repo_options(state)
        inferred_repo, inferred_path, inferred_machine = _infer_repo_from_text(
            options,
            primary_text=item.label or "",
            secondary_text=item.detail or "",
        )
        _open_spawn_modal(
            state,
            mode="new",
            source_label=f"Attention: {item.kind}",
            repo=inferred_repo,
            repo_path=inferred_path,
            machine=inferred_machine,
            title=item.label,
            alert_context=(item.detail or item.label or "").strip(),
            allow_default_repo=False,
        )
        return

    if item.kind == "proactive":
        prop = next((p for p in state.proactive_proposals if p.issue_id == item.target_id), None)
        matched_iss = _find_issue(item.target_id, prop.repo if prop else "", prop.machine if prop else "")
        issue_id = (prop.issue_id if prop else (matched_iss.id if matched_iss else item.target_id)).strip()
        repo = (prop.repo if prop else (matched_iss.repo if matched_iss else "")).strip()
        repo_path = (prop.repo_path if prop else (matched_iss.repo_path if matched_iss else "")).strip()
        machine = (prop.machine if prop else (matched_iss.machine if matched_iss else "")).strip()
        issue_title = (prop.title if prop else (matched_iss.title if matched_iss else item.detail or item.label)).strip()
        prio = prop.priority if prop is not None else (matched_iss.priority if matched_iss is not None else 2)
        ctx = ((prop.reason or prop.tier_reason) if prop is not None else (item.detail or "")).strip()
        if issue_id and repo_path:
            _open_spawn_modal(
                state,
                mode="existing",
                source_label=f"Proposal: {issue_id}",
                issue_id=issue_id,
                issue_title=issue_title,
                repo=repo,
                repo_path=repo_path,
                machine=machine,
                title=issue_title,
                priority=prio,
                alert_context=ctx,
                allow_default_repo=False,
            )
        else:
            _open_spawn_modal(
                state,
                mode="new",
                source_label=f"Proposal: {issue_id or item.label}",
                repo=repo,
                repo_path=repo_path,
                machine=machine,
                title=issue_title,
                priority=prio,
                alert_context=ctx or item.detail,
                allow_default_repo=False,
            )
        return

    if item.kind == "lane":
        matched_lane = next((ln for ln in state.lanes if ln.lane_id == item.target_id), None)
        _, raw_lid = split_machine_key(item.target_id)
        lane_alert = next((a for a in state.open_alerts if a.lane_id in (item.target_id, raw_lid)), None)
        if matched_lane is not None:
            _from_lane(matched_lane, lane_alert)
            return

    if item.kind == "release":
        rel = next((r for r in state.releases if r.release_id == item.target_id), None)
        if rel is not None:
            matched_iss = _find_issue(rel.issue_id or "", rel.repo_name, rel.machine)
            if (
                matched_iss is not None
                and (matched_iss.status or "").strip().lower() in ("open", "ready", "blocked")
                and matched_iss.repo_path
            ):
                _open_spawn_modal(
                    state,
                    mode="existing",
                    source_label=f"Release: {rel.release_id}",
                    issue_id=matched_iss.id,
                    issue_title=matched_iss.title,
                    repo=matched_iss.repo or rel.repo_name,
                    repo_path=matched_iss.repo_path or rel.repo_root,
                    machine=matched_iss.machine or rel.machine,
                    title=matched_iss.title,
                    priority=matched_iss.priority,
                    alert_context=(rel.error_summary or rel.rollout_detail or item.detail or "").strip(),
                )
            else:
                _open_spawn_modal(
                    state,
                    mode="new",
                    source_label=f"Release: {rel.release_id}",
                    repo=rel.repo_name,
                    repo_path=rel.repo_root,
                    machine=rel.machine,
                    title=f"Fix {rel.repo_name}: {item.label}",
                    alert_context=(rel.error_summary or rel.rollout_detail or item.detail or "").strip(),
                )
            return

    options = _collect_spawn_repo_options(state)
    inferred_repo, inferred_path, inferred_machine = _infer_repo_from_text(
        options,
        primary_text=item.label or "",
        secondary_text=item.detail or "",
    )
    if not inferred_path and item.kind == "ceo":
        inferred_repo, inferred_path, inferred_machine = _lookup_repo_in_options(options, "dotfiles")
    _open_spawn_modal(
        state,
        mode="new",
        source_label=f"Attention: {item.kind}",
        repo=inferred_repo,
        repo_path=inferred_path,
        machine=inferred_machine,
        title="" if item.kind == "ceo" else item.label,
        alert_context=(item.detail or item.label or "").strip(),
        allow_default_repo=False,
    )


def handle_key(
    state: HqTuiState,
    key: int | str,
    *,
    page_size: int = 10,
) -> tuple[bool, set[str]]:
    """Apply a single key event to `state`, returning `(should_quit, requested_actions)`."""
    k = _normalize_key(key)
    if not k or k == "KEY_RESIZE":
        return (False, set())

    actions: set[str] = set()
    step = max(1, page_size)

    if state.decision_mode:
        if k == "\x1b":
            state.decision_mode = False
            state.decision_input = ""
            state.status_message = "Decision cancelled"
        elif k in ("KEY_UP", "KEY_BTAB"):
            if state.decision_options:
                if state.decision_selected_option is None:
                    state.decision_selected_option = len(state.decision_options) - 1
                elif state.decision_selected_option == 0:
                    state.decision_selected_option = None
                else:
                    state.decision_selected_option -= 1
        elif k in ("KEY_DOWN", "\t"):
            if state.decision_options:
                if state.decision_selected_option is None:
                    state.decision_selected_option = 0
                elif state.decision_selected_option + 1 < len(state.decision_options):
                    state.decision_selected_option += 1
                else:
                    state.decision_selected_option = None
        elif k in ("KEY_NPAGE", "\x04"):
            state.decision_scroll += step
        elif k in ("KEY_PPAGE", "\x15"):
            state.decision_scroll = max(0, state.decision_scroll - step)
        elif k in ("\n", "\r", "KEY_ENTER"):
            opt_key = ""
            if state.decision_selected_option is not None and 0 <= state.decision_selected_option < len(state.decision_options):
                opt_key = state.decision_options[state.decision_selected_option][0]
            note = state.decision_input.strip()
            if not opt_key and not note:
                state.status_message = "Select an option or type a decision before Enter"
            else:
                state.pending_decision_action = (
                    state.decision_target_alert_id,
                    state.decision_target_lane_id,
                    opt_key,
                    note,
                )
                state.decision_mode = False
                state.decision_input = ""
                state.status_message = "Submitting operator decision..."
                actions.add("decision_action")
        elif k in ("\x7f", "\b", "KEY_BACKSPACE"):
            state.decision_input = state.decision_input[:-1]
        elif len(k) == 1 and k.isprintable():
            matched_opt = None
            if not state.decision_input and k.isdigit() and state.decision_options:
                for idx, (okey, _olbl) in enumerate(state.decision_options):
                    if okey == k:
                        matched_opt = idx
                        break
            if matched_opt is not None:
                state.decision_selected_option = matched_opt
            else:
                state.decision_input += k
        return (False, actions)

    if state.spawn_mode:
        if k == "\x1b":
            state.spawn_mode = False
            state.status_message = "Spawn cancelled"
        elif k in ("\t", "KEY_DOWN", "KEY_BTAB", "KEY_UP"):
            if state.spawn_kind == "new":
                cur_idx = _SPAWN_NEW_FIELDS.index(state.spawn_field) if state.spawn_field in _SPAWN_NEW_FIELDS else 0
                delta = -1 if k in ("KEY_BTAB", "KEY_UP") else 1
                state.spawn_field = _SPAWN_NEW_FIELDS[(cur_idx + delta) % len(_SPAWN_NEW_FIELDS)]
            else:
                state.spawn_field = "note"
        elif k == "\x14":
            if state.spawn_can_toggle_existing:
                if state.spawn_kind == "existing":
                    state.spawn_kind = "new"
                    state.spawn_field = "note" if state.spawn_title.strip() else "title"
                else:
                    state.spawn_kind = "existing"
                    state.spawn_repo_index = state.spawn_existing_repo_index
                    state.spawn_field = "note"
            else:
                state.status_message = "No existing bead available for this item"
        elif k in ("KEY_LEFT", "KEY_RIGHT"):
            delta = -1 if k == "KEY_LEFT" else 1
            if state.spawn_field == "repo" and state.spawn_repo_options:
                filtered = _filtered_spawn_repo_indices(state)
                if not filtered:
                    state.spawn_repo_index = -1
                elif state.spawn_repo_index not in filtered:
                    state.spawn_repo_index = filtered[0] if k == "KEY_RIGHT" else filtered[-1]
                else:
                    pos = filtered.index(state.spawn_repo_index)
                    state.spawn_repo_index = filtered[(pos + delta) % len(filtered)]
            elif state.spawn_field == "priority" and state.spawn_kind == "new":
                state.spawn_priority = max(0, min(4, state.spawn_priority + delta))
        elif k == "\x15":
            if state.spawn_field == "repo" and state.spawn_kind == "new":
                state.spawn_repo_query = ""
        elif k in ("\n", "\r", "KEY_ENTER"):
            target_machine, sub_argv, err_msg = _build_spawn_argv(state)
            if err_msg is not None:
                state.status_message = err_msg
            else:
                state.pending_spawn_action = (target_machine, sub_argv)
                state.spawn_mode = False
                state.status_message = f"Starting factory work ({state.spawn_issue_id or clamp_text(state.spawn_title, 32)})..."
                actions.add("spawn_submit")
        elif k in ("\x7f", "\b", "KEY_BACKSPACE"):
            if state.spawn_field == "title" and state.spawn_kind == "new":
                state.spawn_title = state.spawn_title[:-1]
            elif state.spawn_field == "repo" and state.spawn_kind == "new":
                state.spawn_repo_query = state.spawn_repo_query[:-1]
                filtered = _filtered_spawn_repo_indices(state)
                if state.spawn_repo_index not in filtered:
                    state.spawn_repo_index = filtered[0] if filtered else -1
            elif state.spawn_field == "note" or state.spawn_kind == "existing":
                state.spawn_note = state.spawn_note[:-1]
        elif len(k) == 1 and k.isprintable():
            if state.spawn_field == "title" and state.spawn_kind == "new":
                state.spawn_title += k
            elif state.spawn_field == "repo" and state.spawn_kind == "new":
                state.spawn_repo_query += k
                filtered = _filtered_spawn_repo_indices(state)
                if state.spawn_repo_index not in filtered:
                    state.spawn_repo_index = filtered[0] if filtered else -1
            elif state.spawn_field == "priority" and state.spawn_kind == "new":
                if k in "01234":
                    state.spawn_priority = int(k)
            elif state.spawn_field == "note" or state.spawn_kind == "existing":
                state.spawn_note += k
        return (False, actions)

    if state.search_mode and state.active_tab == "beads":
        if k == "\x1b":
            state.search_query = ""
            state.search_mode = False
            state.beads_scroll = 0
            sync_beads_selection(state)
        elif k in ("\n", "\r", "KEY_ENTER"):
            state.search_mode = False
        elif k in ("\x7f", "\b", "KEY_BACKSPACE"):
            state.search_query = state.search_query[:-1]
            state.beads_scroll = 0
            sync_beads_selection(state)
        elif len(k) == 1 and k.isprintable():
            state.search_query += k
            state.beads_scroll = 0
            sync_beads_selection(state)
        return (False, actions)

    if state.skills_search_mode and state.active_tab == "skills":
        if k == "\x1b":
            state.skills_search_query = ""
            state.skills_search_mode = False
            state.skills_selected_index = 0
            state.skills_scroll = 0
        elif k in ("\n", "\r", "KEY_ENTER"):
            state.skills_search_mode = False
        elif k in ("\x7f", "\b", "KEY_BACKSPACE"):
            state.skills_search_query = state.skills_search_query[:-1]
            state.skills_selected_index = 0
            state.skills_scroll = 0
        elif len(k) == 1 and k.isprintable():
            state.skills_search_query += k
            state.skills_selected_index = 0
            state.skills_scroll = 0
        return (False, actions)

    if state.lanes_search_mode and state.active_tab == "lanes":
        if k == "\x1b":
            state.lanes_search_query = ""
            state.lanes_search_mode = False
            state.lanes_scroll = 0
            sync_lanes_selection(state)
        elif k in ("\n", "\r", "KEY_ENTER"):
            state.lanes_search_mode = False
        elif k in ("\x7f", "\b", "KEY_BACKSPACE"):
            state.lanes_search_query = state.lanes_search_query[:-1]
            state.lanes_scroll = 0
            sync_lanes_selection(state)
        elif len(k) == 1 and k.isprintable():
            state.lanes_search_query += k
            state.lanes_scroll = 0
            sync_lanes_selection(state)
        return (False, actions)

    state.status_message = ""

    if k == "q":
        return (True, actions)

    if k in TAB_KEYS:
        state.active_tab = TAB_KEYS[k]
        if state.active_tab in ("stats", "graphs", "dash") and state.stats_report is None:
            actions.add("reload_stats")
        elif state.active_tab == "skills" and state.skills_report is None:
            actions.add("reload_stats")
        return (False, actions)

    if k in ("\t", "l", "KEY_RIGHT"):
        idx = (TABS.index(state.active_tab) + 1) % len(TABS)
        state.active_tab = TABS[idx]
        if state.active_tab in ("stats", "graphs", "dash") and state.stats_report is None:
            actions.add("reload_stats")
        elif state.active_tab == "skills" and state.skills_report is None:
            actions.add("reload_stats")
        return (False, actions)

    if k in ("KEY_BTAB", "h", "KEY_LEFT"):
        idx = (TABS.index(state.active_tab) - 1) % len(TABS)
        state.active_tab = TABS[idx]
        if state.active_tab in ("stats", "graphs", "dash") and state.stats_report is None:
            actions.add("reload_stats")
        elif state.active_tab == "skills" and state.skills_report is None:
            actions.add("reload_stats")
        return (False, actions)

    if k == "r":
        state.detail_cache.clear()
        state.detail_errors.clear()
        state.lane_events_cache.clear()
        actions.add("refresh")
        actions.add("reload_stats")
        if state.expanded_keys:
            state.detail_loading.update(state.expanded_keys)
            actions.add("fetch_bead_detail")
        if state.expanded_lanes:
            state.lane_events_loading.update(state.expanded_lanes)
            actions.add("fetch_lane_events")
        return (False, actions)

    if state.active_tab == "beads":
        if k in ("j", "KEY_DOWN"):
            _move_beads_cursor(state, 1)
        elif k in ("k", "KEY_UP"):
            _move_beads_cursor(state, -1)
        elif k in ("KEY_NPAGE", "\x04"):
            _move_beads_cursor(state, step)
        elif k in ("KEY_PPAGE", "\x15"):
            _move_beads_cursor(state, -step)
        elif k in ("g", "KEY_HOME"):
            _move_beads_cursor(state, None, to_end=False)
        elif k in ("G", "KEY_END"):
            _move_beads_cursor(state, None, to_end=True)
        elif k in ("\n", "\r", "KEY_ENTER", " "):
            visible = sync_beads_selection(state)
            if state.selected_key is not None and any(bead_key(i) == state.selected_key for i in visible):
                if state.selected_key in state.expanded_keys:
                    state.expanded_keys.remove(state.selected_key)
                else:
                    state.expanded_keys.add(state.selected_key)
                    if state.selected_key not in state.detail_cache:
                        state.detail_loading.add(state.selected_key)
                        state.detail_errors.pop(state.selected_key, None)
                        actions.add("fetch_bead_detail")
        elif k == "/":
            state.search_mode = True
        elif k == "f":
            counts = state.beads_snapshot.get("status_counts") or {}
            base_statuses = ["in_progress", "open", "blocked"]
            extra_statuses = sorted(s for s in counts if s not in base_statuses)
            options: list[str | None] = [None, *base_statuses, *extra_statuses]
            cur_idx = options.index(state.status_filter) if state.status_filter in options else 0
            state.status_filter = options[(cur_idx + 1) % len(options)]
            state.beads_scroll = 0
            sync_beads_selection(state)
        elif k == "R":
            issues: list[BeadIssue] = list(state.beads_snapshot.get("issues") or [])
            repo_names = sorted({issue.repo for issue in issues if issue.repo})
            options_r: list[str | None] = [None, *repo_names]
            cur_idx = options_r.index(state.repo_filter) if state.repo_filter in options_r else 0
            state.repo_filter = options_r[(cur_idx + 1) % len(options_r)]
            state.beads_scroll = 0
            sync_beads_selection(state)
        elif k == "c":
            state.search_query = ""
            state.search_mode = False
            state.status_filter = None
            state.repo_filter = None
            state.beads_scroll = 0
            sync_beads_selection(state)
        elif k == "s":
            visible = sync_beads_selection(state)
            sel_issue = next((iss for iss in visible if bead_key(iss) == state.selected_key), None)
            if sel_issue is None:
                state.status_message = "No bead selected (press n to create a new bead)"
            elif (sel_issue.status or "").strip().lower() not in ("open", "ready", "blocked"):
                state.status_message = f"Cannot spawn {sel_issue.id}: status is {sel_issue.status or 'unknown'} (need open, ready, or blocked)"
            elif not (sel_issue.repo_path or "").strip():
                state.status_message = f"Cannot spawn {sel_issue.id}: missing repo_path"
            else:
                _open_spawn_modal(
                    state,
                    mode="existing",
                    source_label=f"Bead: {sel_issue.id}",
                    issue_id=sel_issue.id,
                    issue_title=sel_issue.title,
                    repo=sel_issue.repo,
                    repo_path=sel_issue.repo_path,
                    machine=sel_issue.machine,
                    title=sel_issue.title,
                    priority=sel_issue.priority,
                )
        elif k == "n":
            visible = sync_beads_selection(state)
            sel_issue = next((iss for iss in visible if bead_key(iss) == state.selected_key), None)
            target_repo = ""
            target_repo_path = ""
            target_machine = ""
            if state.repo_filter:
                target_repo = state.repo_filter
                match_iss = next(
                    (iss for iss in (state.beads_snapshot.get("issues") or ()) if iss.repo == state.repo_filter and iss.repo_path),
                    None,
                )
                if match_iss is not None:
                    target_repo_path = match_iss.repo_path
                    target_machine = match_iss.machine
            elif sel_issue is not None:
                target_repo = sel_issue.repo
                target_repo_path = sel_issue.repo_path
                target_machine = sel_issue.machine
            _open_spawn_modal(
                state,
                mode="new",
                source_label="Beads: New bead",
                repo=target_repo,
                repo_path=target_repo_path,
                machine=target_machine,
            )
        elif k == "\x1b":
            if state.expanded_keys:
                state.expanded_keys.clear()
            elif state.search_query or state.status_filter or state.repo_filter:
                state.search_query = ""
                state.status_filter = None
                state.repo_filter = None
                state.beads_scroll = 0
                sync_beads_selection(state)
        return (False, actions)

    if state.active_tab == "dash":
        attention = dashboard_attention(state)
        if k in ("j", "KEY_DOWN"):
            if attention:
                state.dash_selected = min(len(attention) - 1, state.dash_selected + 1)
            else:
                state.dash_scroll += 1
        elif k in ("k", "KEY_UP"):
            if attention:
                state.dash_selected = max(0, state.dash_selected - 1)
            else:
                state.dash_scroll = max(0, state.dash_scroll - 1)
        elif k in ("KEY_NPAGE", "\x04"):
            state.dash_scroll += step
        elif k in ("KEY_PPAGE", "\x15"):
            state.dash_scroll = max(0, state.dash_scroll - step)
        elif k in ("g", "KEY_HOME"):
            state.dash_scroll = 0
            state.dash_selected = 0
        elif k in ("G", "KEY_END"):
            state.dash_scroll = 10**9
        elif k == "w":
            state.since_index = (state.since_index + 1) % len(SINCE_OPTIONS)
            state.stats_scroll = 0
            state.graphs_scroll = 0
            actions.add("reload_stats")
        elif k in ("\n", "\r", "KEY_ENTER", " ") and attention:
            item = attention[max(0, min(state.dash_selected, len(attention) - 1))]
            actions |= _jump_to_attention(state, item)
        elif k == "e" and attention:
            item = attention[max(0, min(state.dash_selected, len(attention) - 1))]
            _toggle_attention_expand(state, item)
        elif k == "a" and attention:
            item = attention[max(0, min(state.dash_selected, len(attention) - 1))]
            if item.kind == "alert":
                state.pending_alert_action = ("ack", item.target_id)
                state.status_message = f"Queued ack for {item.target_id}..."
                actions.add("alert_action")
            else:
                state.status_message = f"Cannot ack {item.kind} item (select an alert)"
        elif k == "d" and attention:
            item = attention[max(0, min(state.dash_selected, len(attention) - 1))]
            if item.kind == "alert":
                _open_decision_modal(state, alert_id=item.target_id, title=item.label, body=item.detail)
            elif item.kind == "lane":
                _open_decision_modal(state, lane_id=item.target_id, title=item.label, body=item.detail)
            else:
                state.status_message = f"Select an alert or lane to decide ({item.kind})"
        elif k == "s":
            if attention:
                item = attention[max(0, min(state.dash_selected, len(attention) - 1))]
                _open_spawn_from_attention(state, item)
            else:
                state.status_message = "No attention item selected (press n to start new work)"
        elif k == "n":
            _open_spawn_modal(state, mode="new", source_label="Dash: New bead")
        return (False, actions)

    if state.active_tab == "stats":
        if k in ("j", "KEY_DOWN"):
            state.stats_scroll += 1
        elif k in ("k", "KEY_UP"):
            state.stats_scroll = max(0, state.stats_scroll - 1)
        elif k in ("KEY_NPAGE", "\x04"):
            state.stats_scroll += step
        elif k in ("KEY_PPAGE", "\x15"):
            state.stats_scroll = max(0, state.stats_scroll - step)
        elif k in ("g", "KEY_HOME"):
            state.stats_scroll = 0
        elif k in ("G", "KEY_END"):
            state.stats_scroll = 10**9
        elif k == "w":
            state.since_index = (state.since_index + 1) % len(SINCE_OPTIONS)
            state.stats_scroll = 0
            state.graphs_scroll = 0
            actions.add("reload_stats")
        elif k == "b":
            state.group_by_index = (state.group_by_index + 1) % len(GROUP_BY_OPTIONS)
            state.stats_scroll = 0
        return (False, actions)

    if state.active_tab == "graphs":
        if k in ("j", "KEY_DOWN"):
            state.graphs_scroll += 1
        elif k in ("k", "KEY_UP"):
            state.graphs_scroll = max(0, state.graphs_scroll - 1)
        elif k in ("KEY_NPAGE", "\x04"):
            state.graphs_scroll += step
        elif k in ("KEY_PPAGE", "\x15"):
            state.graphs_scroll = max(0, state.graphs_scroll - step)
        elif k in ("g", "KEY_HOME"):
            state.graphs_scroll = 0
        elif k in ("G", "KEY_END"):
            state.graphs_scroll = 10**9
        elif k == "w":
            state.since_index = (state.since_index + 1) % len(SINCE_OPTIONS)
            state.graphs_scroll = 0
            state.stats_scroll = 0
            actions.add("reload_stats")
        return (False, actions)

    if state.active_tab == "lanes":
        if k in ("j", "KEY_DOWN"):
            _move_lanes_cursor(state, 1)
        elif k in ("k", "KEY_UP"):
            _move_lanes_cursor(state, -1)
        elif k in ("KEY_NPAGE", "\x04"):
            _move_lanes_cursor(state, step)
        elif k in ("KEY_PPAGE", "\x15"):
            _move_lanes_cursor(state, -step)
        elif k in ("g", "KEY_HOME"):
            _move_lanes_cursor(state, None, to_end=False)
        elif k in ("G", "KEY_END"):
            _move_lanes_cursor(state, None, to_end=True)
        elif k in ("\n", "\r", "KEY_ENTER", " "):
            lanes = sync_lanes_selection(state)
            if state.selected_lane_id is not None and any(ln.lane_id == state.selected_lane_id for ln in lanes):
                if state.selected_lane_id in state.expanded_lanes:
                    state.expanded_lanes.remove(state.selected_lane_id)
                else:
                    state.expanded_lanes.add(state.selected_lane_id)
                    if state.selected_lane_id not in state.lane_events_cache:
                        state.lane_events_loading.add(state.selected_lane_id)
                        actions.add("fetch_lane_events")
        elif k == "f":
            cur_idx = LANE_FILTER_MODES.index(state.lanes_filter) if state.lanes_filter in LANE_FILTER_MODES else 0
            state.lanes_filter = LANE_FILTER_MODES[(cur_idx + 1) % len(LANE_FILTER_MODES)]
            state.lanes_scroll = 0
            sync_lanes_selection(state)
        elif k == "s":
            state.lanes_sort_index = (state.lanes_sort_index + 1) % len(LANE_SORT_MODES)
            state.lanes_scroll = 0
            sync_lanes_selection(state)
        elif k == "R":
            repo_names = sorted({ln.repo_name for ln in state.lanes if ln.repo_name})
            options_r: list[str | None] = [None, *repo_names]
            cur_idx = options_r.index(state.lanes_repo_filter) if state.lanes_repo_filter in options_r else 0
            state.lanes_repo_filter = options_r[(cur_idx + 1) % len(options_r)]
            state.lanes_scroll = 0
            sync_lanes_selection(state)
        elif k == "/":
            state.lanes_search_mode = True
        elif k == "d":
            lanes = sync_lanes_selection(state)
            sel_lane = next((ln for ln in lanes if ln.lane_id == state.selected_lane_id), None)
            if sel_lane is not None:
                _open_decision_modal(
                    state,
                    lane_id=sel_lane.lane_id,
                    title=f"{sel_lane.lane_id} ({sel_lane.stage}/{sel_lane.status})",
                    body=sel_lane.blocker_summary or "",
                )
        elif k == "c":
            state.lanes_search_query = ""
            state.lanes_search_mode = False
            state.lanes_filter = "all"
            state.lanes_repo_filter = None
            state.lanes_scroll = 0
            sync_lanes_selection(state)
        elif k == "\x1b":
            if state.expanded_lanes:
                state.expanded_lanes.clear()
            elif state.lanes_search_query or state.lanes_filter != "all" or state.lanes_repo_filter:
                state.lanes_search_query = ""
                state.lanes_filter = "all"
                state.lanes_repo_filter = None
                state.lanes_scroll = 0
                sync_lanes_selection(state)
        return (False, actions)

    if state.active_tab == "releases":
        if k in ("j", "KEY_DOWN"):
            _move_releases_cursor(state, 1)
        elif k in ("k", "KEY_UP"):
            _move_releases_cursor(state, -1)
        elif k in ("KEY_NPAGE", "\x04"):
            _move_releases_cursor(state, step)
        elif k in ("KEY_PPAGE", "\x15"):
            _move_releases_cursor(state, -step)
        elif k in ("g", "KEY_HOME"):
            _move_releases_cursor(state, None, to_end=False)
        elif k in ("G", "KEY_END"):
            _move_releases_cursor(state, None, to_end=True)
        elif k in ("\n", "\r", "KEY_ENTER", " "):
            rels = sync_releases_selection(state)
            if state.selected_release_id is not None and any(r.release_id == state.selected_release_id for r in rels):
                if state.selected_release_id in state.expanded_releases:
                    state.expanded_releases.remove(state.selected_release_id)
                else:
                    state.expanded_releases.add(state.selected_release_id)
        elif k == "\x1b":
            state.expanded_releases.clear()
        elif k in ("d", "s", "c"):
            rels = sync_releases_selection(state)
            sel = next((r for r in rels if r.release_id == state.selected_release_id), None)
            if sel is not None:
                verb = {"d": "deploy", "s": "skip", "c": "recheck"}[k]
                state.pending_release_action = (verb, sel.release_id)
                state.status_message = f"Queued {verb} for {sel.release_id}..."
                actions.add("release_action")
        return (False, actions)

    if state.active_tab == "skills":
        selectable = _skills_selectable_keys(state)
        if k in ("j", "KEY_DOWN"):
            if selectable:
                state.skills_selected_index = min(len(selectable) - 1, state.skills_selected_index + 1)
        elif k in ("k", "KEY_UP"):
            if selectable:
                state.skills_selected_index = max(0, state.skills_selected_index - 1)
        elif k in ("KEY_NPAGE", "\x04"):
            state.skills_scroll += step
        elif k in ("KEY_PPAGE", "\x15"):
            state.skills_scroll = max(0, state.skills_scroll - step)
        elif k in ("g", "KEY_HOME"):
            state.skills_selected_index = 0
            state.skills_scroll = 0
        elif k in ("G", "KEY_END"):
            if selectable:
                state.skills_selected_index = len(selectable) - 1
        elif k in ("\n", "\r", "KEY_ENTER", " "):
            if selectable:
                idx = max(0, min(state.skills_selected_index, len(selectable) - 1))
                row_key = selectable[idx][0]
                if row_key in state.skills_expanded:
                    state.skills_expanded.remove(row_key)
                else:
                    state.skills_expanded.add(row_key)
        elif k == "s":
            state.skills_sort_index = (state.skills_sort_index + 1) % len(SKILL_SORT_MODES)
            state.skills_selected_index = 0
            state.skills_scroll = 0
        elif k == "f":
            cur_idx = (
                SKILL_SOURCE_FILTERS.index(state.skills_source_filter)
                if state.skills_source_filter in SKILL_SOURCE_FILTERS
                else 0
            )
            state.skills_source_filter = SKILL_SOURCE_FILTERS[(cur_idx + 1) % len(SKILL_SOURCE_FILTERS)]
            state.skills_selected_index = 0
            state.skills_scroll = 0
            actions.add("reload_stats")
        elif k == "w":
            state.since_index = (state.since_index + 1) % len(SINCE_OPTIONS)
            state.skills_scroll = 0
            actions.add("reload_stats")
        elif k == "/":
            state.skills_search_mode = True
        elif k == "c":
            state.skills_search_query = ""
            state.skills_source_filter = "all"
            state.skills_selected_index = 0
            state.skills_scroll = 0
            actions.add("reload_stats")
        elif k == "\x1b":
            if state.skills_expanded:
                state.skills_expanded.clear()
            elif state.skills_search_query:
                state.skills_search_query = ""
        return (False, actions)

    if state.active_tab == "decisions":
        items = pending_decisions_list(state)
        if k in ("j", "KEY_DOWN"):
            if items:
                state.decisions_selected = min(len(items) - 1, state.decisions_selected + 1)
                state.decisions_scroll = 0
        elif k in ("k", "KEY_UP"):
            if items:
                state.decisions_selected = max(0, state.decisions_selected - 1)
                state.decisions_scroll = 0
        elif k in ("KEY_NPAGE", "\x04"):
            state.decisions_scroll += step
        elif k in ("KEY_PPAGE", "\x15"):
            state.decisions_scroll = max(0, state.decisions_scroll - step)
        elif k in ("g", "KEY_HOME"):
            state.decisions_selected = 0
            state.decisions_scroll = 0
        elif k in ("G", "KEY_END"):
            if items:
                state.decisions_selected = len(items) - 1
                state.decisions_scroll = 0
        elif k in ("d", "\n", "\r", "KEY_ENTER", " "):
            if items:
                sel = items[max(0, min(state.decisions_selected, len(items) - 1))]
                _open_decision_modal(
                    state,
                    alert_id=str(sel.get("alert_id") or sel.get("release_id") or ""),
                    lane_id=str(sel.get("lane_id") or ""),
                    title=str(sel.get("title") or ""),
                    body=str(sel.get("body") or ""),
                )
                rec_key = sel.get("recommended_key")
                if rec_key and state.decision_options:
                    for idx, (okey, _olbl) in enumerate(state.decision_options):
                        if str(okey) == str(rec_key):
                            state.decision_selected_option = idx
                            break
            else:
                state.status_message = "No pending decisions right now"
        elif k == "a":
            if items:
                sel = items[max(0, min(state.decisions_selected, len(items) - 1))]
                al_id = str(sel.get("alert_id") or "")
                if al_id:
                    state.pending_alert_action = ("ack", al_id)
                    state.status_message = f"Acking {al_id}..."
                    actions.add("alert_action")
                else:
                    state.status_message = "Selected item has no alert to ack; press d to submit decision"
        elif k == "o":
            if items:
                sel = items[max(0, min(state.decisions_selected, len(items) - 1))]
                lid = str(sel.get("lane_id") or "")
                if lid and any(ln.lane_id == lid for ln in state.lanes):
                    state.active_tab = "lanes"
                    state.selected_lane_id = lid
                    state.expanded_lanes.add(lid)
        return (False, actions)

    if state.active_tab == "repos":
        rows = autospawn_repos_list(state)
        if rows:
            state.repos_selected = max(0, min(state.repos_selected, len(rows) - 1))
        else:
            state.repos_selected = 0
        if k in ("j", "KEY_DOWN") and rows:
            state.repos_selected = min(len(rows) - 1, state.repos_selected + 1)
        elif k in ("k", "KEY_UP") and rows:
            state.repos_selected = max(0, state.repos_selected - 1)
        elif k in ("g", "KEY_HOME"):
            state.repos_selected = 0
            state.repos_scroll = 0
        elif k in ("G", "KEY_END") and rows:
            state.repos_selected = len(rows) - 1
        elif k == "f":
            idx = REPO_FILTER_MODES.index(state.repos_filter) if state.repos_filter in REPO_FILTER_MODES else 0
            state.repos_filter = REPO_FILTER_MODES[(idx + 1) % len(REPO_FILTER_MODES)]
            state.repos_selected = 0
            state.repos_scroll = 0
        elif k in (" ", "t", "\n", "\r", "KEY_ENTER") and rows:
            repo_name = str(rows[state.repos_selected]["repo"])
            state.pending_repo_action = ("toggle", repo_name)
            state.status_message = f"Toggling autospawn for {repo_name}..."
            actions.add("repo_action")
        elif k in ("u", "K", "+") and rows:
            repo_name = str(rows[state.repos_selected]["repo"])
            state.pending_repo_action = ("up", repo_name)
            state.status_message = f"Raising priority for {repo_name}..."
            actions.add("repo_action")
        elif k in ("d", "J", "-") and rows:
            repo_name = str(rows[state.repos_selected]["repo"])
            state.pending_repo_action = ("down", repo_name)
            state.status_message = f"Lowering priority for {repo_name}..."
            actions.add("repo_action")
        elif k == "T" and rows:
            repo_name = str(rows[state.repos_selected]["repo"])
            state.pending_repo_action = ("top", repo_name)
            state.status_message = f"Pinning {repo_name} to #1..."
            actions.add("repo_action")
        elif k == "x" and rows:
            repo_name = str(rows[state.repos_selected]["repo"])
            state.pending_repo_action = ("clear", repo_name)
            state.status_message = f"Clearing priority for {repo_name}..."
            actions.add("repo_action")
        elif k == "X":
            state.pending_repo_action = ("reset", "")
            state.status_message = "Resetting repo priority order..."
            actions.add("repo_action")
        return (False, actions)

    if state.active_tab == "config":
        items = config_items_list(state)
        if items:
            state.config_selected = max(0, min(state.config_selected, len(items) - 1))
        else:
            state.config_selected = 0
        if k in ("j", "KEY_DOWN") and items:
            state.config_selected = min(len(items) - 1, state.config_selected + 1)
        elif k in ("k", "KEY_UP") and items:
            state.config_selected = max(0, state.config_selected - 1)
        elif k in ("g", "KEY_HOME"):
            state.config_selected = 0
            state.config_scroll = 0
        elif k in ("G", "KEY_END") and items:
            state.config_selected = len(items) - 1
        elif items:
            item = items[state.config_selected]
            argv: list[str] | None = None
            if k in (" ", "t", "\n", "\r", "KEY_ENTER"):
                argv = item.get("toggle_argv") or item.get("inc_argv")
            elif k in ("+", "=", "]"):
                argv = item.get("inc_argv") or item.get("toggle_argv")
            elif k in ("-", "["):
                argv = item.get("dec_argv") or item.get("toggle_argv")
            elif k == "x":
                argv = item.get("reset_argv")
            if argv:
                state.pending_config_action = list(argv)
                state.status_message = f"Updating {item['label']}..."
                actions.add("config_action")
        return (False, actions)

    if state.active_tab == "agents":
        items = filtered_sorted_agents(state)
        if items:
            state.agents_cursor = max(0, min(state.agents_cursor, len(items) - 1))
        else:
            state.agents_cursor = 0
        if k in ("j", "KEY_DOWN") and items:
            state.agents_cursor = min(len(items) - 1, state.agents_cursor + 1)
        elif k in ("k", "KEY_UP") and items:
            state.agents_cursor = max(0, state.agents_cursor - 1)
        elif k in ("g", "KEY_HOME"):
            state.agents_cursor = 0
            state.agents_scroll = 0
        elif k in ("G", "KEY_END") and items:
            state.agents_cursor = len(items) - 1
        elif k in ("KEY_NPAGE", "pgdn") and items:
            state.agents_cursor = min(len(items) - 1, state.agents_cursor + max(1, page_size))
        elif k in ("KEY_PPAGE", "pgup") and items:
            state.agents_cursor = max(0, state.agents_cursor - max(1, page_size))
        elif k == "f":
            idx = AGENTS_FILTER_MODES.index(state.agents_filter) if state.agents_filter in AGENTS_FILTER_MODES else 0
            state.agents_filter = AGENTS_FILTER_MODES[(idx + 1) % len(AGENTS_FILTER_MODES)]
            state.agents_cursor = 0
            state.agents_scroll = 0
        return (False, actions)

    return (False, actions)


def _init_color_attrs() -> dict[str, int]:
    attrs: dict[str, int] = {
        "normal": curses.A_NORMAL,
        "header": curses.A_BOLD,
        "tab_active": curses.A_BOLD | curses.A_REVERSE,
        "tab_inactive": curses.A_NORMAL,
        "tab_key": curses.A_DIM,
        "key": curses.A_BOLD,
        "selected": curses.A_REVERSE | curses.A_BOLD,
        "muted": curses.A_DIM,
        "detail": curses.A_NORMAL,
        "accent": curses.A_BOLD,
        "ok": curses.A_BOLD,
        "error": curses.A_BOLD,
        "warn": curses.A_BOLD,
        "divider": curses.A_DIM,
    }
    if not curses.has_colors():
        return attrs
    try:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_RED, -1)
        curses.init_pair(5, curses.COLOR_GREEN, -1)
        attrs["header"] = curses.color_pair(1) | curses.A_BOLD
        attrs["tab_active"] = curses.color_pair(2) | curses.A_BOLD
        attrs["tab_key"] = curses.color_pair(1)
        attrs["key"] = curses.color_pair(1) | curses.A_BOLD
        attrs["divider"] = curses.A_DIM
        attrs["accent"] = curses.color_pair(5) | curses.A_BOLD
        attrs["ok"] = curses.color_pair(5) | curses.A_BOLD
        attrs["error"] = curses.color_pair(4) | curses.A_BOLD
        attrs["warn"] = curses.color_pair(3) | curses.A_BOLD
        attrs["selected"] = curses.color_pair(2) | curses.A_BOLD
        attrs["detail"] = curses.A_NORMAL
        attrs["muted"] = curses.A_DIM
    except curses.error:
        pass
    return attrs


def _live_terminal_size(fallback: tuple[int, int] = (120, 24)) -> os.terminal_size:
    """Query the live PTY dimensions directly, bypassing stale LINES/COLUMNS env vars."""
    try:
        return os.get_terminal_size()
    except (OSError, ValueError):
        return shutil.get_terminal_size(fallback)


def _sync_terminal_size(
    stdscr: Any,
    *,
    get_term_size: Callable[[], os.terminal_size | tuple[int, int]] | None = None,
) -> tuple[int, int]:
    """Synchronize curses window dimensions with the live terminal size."""
    if hasattr(curses, "update_lines_cols"):
        try:
            curses.update_lines_cols()
        except curses.error:
            pass
    cur_h, cur_w = stdscr.getmaxyx()
    if get_term_size is not None:
        size = get_term_size()
        if hasattr(size, "lines") and hasattr(size, "columns"):
            new_w, new_h = int(size.columns), int(size.lines)
        else:
            new_w, new_h = int(size[0]), int(size[1])
    else:
        size = _live_terminal_size((cur_w, cur_h))
        new_w, new_h = int(size.columns), int(size.lines)
    if new_h > 0 and new_w > 0 and (new_h, new_w) != (cur_h, cur_w):
        try:
            curses.resizeterm(new_h, new_w)
        except curses.error:
            pass
        try:
            stdscr.clear()
        except curses.error:
            pass
        return (new_h, new_w)
    return (cur_h, cur_w)


def execute_alert_action(
    verb: str,
    alert_id: str,
    *,
    ledger_factory: Callable[[], FactoryLedger] | None,
    remote_alert_action_fn: Callable[[str, str, str], str] | None = None,
) -> tuple[bool, str]:
    """Execute a local or remote alert action (currently `ack`) and return `(changed, status_message)`."""
    if verb != "ack":
        return (False, f"Unsupported alert action: {verb}")
    remote_machine, raw_alert_id = split_machine_key(alert_id)
    if remote_machine:
        if remote_alert_action_fn is None:
            return (False, f"Remote ack unavailable for {alert_id}")
        msg = remote_alert_action_fn(remote_machine, verb, raw_alert_id)
        return (True, msg)
    if ledger_factory is None:
        return (False, "ack unavailable (no ledger)")
    ledger = ledger_factory()
    if ledger.read_only:
        return (False, "ack unavailable (read-only mode)")
    open_before = ledger.list_alerts(open_only=True)
    matched_keys = [a.dedupe_key for a in open_before if a.alert_id == raw_alert_id and a.dedupe_key]
    count = ledger.resolve_alerts(alert_id=raw_alert_id, resolved_by="manual_ack")
    for dkey in matched_keys:
        ledger.resolve_proactive_proposals(dedupe_key=dkey, status="dismissed")
    if count:
        return (True, f"Acked {raw_alert_id}")
    return (False, f"Alert {raw_alert_id} already resolved")


def hydrate_state_from_hq_snapshot(state: HqTuiState, payload: dict[str, Any], *, hq_machine: str = "") -> None:
    """Populate `HqTuiState` from a `factory-ctl hq-snapshot` JSON payload (used on workers proxying Master HQ)."""
    if not isinstance(payload, dict):
        return
    state.hq_machine = str(payload.get("hq_machine") or hq_machine or "")
    ceo = payload.get("ceo") if isinstance(payload.get("ceo"), dict) else {}
    state.ceo_blocked = bool(ceo.get("blocked"))
    state.ceo_permission = bool(ceo.get("permission"))
    state.ceo_detail = str(ceo.get("detail") or "")
    state.permission_blocks = list(payload.get("permission_blocks") or []) if isinstance(payload.get("permission_blocks"), list) else []
    state.max_lanes = max(1, int(payload.get("max_lanes") or state.max_lanes or DEFAULT_MAX_LANES))
    state.fleet_hosts = list(payload.get("fleet") or []) if isinstance(payload.get("fleet"), list) else []

    lanes: list[LaneRecord] = []
    progress_map: dict[str, ProgressSnapshot] = {}
    statuses: dict[str, str] = {}
    for raw_ln in payload.get("lanes") or []:
        if not isinstance(raw_ln, dict):
            continue
        try:
            ln = _lane_from_dict(raw_ln, machine="")
            lanes.append(ln)
            raw_prog = raw_ln.get("progress")
            if isinstance(raw_prog, dict):
                progress_map[ln.lane_id] = _progress_from_dict(raw_prog)
            for pinfo in raw_ln.get("panes") or []:
                if isinstance(pinfo, dict) and pinfo.get("status"):
                    role = str(pinfo.get("role") or "")
                    pid = {"orch": ln.orch_pane, "brain": ln.brain_pane, "build": ln.build_pane}.get(role)
                    if pid:
                        statuses[pid] = str(pinfo["status"])
        except Exception:
            continue
    state.lanes = lanes
    state.lane_progress = progress_map
    state.agent_statuses = statuses

    alerts: list[AlertRecord] = []
    for raw_al in payload.get("alerts") or []:
        if isinstance(raw_al, dict):
            try:
                alerts.append(_alert_from_dict(raw_al, machine=""))
            except Exception:
                continue
    state.open_alerts = alerts

    releases: list[ReleaseRecord] = []
    for raw_rel in payload.get("releases") or []:
        if isinstance(raw_rel, dict):
            try:
                releases.append(_release_from_dict(raw_rel, machine=""))
            except Exception:
                continue
    state.releases = releases

    events: list[EventRecord] = []
    for raw_ev in payload.get("events") or []:
        if isinstance(raw_ev, dict):
            try:
                events.append(_event_from_dict(raw_ev, machine=""))
            except Exception:
                continue
    state.recent_events = events

    raw_beads = payload.get("beads") if isinstance(payload.get("beads"), dict) else {}
    issues: list[BeadIssue] = []
    for raw_iss in raw_beads.get("issues") or []:
        if isinstance(raw_iss, dict):
            try:
                issues.append(_bead_from_dict(raw_iss, machine=""))
            except Exception:
                continue
    state.beads_snapshot = {
        "repos_scanned": int(raw_beads.get("repos_scanned") or 0),
        "repos_with_beads": int(raw_beads.get("repos_with_beads") or 0),
        "repo_paths": [],
        "issues": issues,
        "status_counts": dict(raw_beads.get("status_counts") or {}),
        "errors": dict(raw_beads.get("errors") or {}),
    }

    if isinstance(payload.get("decisions"), list):
        state.remote_decisions = list(payload["decisions"])
    if isinstance(payload.get("recent_decisions"), list):
        state.remote_recent_decisions = list(payload["recent_decisions"])
    if isinstance(payload.get("lane_decisions"), dict):
        state.remote_lane_decisions = dict(payload["lane_decisions"])
    state.wiki_lock = payload.get("wiki_lock") if isinstance(payload.get("wiki_lock"), dict) else None
    state.wiki_queue = payload.get("wiki_queue") if isinstance(payload.get("wiki_queue"), dict) else None
    state.active_gates = dict(payload.get("gates") or {}) if isinstance(payload.get("gates"), dict) else {}
    if isinstance(payload.get("stats"), dict):
        state.stats_report = payload["stats"]
    if isinstance(payload.get("skills"), dict):
        state.skills_report = payload["skills"]
    if isinstance(payload.get("proactive"), dict):
        pr = payload["proactive"]
        state.proactive_config = ProactiveConfig(
            enabled=bool(pr.get("enabled", False)),
            paused=bool(pr.get("paused", False)),
            mode=str(pr.get("mode") or "propose_and_labeled"),
            allow_repos=tuple(str(r) for r in (pr.get("allow_repos") or ()) if str(r or "").strip()),
            disabled_repos=tuple(str(r) for r in (pr.get("disabled_repos") or ()) if str(r or "").strip()),
            repo_priority=tuple(str(r) for r in (pr.get("repo_priority") or ()) if str(r or "").strip()),
            master_allow_repos=tuple(str(r) for r in (pr.get("master_allow_repos") or ()) if str(r or "").strip()),
            max_auto_lanes=int(pr.get("max_auto_lanes") or 2),
            auto_spawn_work=bool(pr.get("auto_spawn_work", False)),
        )
    if isinstance(payload.get("autospawn_repos"), list):
        state.remote_autospawn_repos = list(payload["autospawn_repos"])
    if isinstance(payload.get("config"), dict):
        state.config_snapshot = dict(payload["config"])
    if isinstance(payload.get("agents"), list):
        state.live_agents = [dict(a) for a in payload["agents"] if isinstance(a, dict)]
    if isinstance(payload.get("agent_summary"), dict):
        state.agent_summary = dict(payload["agent_summary"])
    elif state.live_agents:
        state.agent_summary = summarize_fleet_agents(state.live_agents)


def run_hq_tui(
    collect_beads_fn: Callable[[], dict[str, Any]] | None,
    *,
    fetch_bead_detail_fn: Callable[[str, str], tuple[BeadDetail | None, str | None]] = get_bead_detail,
    ledger_factory: Callable[[], FactoryLedger] | None = None,
    active_gates_fn: Callable[[], dict[str, bool]] | None = None,
    interval: float = 15.0,
    limit: int | None = None,
    source_fingerprint_fn: Callable[[], Any] | None = None,
    initial_tab: str = "beads",
    initial_since: str | None = None,
    initial_group_by: str | None = None,
    initial_source: str | None = None,
    repo_filter: str | None = None,
    calibration_log: Path | None = None,
    experiments_config_path: Path | None = None,
    agy_brain_dir: Path | None = None,
    sync_tokens: bool | str = False,
    agent_statuses_fn: Callable[[], dict[str, str]] | None = None,
    live_agents_fn: Callable[[], list[dict[str, Any]]] | None = None,
    ceo_status_fn: Callable[[], tuple[bool, str]] | None = None,
    fleet_snapshots_fn: Callable[[], list[RemoteHostSnapshot]] | None = None,
    fleet_snapshots_for_tab_fn: Callable[[str, bool], Sequence[RemoteHostSnapshot]] | None = None,
    remote_release_action_fn: Callable[[str, str, str], str] | None = None,
    remote_alert_action_fn: Callable[[str, str, str], str] | None = None,
    decision_action_fn: Callable[[str | None, str | None, str | None, str], dict[str, Any]] | None = None,
    repo_action_fn: Callable[[str, str], str] | None = None,
    proactive_config_fn: Callable[[], ProactiveConfig] | None = None,
    config_snapshot_fn: Callable[[Sequence[RemoteHostSnapshot], Sequence[LaneRecord], dict[str, bool]], dict[str, Any]] | None = None,
    config_action_fn: Callable[[Sequence[str]], str] | None = None,
    spawn_action_fn: Callable[[str, Sequence[str]], str] | None = None,
    remote_snapshot_fn: Callable[[], dict[str, Any]] | None = None,
    hq_machine: str = "",
    max_lanes: int = DEFAULT_MAX_LANES,
    is_master: bool = False,
    watch_tick_fn: Callable[[], dict[str, Any] | None] | None = None,
    watch_wake_event: threading.Event | None = None,
    beads_interval: float | None = None,
    initial_lanes_filter: str | None = None,
    initial_lanes_sort: str | None = None,
) -> str:
    """Run the interactive curses HQ TUI and return `'quit'` or `'reload'`.

    sync_tokens is deprecated and ignored: telemetry sync is owned by the
    factory-ctl watch lock holder, so the TUI rendering path stays read-only.
    """
    initial_fp = source_fingerprint_fn() if source_fingerprint_fn is not None else None
    result_holder = ["quit"]
    start_tab = initial_tab if initial_tab in TABS else "beads"
    start_since_idx = SINCE_OPTIONS.index(initial_since) if initial_since in SINCE_OPTIONS else 0
    start_group_idx = GROUP_BY_OPTIONS.index(initial_group_by) if initial_group_by in GROUP_BY_OPTIONS else 0
    start_source = initial_source if initial_source in SKILL_SOURCE_FILTERS else "all"
    start_lanes_filter = initial_lanes_filter if initial_lanes_filter in LANE_FILTER_MODES else "all"
    start_lanes_sort_idx = LANE_SORT_MODES.index(initial_lanes_sort) if initial_lanes_sort in LANE_SORT_MODES else 0

    def _tui_main(stdscr: Any) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        stdscr.timeout(200)
        try:
            curses.set_escdelay(40)
        except (AttributeError, curses.error):
            pass
        attrs = _init_color_attrs()

        base_max_lanes = max(1, int(max_lanes))
        state = HqTuiState(
            active_tab=start_tab,
            since_index=start_since_idx,
            group_by_index=start_group_idx,
            skills_source_filter=start_source,
            lanes_filter=start_lanes_filter,
            lanes_sort_index=start_lanes_sort_idx,
            limit=limit,
            max_lanes=base_max_lanes,
            hq_machine=hq_machine,
        )
        state_lock = threading.Lock()
        stop_event = threading.Event()
        worker_wake = threading.Event()
        force_refresh = threading.Event()
        force_stats = threading.Event()
        force_refresh.set()

        def _extract_remote_fleet_records(
            snaps: Sequence[RemoteHostSnapshot],
        ) -> tuple[
            list[LaneRecord],
            list[TokenUsageRecord],
            list[SkillObservationRecord],
            list[SkillAttemptTotalRecord],
            list[SkillEvaluationRecord],
        ]:
            r_lanes: list[LaneRecord] = []
            r_tokens: list[TokenUsageRecord] = []
            r_obs: list[SkillObservationRecord] = []
            r_totals: list[SkillAttemptTotalRecord] = []
            r_evals: list[SkillEvaluationRecord] = []
            for rsnap in snaps:
                if not rsnap.ok:
                    continue
                r_lanes.extend(rsnap.lanes)
                r_tokens.extend(rsnap.token_usage)
                r_obs.extend(rsnap.skill_observations)
                r_totals.extend(rsnap.skill_attempt_totals)
                r_evals.extend(rsnap.skill_evaluations)
            return r_lanes, r_tokens, r_obs, r_totals, r_evals

        def _load_ledger_and_stats(
            since_spec: str,
            skills_source: str,
            *,
            extra_lanes: Sequence[LaneRecord] | None = None,
            extra_token_usage: Sequence[TokenUsageRecord] | None = None,
            extra_skill_observations: Sequence[SkillObservationRecord] | None = None,
            extra_skill_attempt_totals: Sequence[SkillAttemptTotalRecord] | None = None,
            extra_skill_evaluations: Sequence[SkillEvaluationRecord] | None = None,
            include_stats: bool = True,
            include_skills: bool = True,
        ) -> tuple[
            list[LaneRecord],
            dict[str, Any] | None,
            dict[str, Any] | None,
            dict[str, bool],
            dict[str, Any] | None,
            list[ReleaseRecord],
            dict[str, ProgressSnapshot],
            list[EventRecord],
            dict[str, Any] | None,
            list[AlertRecord],
            list[ProactiveProposalRecord],
        ]:
            if ledger_factory is None:
                return ([], None, None, {}, None, [], {}, [], None, [], [])
            ledger = ledger_factory()
            since_ts = parse_since(since_spec)
            ro_ledger = ledger if ledger.read_only else FactoryLedger(db_path=ledger.db_path, read_only=True)
            skills_report = (
                compute_skills_report(
                    ro_ledger,
                    since=since_ts,
                    source=skills_source,
                    extra_skill_observations=extra_skill_observations,
                    extra_skill_attempt_totals=extra_skill_attempt_totals,
                    extra_skill_evaluations=extra_skill_evaluations,
                )
                if (include_skills or ledger.read_only)
                else None
            )
            if ledger.read_only:
                return ([], None, None, {}, None, [], {}, [], skills_report, [], [])
            lanes = ledger.list_lanes(active_only=False)
            releases = ledger.list_releases(active_only=False)
            wiki_lock = ledger.lock_status("wiki")
            wiki_queue = ledger.wiki_queue_summary()
            gates = active_gates_fn() if active_gates_fn is not None else {}
            stats_report = None
            if include_stats:
                exp_cfg = load_experiments_config(experiments_config_path)
                cal_log = calibration_log if calibration_log is not None else DEFAULT_CALIBRATION_LOG
                brain_dir = agy_brain_dir if agy_brain_dir is not None else DEFAULT_AGY_BRAIN_DIR
                stats_report = compute_stats(
                    ledger,
                    since=since_ts,
                    repo=repo_filter,
                    calibration_log=cal_log,
                    active_gates=gates,
                    include_jev=True,
                    experiments_config=exp_cfg,
                    agy_brain_dir=brain_dir,
                    sync_tokens=False,
                    extra_lanes=extra_lanes,
                    extra_token_usage=extra_token_usage,
                )
            progress_map: dict[str, ProgressSnapshot] = {}
            for ln in lanes:
                if _is_lane_active(ln):
                    try:
                        prog = resolve_lane_progress(ln.worktree_path, lane_id=ln.lane_id)
                        if prog is not None:
                            progress_map[ln.lane_id] = prog
                    except Exception:
                        pass
            try:
                events = ledger.list_events(since=time.time() - EVENT_FEED_WINDOW_SECONDS, limit=EVENT_FEED_LIMIT)
            except Exception:
                events = []
            try:
                dec_events = load_decision_events(ledger)
                with state_lock:
                    state.decision_events = dec_events
            except Exception:
                pass
            try:
                open_alerts = ledger.list_alerts(open_only=True)
            except Exception:
                open_alerts = []
            try:
                proactive_proposals = ledger.list_proactive_proposals(status="pending")
            except Exception:
                proactive_proposals = []
            return (lanes, wiki_lock, wiki_queue, gates, stats_report, releases, progress_map, events, skills_report, open_alerts, proactive_proposals)

        def _load_agent_statuses() -> dict[str, str] | None:
            if agent_statuses_fn is None:
                return None
            try:
                return dict(agent_statuses_fn())
            except Exception:
                return None

        def _load_live_agents() -> list[dict[str, Any]] | None:
            if live_agents_fn is None:
                return None
            try:
                return [dict(a) for a in (live_agents_fn() or []) if isinstance(a, Mapping)]
            except Exception:
                return None

        def _load_ceo_status() -> tuple[bool, str] | None:
            if ceo_status_fn is None:
                return None
            try:
                blocked, detail = ceo_status_fn()
                return (bool(blocked), str(detail or ""))
            except Exception:
                return None

        def _merge_fleet_records(
            fleet_snaps: Sequence[RemoteHostSnapshot],
            lanes: list[LaneRecord],
            releases: list[ReleaseRecord],
            open_alerts: list[AlertRecord],
            events: list[EventRecord],
            progress_map: dict[str, ProgressSnapshot],
            statuses: dict[str, str] | None,
        ) -> tuple[list[dict[str, Any]], list[EventRecord], dict[str, str] | None]:
            fleet_host_summaries: list[dict[str, Any]] = []
            if not fleet_snaps:
                return (fleet_host_summaries, events, statuses)
            merged_statuses = dict(statuses or {})
            for rsnap in fleet_snaps:
                fleet_host_summaries.append(rsnap.summary_dict())
                if not rsnap.ok:
                    continue
                lanes.extend(rsnap.lanes)
                releases.extend(rsnap.releases)
                open_alerts.extend(rsnap.open_alerts)
                events.extend(rsnap.recent_events)
                progress_map.update(rsnap.progress)
                merged_statuses.update(rsnap.agent_statuses)
            events.sort(key=lambda ev: ev.created_at)
            events = events[-EVENT_FEED_LIMIT:]
            return (fleet_host_summaries, events, merged_statuses)

        def _worker() -> None:
            last_full_refresh = 0.0
            last_beads_refresh = 0.0
            last_beads_snap = _empty_beads_snapshot()
            last_fleet_snaps: list[RemoteHostSnapshot] = []
            refresh_period = max(0.5, float(interval))
            while not stop_event.is_set():
                now = time.monotonic()
                watch_woke = watch_wake_event is not None and watch_wake_event.is_set()
                if watch_woke and watch_wake_event is not None:
                    watch_wake_event.clear()
                manual_refresh = force_refresh.is_set()
                do_full = manual_refresh or watch_woke or (now - last_full_refresh >= refresh_period)
                do_stats = force_stats.is_set()

                with state_lock:
                    active_tab_now = state.active_tab
                    pending_beads = [
                        k for k in state.expanded_keys if k not in state.detail_cache and k not in state.detail_errors
                    ]
                    pending_lanes = [
                        lid for lid in state.expanded_lanes if lid not in state.lane_events_cache
                    ]
                    pending_rel_act = state.pending_release_action
                    state.pending_release_action = None
                    pending_alert_act = state.pending_alert_action
                    state.pending_alert_action = None
                    pending_dec_act = state.pending_decision_action
                    state.pending_decision_action = None
                    pending_repo_act = state.pending_repo_action
                    state.pending_repo_action = None
                    pending_cfg_act = state.pending_config_action
                    state.pending_config_action = None
                    pending_spawn_act = state.pending_spawn_action
                    state.pending_spawn_action = None
                    since_spec = SINCE_OPTIONS[state.since_index % len(SINCE_OPTIONS)]
                    skills_source = state.skills_source_filter

                if pending_cfg_act is not None:
                    try:
                        if config_action_fn is None:
                            raise RuntimeError("config update handler unavailable")
                        msg = config_action_fn(pending_cfg_act)
                        with state_lock:
                            state.status_message = msg
                        force_refresh.set()
                    except Exception as exc:
                        with state_lock:
                            state.status_message = f"Config update failed: {exc}"

                if pending_spawn_act is not None:
                    target_machine, sub_argv = pending_spawn_act
                    try:
                        if spawn_action_fn is None:
                            raise RuntimeError("spawn handler unavailable")
                        msg = spawn_action_fn(target_machine, sub_argv)
                        with state_lock:
                            state.status_message = msg or "Started factory work"
                        force_refresh.set()
                    except Exception as exc:
                        with state_lock:
                            state.status_message = f"Spawn failed: {exc}"

                if pending_repo_act is not None:
                    r_verb, r_name = pending_repo_act
                    try:
                        if repo_action_fn is not None:
                            msg = repo_action_fn(r_verb, r_name)
                        else:
                            cur_pcfg = proactive_config_fn() if proactive_config_fn is not None else load_proactive_config()
                            if r_verb == "toggle":
                                next_pcfg = update_proactive_repo_policy(cur_pcfg, toggle=(r_name,))
                            elif r_verb in ("up", "down", "top", "bottom", "clear"):
                                next_pcfg = update_proactive_repo_policy(cur_pcfg, move_repo=r_name, move_direction=r_verb)
                            elif r_verb == "reset":
                                next_pcfg = update_proactive_repo_policy(cur_pcfg, reset_priority=True)
                            else:
                                raise RuntimeError(f"Unsupported repo action: {r_verb}")
                            save_proactive_config(next_pcfg)
                            msg = f"Updated autospawn policy ({r_verb}{(' ' + r_name) if r_name else ''})"
                        with state_lock:
                            if remote_snapshot_fn is None:
                                state.proactive_config = (
                                    proactive_config_fn() if proactive_config_fn is not None else load_proactive_config()
                                )
                            state.status_message = msg
                        force_refresh.set()
                    except Exception as exc:
                        with state_lock:
                            state.status_message = f"Repo update failed: {exc}"

                if pending_dec_act is not None:
                    dec_alert_id, dec_lane_id, dec_opt, dec_text = pending_dec_act
                    try:
                        if decision_action_fn is None:
                            raise RuntimeError("decision handler unavailable")
                        res = decision_action_fn(dec_alert_id or None, dec_lane_id or None, dec_opt or None, dec_text)
                        delivery = str(res.get("delivery") or "recorded")
                        summary = str(res.get("decision") or dec_text or dec_opt)[:60]
                        with state_lock:
                            if res.get("alert_acked") and res.get("alert_id"):
                                acked_id = str(res["alert_id"])
                                state.open_alerts = [a for a in state.open_alerts if a.alert_id != acked_id]
                                state.expanded_attention.discard(f"alert:{acked_id}")
                            state.status_message = f"Decision recorded ({delivery}): {summary}"
                        force_refresh.set()
                    except Exception as exc:
                        with state_lock:
                            state.status_message = f"Decision failed: {exc}"

                if pending_alert_act is not None:
                    verb, alert_id = pending_alert_act
                    try:
                        changed, msg = execute_alert_action(
                            verb,
                            alert_id,
                            ledger_factory=ledger_factory,
                            remote_alert_action_fn=remote_alert_action_fn,
                        )
                        with state_lock:
                            if changed:
                                state.open_alerts = [a for a in state.open_alerts if a.alert_id != alert_id]
                                state.expanded_attention.discard(f"alert:{alert_id}")
                            state.status_message = msg
                        if changed:
                            force_refresh.set()
                    except Exception as exc:
                        with state_lock:
                            state.status_message = f"{verb} failed: {exc}"

                if pending_rel_act is not None and ledger_factory is not None:
                    verb, rel_id = pending_rel_act
                    try:
                        remote_machine, raw_rel_id = split_machine_key(rel_id)
                        if remote_machine and remote_release_action_fn is not None:
                            msg = remote_release_action_fn(remote_machine, verb, raw_rel_id)
                            with state_lock:
                                state.status_message = msg
                            force_refresh.set()
                        else:
                            ledger = ledger_factory()
                            watcher = ReleaseWatcher(ledger)
                            if verb == "deploy":
                                updated_rel = watcher.approve_deploy(rel_id)
                                msg = f"Deploying {updated_rel.release_id} ({updated_rel.tag or ''})"
                            elif verb == "skip":
                                updated_rel = watcher.skip_release(rel_id)
                                msg = f"Skipped {updated_rel.release_id}"
                            else:
                                updated_rel = watcher.recheck_release(rel_id)
                                msg = f"Rechecking {updated_rel.release_id} ({updated_rel.status})"
                            fresh_releases = ledger.list_releases(active_only=False)
                            with state_lock:
                                state.releases = fresh_releases
                                sync_releases_selection(state)
                                state.status_message = msg
                    except Exception as exc:
                        with state_lock:
                            state.status_message = f"{verb} failed: {exc}"

                if do_full:
                    force_refresh.clear()
                    force_stats.clear()
                    with state_lock:
                        state.refresh_in_flight = True
                    if remote_snapshot_fn is not None:
                        try:
                            remote_payload = remote_snapshot_fn()
                            with state_lock:
                                hydrate_state_from_hq_snapshot(state, remote_payload, hq_machine=hq_machine)
                                state.last_refreshed_at = datetime.now()
                                state.refresh_in_flight = False
                                sync_beads_selection(state)
                                sync_lanes_selection(state)
                                sync_releases_selection(state)
                        except Exception as exc:
                            with state_lock:
                                state.refresh_in_flight = False
                                state.status_message = f"HQ sync error: {exc}"
                        last_full_refresh = time.monotonic()
                        continue
                    tab_wants_beads = active_tab_now in ("beads", "dash", "repos")
                    need_beads = tab_wants_beads and (
                        beads_interval is None
                        or manual_refresh
                        or last_beads_refresh == 0.0
                        or (now - last_beads_refresh >= beads_interval)
                    )
                    need_stats = active_tab_now in ("dash", "stats", "graphs")
                    need_skills = active_tab_now == "skills"
                    has_remote_fleet = fleet_snapshots_for_tab_fn is not None or fleet_snapshots_fn is not None
                    if (
                        last_full_refresh == 0.0
                        and ledger_factory is not None
                        and ((collect_beads_fn is not None and need_beads) or has_remote_fleet)
                    ):
                        try:
                            f_statuses = _load_agent_statuses()
                            f_ceo = _load_ceo_status()
                            f_lanes, f_wlock, f_wqueue, f_gates, f_stats, f_rels, f_prog, f_evs, f_sk, f_alerts, f_props = _load_ledger_and_stats(
                                since_spec,
                                skills_source,
                                include_stats=need_stats,
                                include_skills=need_skills,
                            )
                            with state_lock:
                                state.lanes = f_lanes
                                state.releases = f_rels
                                state.wiki_lock = f_wlock
                                state.wiki_queue = f_wqueue
                                state.active_gates = f_gates
                                state.lane_progress = f_prog
                                state.recent_events = f_evs
                                state.open_alerts = f_alerts
                                state.proactive_proposals = f_props
                                if f_stats is not None:
                                    state.stats_report = f_stats
                                if f_sk is not None:
                                    state.skills_report = f_sk
                                if f_statuses is not None:
                                    state.agent_statuses = f_statuses
                                if f_ceo is not None:
                                    state.ceo_blocked, state.ceo_detail = f_ceo
                                sync_lanes_selection(state)
                                sync_releases_selection(state)
                        except Exception:
                            pass

                    watch_ctx: dict[str, Any] = {}
                    if watch_tick_fn is not None:
                        try:
                            tick_res = watch_tick_fn()
                            if isinstance(tick_res, dict):
                                watch_ctx = tick_res
                        except Exception:
                            watch_ctx = {}

                    def _run_beads_fetch() -> dict[str, Any]:
                        try:
                            return collect_beads_fn()  # type: ignore[misc]
                        except Exception as exc:
                            return {
                                "repos_scanned": 0,
                                "repos_with_beads": 0,
                                "repo_paths": [],
                                "issues": [],
                                "status_counts": {},
                                "errors": {"beads": str(exc)},
                            }

                    def _run_fleet_fetch() -> list[RemoteHostSnapshot]:
                        try:
                            if fleet_snapshots_for_tab_fn is not None:
                                return list(fleet_snapshots_for_tab_fn(active_tab_now, manual_refresh) or [])
                            if fleet_snapshots_fn is not None:
                                return list(fleet_snapshots_fn() or [])
                        except Exception:
                            return []
                        return []

                    use_watch_fleet = (
                        "fleet_snapshots" in watch_ctx
                        and watch_ctx["fleet_snapshots"] is not None
                        and active_tab_now not in ("dash", "beads", "stats", "graphs", "skills", "repos")
                    )
                    want_fleet_call = (not use_watch_fleet) and (fleet_snapshots_for_tab_fn is not None or fleet_snapshots_fn is not None)
                    want_beads_call = collect_beads_fn is not None and need_beads

                    if want_beads_call and want_fleet_call:
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            b_fut = pool.submit(_run_beads_fetch)
                            f_fut = pool.submit(_run_fleet_fetch)
                            snap = b_fut.result()
                            fleet_snaps = f_fut.result()
                        last_beads_snap = dict(snap)
                        last_beads_refresh = time.monotonic()
                    else:
                        if want_beads_call:
                            snap = _run_beads_fetch()
                            last_beads_snap = dict(snap)
                            last_beads_refresh = time.monotonic()
                        elif collect_beads_fn is not None:
                            snap = dict(last_beads_snap)
                        else:
                            snap = _empty_beads_snapshot()
                        if use_watch_fleet:
                            fleet_snaps = list(watch_ctx["fleet_snapshots"])
                        elif want_fleet_call:
                            fleet_snaps = _run_fleet_fetch()
                        else:
                            fleet_snaps = []
                    last_fleet_snaps = fleet_snaps
                    if fleet_snaps:
                        snap = merge_beads_snapshots(snap, fleet_snaps)
                    remote_lanes, remote_tokens, remote_sk_obs, remote_sk_totals, remote_sk_evals = _extract_remote_fleet_records(
                        fleet_snaps
                    )
                    ledger_ok = True
                    if "agent_statuses" in watch_ctx and watch_ctx["agent_statuses"] is not None:
                        statuses = dict(watch_ctx["agent_statuses"])
                    else:
                        statuses = _load_agent_statuses()
                    fetched_live_agents = _load_live_agents()
                    if "ceo_status" in watch_ctx and watch_ctx["ceo_status"] is not None:
                        ceo_status = (bool(watch_ctx["ceo_status"][0]), str(watch_ctx["ceo_status"][1] or ""))
                    else:
                        ceo_status = _load_ceo_status()
                    try:
                        lanes, wiki_lock, wiki_queue, gates, stats_report, releases, progress_map, events, skills_report, open_alerts, proactive_proposals = _load_ledger_and_stats(
                            since_spec,
                            skills_source,
                            extra_lanes=remote_lanes or None,
                            extra_token_usage=remote_tokens or None,
                            extra_skill_observations=remote_sk_obs or None,
                            extra_skill_attempt_totals=remote_sk_totals or None,
                            extra_skill_evaluations=remote_sk_evals or None,
                            include_stats=need_stats,
                            include_skills=need_skills,
                        )
                    except Exception:
                        ledger_ok = False
                        lanes, wiki_lock, wiki_queue, gates, stats_report, releases, progress_map, events, skills_report, open_alerts, proactive_proposals = (
                            [],
                            None,
                            None,
                            {},
                            None,
                            [],
                            {},
                            [],
                            None,
                            [],
                            [],
                        )
                    local_active_lanes = sum(1 for ln in lanes if is_lane_slot_active(ln))
                    fleet_host_summaries, events, statuses = _merge_fleet_records(
                        fleet_snaps, lanes, releases, open_alerts, events, progress_map, statuses
                    )
                    try:
                        refreshed_pcfg = proactive_config_fn() if proactive_config_fn is not None else load_proactive_config()
                    except Exception:
                        refreshed_pcfg = None
                    refreshed_cfg_snap: dict[str, Any] | None = None
                    if config_snapshot_fn is not None:
                        try:
                            refreshed_cfg_snap = config_snapshot_fn(fleet_snaps, lanes, gates)
                        except Exception:
                            refreshed_cfg_snap = None
                    elif refreshed_pcfg is not None:
                        try:
                            refreshed_cfg_snap = build_config_snapshot(
                                proactive_cfg=refreshed_pcfg,
                                fleet_cfg=load_fleet_config(),
                                kube_watch_cfg=load_kube_watch_config(),
                                releases_cfg=load_releases_config(),
                                gates=gates,
                                fleet_hosts=fleet_host_summaries,
                                lanes=lanes,
                            )
                        except Exception:
                            refreshed_cfg_snap = None
                    with state_lock:
                        state.beads_snapshot = snap
                        if refreshed_pcfg is not None:
                            state.proactive_config = refreshed_pcfg
                        if refreshed_cfg_snap is not None:
                            state.config_snapshot = refreshed_cfg_snap
                        state.fleet_hosts = fleet_host_summaries
                        state.max_lanes = resolve_fleet_max_lanes(
                            base_max_lanes,
                            fleet_snaps,
                            is_master=is_master,
                            local_active_lanes=local_active_lanes,
                        )
                        if ledger_ok:
                            state.lanes = lanes
                            state.releases = releases
                            state.wiki_lock = wiki_lock
                            state.wiki_queue = wiki_queue
                            state.active_gates = gates
                            state.lane_progress = progress_map
                            state.recent_events = events
                            state.open_alerts = open_alerts
                            state.proactive_proposals = proactive_proposals
                            if stats_report is not None:
                                state.stats_report = stats_report
                            if skills_report is not None:
                                state.skills_report = skills_report
                        if statuses is not None:
                            state.agent_statuses = statuses
                        if ceo_status is not None:
                            state.ceo_blocked, state.ceo_detail = ceo_status
                        if fetched_live_agents is not None:
                            enriched_ag = enrich_fleet_agents(fetched_live_agents, state.lanes)
                            state.live_agents = enriched_ag
                            state.agent_summary = summarize_fleet_agents(enriched_ag)
                        state.last_refreshed_at = datetime.now()
                        state.refresh_in_flight = False
                        sync_beads_selection(state)
                        sync_lanes_selection(state)
                        sync_releases_selection(state)
                    last_full_refresh = time.monotonic()
                elif do_stats:
                    force_stats.clear()
                    need_stats = active_tab_now in ("dash", "stats", "graphs")
                    need_skills = active_tab_now == "skills"
                    remote_lanes, remote_tokens, remote_sk_obs, remote_sk_totals, remote_sk_evals = _extract_remote_fleet_records(
                        last_fleet_snaps
                    )
                    ledger_ok = True
                    statuses = _load_agent_statuses()
                    ceo_status = _load_ceo_status()
                    try:
                        lanes, wiki_lock, wiki_queue, gates, stats_report, releases, progress_map, events, skills_report, open_alerts, proactive_proposals = _load_ledger_and_stats(
                            since_spec,
                            skills_source,
                            extra_lanes=remote_lanes or None,
                            extra_token_usage=remote_tokens or None,
                            extra_skill_observations=remote_sk_obs or None,
                            extra_skill_attempt_totals=remote_sk_totals or None,
                            extra_skill_evaluations=remote_sk_evals or None,
                            include_stats=need_stats,
                            include_skills=need_skills,
                        )
                    except Exception:
                        ledger_ok = False
                        lanes, wiki_lock, wiki_queue, gates, stats_report, releases, progress_map, events, skills_report, open_alerts, proactive_proposals = (
                            [],
                            None,
                            None,
                            {},
                            None,
                            [],
                            {},
                            [],
                            None,
                            [],
                            [],
                        )
                    local_active_lanes = sum(1 for ln in lanes if is_lane_slot_active(ln))
                    fleet_host_summaries, events, statuses = _merge_fleet_records(
                        last_fleet_snaps, lanes, releases, open_alerts, events, progress_map, statuses
                    )
                    if ledger_ok:
                        with state_lock:
                            state.fleet_hosts = fleet_host_summaries
                            state.max_lanes = resolve_fleet_max_lanes(
                                base_max_lanes,
                                last_fleet_snaps,
                                is_master=is_master,
                                local_active_lanes=local_active_lanes,
                            )
                            state.lanes = lanes
                            state.releases = releases
                            state.wiki_lock = wiki_lock
                            state.wiki_queue = wiki_queue
                            state.active_gates = gates
                            state.lane_progress = progress_map
                            state.recent_events = events
                            state.open_alerts = open_alerts
                            state.proactive_proposals = proactive_proposals
                            if stats_report is not None:
                                state.stats_report = stats_report
                            if skills_report is not None:
                                state.skills_report = skills_report
                            if statuses is not None:
                                state.agent_statuses = statuses
                            if ceo_status is not None:
                                state.ceo_blocked, state.ceo_detail = ceo_status
                            sync_lanes_selection(state)
                            sync_releases_selection(state)

                for req_key in pending_beads:
                    if stop_event.is_set():
                        break
                    repo_path, issue_id = req_key
                    detail, err = fetch_bead_detail_fn(repo_path, issue_id)
                    with state_lock:
                        state.detail_loading.discard(req_key)
                        if detail is not None:
                            state.detail_cache[req_key] = detail
                            state.detail_errors.pop(req_key, None)
                        else:
                            state.detail_errors[req_key] = err or "failed to load bead details"

                if pending_lanes and ledger_factory is not None:
                    try:
                        ledger = ledger_factory()
                        for lane_id in pending_lanes:
                            if stop_event.is_set():
                                break
                            evs = ledger.list_events(lane_id=lane_id)
                            with state_lock:
                                state.lane_events_loading.discard(lane_id)
                                state.lane_events_cache[lane_id] = evs
                    except Exception:
                        with state_lock:
                            for lane_id in pending_lanes:
                                state.lane_events_loading.discard(lane_id)

                wait_slice = min(refresh_period, 0.25 if watch_wake_event is not None else 0.5)
                worker_wake.wait(timeout=wait_slice)
                worker_wake.clear()

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()

        try:
            while True:
                if source_fingerprint_fn is not None and source_fingerprint_fn() != initial_fp:
                    result_holder[0] = "reload"
                    break

                height, width = _sync_terminal_size(stdscr)
                with state_lock:
                    frame = render_hq_tui_frame(state, width, height)

                stdscr.erase()
                for row_idx, line in enumerate(frame[:height]):
                    attr = attrs.get(line.style, curses.A_NORMAL)
                    try:
                        if line.segments:
                            col = 0
                            for seg_text, seg_style in line.segments:
                                if col >= width or not seg_text:
                                    continue
                                stdscr.addnstr(row_idx, col, seg_text, max(1, width - col), attrs.get(seg_style, attr))
                                col += len(seg_text)
                        else:
                            stdscr.addnstr(row_idx, 0, line.text, max(1, width), attr)
                    except curses.error:
                        pass
                stdscr.refresh()

                try:
                    ch = read_key(stdscr, restore_timeout_ms=200)
                except KeyboardInterrupt:
                    result_holder[0] = "quit"
                    break

                if ch == -1:
                    continue
                if ch == curses.KEY_RESIZE:
                    _sync_terminal_size(stdscr)
                    continue

                with state_lock:
                    prev_tab = state.active_tab
                    should_quit, actions = handle_key(state, ch, page_size=max(1, height - 6))
                    tab_changed = state.active_tab != prev_tab
                    switched_to_unloaded_beads = (
                        tab_changed
                        and state.active_tab in ("beads", "dash", "repos")
                        and int(state.beads_snapshot.get("repos_scanned") or 0) == 0
                    )
                    switched_to_unloaded_stats = (
                        tab_changed
                        and state.active_tab in ("stats", "graphs", "dash")
                        and state.stats_report is None
                    )
                    switched_to_unloaded_skills = (
                        tab_changed
                        and state.active_tab == "skills"
                        and state.skills_report is None
                    )
                if should_quit:
                    result_holder[0] = "quit"
                    break
                if "refresh" in actions or switched_to_unloaded_beads:
                    force_refresh.set()
                if "reload_stats" in actions or switched_to_unloaded_stats or switched_to_unloaded_skills:
                    if fleet_snapshots_for_tab_fn is not None and (switched_to_unloaded_stats or switched_to_unloaded_skills):
                        force_refresh.set()
                    else:
                        force_stats.set()
                if actions or switched_to_unloaded_beads or switched_to_unloaded_stats or switched_to_unloaded_skills:
                    worker_wake.set()
        finally:
            stop_event.set()
            worker_wake.set()
            worker.join(timeout=1.0)

    curses.wrapper(_tui_main)
    return result_holder[0]


def run_skills_tui(
    db_path: Path | None = None,
    *,
    interval: float = 15.0,
    initial_since: str | None = None,
    initial_source: str | None = None,
    source_fingerprint_fn: Callable[[], Any] | None = None,
    fleet_snapshots_fn: Callable[[], Sequence[RemoteHostSnapshot]] | None = None,
) -> str:
    """Run the strictly read-only Skills TUI reusing HQ TUI."""
    return run_hq_tui(
        None,
        ledger_factory=lambda: FactoryLedger(db_path=db_path, read_only=True),
        interval=interval,
        source_fingerprint_fn=source_fingerprint_fn,
        initial_tab="skills",
        initial_since=initial_since,
        initial_source=initial_source,
        fleet_snapshots_fn=fleet_snapshots_fn,
    )
