"""Dedicated lightweight curses CLI for Factory Deployments (`factory-ctl deployments --watch`).

Intentionally decoupled from the 8-tab HQ TUI: no beads scans, no stats/skills
computations, live release stage tracking, deploy log inspection, and direct
one-key remediation spawning (`f` -> create new bead + spawn autonomous fix lane).
"""

from __future__ import annotations

import curses
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from .dashboard import is_lane_active, summarize_event
from .fleet import (
    RemoteHostSnapshot,
    _event_from_dict,
    _lane_from_dict,
    _release_from_dict,
    split_machine_key,
)
from .hq_snapshot import build_release_remediations, load_release_events
from .hq_tui import (
    RenderedLine,
    _init_color_attrs,
    _normalize_key,
    _sync_terminal_size,
    clamp_text,
    wrap_lines,
)
from .ledger import EventRecord, FactoryLedger, LaneRecord, ReleaseRecord
from .progress import _fmt_age
from .releases import (
    RELEASE_FAILED_STATUSES,
    RELEASE_SETTLED_STATUSES,
    ReleasesConfig,
    load_releases_config,
    read_deploy_log_tail,
)

DEPLOYMENTS_EVENT_WINDOW_SECONDS = 7 * 86400
DEPLOYMENTS_EVENT_LIMIT = 40
FIX_TARGET_MODES: tuple[tuple[str, str], ...] = (
    ("auto", "Auto (classify app repo vs kube-lvl47)"),
    ("app", "App repo (source / CI / runtime fix)"),
    ("kube", "kube-lvl47 (GitOps / kustomize / Flux fix)"),
)
VIEW_FILTERS: tuple[tuple[str, str], ...] = (
    ("in_flight", "In-Flight"),
    ("failed", "Failed"),
    ("all", "All"),
)
CONFIRM_TTL_S = 6.0


@dataclass
class DeploymentsTuiState:
    """Mutable state for the standalone Factory Deployments monitor."""

    releases: list[ReleaseRecord] = field(default_factory=list)
    lanes: list[LaneRecord] = field(default_factory=list)
    recent_events: list[EventRecord] = field(default_factory=list)
    remediations: dict[str, dict[str, Any]] = field(default_factory=dict)
    deploy_log_tails: dict[str, str] = field(default_factory=dict)
    fleet_hosts: list[dict[str, Any]] = field(default_factory=list)
    releases_config: ReleasesConfig = field(default_factory=ReleasesConfig)
    hq_machine: str = ""

    view_filter: str = "in_flight"
    selected_index: int = 0
    scroll: int = 0

    fix_open: bool = False
    fix_release_id: str = ""
    fix_machine: str = ""
    fix_repo_name: str = ""
    fix_tag_label: str = ""
    fix_status: str = ""
    fix_error: str = ""
    fix_target_idx: int = 0
    fix_note: str = ""
    fix_force: bool = False

    confirm_action: tuple[str, str, float] | None = None
    pending_action: dict[str, Any] | None = None

    last_refreshed_at: datetime | None = None
    last_refresh_ms: int = 0
    refresh_in_flight: bool = False
    status_message: str = ""


def _release_urgency(rel: ReleaseRecord) -> int:
    st = (rel.status or "").strip()
    if st in RELEASE_FAILED_STATUSES:
        return 0
    if st == "await_deploy_approval":
        return 1
    if st in ("deploying", "verifying_rollout", "watching_autodeploy"):
        return 2
    if st in ("post_merge_ci", "ci_green"):
        return 3
    if st == "deployed":
        return 4
    return 5


def _release_style(status: str) -> str:
    st = (status or "").strip()
    if st in RELEASE_FAILED_STATUSES:
        return "error"
    if st == "await_deploy_approval":
        return "warn"
    if st in ("deploying", "verifying_rollout", "watching_autodeploy", "post_merge_ci", "ci_green"):
        return "accent"
    if st == "deployed":
        return "accent"
    return "muted"


def _release_remediation(state: DeploymentsTuiState, rel: ReleaseRecord) -> dict[str, Any] | None:
    raw_rid = split_machine_key(rel.release_id)[1] or rel.release_id
    return state.remediations.get(rel.release_id) or state.remediations.get(raw_rid)


