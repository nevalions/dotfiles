"""Dedicated lightweight curses CLI for Operator Decisions (`factory-ctl decide --watch`).

Intentionally decoupled from the 8-tab HQ TUI: no beads scans, no stats/skills
computations, and direct 1-9 option hotkeys for sub-second load and refresh.
"""

from __future__ import annotations

import curses
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
import time
import threading
from typing import Any, Callable, Sequence

from .beads import format_epoch_timestamp
from .controller import parse_decision_options
from .dashboard import STAGE_SHORT, clamp_segments, describe_lane_status, is_lane_active, is_lane_slot_active, lane_pane_statuses, summarize_lane_statuses
from .fleet import (
    DEFAULT_MAX_LANES,
    RemoteHostSnapshot,
    _alert_from_dict,
    _event_from_dict,
    _lane_from_dict,
    _progress_from_dict,
    _release_from_dict,
    resolve_fleet_max_lanes,
)
from .hq_snapshot import build_pending_decisions, build_recent_decisions
from .hq_tui import (
    RenderedLine,
    VALID_STYLES,
    _init_color_attrs,
    _normalize_key,
    read_key,
    _sync_terminal_size,
    clamp_text,
    execute_alert_action,
    wrap_lines,
)
from .ledger import AlertRecord, EventRecord, FactoryLedger, LaneRecord, ReleaseRecord
from .progress import ProgressSnapshot, _fmt_age, resolve_lane_progress
from .releases import ReleasesConfig, is_release_needs_operator_decision, load_releases_config

DECISIONS_EVENT_WINDOW_SECONDS = 7 * 86400
DECISIONS_EVENT_LIMIT = 40
HANDLED_TARGET_TTL_SECONDS = 90.0
LIVE_LANES_LIMIT = 10
RECENT_DECISIONS_LIMIT = 6
BODY_ACCENT_PREFIXES = ("recommended:",)
BODY_WARN_PREFIXES = ("auto-deploy paused:", "hold:", "risk flags:", "risk:")
ENTER_KEYS = ("\n", "\r", "KEY_ENTER")
BACKSPACE_KEYS = ("\x7f", "\b", "KEY_BACKSPACE")
PAGE_DOWN_KEYS = ("KEY_NPAGE", "\x04")
PAGE_UP_KEYS = ("KEY_PPAGE", "\x15")


@dataclass
class DecisionsTuiState:
    """Mutable state for the standalone Operator Decisions console."""

    lanes: list[LaneRecord] = field(default_factory=list)
    releases: list[ReleaseRecord] = field(default_factory=list)
    open_alerts: list[AlertRecord] = field(default_factory=list)
    recent_events: list[EventRecord] = field(default_factory=list)
    lane_progress: dict[str, ProgressSnapshot] = field(default_factory=dict)
    fleet_hosts: list[dict[str, Any]] = field(default_factory=list)
    agent_statuses: dict[str, str] = field(default_factory=dict)
    ceo_blocked: bool = False
    ceo_permission: bool = False
    ceo_detail: str = ""
    max_lanes: int = DEFAULT_MAX_LANES
    hq_machine: str = ""
    remote_decisions: list[dict[str, Any]] | None = None
    remote_recent_decisions: list[dict[str, Any]] | None = None
    releases_config: ReleasesConfig | None = None

    selected_index: int = 0
    scroll: int = 0
    follow_selection: bool = True

    composer_open: bool = False
    composer_alert_id: str = ""
    composer_lane_id: str = ""
    composer_title: str = ""
    composer_body: str = ""
    composer_options: list[tuple[str, str]] = field(default_factory=list)
    composer_selected_option: int | None = None
    composer_input: str = ""
    composer_scroll: int = 0

    pending_decision_action: tuple[str, str, str, str] | None = None
    pending_alert_action: tuple[str, str] | None = None
    recently_handled_targets: dict[str, float] = field(default_factory=dict)

    last_refreshed_at: datetime | None = None
    last_refresh_ms: int = 0
    refresh_in_flight: bool = False
    status_message: str = ""


@dataclass
class LocalDecisionsSnapshot:
    """Ledger + fleet data gathered off the UI lock for one local refresh."""

    lanes: list[LaneRecord] = field(default_factory=list)
    releases: list[ReleaseRecord] = field(default_factory=list)
    open_alerts: list[AlertRecord] = field(default_factory=list)
    events: list[EventRecord] = field(default_factory=list)
    progress: dict[str, ProgressSnapshot] = field(default_factory=dict)
    agent_statuses: dict[str, str] = field(default_factory=dict)
    ceo_blocked: bool = False
    ceo_detail: str = ""
    fleet_hosts: list[dict[str, Any]] = field(default_factory=list)
    releases_config: ReleasesConfig | None = None
    max_lanes: int = DEFAULT_MAX_LANES


def decision_target_id(item: dict[str, Any]) -> str:
    """Canonical id for a pending decision row: release, then alert, then lane."""
    return str(item.get("release_id") or item.get("alert_id") or item.get("lane_id") or item.get("target") or "")


def _decision_keys(item: dict[str, Any]) -> set[str]:
    keys = {str(item.get(k) or "") for k in ("target", "alert_id", "release_id")}
    keys.discard("")
    return keys


def _first_line(text: Any) -> str:
    lines = str(text or "").splitlines()
    return lines[0] if lines else ""


