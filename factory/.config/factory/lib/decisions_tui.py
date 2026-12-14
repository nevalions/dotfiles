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
    ceo_detail: str = ""
    max_lanes: int = DEFAULT_MAX_LANES
    hq_machine: str = ""
    remote_decisions: list[dict[str, Any]] | None = None
    remote_recent_decisions: list[dict[str, Any]] | None = None
    releases_config: ReleasesConfig | None = None

    selected_index: int = 0
    scroll: int = 0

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
    active_handled = {k: ts for k, ts in state.recently_handled_targets.items() if now - ts < 90.0}
    if len(active_handled) != len(state.recently_handled_targets):
        state.recently_handled_targets = active_handled
    if not active_handled:
        return raw
    out: list[dict[str, Any]] = []
    for item in raw:
        keys = {
            str(item.get("target") or ""),
            str(item.get("alert_id") or ""),
            str(item.get("release_id") or ""),
        }
        keys.discard("")
        if keys & active_handled.keys():
            continue
        out.append(item)
    return out


def recent_decisions(state: DecisionsTuiState) -> list[dict[str, Any]]:
    if state.remote_recent_decisions is not None:
        return list(state.remote_recent_decisions)
    return build_recent_decisions(state.recent_events, limit=8)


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
            for pinfo in raw_ln.get("panes") or []:
                if isinstance(pinfo, dict) and pinfo.get("status"):
                    pid = {"orch": ln.orch_pane, "brain": ln.brain_pane, "build": ln.build_pane}.get(str(pinfo.get("role") or ""))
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

    if isinstance(payload.get("decisions"), list):
        state.remote_decisions = list(payload["decisions"])
    if isinstance(payload.get("recent_decisions"), list):
        state.remote_recent_decisions = list(payload["recent_decisions"])