def visible_releases(state: DeploymentsTuiState) -> list[ReleaseRecord]:
    if state.view_filter == "failed":
        rows = [r for r in state.releases if r.status in RELEASE_FAILED_STATUSES]
    elif state.view_filter == "all":
        rows = list(state.releases)
    else:
        rows = [r for r in state.releases if r.status not in RELEASE_SETTLED_STATUSES]
    rows.sort(key=lambda r: (_release_urgency(r), -(float(r.updated_at or r.created_at or 0.0))))
    return rows


def deployment_counts(state: DeploymentsTuiState) -> dict[str, int]:
    in_flight = sum(1 for r in state.releases if r.status not in RELEASE_SETTLED_STATUSES)
    failed = sum(1 for r in state.releases if r.status in RELEASE_FAILED_STATUSES)
    awaiting = sum(1 for r in state.releases if r.status == "await_deploy_approval")
    rolling = sum(1 for r in state.releases if r.status in ("deploying", "verifying_rollout", "watching_autodeploy"))
    deployed = sum(1 for r in state.releases if r.status == "deployed")
    remediating = 0
    seen_lanes: set[str] = set()
    for rem in state.remediations.values():
        lid = str(rem.get("lane_id") or "").strip()
        if rem.get("lane_active") and lid and lid not in seen_lanes:
            seen_lanes.add(lid)
            remediating += 1
    return {
        "total": len(state.releases),
        "in_flight": in_flight,
        "failed": failed,
        "awaiting": awaiting,
        "rolling": rolling,
        "deployed": deployed,
        "remediating": remediating,
    }


def hydrate_deployments_from_snapshot(
    state: DeploymentsTuiState,
    payload: Mapping[str, Any],
    *,
    hq_machine: str = "",
) -> None:
    if not isinstance(payload, Mapping):
        return
    state.hq_machine = str(payload.get("hq_machine") or hq_machine or "")
    state.fleet_hosts = list(payload.get("fleet") or []) if isinstance(payload.get("fleet"), list) else []

    cfg_raw = None
    dep_block = payload.get("deployments")
    if isinstance(dep_block, Mapping) and isinstance(dep_block.get("config"), Mapping):
        cfg_raw = dep_block["config"]
    elif isinstance(payload.get("config"), Mapping) and isinstance(payload["config"].get("releases"), Mapping):
        cfg_raw = payload["config"]["releases"]
    if isinstance(cfg_raw, Mapping):
        state.releases_config = ReleasesConfig(
            auto_deploy_dev=bool(cfg_raw.get("auto_deploy_dev", False)),
            auto_deploy_prod=bool(cfg_raw.get("auto_deploy_prod", False)),
            bypass_risk_gates=bool(cfg_raw.get("bypass_risk_gates", False)),
            auto_remediate_failures=bool(cfg_raw.get("auto_remediate_failures", False)),
        )

    lanes: list[LaneRecord] = []
    for raw_ln in payload.get("lanes") or []:
        if isinstance(raw_ln, dict):
            try:
                lanes.append(_lane_from_dict(raw_ln, machine=""))
            except Exception:
                continue
    state.lanes = lanes

    releases: list[ReleaseRecord] = []
    remediations: dict[str, dict[str, Any]] = {}
    log_tails: dict[str, str] = {}
    for raw_rel in payload.get("releases") or []:
        if not isinstance(raw_rel, dict):
            continue
        try:
            rel = _release_from_dict(raw_rel, machine="")
            releases.append(rel)
            if isinstance(raw_rel.get("remediation"), dict):
                remediations[rel.release_id] = dict(raw_rel["remediation"])
            if isinstance(raw_rel.get("deploy_log_tail"), str) and raw_rel["deploy_log_tail"].strip():
                log_tails[rel.release_id] = raw_rel["deploy_log_tail"]
        except Exception:
            continue
    state.releases = releases
    state.deploy_log_tails = log_tails

    events: list[EventRecord] = []
    raw_evs = []
    if isinstance(dep_block, Mapping) and isinstance(dep_block.get("recent_events"), list):
        raw_evs.extend(dep_block["recent_events"])
    if isinstance(payload.get("events"), list):
        raw_evs.extend(payload["events"])
    seen_ev: set[tuple[str, float, str]] = set()
    for raw_ev in raw_evs:
        if not isinstance(raw_ev, dict):
            continue
        try:
            ev = _event_from_dict(raw_ev, machine="")
            sig = (ev.kind, round(float(ev.created_at or 0.0), 3), str(ev.lane_id or ""))
            if sig in seen_ev:
                continue
            seen_ev.add(sig)
            events.append(ev)
        except Exception:
            continue
    events.sort(key=lambda e: e.created_at)
    state.recent_events = events[-DEPLOYMENTS_EVENT_LIMIT:]

    computed_rem = build_release_remediations(events, lanes)
    for k, v in computed_rem.items():
        remediations.setdefault(k, v)
    state.remediations = remediations