def _body_line_style(line: str) -> str:
    low = line.strip().lower()
    if low.startswith(BODY_ACCENT_PREFIXES):
        return "accent"
    if low.startswith(BODY_WARN_PREFIXES):
        return "warn"
    return "detail"


def _body_lines(text: str, width: int, *, indent: str) -> list[RenderedLine]:
    out: list[RenderedLine] = []
    wrap_w = max(10, width - len(indent))
    for raw_ln in (text or "(no details)").splitlines():
        style = _body_line_style(raw_ln)
        for wl in wrap_lines(raw_ln, wrap_w):
            out.append(RenderedLine(clamp_text(f"{indent}{wl}", width), style))
    return out


def _divider(width: int) -> RenderedLine:
    return RenderedLine("─" * width, "divider")


def _segments_line(segs: Sequence[tuple[str, str]], style: str = "normal") -> RenderedLine:
    segs_t = tuple(segs)
    return RenderedLine("".join(t for t, _ in segs_t), style, segs_t)


def _forget_handled(state: DecisionsTuiState, *, alert_id: str = "", release_id: str = "") -> None:
    if alert_id:
        state.open_alerts = [a for a in state.open_alerts if a.alert_id != alert_id]
        if state.remote_decisions is not None:
            state.remote_decisions = [d for d in state.remote_decisions if d.get("alert_id") != alert_id]
    if release_id:
        state.releases = [r for r in state.releases if r.release_id != release_id]
        if state.remote_decisions is not None:
            state.remote_decisions = [d for d in state.remote_decisions if d.get("release_id") != release_id]


def pending_decisions(state: DecisionsTuiState) -> list[dict[str, Any]]:
    raw = (
        list(state.remote_decisions)
        if state.remote_decisions is not None
        else build_pending_decisions(
            alerts=state.open_alerts,
            lanes=state.lanes,
            releases=state.releases,
            releases_cfg=state.releases_config,
        )
    )
    if not state.recently_handled_targets:
        return raw
    now = time.time()
    active_handled = {k: ts for k, ts in state.recently_handled_targets.items() if now - ts < HANDLED_TARGET_TTL_SECONDS}
    if len(active_handled) != len(state.recently_handled_targets):
        state.recently_handled_targets = active_handled
    if not active_handled:
        return raw
    return [item for item in raw if not (_decision_keys(item) & active_handled.keys())]


def recent_decisions(state: DecisionsTuiState) -> list[dict[str, Any]]:
    if state.remote_recent_decisions is not None:
        return list(state.remote_recent_decisions)
    return build_recent_decisions(state.recent_events, limit=8)