def _open_composer(state: DecisionsTuiState, item: dict[str, Any], *, preselect_key: str | None = None) -> None:
    body = str(item.get("body") or "")
    raw_opts = item.get("options") or []
    options: list[tuple[str, str]] = []
    if raw_opts:
        for opt in raw_opts:
            if isinstance(opt, dict) and opt.get("key") and opt.get("label"):
                options.append((str(opt["key"]), str(opt["label"])))
    if not options:
        options = parse_decision_options(body)

    selected_idx: int | None = 0 if options else None
    wanted = preselect_key or (str(item.get("recommended_key")) if item.get("recommended_key") else None)
    if wanted and options:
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
        RenderedLine("─" * w, "divider"),
    ]
    bottom: list[RenderedLine] = [RenderedLine("─" * w, "divider")]
    if state.composer_options:
        bottom.append(RenderedLine(clamp_text(" Options (1-9 or Up/Down; Up past 1 = custom text only):", w), "header"))
        for idx, (okey, olbl) in enumerate(state.composer_options):
            is_sel = state.composer_selected_option == idx
            prefix = " > " if is_sel else "   "
            bottom.append(RenderedLine(clamp_text(f"{prefix}[{okey}] {olbl}", w), "selected" if is_sel else "normal"))
    sel_preview = ""
    if state.composer_selected_option is not None and 0 <= state.composer_selected_option < len(state.composer_options):
        ok, _ol = state.composer_options[state.composer_selected_option]
        sel_preview = f"[Option {ok}] "
    bottom.append(RenderedLine(clamp_text(f" Decision: {sel_preview}{state.composer_input}_", w), "accent"))

    budget = max(1, h - len(header) - len(bottom))
    wrapped: list[RenderedLine] = []
    for raw_ln in (state.composer_body or "(no details)").splitlines():
        low_ln = raw_ln.strip().lower()
        if low_ln.startswith("recommended:"):
            style = "accent"
        elif low_ln.startswith(("auto-deploy paused:", "hold:", "risk flags:")):
            style = "warn"
        else:
            style = "detail"
        for wl in wrap_lines(raw_ln, max(10, w - 2)):
            wrapped.append(RenderedLine(clamp_text(f" {wl}", w), style))
    max_scroll = max(0, len(wrapped) - budget)
    state.composer_scroll = max(0, min(state.composer_scroll, max_scroll))
    visible = wrapped[state.composer_scroll : state.composer_scroll + budget]
    while len(visible) < budget:
        visible.append(RenderedLine("", "normal"))
    return [*header, *visible, *bottom][:h]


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
    if items:
        state.selected_index = max(0, min(state.selected_index, len(items) - 1))
    else:
        state.selected_index = 0

    lane_sum = summarize_lane_statuses(
        state.lanes,
        progress=state.lane_progress,
        agent_statuses=state.agent_statuses,
        now=now,
    )
    active_n = int(lane_sum.get("active", 0))
    attn_n = int(lane_sum.get("attention", 0))
    work_n = int(lane_sum.get("working", 0))
    held_n = int(lane_sum.get("held", 0))

    hq_tag = f" [HQ:{state.hq_machine}]" if state.hq_machine else ""
    pend_badge = f" ▲{len(items)}" if items else " ✓"
    ts_str = state.last_refreshed_at.astimezone(tz).strftime("%H:%M:%S") if state.last_refreshed_at else "--:--:--"
    ms_tag = f" {state.last_refresh_ms}ms" if state.last_refresh_ms else ""
    sync_tag = " [sync]" if state.refresh_in_flight else ""
    left_hdr = f" FACTORY DECISIONS{hq_tag}{pend_badge}"
    right_hdr = f"{ts_str}{ms_tag}{sync_tag} "
    gap = max(1, w - len(left_hdr) - len(right_hdr))
    top_line = RenderedLine(clamp_text(left_hdr + (" " * gap) + right_hdr, w), "tab_active" if items else "header")

    if state.composer_open:
        footer_txt = "1-9/Up/Down:option  Type:note/custom  Enter:submit  PgUp/PgDn:scroll  Esc:cancel"
        if state.status_message:
            footer_txt = f"{state.status_message} | {footer_txt}"
        footer_line = RenderedLine(clamp_text(footer_txt, w), "accent")
        body = _render_composer(state, w, max(1, h - 2))
    else:
        if state.status_message:
            footer_line = RenderedLine(clamp_text(state.status_message, w), "accent")
        elif w >= 86:
            footer_line = RenderedLine(
                clamp_text("1-9:pick option  d/Enter:decide  j/k:select  a:ack  PgUp/PgDn:scroll  r:refresh  q:quit", w),
                "muted",
            )
        else:
            footer_line = RenderedLine(clamp_text("1-9:opt d/Ent:decide j/k a:ack r:ref q:quit", w), "muted")

        body_h = max(1, h - 2)
        lines: list[RenderedLine] = []

        ceo_seg = ("▲ CEO BLOCKED", "error") if state.ceo_blocked else ("● CEO ok", "accent")
        status_segs: list[tuple[str, str]] = [
            (" ", "normal"),
            ceo_seg,
            (f"   Active {active_n}/{state.max_lanes}", "normal"),
            (f"  ▲Attn {attn_n}", "error" if attn_n else "muted"),
            (f"  ⏸Held {held_n}", "warn" if held_n else "muted"),
            (f"  ●Work {work_n}", "accent" if work_n else "muted"),
        ]
        if state.fleet_hosts:
            status_segs.append(("   FLEET: ", "header"))
            for idx, host in enumerate(state.fleet_hosts):
                if idx:
                    status_segs.append((" · ", "muted"))
                m = str(host.get("machine") or "?")
                ok = bool(host.get("ok"))
                act = int(host.get("active_lanes") or 0)
                hld = int(host.get("held_lanes") or 0)
                iss = int(host.get("open_alerts") or 0) + int(host.get("blocked_lanes") or 0)
                hld_tag = f" ⏸{hld}" if hld > 0 else ""
                if not ok:
                    status_segs.append((f"{m}(offline)", "warn"))
                elif iss > 0:
                    status_segs.append((f"{m}({act}L{hld_tag} ▲{iss})", "error"))
                else:
                    status_segs.append((f"{m}({act}L{hld_tag})", "accent" if act else ("warn" if hld else "muted")))
        lines.append(RenderedLine("".join(t for t, _ in status_segs), "normal", tuple(status_segs)))
        lines.append(RenderedLine("─" * w, "divider"))

        lines.append(
            RenderedLine(
                clamp_text(f" PENDING HUMAN DECISIONS ({len(items)})", w),
                "error" if items else "accent",
            )
        )
        if not items:
            lines.append(
                RenderedLine(
                    clamp_text("  ✓ All clear — waiting for operator decisions (auto-refreshing; press r to refresh)", w),
                    "muted",
                )
            )
        else:
            for idx, item in enumerate(items):
                is_sel = idx == state.selected_index
                prefix = "▸" if is_sel else " "
                tid = str(item.get("alert_id") or item.get("lane_id") or item.get("target") or "?")
                tgt_agent = str(item.get("target_agent") or "ceo").upper()
                agent_tag = f" [{tgt_agent}]" if tgt_agent else ""
                lane_tag = f" [{item['lane_id']}]" if item.get("lane_id") and item["lane_id"] != tid else ""
                opts = item.get("options") or []
                opts_tag = f" ({len(opts)} opts)" if opts else ""
                age = _fmt_age(now - float(item.get("created_at") or now)) if item.get("created_at") else ""
                title = str(item.get("title") or "").strip()
                row_txt = f" {prefix} {idx + 1}.{agent_tag} {tid}{lane_tag}{opts_tag} — {title}"
                if age and len(row_txt) + len(age) + 2 <= w:
                    row_txt = f"{row_txt}{' ' * (w - len(row_txt) - len(age) - 1)}{age}"
                lines.append(RenderedLine(clamp_text(row_txt, w), "selected" if is_sel else "warn"))

            sel = items[state.selected_index]
            lines.append(RenderedLine("─" * w, "divider"))
            sel_id = str(sel.get("alert_id") or sel.get("lane_id") or sel.get("target") or "")
            sel_agent = str(sel.get("target_agent") or "ceo").upper()
            meta_bits = [str(b) for b in (f"→ {sel_agent}", sel_id, sel.get("repo"), sel.get("lane_status"), sel.get("lane_stage")) if b]
            lines.append(RenderedLine(clamp_text(f" SELECTED: {' · '.join(meta_bits)}", w), "header"))
            for wl in wrap_lines(str(sel.get("title") or ""), max(10, w - 2)):
                lines.append(RenderedLine(clamp_text(f"  {wl}", w), "accent"))
            for raw_ln in str(sel.get("body") or "(no details)").splitlines():
                low_ln = raw_ln.strip().lower()
                if low_ln.startswith("recommended:"):
                    style = "accent"
                elif low_ln.startswith(("auto-deploy paused:", "hold:", "risk flags:")):
                    style = "warn"
                else:
                    style = "detail"
                for wl in wrap_lines(raw_ln, max(10, w - 2)):
                    lines.append(RenderedLine(clamp_text(f"  {wl}", w), style))
            sel_opts = sel.get("options") or []
            if sel_opts:
                lines.append(RenderedLine(clamp_text(" Options (press 1-9 directly to choose, or d/Enter to compose):", w), "header"))
                rec_key = sel.get("recommended_key")
                for opt in sel_opts:
                    okey = str(opt.get("key") or "")
                    olbl = str(opt.get("label") or "")
                    is_rec = bool(rec_key and okey == str(rec_key))
                    mark = "★ " if is_rec else "  "
                    for widx, wl in enumerate(wrap_lines(olbl, max(10, w - 9))):
                        lead = f" {mark}[{okey}] " if widx == 0 else "       "
                        lines.append(RenderedLine(clamp_text(f"{lead}{wl}", w), "accent" if is_rec else "normal"))
            else:
                lines.append(RenderedLine(clamp_text(f" Press d or Enter to type a decision for {sel_agent}, or a to ack.", w), "muted"))

        lines.append(RenderedLine("─" * w, "divider"))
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
        lines.append(RenderedLine(clamp_text(f" LIVE LANES & WATCHERS ({len(active_lanes)} active/held)", w), "header"))
        if not active_lanes:
            lines.append(RenderedLine(clamp_text("  (no active or held lanes)", w), "muted"))
        else:
            for ln in active_lanes[:10]:
                panes_st = lane_pane_statuses(ln, state.agent_statuses)
                meta = describe_lane_status(ln, progress=state.lane_progress.get(ln.lane_id), panes=panes_st, now=now)
                stage_s = STAGE_SHORT.get(ln.stage, ln.stage)[:5]
                age_s = _fmt_age(now - (ln.updated_at or ln.created_at or now))
                note = (ln.blocker_summary or "").splitlines()[0] if ln.blocker_summary else ""
                row_segs: list[tuple[str, str]] = [
                    (f"  {ln.lane_id[:28]:<28} ", "normal"),
                    (f"{stage_s:<5} ", "muted"),
                    (f"{meta.icon} {meta.label:<12} ", meta.tui_style),
                    (f"{age_s:>5} ", "muted"),
                ]
                if note:
                    row_segs.append((note, "detail"))
                lines.append(RenderedLine("".join(t for t, _ in row_segs), meta.tui_style, tuple(row_segs)))

        recent = recent_decisions(state)
        if recent:
            lines.append(RenderedLine("─" * w, "divider"))
            lines.append(RenderedLine(clamp_text(f" RECENT DECISIONS ({len(recent)})", w), "header"))
            for rd in recent[:6]:
                ts_d = format_epoch_timestamp(rd.get("created_at"), tz=tz) if rd.get("created_at") else ""
                tgt = str(rd.get("lane_id") or rd.get("alert_id") or rd.get("decision_id") or "?")
                delivered = bool(rd.get("delivered"))
                via = str(rd.get("delivery_via") or "")
                badge = f"✓ {via}" if delivered else f"⏳ {via}"
                opt_s = f"[Opt {rd['option']}] " if rd.get("option") else ""
                dec_s = str(rd.get("decision") or "").splitlines()[0]
                segs = (
                    (f"  {ts_d} ", "muted"),
                    (f"{badge:<12} ", "accent" if delivered else "warn"),
                    (f"{tgt[:24]:<24} ", "normal"),
                    (f"{opt_s}{dec_s}", "detail"),
                )
                lines.append(RenderedLine("".join(t for t, _ in segs), "normal", segs))

        max_scroll = max(0, len(lines) - body_h)
        state.scroll = max(0, min(state.scroll, max_scroll))
        body = lines[state.scroll : state.scroll + body_h]
        while len(body) < body_h:
            body.append(RenderedLine("", "normal"))

    frame = [top_line, *body[: max(1, h - 2)], footer_line]
    out: list[RenderedLine] = []
    for line in frame[:h]:
        style = line.style if line.style in VALID_STYLES else "normal"
        if line.segments:
            segs = tuple((t, s if s in VALID_STYLES else "normal") for t, s in clamp_segments(line.segments, w))
            out.append(RenderedLine("".join(t for t, _ in segs), style, segs))
        else:
            out.append(RenderedLine(clamp_text(line.text, w), style))
    return out