def _open_fix_composer(state: DeploymentsTuiState, rel: ReleaseRecord) -> None:
    rem = _release_remediation(state, rel)
    state.fix_open = True
    state.fix_release_id = rel.release_id
    state.fix_machine = rel.machine or ""
    state.fix_repo_name = rel.repo_name
    state.fix_tag_label = rel.tag or (rel.commit_sha or "")[:10] or rel.release_id
    state.fix_status = rel.status
    state.fix_error = (rel.error_summary or rel.rollout_detail or "").strip()
    state.fix_target_idx = 0
    state.fix_note = ""
    state.fix_force = bool(rem is not None)
    state.status_message = ""


def _render_fix_composer(state: DeploymentsTuiState, width: int, height: int) -> list[RenderedLine]:
    w = max(20, width)
    h = max(6, height)
    lines: list[RenderedLine] = [
        RenderedLine(clamp_text(f" SPAWN PERSISTENT-FIX FACTORY [{state.fix_release_id}]", w), "tab_active"),
        RenderedLine(
            clamp_text(f" Release: {state.fix_repo_name} {state.fix_tag_label} ({state.fix_status})", w),
            "error" if state.fix_status in RELEASE_FAILED_STATUSES else "header",
        ),
        RenderedLine("─" * w, "divider"),
        RenderedLine(
            clamp_text(" Creates a new P1 bead and spawns an autonomous factory lane for a persistent Git-backed fix.", w),
            "detail",
        ),
    ]
    if state.fix_error:
        for wl in wrap_lines(f"Failure: {state.fix_error}", max(10, w - 2))[:4]:
            lines.append(RenderedLine(clamp_text(f"  {wl}", w), "warn"))
    lines.append(RenderedLine("─" * w, "divider"))
    lines.append(RenderedLine(clamp_text(" Target repository (Tab or Up/Down to switch):", w), "header"))
    for idx, (mode_key, desc) in enumerate(FIX_TARGET_MODES):
        is_sel = idx == state.fix_target_idx
        prefix = " ▸ " if is_sel else "   "
        lines.append(RenderedLine(clamp_text(f"{prefix}[{mode_key}] {desc}", w), "selected" if is_sel else "normal"))
    if state.fix_force:
        lines.append(
            RenderedLine(
                clamp_text(" Note: a remediation lane already existed for this release — submitting spawns a fresh bead (--force).", w),
                "warn",
            )
        )
    lines.append(RenderedLine("─" * w, "divider"))
    lines.append(RenderedLine(clamp_text(f" Optional hint: {state.fix_note}_", w), "accent"))
    while len(lines) < h:
        lines.append(RenderedLine("", "normal"))
    return lines[:h]