def _selected_item(state: DecisionsTuiState, items: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    if not items:
        state.selected_index = 0
        return None
    state.selected_index = max(0, min(state.selected_index, len(items) - 1))
    return items[state.selected_index]


def _hydrate_records(raw_rows: Any, parse: Callable[..., Any]) -> list[Any]:
    out: list[Any] = []
    for raw in raw_rows or []:
        if not isinstance(raw, dict):
            continue
        try:
            out.append(parse(raw, machine=""))
        except Exception:
            continue
    return out


def hydrate_decisions_from_snapshot(
    state: DecisionsTuiState,
    payload: dict[str, Any],
    *,
    hq_machine: str = "",
) -> None:
    if not isinstance(payload, dict):
        return
    state.hq_machine = str(payload.get("hq_machine") or hq_machine or "")
    ceo = payload.get("ceo") if isinstance(payload.get("ceo"), dict) else {}
    state.ceo_blocked = bool(ceo.get("blocked"))
    state.ceo_permission = bool(ceo.get("permission"))
    state.ceo_detail = str(ceo.get("detail") or "")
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
            role_panes = {"orch": ln.orch_pane, "brain": ln.brain_pane, "build": ln.build_pane}
            for pinfo in raw_ln.get("panes") or []:
                if isinstance(pinfo, dict) and pinfo.get("status"):
                    pid = role_panes.get(str(pinfo.get("role") or ""))
                    if pid:
                        statuses[pid] = str(pinfo["status"])
        except Exception:
            continue
    state.lanes = lanes
    state.lane_progress = progress_map
    state.agent_statuses = statuses
    state.open_alerts = _hydrate_records(payload.get("alerts"), _alert_from_dict)
    state.releases = _hydrate_records(payload.get("releases"), _release_from_dict)
    state.recent_events = _hydrate_records(payload.get("events"), _event_from_dict)
    state.remote_decisions = list(payload["decisions"]) if isinstance(payload.get("decisions"), list) else None
    state.remote_recent_decisions = list(payload["recent_decisions"]) if isinstance(payload.get("recent_decisions"), list) else None


def apply_local_snapshot(state: DecisionsTuiState, snap: LocalDecisionsSnapshot, *, elapsed_ms: int = 0) -> None:
    state.lanes = snap.lanes
    state.releases = snap.releases
    state.open_alerts = snap.open_alerts
    state.recent_events = snap.events
    state.lane_progress = snap.progress
    state.agent_statuses = snap.agent_statuses
    state.ceo_blocked = snap.ceo_blocked
    state.ceo_permission = any(al.status == "open" and al.source == "ceo_permission" for al in snap.open_alerts)
    state.ceo_detail = snap.ceo_detail
    state.fleet_hosts = snap.fleet_hosts
    state.releases_config = snap.releases_config
    state.max_lanes = snap.max_lanes
    state.last_refreshed_at = datetime.now()
    state.last_refresh_ms = elapsed_ms
    state.refresh_in_flight = False


def apply_decision_result(
    state: DecisionsTuiState,
    *,
    alert_id: str,
    lane_id: str,
    option: str,
    note: str,
    result: dict[str, Any],
) -> None:
    """Optimistically hide the decided item and record the delivery status message."""
    handled_ts = time.time()
    primary = alert_id or lane_id
    if primary:
        state.recently_handled_targets[primary] = handled_ts
    if result.get("alert_acked") and result.get("alert_id"):
        acked = str(result["alert_id"])
        state.recently_handled_targets[acked] = handled_ts
        _forget_handled(state, alert_id=acked)
    if result.get("release_id"):
        handled_rel = str(result["release_id"])
        state.recently_handled_targets[handled_rel] = handled_ts
        _forget_handled(state, release_id=handled_rel)
    delivery = str(result.get("delivery") or "recorded")
    summary = str(result.get("decision") or note or option)[:60]
    state.status_message = f"Decision sent ({delivery}): {summary}"


def load_local_decisions_snapshot(
    *,
    ledger_factory: Callable[[], FactoryLedger] | None,
    agent_statuses_fn: Callable[[], dict[str, str]] | None,
    ceo_status_fn: Callable[[], tuple[bool, str]] | None,
    fleet_snapshots_fn: Callable[[], Sequence[RemoteHostSnapshot]] | None,
    base_max_lanes: int,
    is_master: bool,
    now: float | None = None,
) -> LocalDecisionsSnapshot:
    snap = LocalDecisionsSnapshot(max_lanes=base_max_lanes)
    ts = time.time() if now is None else now
    if ledger_factory is not None:
        ledger = ledger_factory()
        snap.lanes = [ln for ln in ledger.list_lanes(active_only=False) if ln.status not in ("CLEANED", "CANCELLED")]
        snap.releases = [r for r in ledger.list_releases(active_only=True) if is_release_needs_operator_decision(r)]
        snap.open_alerts = ledger.list_alerts(open_only=True)
        snap.events = ledger.list_events(since=ts - DECISIONS_EVENT_WINDOW_SECONDS, limit=DECISIONS_EVENT_LIMIT)
        for ln in snap.lanes:
            if not is_lane_active(ln):
                continue
            try:
                prog = resolve_lane_progress(ln.worktree_path, lane_id=ln.lane_id)
            except Exception:
                prog = None
            if prog is not None:
                snap.progress[ln.lane_id] = prog
    if agent_statuses_fn is not None:
        try:
            snap.agent_statuses = dict(agent_statuses_fn())
        except Exception:
            snap.agent_statuses = {}
    if ceo_status_fn is not None:
        try:
            blocked, detail = ceo_status_fn()
            snap.ceo_blocked, snap.ceo_detail = bool(blocked), str(detail or "")
        except Exception:
            pass
    fleet_snaps: list[RemoteHostSnapshot] = []
    if fleet_snapshots_fn is not None:
        try:
            fleet_snaps = list(fleet_snapshots_fn() or [])
        except Exception:
            fleet_snaps = []
    local_active = sum(1 for ln in snap.lanes if is_lane_slot_active(ln))
    for rsnap in fleet_snaps:
        snap.fleet_hosts.append(rsnap.summary_dict())
        if not rsnap.ok:
            continue
        snap.lanes.extend(rsnap.lanes)
        snap.releases.extend(r for r in rsnap.releases if is_release_needs_operator_decision(r))
        snap.open_alerts.extend(rsnap.open_alerts)
        snap.events.extend(rsnap.recent_events)
        snap.progress.update(rsnap.progress)
        snap.agent_statuses.update(rsnap.agent_statuses)
    snap.events.sort(key=lambda ev: ev.created_at)
    snap.events = snap.events[-DECISIONS_EVENT_LIMIT:]
    try:
        snap.releases_config = load_releases_config()
    except Exception:
        snap.releases_config = None
    snap.max_lanes = resolve_fleet_max_lanes(base_max_lanes, fleet_snaps, is_master=is_master, local_active_lanes=local_active)
    return snap


def _open_composer(state: DecisionsTuiState, item: dict[str, Any], *, preselect_key: str | None = None) -> None:
    body = str(item.get("body") or "")
    options: list[tuple[str, str]] = [
        (str(opt["key"]), str(opt["label"])) for opt in item.get("options") or [] if isinstance(opt, dict) and opt.get("key") and opt.get("label")
    ]
    if not options:
        options = parse_decision_options(body)

    selected_idx: int | None = 0 if options else None
    wanted = preselect_key or (str(item.get("recommended_key")) if item.get("recommended_key") else None)
    if wanted:
        for idx, (okey, _olbl) in enumerate(options):
            if okey.upper() == wanted.upper():
                selected_idx = idx
                break

    state.composer_open = True
    state.composer_alert_id = str(item.get("alert_id") or item.get("release_id") or "")
    state.composer_lane_id = str(item.get("lane_id") or "")
    state.composer_title = str(item.get("title") or item.get("target") or "")
    state.composer_body = body
    state.composer_options = options
    state.composer_selected_option = selected_idx
    state.composer_input = ""
    state.composer_scroll = 0
    state.status_message = ""


def _render_composer(state: DecisionsTuiState, width: int, height: int) -> list[RenderedLine]:
    w = max(20, width)
    h = max(4, height)
    bits = [b for b in (state.composer_alert_id, state.composer_lane_id) if b]
    tag = f" [{' · '.join(bits)}]" if bits else ""
    header: list[RenderedLine] = [
        RenderedLine(clamp_text(f" SUBMIT OPERATOR DECISION{tag}", w), "tab_active"),
        RenderedLine(clamp_text(f" {state.composer_title}", w), "header"),
        _divider(w),
    ]
    bottom: list[RenderedLine] = [_divider(w)]
    if state.composer_options:
        bottom.append(RenderedLine(clamp_text(" Options (1-9 or Up/Down; Up past 1 = custom text only):", w), "header"))
        for idx, (okey, olbl) in enumerate(state.composer_options):
            is_sel = state.composer_selected_option == idx
            prefix = " > " if is_sel else "   "
            bottom.append(RenderedLine(clamp_text(f"{prefix}[{okey}] {olbl}", w), "selected" if is_sel else "normal"))
    sel_preview = ""
    if state.composer_selected_option is not None and 0 <= state.composer_selected_option < len(state.composer_options):
        sel_preview = f"[Option {state.composer_options[state.composer_selected_option][0]}] "
    bottom.append(RenderedLine(clamp_text(f" Decision: {sel_preview}{state.composer_input}_", w), "accent"))

    budget = max(1, h - len(header) - len(bottom))
    wrapped = _body_lines(state.composer_body, w, indent=" ")
    state.composer_scroll = max(0, min(state.composer_scroll, max(0, len(wrapped) - budget)))
    visible = wrapped[state.composer_scroll : state.composer_scroll + budget]
    visible.extend(RenderedLine("", "normal") for _ in range(budget - len(visible)))
    return [*header, *visible, *bottom][:h]


def _render_top_line(state: DecisionsTuiState, pending_n: int, w: int, tz: tzinfo | None) -> RenderedLine:
    hq_tag = f" [HQ:{state.hq_machine}]" if state.hq_machine else ""
    pend_badge = f" ▲{pending_n}" if pending_n else " ✓"
    ts_str = state.last_refreshed_at.astimezone(tz).strftime("%H:%M:%S") if state.last_refreshed_at else "--:--:--"
    ms_tag = f" {state.last_refresh_ms}ms" if state.last_refresh_ms else ""
    sync_tag = " [sync]" if state.refresh_in_flight else ""
    left_hdr = f" FACTORY DECISIONS{hq_tag}{pend_badge}"
    right_hdr = f"{ts_str}{ms_tag}{sync_tag} "
    gap = max(1, w - len(left_hdr) - len(right_hdr))
    return RenderedLine(clamp_text(left_hdr + (" " * gap) + right_hdr, w), "tab_active" if pending_n else "header")


def _render_footer(state: DecisionsTuiState, w: int) -> RenderedLine:
    if state.composer_open:
        txt = "1-9/Up/Down:option  Type:note/custom  Enter:submit  PgUp/PgDn:scroll  Esc:cancel"
        return RenderedLine(clamp_text(f"{state.status_message} | {txt}" if state.status_message else txt, w), "accent")
    if state.status_message:
        return RenderedLine(clamp_text(state.status_message, w), "accent")
    if w >= 86:
        return RenderedLine(clamp_text("1-9:pick option  d/Enter:decide  j/k:select  a:ack  PgUp/PgDn:scroll  r:refresh  q:quit", w), "muted")
    return RenderedLine(clamp_text("1-9:opt d/Ent:decide j/k a:ack r:ref q:quit", w), "muted")


def _ceo_segment(state: DecisionsTuiState) -> tuple[str, str]:
    if state.ceo_permission:
        return ("🔑 CEO PERM", "warn")
    if state.ceo_blocked:
        return ("▲ CEO BLOCKED", "error")
    return ("● CEO ok", "accent")


def _fleet_segments(hosts: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
    segs: list[tuple[str, str]] = [("   FLEET: ", "header")]
    for idx, host in enumerate(hosts):
        if idx:
            segs.append((" · ", "muted"))
        m = str(host.get("machine") or "?")
        act = int(host.get("active_lanes") or 0)
        hld = int(host.get("held_lanes") or 0)
        iss = int(host.get("open_alerts") or 0) + int(host.get("blocked_lanes") or 0)
        hld_tag = f" ⏸{hld}" if hld > 0 else ""
        if not host.get("ok"):
            segs.append((f"{m}(offline)", "warn"))
        elif iss > 0:
            segs.append((f"{m}({act}L{hld_tag} ▲{iss})", "error"))
        else:
            segs.append((f"{m}({act}L{hld_tag})", "accent" if act else ("warn" if hld else "muted")))
    return segs


def _render_status_section(state: DecisionsTuiState, w: int, now: float) -> list[RenderedLine]:
    lane_sum = summarize_lane_statuses(state.lanes, progress=state.lane_progress, agent_statuses=state.agent_statuses, now=now)
    attn_n = int(lane_sum.get("attention", 0))
    held_n = int(lane_sum.get("held", 0))
    work_n = int(lane_sum.get("working", 0))
    segs: list[tuple[str, str]] = [
        (" ", "normal"),
        _ceo_segment(state),
        (f"   Active {int(lane_sum.get('active', 0))}/{state.max_lanes}", "normal"),
        (f"  ▲Attn {attn_n}", "error" if attn_n else "muted"),
        (f"  ⏸Held {held_n}", "warn" if held_n else "muted"),
        (f"  ●Work {work_n}", "accent" if work_n else "muted"),
    ]
    if state.fleet_hosts:
        segs.extend(_fleet_segments(state.fleet_hosts))
    lines = [_segments_line(segs)]
    if (state.ceo_blocked or state.ceo_permission) and state.ceo_detail:
        lines.append(RenderedLine(clamp_text(f"   CEO: {_first_line(state.ceo_detail)}", w), "warn" if state.ceo_permission else "error"))
    lines.append(_divider(w))
    return lines


def _pending_row(item: dict[str, Any], idx: int, is_sel: bool, w: int, now: float) -> RenderedLine:
    tid = decision_target_id(item) or "?"
    agent_tag = f" [{str(item.get('target_agent') or 'ceo').upper()}]"
    lane_tag = f" [{item['lane_id']}]" if item.get("lane_id") and item["lane_id"] != tid else ""
    opts = item.get("options") or []
    opts_tag = f" ({len(opts)} opts)" if opts else ""
    sibs = item.get("sibling_alert_ids") or []
    dup_tag = f" +{len(sibs)} dup" if sibs else ""
    age = _fmt_age(now - float(item["created_at"])) if item.get("created_at") else ""
    title = str(item.get("title") or "").strip()
    row_txt = f" {'▸' if is_sel else ' '} {idx + 1}.{agent_tag} {tid}{lane_tag}{opts_tag}{dup_tag} — {title}"
    if age and len(row_txt) + len(age) + 2 <= w:
        row_txt = f"{row_txt}{' ' * (w - len(row_txt) - len(age) - 1)}{age}"
    return RenderedLine(clamp_text(row_txt, w), "selected" if is_sel else "warn")


def _selected_detail(sel: dict[str, Any], w: int) -> list[RenderedLine]:
    sel_agent = str(sel.get("target_agent") or "ceo").upper()
    meta_bits = [str(b) for b in (f"→ {sel_agent}", decision_target_id(sel), sel.get("repo"), sel.get("lane_status"), sel.get("lane_stage")) if b]
    lines = [_divider(w), RenderedLine(clamp_text(f" SELECTED: {' · '.join(meta_bits)}", w), "header")]
    for wl in wrap_lines(str(sel.get("title") or ""), max(10, w - 2)):
        lines.append(RenderedLine(clamp_text(f"  {wl}", w), "accent"))
    lines.extend(_body_lines(str(sel.get("body") or ""), w, indent="  "))
    sel_opts = sel.get("options") or []
    if not sel_opts:
        lines.append(RenderedLine(clamp_text(f" Press d or Enter to type a decision for {sel_agent}, or a to ack.", w), "muted"))
        return lines
    lines.append(RenderedLine(clamp_text(" Options (press 1-9 directly to choose, or d/Enter to compose):", w), "header"))
    rec_key = str(sel.get("recommended_key") or "")
    for opt in sel_opts:
        okey = str(opt.get("key") or "")
        is_rec = bool(rec_key) and okey == rec_key
        mark = "★ " if is_rec else "  "
        for widx, wl in enumerate(wrap_lines(str(opt.get("label") or ""), max(10, w - 9))):
            lead = f" {mark}[{okey}] " if widx == 0 else "       "
            lines.append(RenderedLine(clamp_text(f"{lead}{wl}", w), "accent" if is_rec else "normal"))
    return lines


def _render_pending_section(state: DecisionsTuiState, items: Sequence[dict[str, Any]], w: int, now: float) -> tuple[list[RenderedLine], int | None]:
    """Return pending-decision lines and the offset of the selected row (for scroll-follow)."""
    lines = [RenderedLine(clamp_text(f" PENDING HUMAN DECISIONS ({len(items)})", w), "error" if items else "accent")]
    sel = _selected_item(state, items)
    if sel is None:
        lines.append(RenderedLine(clamp_text("  ✓ All clear — waiting for operator decisions (auto-refreshing; press r to refresh)", w), "muted"))
        return lines, None
    sel_row = len(lines) + state.selected_index
    for idx, item in enumerate(items):
        lines.append(_pending_row(item, idx, idx == state.selected_index, w, now))
    lines.extend(_selected_detail(sel, w))
    return lines, sel_row


def _render_lanes_section(state: DecisionsTuiState, w: int, now: float) -> list[RenderedLine]:
    ranked: list[tuple[Any, LaneRecord]] = []
    for ln in state.lanes:
        if not (is_lane_active(ln) or ln.status == "HELD"):
            continue
        meta = describe_lane_status(ln, progress=state.lane_progress.get(ln.lane_id), panes=lane_pane_statuses(ln, state.agent_statuses), now=now)
        ranked.append((meta, ln))
    ranked.sort(key=lambda pair: (pair[0].urgency, -(pair[1].updated_at or pair[1].created_at or 0.0)))
    lines = [_divider(w), RenderedLine(clamp_text(f" LIVE LANES & WATCHERS ({len(ranked)} active/held)", w), "header")]
    if not ranked:
        lines.append(RenderedLine(clamp_text("  (no active or held lanes)", w), "muted"))
        return lines
    for meta, ln in ranked[:LIVE_LANES_LIMIT]:
        stage_s = STAGE_SHORT.get(ln.stage, ln.stage)[:5]
        age_s = _fmt_age(now - (ln.updated_at or ln.created_at or now))
        segs: list[tuple[str, str]] = [
            (f"  {ln.lane_id[:28]:<28} ", "normal"),
            (f"{stage_s:<5} ", "muted"),
            (f"{meta.icon} {meta.label:<12} ", meta.tui_style),
            (f"{age_s:>5} ", "muted"),
        ]
        note = _first_line(ln.blocker_summary)
        if note:
            segs.append((note, "detail"))
        lines.append(_segments_line(segs, meta.tui_style))
    if len(ranked) > LIVE_LANES_LIMIT:
        lines.append(RenderedLine(clamp_text(f"  … +{len(ranked) - LIVE_LANES_LIMIT} more (see factory-ctl watch)", w), "muted"))
    return lines


def _render_recent_section(state: DecisionsTuiState, w: int, tz: tzinfo | None) -> list[RenderedLine]:
    recent = recent_decisions(state)
    if not recent:
        return []
    lines = [_divider(w), RenderedLine(clamp_text(f" RECENT DECISIONS ({len(recent)})", w), "header")]
    for rd in recent[:RECENT_DECISIONS_LIMIT]:
        ts_d = format_epoch_timestamp(rd.get("created_at"), tz=tz) if rd.get("created_at") else ""
        tgt = str(rd.get("lane_id") or rd.get("alert_id") or rd.get("decision_id") or "?")
        delivered = bool(rd.get("delivered"))
        via = str(rd.get("delivery_via") or "")
        badge = f"✓ {via}" if delivered else f"⏳ {via}"
        opt_s = f"[Opt {rd['option']}] " if rd.get("option") else ""
        lines.append(
            _segments_line(
                (
                    (f"  {ts_d} ", "muted"),
                    (f"{badge:<12} ", "accent" if delivered else "warn"),
                    (f"{tgt[:24]:<24} ", "normal"),
                    (f"{opt_s}{_first_line(rd.get('decision'))}", "detail"),
                )
            )
        )
    return lines


def _scroll_window(state: DecisionsTuiState, lines: list[RenderedLine], body_h: int, sel_row: int | None) -> list[RenderedLine]:
    max_scroll = max(0, len(lines) - body_h)
    if state.follow_selection and sel_row is not None:
        if sel_row < state.scroll:
            state.scroll = max(0, sel_row - 1)
        elif sel_row >= state.scroll + body_h:
            state.scroll = sel_row - body_h + 1
    state.scroll = max(0, min(state.scroll, max_scroll))
    body = lines[state.scroll : state.scroll + body_h]
    body.extend(RenderedLine("", "normal") for _ in range(body_h - len(body)))
    return body


def _finalize_frame(frame: Sequence[RenderedLine], w: int, h: int) -> list[RenderedLine]:
    out: list[RenderedLine] = []
    for line in frame[:h]:
        style = line.style if line.style in VALID_STYLES else "normal"
        if line.segments:
            segs = tuple((t, s if s in VALID_STYLES else "normal") for t, s in clamp_segments(line.segments, w))
            out.append(RenderedLine("".join(t for t, _ in segs), style, segs))
        else:
            out.append(RenderedLine(clamp_text(line.text, w), style))
    return out


def render_decisions_tui_frame(
    state: DecisionsTuiState,
    width: int,
    height: int,
    *,
    tz: tzinfo | None = None,
) -> list[RenderedLine]:
    w = max(20, width)
    h = max(5, height)
    now = time.time()
    items = pending_decisions(state)
    body_h = max(1, h - 2)

    if state.composer_open:
        body = _render_composer(state, w, body_h)
    else:
        pending_lines, sel_row = _render_pending_section(state, items, w, now)
        status_lines = _render_status_section(state, w, now)
        lines = [
            *status_lines,
            *pending_lines,
            *_render_lanes_section(state, w, now),
            *_render_recent_section(state, w, tz),
        ]
        body = _scroll_window(state, lines, body_h, None if sel_row is None else sel_row + len(status_lines))

    return _finalize_frame([_render_top_line(state, len(items), w, tz), *body[:body_h], _render_footer(state, w)], w, h)


def _composer_cycle_option(state: DecisionsTuiState, delta: int) -> None:
    """Cycle options with a virtual 'custom text only' slot (None) between last and first."""
    n = len(state.composer_options)
    if not n:
        return
    slots: list[int | None] = [*range(n), None]
    cur = slots.index(state.composer_selected_option) if state.composer_selected_option in slots else n
    state.composer_selected_option = slots[(cur + delta) % len(slots)]


def _handle_composer_key(state: DecisionsTuiState, k: str, step: int) -> set[str]:
    actions: set[str] = set()
    if k == "\x1b":
        state.composer_open = False
        state.composer_input = ""
        state.status_message = "Decision cancelled"
    elif k in ("KEY_UP", "KEY_BTAB") or (k == "KEY_LEFT" and not state.composer_input):
        _composer_cycle_option(state, -1)
    elif k in ("KEY_DOWN", "\t") or (k == "KEY_RIGHT" and not state.composer_input):
        _composer_cycle_option(state, 1)
    elif k in PAGE_DOWN_KEYS:
        state.composer_scroll += step
    elif k in PAGE_UP_KEYS:
        state.composer_scroll = max(0, state.composer_scroll - step)
    elif k in ENTER_KEYS:
        opt_key = ""
        if state.composer_selected_option is not None and 0 <= state.composer_selected_option < len(state.composer_options):
            opt_key = state.composer_options[state.composer_selected_option][0]
        note = state.composer_input.strip()
        if not opt_key and not note:
            state.status_message = "Select an option or type a decision before Enter"
        else:
            state.pending_decision_action = (state.composer_alert_id, state.composer_lane_id, opt_key, note)
            state.composer_open = False
            state.composer_input = ""
            state.status_message = "Submitting operator decision..."
            actions.add("decision_action")
    elif k in BACKSPACE_KEYS:
        state.composer_input = state.composer_input[:-1]
    elif len(k) == 1 and k.isprintable():
        matched_opt = None
        if not state.composer_input and k.isdigit():
            matched_opt = next((idx for idx, (okey, _l) in enumerate(state.composer_options) if okey == k), None)
        if matched_opt is not None:
            state.composer_selected_option = matched_opt
        else:
            state.composer_input += k
    return actions


def _move_selection(state: DecisionsTuiState, items: Sequence[dict[str, Any]], index: int) -> None:
    if items:
        state.selected_index = max(0, min(len(items) - 1, index))
    state.follow_selection = True


def handle_decisions_key(
    state: DecisionsTuiState,
    key: int | str,
    *,
    page_size: int = 10,
) -> tuple[bool, set[str]]:
    k = _normalize_key(key)
    if not k or k == "KEY_RESIZE":
        return (False, set())
    step = max(1, page_size)
    if state.composer_open:
        return (False, _handle_composer_key(state, k, step))

    actions: set[str] = set()
    state.status_message = ""
    if k in ("q", "Q"):
        return (True, actions)
    if k == "r":
        actions.add("refresh")
        return (False, actions)

    items = pending_decisions(state)
    sel = _selected_item(state, items)
    if k in ("j", "KEY_DOWN"):
        if items:
            _move_selection(state, items, state.selected_index + 1)
        else:
            state.follow_selection = False
            state.scroll += 1
    elif k in ("k", "KEY_UP"):
        if items:
            _move_selection(state, items, state.selected_index - 1)
        else:
            state.follow_selection = False
            state.scroll = max(0, state.scroll - 1)
    elif k in ("l", "KEY_RIGHT"):
        if len(items) > 1:
            _move_selection(state, items, (state.selected_index + 1) % len(items))
        else:
            state.follow_selection = False
            state.scroll += 1
    elif k in ("h", "KEY_LEFT"):
        if len(items) > 1:
            _move_selection(state, items, (state.selected_index - 1) % len(items))
        else:
            state.follow_selection = False
            state.scroll = max(0, state.scroll - 1)
    elif k == "J":
        state.follow_selection = False
        state.scroll += 1
    elif k == "K":
        state.follow_selection = False
        state.scroll = max(0, state.scroll - 1)
    elif k in ("g", "KEY_HOME"):
        _move_selection(state, items, 0)
        state.scroll = 0
    elif k in ("G", "KEY_END"):
        if items:
            _move_selection(state, items, len(items) - 1)
        else:
            state.follow_selection = False
            state.scroll = 10**9
    elif k in PAGE_DOWN_KEYS:
        state.follow_selection = False
        state.scroll += step
    elif k in PAGE_UP_KEYS:
        state.follow_selection = False
        state.scroll = max(0, state.scroll - step)
    elif k in ("d", " ", *ENTER_KEYS):
        if sel is not None:
            _open_composer(state, sel)
        else:
            state.status_message = "No pending decisions right now"
    elif len(k) == 1 and k in "123456789":
        if sel is not None:
            if any(str(o.get("key") or "") == k for o in sel.get("options") or []):
                _open_composer(state, sel, preselect_key=k)
            else:
                state.status_message = f"No option {k} on selected decision (press d to compose)"
    elif k == "a" and sel is not None:
        al_id = str(sel.get("alert_id") or "")
        if al_id:
            state.pending_alert_action = ("ack", al_id)
            state.status_message = f"Acking {al_id}..."
            actions.add("alert_action")
        else:
            state.status_message = "Selected item has no alert to ack; press d to decide"
    return (False, actions)


def _draw_decisions_frame(stdscr: Any, frame: Sequence[RenderedLine], attrs: dict[str, int]) -> None:
    height, width = stdscr.getmaxyx()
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


def run_decisions_tui(
    *,
    ledger_factory: Callable[[], FactoryLedger] | None = None,
    agent_statuses_fn: Callable[[], dict[str, str]] | None = None,
    ceo_status_fn: Callable[[], tuple[bool, str]] | None = None,
    fleet_snapshots_fn: Callable[[], Sequence[RemoteHostSnapshot]] | None = None,
    remote_snapshot_fn: Callable[[], dict[str, Any]] | None = None,
    remote_alert_action_fn: Callable[[str, str, str], str] | None = None,
    decision_action_fn: Callable[[str | None, str | None, str | None, str], dict[str, Any]] | None = None,
    source_fingerprint_fn: Callable[[], Any] | None = None,
    interval: float = 6.0,
    max_lanes: int = DEFAULT_MAX_LANES,
    is_master: bool = False,
    hq_machine: str = "",
) -> str:
    """Run the fast standalone Operator Decisions curses TUI; returns `'quit'` or `'reload'`."""
    initial_fp = source_fingerprint_fn() if source_fingerprint_fn is not None else None
    result_holder = ["quit"]
    base_max_lanes = max(1, int(max_lanes))
    refresh_period = max(1.0, float(interval))

    def _main(stdscr: Any) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        stdscr.timeout(150)
        try:
            curses.set_escdelay(40)
        except (AttributeError, curses.error):
            pass
        attrs = _init_color_attrs()

        state = DecisionsTuiState(max_lanes=base_max_lanes, hq_machine=hq_machine)
        state_lock = threading.Lock()
        stop_event = threading.Event()
        worker_wake = threading.Event()
        force_refresh = threading.Event()
        force_refresh.set()

        def _set_status(msg: str) -> None:
            with state_lock:
                state.status_message = msg

        def _run_decision(pending: tuple[str, str, str, str]) -> bool:
            al_id, ln_id, opt_k, dec_txt = pending
            try:
                if decision_action_fn is None:
                    raise RuntimeError("decision handler unavailable")
                res = decision_action_fn(al_id or None, ln_id or None, opt_k or None, dec_txt)
            except Exception as exc:
                _set_status(f"Decision failed: {exc}")
                return False
            with state_lock:
                apply_decision_result(state, alert_id=al_id, lane_id=ln_id, option=opt_k, note=dec_txt, result=res or {})
            return True

        def _run_alert(pending: tuple[str, str]) -> bool:
            verb, al_id = pending
            try:
                changed, msg = execute_alert_action(verb, al_id, ledger_factory=ledger_factory, remote_alert_action_fn=remote_alert_action_fn)
            except Exception as exc:
                _set_status(f"Ack failed: {exc}")
                return False
            with state_lock:
                if changed:
                    _forget_handled(state, alert_id=al_id)
                state.status_message = msg
            return bool(changed)

        def _refresh() -> None:
            t0 = time.monotonic()
            with state_lock:
                state.refresh_in_flight = True
            try:
                if remote_snapshot_fn is not None:
                    payload = remote_snapshot_fn()
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    with state_lock:
                        hydrate_decisions_from_snapshot(state, payload, hq_machine=hq_machine)
                        state.last_refreshed_at = datetime.now()
                        state.last_refresh_ms = elapsed_ms
                        state.refresh_in_flight = False
                    return
                snap = load_local_decisions_snapshot(
                    ledger_factory=ledger_factory,
                    agent_statuses_fn=agent_statuses_fn,
                    ceo_status_fn=ceo_status_fn,
                    fleet_snapshots_fn=fleet_snapshots_fn,
                    base_max_lanes=base_max_lanes,
                    is_master=is_master,
                )
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                with state_lock:
                    apply_local_snapshot(state, snap, elapsed_ms=elapsed_ms)
            except Exception as exc:
                prefix = "HQ sync error" if remote_snapshot_fn is not None else "Refresh error"
                with state_lock:
                    state.refresh_in_flight = False
                    state.status_message = f"{prefix}: {exc}"

        def _worker() -> None:
            last_refresh = 0.0
            while not stop_event.is_set():
                with state_lock:
                    pending_dec, state.pending_decision_action = state.pending_decision_action, None
                    pending_al, state.pending_alert_action = state.pending_alert_action, None
                if pending_dec is not None and _run_decision(pending_dec):
                    force_refresh.set()
                if pending_al is not None and _run_alert(pending_al):
                    force_refresh.set()
                if force_refresh.is_set() or (time.monotonic() - last_refresh >= refresh_period):
                    force_refresh.clear()
                    _refresh()
                    last_refresh = time.monotonic()
                worker_wake.wait(timeout=0.5)
                worker_wake.clear()

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()
        try:
            while True:
                if source_fingerprint_fn is not None and source_fingerprint_fn() != initial_fp:
                    result_holder[0] = "reload"
                    break
                h, w = stdscr.getmaxyx()
                with state_lock:
                    frame = render_decisions_tui_frame(state, w, h)
                _draw_decisions_frame(stdscr, frame, attrs)
                try:
                    ch = read_key(stdscr, restore_timeout_ms=150)
                except KeyboardInterrupt:
                    result_holder[0] = "quit"
                    break
                if ch == -1:
                    continue
                if ch == curses.KEY_RESIZE:
                    _sync_terminal_size(stdscr)
                    continue
                with state_lock:
                    quit_flag, actions = handle_decisions_key(state, ch, page_size=max(1, h - 6))
                if quit_flag:
                    result_holder[0] = "quit"
                    break
                if "refresh" in actions:
                    force_refresh.set()
                if actions:
                    worker_wake.set()
        finally:
            stop_event.set()
            worker_wake.set()
            worker.join(timeout=0.3)

    curses.wrapper(_main)
    return result_holder[0]