def handle_decisions_key(
    state: DecisionsTuiState,
    key: int | str,
    *,
    page_size: int = 10,
) -> tuple[bool, set[str]]:
    k = _normalize_key(key)
    if not k or k == "KEY_RESIZE":
        return (False, set())

    actions: set[str] = set()
    step = max(1, page_size)

    if state.composer_open:
        if k == "\x1b":
            state.composer_open = False
            state.composer_input = ""
            state.status_message = "Decision cancelled"
        elif k in ("KEY_UP", "KEY_BTAB"):
            if state.composer_options:
                if state.composer_selected_option is None:
                    state.composer_selected_option = len(state.composer_options) - 1
                elif state.composer_selected_option == 0:
                    state.composer_selected_option = None
                else:
                    state.composer_selected_option -= 1
        elif k in ("KEY_DOWN", "\t"):
            if state.composer_options:
                if state.composer_selected_option is None:
                    state.composer_selected_option = 0
                elif state.composer_selected_option + 1 < len(state.composer_options):
                    state.composer_selected_option += 1
                else:
                    state.composer_selected_option = None
        elif k in ("KEY_NPAGE", "\x04"):
            state.composer_scroll += step
        elif k in ("KEY_PPAGE", "\x15"):
            state.composer_scroll = max(0, state.composer_scroll - step)
        elif k in ("\n", "\r", "KEY_ENTER"):
            opt_key = ""
            if state.composer_selected_option is not None and 0 <= state.composer_selected_option < len(state.composer_options):
                opt_key = state.composer_options[state.composer_selected_option][0]
            note = state.composer_input.strip()
            if not opt_key and not note:
                state.status_message = "Select an option or type a decision before Enter"
            else:
                state.pending_decision_action = (
                    state.composer_alert_id,
                    state.composer_lane_id,
                    opt_key,
                    note,
                )
                state.composer_open = False
                state.composer_input = ""
                state.status_message = "Submitting operator decision..."
                actions.add("decision_action")
        elif k in ("\x7f", "\b", "KEY_BACKSPACE"):
            state.composer_input = state.composer_input[:-1]
        elif len(k) == 1 and k.isprintable():
            matched_opt = None
            if not state.composer_input and k.isdigit() and state.composer_options:
                for idx, (okey, _olbl) in enumerate(state.composer_options):
                    if okey == k:
                        matched_opt = idx
                        break
            if matched_opt is not None:
                state.composer_selected_option = matched_opt
            else:
                state.composer_input += k
        return (False, actions)

    state.status_message = ""
    if k == "q":
        return (True, actions)
    if k == "r":
        actions.add("refresh")
        return (False, actions)

    items = pending_decisions(state)
    if k in ("j", "KEY_DOWN"):
        if items:
            state.selected_index = min(len(items) - 1, state.selected_index + 1)
            state.scroll = 0
    elif k in ("k", "KEY_UP"):
        if items:
            state.selected_index = max(0, state.selected_index - 1)
            state.scroll = 0
    elif k in ("g", "KEY_HOME"):
        state.selected_index = 0
        state.scroll = 0
    elif k in ("G", "KEY_END"):
        if items:
            state.selected_index = len(items) - 1
            state.scroll = 0
    elif k in ("KEY_NPAGE", "\x04"):
        state.scroll += step
    elif k in ("KEY_PPAGE", "\x15"):
        state.scroll = max(0, state.scroll - step)
    elif k in ("d", "\n", "\r", "KEY_ENTER", " "):
        if items:
            _open_composer(state, items[max(0, min(state.selected_index, len(items) - 1))])
        else:
            state.status_message = "No pending decisions right now"
    elif len(k) == 1 and k in "123456789":
        if items:
            sel = items[max(0, min(state.selected_index, len(items) - 1))]
            opts = sel.get("options") or []
            if any(str(o.get("key") or "") == k for o in opts):
                _open_composer(state, sel, preselect_key=k)
            else:
                state.status_message = f"No option {k} on selected decision (press d to compose)"
    elif k == "a":
        if items:
            sel = items[max(0, min(state.selected_index, len(items) - 1))]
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

    def _main(stdscr: Any) -> None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        stdscr.timeout(150)
        attrs = _init_color_attrs()

        base_max_lanes = max(1, int(max_lanes))
        state = DecisionsTuiState(max_lanes=base_max_lanes, hq_machine=hq_machine)
        state_lock = threading.Lock()
        stop_event = threading.Event()
        worker_wake = threading.Event()
        force_refresh = threading.Event()
        force_refresh.set()

        def _worker() -> None:
            last_refresh = 0.0
            refresh_period = max(1.0, float(interval))
            while not stop_event.is_set():
                now_mono = time.monotonic()
                do_refresh = force_refresh.is_set() or (now_mono - last_refresh >= refresh_period)

                with state_lock:
                    pending_dec = state.pending_decision_action
                    state.pending_decision_action = None
                    pending_al = state.pending_alert_action
                    state.pending_alert_action = None

                if pending_dec is not None:
                    al_id, ln_id, opt_k, dec_txt = pending_dec
                    try:
                        if decision_action_fn is None:
                            raise RuntimeError("decision handler unavailable")
                        res = decision_action_fn(al_id or None, ln_id or None, opt_k or None, dec_txt)
                        delivery = str(res.get("delivery") or "recorded")
                        summary = str(res.get("decision") or dec_txt or opt_k)[:60]
                        with state_lock:
                            handled_ts = time.time()
                            if al_id:
                                state.recently_handled_targets[al_id] = handled_ts
                            if res.get("alert_acked") and res.get("alert_id"):
                                acked = str(res["alert_id"])
                                state.recently_handled_targets[acked] = handled_ts
                                state.open_alerts = [a for a in state.open_alerts if a.alert_id != acked]
                                if state.remote_decisions is not None:
                                    state.remote_decisions = [d for d in state.remote_decisions if d.get("alert_id") != acked]
                            if res.get("release_id"):
                                handled_rel = str(res["release_id"])
                                state.recently_handled_targets[handled_rel] = handled_ts
                                state.releases = [r for r in state.releases if r.release_id != handled_rel]
                                if state.remote_decisions is not None:
                                    state.remote_decisions = [d for d in state.remote_decisions if d.get("release_id") != handled_rel]
                            state.status_message = f"Decision sent ({delivery}): {summary}"
                        force_refresh.set()
                        do_refresh = True
                    except Exception as exc:
                        with state_lock:
                            state.status_message = f"Decision failed: {exc}"

                if pending_al is not None:
                    verb, al_id = pending_al
                    try:
                        changed, msg = execute_alert_action(
                            verb,
                            al_id,
                            ledger_factory=ledger_factory,
                            remote_alert_action_fn=remote_alert_action_fn,
                        )
                        with state_lock:
                            if changed:
                                state.open_alerts = [a for a in state.open_alerts if a.alert_id != al_id]
                                if state.remote_decisions is not None:
                                    state.remote_decisions = [d for d in state.remote_decisions if d.get("alert_id") != al_id]
                            state.status_message = msg
                        if changed:
                            force_refresh.set()
                            do_refresh = True
                    except Exception as exc:
                        with state_lock:
                            state.status_message = f"Ack failed: {exc}"

                if do_refresh:
                    force_refresh.clear()
                    t0 = time.monotonic()
                    with state_lock:
                        state.refresh_in_flight = True
                    if remote_snapshot_fn is not None:
                        try:
                            payload = remote_snapshot_fn()
                            elapsed_ms = int((time.monotonic() - t0) * 1000)
                            with state_lock:
                                hydrate_decisions_from_snapshot(state, payload, hq_machine=hq_machine)
                                state.last_refreshed_at = datetime.now()
                                state.last_refresh_ms = elapsed_ms
                                state.refresh_in_flight = False
                        except Exception as exc:
                            with state_lock:
                                state.refresh_in_flight = False
                                state.status_message = f"HQ sync error: {exc}"
                        last_refresh = time.monotonic()
                        continue

                    try:
                        lanes: list[LaneRecord] = []
                        releases: list[ReleaseRecord] = []
                        open_alerts: list[AlertRecord] = []
                        events: list[EventRecord] = []
                        progress_map: dict[str, ProgressSnapshot] = {}
                        if ledger_factory is not None:
                            ledger = ledger_factory()
                            lanes = [ln for ln in ledger.list_lanes(active_only=False) if ln.status not in ("CLEANED", "CANCELLED")]
                            releases = [r for r in ledger.list_releases(active_only=True) if is_release_needs_operator_decision(r)]
                            open_alerts = ledger.list_alerts(open_only=True)
                            events = ledger.list_events(since=time.time() - DECISIONS_EVENT_WINDOW_SECONDS, limit=DECISIONS_EVENT_LIMIT)
                            for ln in lanes:
                                if is_lane_active(ln):
                                    try:
                                        prog = resolve_lane_progress(ln.worktree_path, lane_id=ln.lane_id)
                                        if prog is not None:
                                            progress_map[ln.lane_id] = prog
                                    except Exception:
                                        pass
                        statuses: dict[str, str] = {}
                        if agent_statuses_fn is not None:
                            try:
                                statuses = dict(agent_statuses_fn())
                            except Exception:
                                statuses = {}
                        ceo_blocked, ceo_detail = (False, "")
                        if ceo_status_fn is not None:
                            try:
                                b, det = ceo_status_fn()
                                ceo_blocked, ceo_detail = (bool(b), str(det or ""))
                            except Exception:
                                pass
                        fleet_snaps: list[RemoteHostSnapshot] = []
                        if fleet_snapshots_fn is not None:
                            try:
                                fleet_snaps = list(fleet_snapshots_fn() or [])
                            except Exception:
                                fleet_snaps = []
                        local_active = sum(1 for ln in lanes if is_lane_slot_active(ln))
                        fleet_hosts: list[dict[str, Any]] = []
                        for rsnap in fleet_snaps:
                            fleet_hosts.append(rsnap.summary_dict())
                            if not rsnap.ok:
                                continue
                            lanes.extend(rsnap.lanes)
                            releases.extend(r for r in rsnap.releases if is_release_needs_operator_decision(r))
                            open_alerts.extend(rsnap.open_alerts)
                            events.extend(rsnap.recent_events)
                            progress_map.update(rsnap.progress)
                            statuses.update(rsnap.agent_statuses)
                        events.sort(key=lambda ev: ev.created_at)
                        events = events[-DECISIONS_EVENT_LIMIT:]
                        elapsed_ms = int((time.monotonic() - t0) * 1000)
                        with state_lock:
                            state.lanes = lanes
                            state.releases = releases
                            state.open_alerts = open_alerts
                            state.recent_events = events
                            state.lane_progress = progress_map
                            state.agent_statuses = statuses
                            state.ceo_blocked = ceo_blocked
                            state.ceo_detail = ceo_detail
                            state.fleet_hosts = fleet_hosts
                            state.releases_config = load_releases_config()
                            state.max_lanes = resolve_fleet_max_lanes(
                                base_max_lanes,
                                fleet_snaps,
                                is_master=is_master,
                                local_active_lanes=local_active,
                            )
                            state.last_refreshed_at = datetime.now()
                            state.last_refresh_ms = elapsed_ms
                            state.refresh_in_flight = False
                    except Exception as exc:
                        with state_lock:
                            state.refresh_in_flight = False
                            state.status_message = f"Refresh error: {exc}"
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
                    ch = stdscr.getch()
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
                    worker_wake.set()
                elif "decision_action" in actions or "alert_action" in actions:
                    worker_wake.set()
        finally:
            stop_event.set()
            worker_wake.set()
            worker.join(timeout=2.0)

    curses.wrapper(_main)
    return result_holder[0]