def render_deployments_tui_frame(
    state: DeploymentsTuiState,
    width: int,
    height: int,
    *,
    tz: tzinfo | None = None,
) -> list[RenderedLine]:
    w = max(24, width)
    h = max(6, height)
    now = time.time()

    rows = visible_releases(state)
    if rows:
        state.selected_index = max(0, min(state.selected_index, len(rows) - 1))
    else:
        state.selected_index = 0

    counts = deployment_counts(state)
    hq_tag = f" [HQ:{state.hq_machine}]" if state.hq_machine else ""
    if counts["failed"] > 0:
        badge = f" ▲{counts['failed']} FAIL"
    elif counts["awaiting"] > 0:
        badge = f" ◌{counts['awaiting']} APPROVE"
    elif counts["in_flight"] > 0:
        badge = f" ●{counts['in_flight']} LIVE"
    else:
        badge = " ✓"

    ts_str = state.last_refreshed_at.astimezone(tz).strftime("%H:%M:%S") if state.last_refreshed_at else "--:--:--"
    ms_tag = f" {state.last_refresh_ms}ms" if state.last_refresh_ms else ""
    sync_tag = " [sync]" if state.refresh_in_flight else ""
    left_hdr = f" FACTORY DEPLOYMENTS{hq_tag}{badge}"
    right_hdr = f"{ts_str}{ms_tag}{sync_tag} "
    gap = max(1, w - len(left_hdr) - len(right_hdr))
    top_style = "error" if counts["failed"] > 0 else ("tab_active" if counts["awaiting"] > 0 else "header")
    top_line = RenderedLine(clamp_text(left_hdr + (" " * gap) + right_hdr, w), top_style)

    if state.fix_open:
        footer_txt = "Tab/Up/Down:target  Type:hint  Enter:create bead & spawn fix lane  Esc:cancel"
        if state.status_message:
            footer_txt = f"{state.status_message} | {footer_txt}"
        footer_line = RenderedLine(clamp_text(footer_txt, w), "accent")
        body = _render_fix_composer(state, w, max(1, h - 2))
        return [top_line, *body, footer_line][:h]

    if state.status_message:
        footer_line = RenderedLine(clamp_text(state.status_message, w), "accent")
    elif w >= 92:
        footer_line = RenderedLine(
            clamp_text("f/Ent:spawn fix  d:deploy  c:recheck  s:skip  A:auto-fix  1-3/v:filter  t:tick  j/k  r:ref  q:quit", w),
            "muted",
        )
    else:
        footer_line = RenderedLine(clamp_text("f:fix d:dep c:rechk s:skip A:auto v:filt r:ref q:quit", w), "muted")

    body_h = max(1, h - 2)
    lines: list[RenderedLine] = []

    cfg = state.releases_config
    status_segs: list[tuple[str, str]] = [
        (" ", "normal"),
        (f"In-Flight {counts['in_flight']}", "accent" if counts["in_flight"] else "muted"),
        (f"  ▲Fail {counts['failed']}", "error" if counts["failed"] else "muted"),
        (f"  ◌Await {counts['awaiting']}", "warn" if counts["awaiting"] else "muted"),
        (f"  ●Rollout {counts['rolling']}", "accent" if counts["rolling"] else "muted"),
        (f"  ⚙Fix {counts['remediating']}", "accent" if counts["remediating"] else "muted"),
        (f"  ✓Done {counts['deployed']}", "muted"),
        ("  |  ", "divider"),
        (f"AutoFix:{'ON' if cfg.auto_remediate_failures else 'off'}", "accent" if cfg.auto_remediate_failures else "muted"),
        (f" Dev:{'ON' if cfg.auto_deploy_dev else 'off'}", "accent" if cfg.auto_deploy_dev else "muted"),
        (f" Prod:{'ON' if cfg.auto_deploy_prod else 'off'}", "warn" if cfg.auto_deploy_prod else "muted"),
    ]
    if state.fleet_hosts:
        status_segs.append(("  |  FLEET: ", "header"))
        for idx, host in enumerate(state.fleet_hosts):
            if idx:
                status_segs.append((" · ", "muted"))
            m = str(host.get("machine") or "?")
            ok = bool(host.get("ok"))
            status_segs.append((m if ok else f"{m}(off)", "accent" if ok else "warn"))
    lines.append(RenderedLine("".join(t for t, _ in status_segs), "normal", tuple(status_segs)))

    filter_segs: list[tuple[str, str]] = [(" VIEW: ", "header")]
    filter_counts = {"in_flight": counts["in_flight"], "failed": counts["failed"], "all": counts["total"]}
    for idx, (fkey, flbl) in enumerate(VIEW_FILTERS, start=1):
        if idx > 1:
            filter_segs.append(("  ", "normal"))
        active = state.view_filter == fkey
        filter_segs.append((f"[{idx}] {flbl} ({filter_counts[fkey]})", "tab_active" if active else "muted"))
    lines.append(RenderedLine("".join(t for t, _ in filter_segs), "normal", tuple(filter_segs)))
    lines.append(RenderedLine("─" * w, "divider"))

    if not rows:
        empty_msg = (
            "  ✓ No failed deployments right now."
            if state.view_filter == "failed"
            else "  ✓ No releases in flight — press 3 for full release history or t to tick."
            if state.view_filter == "in_flight"
            else "  No tracked releases yet — merged lanes with deploy targets appear here."
        )
        lines.append(RenderedLine(clamp_text(empty_msg, w), "muted"))
    else:
        max_rows = min(len(rows), max(4, body_h // 3))
        start_idx = 0
        if state.selected_index >= max_rows:
            start_idx = state.selected_index - max_rows + 1
        visible_slice = rows[start_idx : start_idx + max_rows]
        for rel_offset, rel in enumerate(visible_slice):
            idx = start_idx + rel_offset
            is_sel = idx == state.selected_index
            prefix = "▸" if is_sel else " "
            tag_label = (rel.tag or (rel.commit_sha or "")[:8] or "?")[:14]
            st = rel.current_stage
            stage_s = f"{rel.current_stage_idx + 1}/{len(rel.stages)}:{st.get('name', '?')}" if (st and rel.stages) else "-"
            rem = _release_remediation(state, rel)
            fix_tag = ""
            if rem:
                fix_tag = f" [⚙FIX:{rem.get('issue_id') or rem.get('lane_id') or 'active'}]" if rem.get("lane_active") else f" [fix:{rem.get('issue_id') or 'done'}]"
            age_s = _fmt_age(now - float(rel.updated_at or rel.created_at or now))
            detail = (rel.error_summary or rel.rollout_detail or "").replace("\r", " ").replace("\n", " ").strip()
            mach_tag = f"@{rel.machine} " if rel.machine else ""
            row_txt = f" {prefix} {mach_tag}{rel.repo_name[:18]:<18} {tag_label:<12} {rel.status[:20]:<20} {stage_s[:16]:<16}{fix_tag} {detail}"
            if age_s and len(row_txt) + len(age_s) + 2 <= w:
                row_txt = f"{row_txt}{' ' * (w - len(row_txt) - len(age_s) - 1)}{age_s}"
            lines.append(RenderedLine(clamp_text(row_txt, w), "selected" if is_sel else _release_style(rel.status)))

        sel = rows[state.selected_index]
        lines.append(RenderedLine("─" * w, "divider"))
        sel_tag = sel.tag or (sel.commit_sha or "")[:10]
        mach_bit = f"machine={sel.machine}" if sel.machine else "local"
        lines.append(
            RenderedLine(
                clamp_text(f" SELECTED: {sel.release_id} · {sel.repo_name} {sel_tag} · {sel.status} · ci={sel.ci_state} · {mach_bit}", w),
                _release_style(sel.status),
            )
        )
        lines.append(
            RenderedLine(
                clamp_text(f"  Branch: {sel.base_branch} @ {(sel.commit_sha or '')[:12]}   Mode: {sel.deploy_mode}   Issue: {sel.issue_id or '-'}", w),
                "detail",
            )
        )
        if sel.pr_url or sel.kube_pr_url:
            pr_bits = [b for b in (f"PR: {sel.pr_url}" if sel.pr_url else "", f"Kube PR: {sel.kube_pr_url}" if sel.kube_pr_url else "") if b]
            lines.append(RenderedLine(clamp_text(f"  {'  |  '.join(pr_bits)}", w), "detail"))
        if sel.risk_flags:
            lines.append(RenderedLine(clamp_text(f"  Risk flags: {', '.join(sel.risk_flags)}", w), "warn"))
        if sel.failed_checks:
            lines.append(RenderedLine(clamp_text(f"  Failed CI: {', '.join(sel.failed_checks)}", w), "error"))
        if sel.error_summary:
            for wl in wrap_lines(f"Error: {sel.error_summary}", max(10, w - 2)):
                lines.append(RenderedLine(clamp_text(f"  {wl}", w), "error"))
        if sel.rollout_detail and sel.rollout_detail != sel.error_summary:
            for wl in wrap_lines(f"Detail: {sel.rollout_detail}", max(10, w - 2)):
                lines.append(RenderedLine(clamp_text(f"  {wl}", w), "detail"))
        if sel.rollback_cmd:
            lines.append(RenderedLine(clamp_text(f"  Rollback: {sel.rollback_cmd}", w), "warn"))

        if sel.stages:
            lines.append(RenderedLine(clamp_text(" STAGES:", w), "header"))
            for sidx, st in enumerate(sel.stages):
                done = sidx < sel.current_stage_idx or sel.status == "deployed"
                cur = sidx == sel.current_stage_idx and sel.status not in RELEASE_SETTLED_STATUSES
                failed_here = cur and sel.status in ("deploy_failed", "rollout_failed")
                mark = "✓" if done else ("✗" if failed_here else ("●" if cur else "·"))
                st_style = "error" if failed_here else ("accent" if (done or cur) else "muted")
                imgs = ", ".join(str(im) for im in (st.get("images") or []))
                hold_tag = " [HOLD]" if st.get("hold") else (" [auto]" if st.get("auto_deploy") else "")
                st_line = f"  {mark} {sidx + 1}. {st.get('name', '?')}  cluster={st.get('cluster', '?')}  ns={st.get('namespace', '?')}  overlay={st.get('overlay', '?')}  images={imgs}{hold_tag}"
                lines.append(RenderedLine(clamp_text(st_line, w), st_style))

        rem = _release_remediation(state, sel)
        if rem:
            rem_state = "ACTIVE" if rem.get("lane_active") else (str(rem.get("lane_status") or "recorded").upper())
            rem_line = (
                f" REMEDIATION ({rem_state}): bead={rem.get('issue_id') or '-'}  lane={rem.get('lane_id') or '-'}  "
                f"stage={rem.get('lane_stage') or '-'}  repo={rem.get('target_repo_name') or rem.get('target_repo') or '-'}  "
                f"mode={'auto' if rem.get('auto') else 'manual'}  attempts={rem.get('attempts', 1)}"
            )
            lines.append(RenderedLine(clamp_text(rem_line, w), "accent" if rem.get("lane_active") else "header"))
        elif sel.status in RELEASE_FAILED_STATUSES:
            lines.append(
                RenderedLine(
                    clamp_text("  Tip: press f (or Enter) to create a new bead and spawn an autonomous persistent-fix factory lane.", w),
                    "warn",
                )
            )

        log_tail = state.deploy_log_tails.get(sel.release_id, "")
        if not log_tail and sel.deploy_log_path and not sel.machine:
            log_tail = read_deploy_log_tail(sel.deploy_log_path, max_lines=20, max_chars=2000)
        if log_tail:
            lines.append(RenderedLine(clamp_text(" DEPLOY LOG TAIL:", w), "header"))
            for raw_ln in log_tail.splitlines()[-12:]:
                lines.append(RenderedLine(clamp_text(f"  {raw_ln}", w), "muted"))

    rel_events = [ev for ev in reversed(state.recent_events) if str(ev.kind or "").startswith("release_")][:6]
    if rel_events:
        lines.append(RenderedLine("─" * w, "divider"))
        lines.append(RenderedLine(clamp_text(f" RECENT DEPLOYMENT EVENTS ({len(rel_events)})", w), "header"))
        for ev in rel_events:
            age_s = _fmt_age(now - float(ev.created_at or now))
            summary = summarize_event(ev)
            ev_style = "error" if "failed" in ev.kind else ("accent" if "remediation" in ev.kind or "recovered" in ev.kind else "muted")
            lines.append(RenderedLine(clamp_text(f"  {age_s:>4}  {summary}", w), ev_style))

    max_scroll = max(0, len(lines) - body_h)
    state.scroll = max(0, min(state.scroll, max_scroll))
    visible_body = lines[state.scroll : state.scroll + body_h]
    while len(visible_body) < body_h:
        visible_body.append(RenderedLine("", "normal"))
    return [top_line, *visible_body, footer_line][:h]


def handle_deployments_key(
    state: DeploymentsTuiState,
    ch: int | str,
    *,
    page_size: int = 10,
) -> tuple[bool, set[str]]:
    """Process one keystroke; returns `(should_quit, triggered_actions)`."""
    actions: set[str] = set()
    k = _normalize_key(ch)
    if not k:
        return (False, actions)

    if state.fix_open:
        if k == "\x1b":
            state.fix_open = False
            state.status_message = "Cancelled fix spawn"
            return (False, actions)
        if k in ("\t", "KEY_DOWN", "KEY_RIGHT"):
            state.fix_target_idx = (state.fix_target_idx + 1) % len(FIX_TARGET_MODES)
            return (False, actions)
        if k in ("KEY_BTAB", "KEY_UP", "KEY_LEFT"):
            state.fix_target_idx = (state.fix_target_idx - 1) % len(FIX_TARGET_MODES)
            return (False, actions)
        if k in ("\n", "\r", "KEY_ENTER"):
            mode_key = FIX_TARGET_MODES[state.fix_target_idx][0]
            state.pending_action = {
                "kind": "fix",
                "release_id": state.fix_release_id,
                "machine": state.fix_machine,
                "target": mode_key,
                "note": state.fix_note.strip(),
                "force": state.fix_force,
            }
            state.fix_open = False
            state.status_message = f"Spawning persistent-fix factory ({mode_key}) for {state.fix_repo_name}..."
            actions.add("action")
            return (False, actions)
        if k in ("KEY_BACKSPACE", "\x7f", "\b"):
            state.fix_note = state.fix_note[:-1]
            return (False, actions)
        if len(k) == 1 and k.isprintable():
            state.fix_note += k
            return (False, actions)
        return (False, actions)

    rows = visible_releases(state)
    sel = rows[max(0, min(state.selected_index, len(rows) - 1))] if rows else None
    step = max(1, int(page_size))

    def _confirm(kind: str, release_id: str, label: str) -> bool:
        now = time.time()
        if state.confirm_action is not None:
            ck, crid, cts = state.confirm_action
            if ck == kind and crid == release_id and (now - cts) <= CONFIRM_TTL_S:
                state.confirm_action = None
                return True
        state.confirm_action = (kind, release_id, now)
        state.status_message = f"Press {label} again within {int(CONFIRM_TTL_S)}s to confirm {kind} on {release_id}"
        return False

    if k in ("q", "Q", "\x1b"):
        return (True, actions)
    if k == "r":
        state.status_message = "Refreshing deployments..."
        actions.add("refresh")
        return (False, actions)
    if k in ("j", "KEY_DOWN"):
        if rows:
            state.selected_index = min(len(rows) - 1, state.selected_index + 1)
            state.scroll = 0
        return (False, actions)
    if k in ("k", "KEY_UP"):
        if rows:
            state.selected_index = max(0, state.selected_index - 1)
            state.scroll = 0
        return (False, actions)
    if k in ("g", "KEY_HOME"):
        state.selected_index = 0
        state.scroll = 0
        return (False, actions)
    if k in ("G", "KEY_END"):
        if rows:
            state.selected_index = len(rows) - 1
            state.scroll = 0
        return (False, actions)
    if k in ("KEY_NPAGE", "\x04"):
        state.scroll += step
        return (False, actions)
    if k in ("KEY_PPAGE", "\x15"):
        state.scroll = max(0, state.scroll - step)
        return (False, actions)
    if k in ("1", "2", "3"):
        state.view_filter = VIEW_FILTERS[int(k) - 1][0]
        state.selected_index = 0
        state.scroll = 0
        state.status_message = f"Filter: {VIEW_FILTERS[int(k) - 1][1]}"
        return (False, actions)
    if k == "v":
        cur_idx = next((i for i, (fk, _) in enumerate(VIEW_FILTERS) if fk == state.view_filter), 0)
        nxt = VIEW_FILTERS[(cur_idx + 1) % len(VIEW_FILTERS)]
        state.view_filter = nxt[0]
        state.selected_index = 0
        state.scroll = 0
        state.status_message = f"Filter: {nxt[1]}"
        return (False, actions)
    if k in ("f", "\n", "\r", "KEY_ENTER"):
        if sel is None:
            state.status_message = "No release selected"
        else:
            _open_fix_composer(state, sel)
        return (False, actions)
    if k == "d":
        if sel is None:
            state.status_message = "No release selected"
        elif sel.status not in ("await_deploy_approval", "deploy_failed"):
            state.status_message = f"Cannot deploy release in status '{sel.status}'"
        elif _confirm("deploy", sel.release_id, "d"):
            state.pending_action = {"kind": "deploy", "release_id": sel.release_id, "machine": sel.machine or ""}
            state.status_message = f"Deploying {sel.repo_name} ({sel.release_id})..."
            actions.add("action")
        return (False, actions)
    if k == "s":
        if sel is None:
            state.status_message = "No release selected"
        elif sel.status in RELEASE_SETTLED_STATUSES:
            state.status_message = f"Release is already {sel.status}"
        elif _confirm("skip", sel.release_id, "s"):
            state.pending_action = {"kind": "skip", "release_id": sel.release_id, "machine": sel.machine or ""}
            state.status_message = f"Skipping {sel.repo_name} ({sel.release_id})..."
            actions.add("action")
        return (False, actions)
    if k == "c":
        if sel is None:
            state.status_message = "No release selected"
        else:
            state.pending_action = {"kind": "recheck", "release_id": sel.release_id, "machine": sel.machine or ""}
            state.status_message = f"Rechecking {sel.repo_name} ({sel.release_id})..."
            actions.add("action")
        return (False, actions)
    if k == "t":
        state.pending_action = {"kind": "tick"}
        state.status_message = "Running release poll tick..."
        actions.add("action")
        return (False, actions)
    if k == "A":
        nxt_val = not bool(state.releases_config.auto_remediate_failures)
        state.pending_action = {"kind": "toggle_auto_remediate", "enabled": nxt_val}
        state.status_message = f"Setting auto-remediate failures -> {'ON' if nxt_val else 'OFF'}..."
        actions.add("action")
        return (False, actions)
    return (False, actions)


def _draw_deployments_frame(stdscr: Any, frame: Sequence[RenderedLine], attrs: dict[str, int]) -> None:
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


def run_deployments_tui(
    *,
    ledger_factory: Callable[[], FactoryLedger] | None = None,
    fleet_snapshots_fn: Callable[[], Sequence[RemoteHostSnapshot]] | None = None,
    remote_snapshot_fn: Callable[[], dict[str, Any]] | None = None,
    action_fn: Callable[[dict[str, Any]], str] | None = None,
    source_fingerprint_fn: Callable[[], Any] | None = None,
    interval: float = 6.0,
    hq_machine: str = "",
) -> str:
    """Run the fast standalone Factory Deployments curses TUI; returns `'quit'` or `'reload'`."""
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

        state = DeploymentsTuiState(hq_machine=hq_machine)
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
                    pending = state.pending_action
                    state.pending_action = None

                if pending is not None:
                    try:
                        if action_fn is None:
                            raise RuntimeError("deployment action handler unavailable")
                        msg = action_fn(pending)
                        with state_lock:
                            state.status_message = msg or "Done"
                        force_refresh.set()
                        do_refresh = True
                    except Exception as exc:
                        with state_lock:
                            state.status_message = f"Action failed: {exc}"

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
                                hydrate_deployments_from_snapshot(state, payload, hq_machine=hq_machine)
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
                        releases: list[ReleaseRecord] = []
                        lanes: list[LaneRecord] = []
                        events: list[EventRecord] = []
                        log_tails: dict[str, str] = {}
                        if ledger_factory is not None:
                            ledger = ledger_factory()
                            releases = list(ledger.list_releases(active_only=False))
                            lanes = [ln for ln in ledger.list_lanes(active_only=False) if ln.status not in ("CLEANED", "CANCELLED")]
                            events = load_release_events(ledger, window_s=DEPLOYMENTS_EVENT_WINDOW_SECONDS, limit=DEPLOYMENTS_EVENT_LIMIT)
                            for rel in releases:
                                if rel.status not in RELEASE_SETTLED_STATUSES and rel.deploy_log_path:
                                    tail = read_deploy_log_tail(rel.deploy_log_path, max_lines=20, max_chars=2000)
                                    if tail:
                                        log_tails[rel.release_id] = tail
                        fleet_snaps: list[RemoteHostSnapshot] = []
                        if fleet_snapshots_fn is not None:
                            try:
                                fleet_snaps = list(fleet_snapshots_fn() or [])
                            except Exception:
                                fleet_snaps = []
                        fleet_hosts: list[dict[str, Any]] = []
                        for rsnap in fleet_snaps:
                            fleet_hosts.append(rsnap.summary_dict())
                            if not rsnap.ok:
                                continue
                            releases.extend(rsnap.releases)
                            lanes.extend(rsnap.lanes)
                            events.extend(ev for ev in rsnap.recent_events if str(ev.kind or "").startswith("release_"))
                        events.sort(key=lambda e: e.created_at)
                        events = events[-DEPLOYMENTS_EVENT_LIMIT:]
                        remediations = build_release_remediations(events, lanes)
                        elapsed_ms = int((time.monotonic() - t0) * 1000)
                        with state_lock:
                            state.releases = releases
                            state.lanes = lanes
                            state.recent_events = events
                            state.remediations = remediations
                            state.deploy_log_tails = log_tails
                            state.fleet_hosts = fleet_hosts
                            state.releases_config = load_releases_config()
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
                    frame = render_deployments_tui_frame(state, w, h)
                _draw_deployments_frame(stdscr, frame, attrs)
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
                    quit_flag, actions = handle_deployments_key(state, ch, page_size=max(1, h - 6))
                if quit_flag:
                    result_holder[0] = "quit"
                    break
                if "refresh" in actions:
                    force_refresh.set()
                    worker_wake.set()
                elif "action" in actions:
                    worker_wake.set()
        finally:
            stop_event.set()
            worker_wake.set()
            worker.join(timeout=2.0)

    curses.wrapper(_main)
    return result_holder[0]
