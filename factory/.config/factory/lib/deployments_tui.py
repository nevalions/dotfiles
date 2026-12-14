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

from .dashboard import summarize_event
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
    read_key,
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
    is_release_ci_only,
    is_release_settled,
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
    ("awaiting", "Awaiting"),
    ("all", "All"),
)
CONFIRM_TTL_S = 6.0
ROLLING_STATUSES = frozenset({"deploying", "verifying_rollout", "watching_autodeploy"})
CI_STATUSES = frozenset({"post_merge_ci", "ci_green"})
DEPLOYABLE_STATUSES = frozenset({"await_deploy_approval", "deploy_failed"})
STAGE_FAILED_STATUSES = frozenset({"deploy_failed", "rollout_failed"})
LOG_TAIL_LINES = 12
RECENT_EVENTS_LIMIT = 6
ENTER_KEYS = ("\n", "\r", "KEY_ENTER")
BACKSPACE_KEYS = ("KEY_BACKSPACE", "\x7f", "\b")
FORCE_TOGGLE_KEY = "\x06"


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
    filter_user_set: bool = False
    selected_index: int = 0
    selected_release_id: str = ""
    list_offset: int = 0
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
    fix_existing: dict[str, Any] | None = None

    confirm_action: tuple[str, str, float] | None = None
    pending_action: dict[str, Any] | None = None

    last_refreshed_at: datetime | None = None
    last_refresh_ms: int = 0
    refresh_in_flight: bool = False
    status_message: str = ""


@dataclass
class LocalDeploymentsSnapshot:
    """Ledger + fleet data gathered off the UI lock for one local refresh."""

    releases: list[ReleaseRecord] = field(default_factory=list)
    lanes: list[LaneRecord] = field(default_factory=list)
    events: list[EventRecord] = field(default_factory=list)
    remediations: dict[str, dict[str, Any]] = field(default_factory=dict)
    log_tails: dict[str, str] = field(default_factory=dict)
    fleet_hosts: list[dict[str, Any]] = field(default_factory=list)
    releases_config: ReleasesConfig = field(default_factory=ReleasesConfig)


def _release_urgency(rel: ReleaseRecord) -> int:
    st = (rel.status or "").strip()
    if st in RELEASE_FAILED_STATUSES:
        return 0
    if st == "await_deploy_approval":
        return 1
    if st in ROLLING_STATUSES:
        return 2
    if is_release_settled(rel):
        return 4
    if st in CI_STATUSES:
        return 3
    return 3


def _status_label(rel: ReleaseRecord) -> str:
    return "ci-only (no target)" if is_release_ci_only(rel) else (rel.status or "?")


def _release_style(status: str) -> str:
    st = (status or "").strip()
    if st in RELEASE_FAILED_STATUSES:
        return "error"
    if st == "await_deploy_approval":
        return "warn"
    if st == "ci_green":
        return "muted"
    if st in ROLLING_STATUSES or st in CI_STATUSES or st == "deployed":
        return "accent"
    return "muted"


def _release_label(rel: ReleaseRecord, n: int = 10) -> str:
    return rel.tag or (rel.commit_sha or "")[:n] or rel.release_id


def _one_line(text: Any) -> str:
    return str(text or "").replace("\r", " ").replace("\n", " ").strip()


def _divider(width: int) -> RenderedLine:
    return RenderedLine("─" * width, "divider")


def _segments_line(segs: Sequence[tuple[str, str]], style: str = "normal") -> RenderedLine:
    segs_t = tuple(segs)
    return RenderedLine("".join(t for t, _ in segs_t), style, segs_t)


def _release_remediation(state: DeploymentsTuiState, rel: ReleaseRecord) -> dict[str, Any] | None:
    raw_rid = split_machine_key(rel.release_id)[1] or rel.release_id
    return state.remediations.get(rel.release_id) or state.remediations.get(raw_rid)


def _matches_filter(rel: ReleaseRecord, view_filter: str) -> bool:
    if view_filter == "failed":
        return rel.status in RELEASE_FAILED_STATUSES
    if view_filter == "awaiting":
        return rel.status == "await_deploy_approval"
    if view_filter == "all":
        return True
    return not is_release_settled(rel)


def visible_releases(state: DeploymentsTuiState) -> list[ReleaseRecord]:
    rows = [r for r in state.releases if _matches_filter(r, state.view_filter)]
    rows.sort(key=lambda r: (_release_urgency(r), -(float(r.updated_at or r.created_at or 0.0))))
    return rows


def _resolve_selection(state: DeploymentsTuiState, rows: Sequence[ReleaseRecord]) -> ReleaseRecord | None:
    """Keep the selected release stable by id across refreshes and re-sorts."""
    if not rows:
        state.selected_index = 0
        return None
    if state.selected_release_id:
        for idx, rel in enumerate(rows):
            if rel.release_id == state.selected_release_id:
                state.selected_index = idx
                return rel
    state.selected_index = max(0, min(state.selected_index, len(rows) - 1))
    sel = rows[state.selected_index]
    state.selected_release_id = sel.release_id
    return sel


def _select_index(state: DeploymentsTuiState, rows: Sequence[ReleaseRecord], index: int) -> None:
    if not rows:
        return
    state.selected_index = max(0, min(len(rows) - 1, index))
    state.selected_release_id = rows[state.selected_index].release_id
    state.scroll = 0


def deployment_counts(state: DeploymentsTuiState) -> dict[str, int]:
    rels = state.releases
    active_fix_lanes = {
        str(rem.get("lane_id") or "").strip()
        for rem in state.remediations.values()
        if rem.get("lane_active") and str(rem.get("lane_id") or "").strip()
    }
    return {
        "total": len(rels),
        "in_flight": sum(1 for r in rels if not is_release_settled(r)),
        "failed": sum(1 for r in rels if r.status in RELEASE_FAILED_STATUSES),
        "awaiting": sum(1 for r in rels if r.status == "await_deploy_approval"),
        "rolling": sum(1 for r in rels if r.status in ROLLING_STATUSES),
        "ci": sum(1 for r in rels if r.status in CI_STATUSES and not is_release_settled(r)),
        "deployed": sum(1 for r in rels if r.status == "deployed"),
        "ci_only": sum(1 for r in rels if is_release_ci_only(r)),
        "remediating": len(active_fix_lanes),
    }


def _releases_config_from(cfg_raw: Mapping[str, Any]) -> ReleasesConfig:
    return ReleasesConfig(
        auto_deploy_dev=bool(cfg_raw.get("auto_deploy_dev", False)),
        auto_deploy_prod=bool(cfg_raw.get("auto_deploy_prod", False)),
        bypass_risk_gates=bool(cfg_raw.get("bypass_risk_gates", False)),
        auto_remediate_failures=bool(cfg_raw.get("auto_remediate_failures", False)),
    )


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

    dep_block = payload.get("deployments") if isinstance(payload.get("deployments"), Mapping) else {}
    cfg_raw = dep_block.get("config")
    if not isinstance(cfg_raw, Mapping):
        cfg_root = payload.get("config")
        cfg_raw = cfg_root.get("releases") if isinstance(cfg_root, Mapping) else None
    if isinstance(cfg_raw, Mapping):
        state.releases_config = _releases_config_from(cfg_raw)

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
        except Exception:
            continue
        releases.append(rel)
        if isinstance(raw_rel.get("remediation"), dict):
            remediations[rel.release_id] = dict(raw_rel["remediation"])
        tail = raw_rel.get("deploy_log_tail")
        if isinstance(tail, str) and tail.strip():
            log_tails[rel.release_id] = tail
    state.releases = releases
    state.deploy_log_tails = log_tails

    raw_evs: list[Any] = []
    if isinstance(dep_block.get("recent_events"), list):
        raw_evs.extend(dep_block["recent_events"])
    if isinstance(payload.get("events"), list):
        raw_evs.extend(payload["events"])
    events: list[EventRecord] = []
    seen_ev: set[tuple[str, float, str]] = set()
    for raw_ev in raw_evs:
        if not isinstance(raw_ev, dict):
            continue
        try:
            ev = _event_from_dict(raw_ev, machine="")
        except Exception:
            continue
        sig = (ev.kind, round(float(ev.created_at or 0.0), 3), str(ev.lane_id or ""))
        if sig in seen_ev:
            continue
        seen_ev.add(sig)
        events.append(ev)
    events.sort(key=lambda e: e.created_at)
    state.recent_events = events[-DEPLOYMENTS_EVENT_LIMIT:]

    for k, v in build_release_remediations(events, lanes).items():
        remediations.setdefault(k, v)
    state.remediations = remediations


def load_local_deployments_snapshot(
    *,
    ledger_factory: Callable[[], FactoryLedger] | None,
    fleet_snapshots_fn: Callable[[], Sequence[RemoteHostSnapshot]] | None,
) -> LocalDeploymentsSnapshot:
    snap = LocalDeploymentsSnapshot()
    if ledger_factory is not None:
        ledger = ledger_factory()
        snap.releases = list(ledger.list_releases(active_only=False))
        snap.lanes = [ln for ln in ledger.list_lanes(active_only=False) if ln.status not in ("CLEANED", "CANCELLED")]
        snap.events = load_release_events(ledger, window_s=DEPLOYMENTS_EVENT_WINDOW_SECONDS, limit=DEPLOYMENTS_EVENT_LIMIT)
        for rel in snap.releases:
            if not is_release_settled(rel) and rel.deploy_log_path:
                tail = read_deploy_log_tail(rel.deploy_log_path, max_lines=20, max_chars=2000)
                if tail:
                    snap.log_tails[rel.release_id] = tail
    fleet_snaps: list[RemoteHostSnapshot] = []
    if fleet_snapshots_fn is not None:
        try:
            fleet_snaps = list(fleet_snapshots_fn() or [])
        except Exception:
            fleet_snaps = []
    for rsnap in fleet_snaps:
        snap.fleet_hosts.append(rsnap.summary_dict())
        if not rsnap.ok:
            continue
        snap.releases.extend(rsnap.releases)
        snap.lanes.extend(rsnap.lanes)
        snap.events.extend(ev for ev in rsnap.recent_events if str(ev.kind or "").startswith("release_"))
    snap.events.sort(key=lambda e: e.created_at)
    snap.events = snap.events[-DEPLOYMENTS_EVENT_LIMIT:]
    snap.remediations = build_release_remediations(snap.events, snap.lanes)
    try:
        snap.releases_config = load_releases_config()
    except Exception:
        snap.releases_config = ReleasesConfig()
    return snap


def apply_local_deployments_snapshot(state: DeploymentsTuiState, snap: LocalDeploymentsSnapshot, *, elapsed_ms: int = 0) -> None:
    state.releases = snap.releases
    state.lanes = snap.lanes
    state.recent_events = snap.events
    state.remediations = snap.remediations
    state.deploy_log_tails = snap.log_tails
    state.fleet_hosts = snap.fleet_hosts
    state.releases_config = snap.releases_config
    state.last_refreshed_at = datetime.now()
    state.last_refresh_ms = elapsed_ms
    state.refresh_in_flight = False


def _log_tail_for(state: DeploymentsTuiState, rel: ReleaseRecord) -> str:
    """Return the cached deploy log tail, lazily reading a local settled release's log at most once per refresh."""
    if rel.release_id in state.deploy_log_tails:
        return state.deploy_log_tails[rel.release_id]
    tail = ""
    if rel.deploy_log_path and not rel.machine:
        try:
            tail = read_deploy_log_tail(rel.deploy_log_path, max_lines=20, max_chars=2000) or ""
        except Exception:
            tail = ""
    state.deploy_log_tails[rel.release_id] = tail
    return tail


def _open_fix_composer(state: DeploymentsTuiState, rel: ReleaseRecord) -> None:
    rem = _release_remediation(state, rel)
    state.fix_open = True
    state.fix_release_id = rel.release_id
    state.fix_machine = rel.machine or ""
    state.fix_repo_name = rel.repo_name
    state.fix_tag_label = _release_label(rel)
    state.fix_status = rel.status
    state.fix_error = (rel.error_summary or rel.rollout_detail or "").strip()
    state.fix_target_idx = 0
    state.fix_note = ""
    state.fix_force = False
    state.fix_existing = dict(rem) if rem and rem.get("lane_active") else None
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
        _divider(w),
        RenderedLine(clamp_text(" Creates a new P1 bead and spawns an autonomous factory lane for a persistent Git-backed fix.", w), "detail"),
    ]
    if state.fix_error:
        for wl in wrap_lines(f"Failure: {state.fix_error}", max(10, w - 2))[:4]:
            lines.append(RenderedLine(clamp_text(f"  {wl}", w), "warn"))
    lines.append(_divider(w))
    lines.append(RenderedLine(clamp_text(" Target repository (Tab or Up/Down to switch):", w), "header"))
    for idx, (mode_key, desc) in enumerate(FIX_TARGET_MODES):
        is_sel = idx == state.fix_target_idx
        lines.append(RenderedLine(clamp_text(f"{' ▸ ' if is_sel else '   '}[{mode_key}] {desc}", w), "selected" if is_sel else "normal"))
    if state.fix_existing:
        ex = state.fix_existing
        lines.append(
            RenderedLine(
                clamp_text(f" Active fix lane exists: bead={ex.get('issue_id') or '-'} lane={ex.get('lane_id') or '-'} ({ex.get('lane_stage') or '?'})", w),
                "warn",
            )
        )
        force_txt = "ON — Enter spawns a fresh duplicate bead/lane" if state.fix_force else "off — Enter reuses the active lane (Ctrl+F to force a fresh one)"
        lines.append(RenderedLine(clamp_text(f" Force: {force_txt}", w), "error" if state.fix_force else "muted"))
    elif state.fix_force:
        lines.append(RenderedLine(clamp_text(" Force: ON — bypasses the in-progress remediation lock (Ctrl+F to turn off)", w), "error"))
    lines.append(_divider(w))
    lines.append(RenderedLine(clamp_text(f" Optional hint: {state.fix_note}_", w), "accent"))
    lines.extend(RenderedLine("", "normal") for _ in range(h - len(lines)))
    return lines[:h]


def _render_top_line(state: DeploymentsTuiState, counts: Mapping[str, int], w: int, tz: tzinfo | None) -> RenderedLine:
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
    style = "error" if counts["failed"] > 0 else ("tab_active" if counts["awaiting"] > 0 else "header")
    return RenderedLine(clamp_text(left_hdr + (" " * gap) + right_hdr, w), style)


def _render_footer(state: DeploymentsTuiState, w: int) -> RenderedLine:
    if state.fix_open:
        txt = "Tab/Up/Down:target  Type:hint  Ctrl+F:force  Enter:create bead & spawn fix lane  Esc:cancel"
        return RenderedLine(clamp_text(f"{state.status_message} | {txt}" if state.status_message else txt, w), "accent")
    if state.status_message:
        return RenderedLine(clamp_text(state.status_message, w), "accent")
    if w >= 100:
        return RenderedLine(clamp_text("f/Ent:spawn fix  d:deploy  c:recheck  s:skip  A:auto-fix  ←/→ 1-4:filter  t:tick  j/k  PgUp/PgDn  r:ref  q:quit", w), "muted")
    return RenderedLine(clamp_text("f:fix d:dep c:rechk s:skip A:auto ←/→:filt r:ref q:quit", w), "muted")


def _toggle_seg(label: str, on: bool, on_style: str = "accent") -> tuple[str, str]:
    return (f"{label}:{'ON' if on else 'off'}", on_style if on else "muted")


def _render_status_section(state: DeploymentsTuiState, counts: Mapping[str, int], w: int) -> list[RenderedLine]:
    cfg = state.releases_config
    wide = w >= 100
    segs: list[tuple[str, str]] = [
        (" ", "normal"),
        (f"Live {counts['in_flight']}" if not wide else f"In-Flight {counts['in_flight']}", "accent" if counts["in_flight"] else "muted"),
        (f"  ▲{counts['failed']}" if not wide else f"  ▲Fail {counts['failed']}", "error" if counts["failed"] else "muted"),
        (f"  ◌{counts['awaiting']}" if not wide else f"  ◌Await {counts['awaiting']}", "warn" if counts["awaiting"] else "muted"),
        (f"  ●{counts['rolling']}" if not wide else f"  ●Rollout {counts['rolling']}", "accent" if counts["rolling"] else "muted"),
        (f"  ⚙{counts['remediating']}" if not wide else f"  ⚙Fix {counts['remediating']}", "accent" if counts["remediating"] else "muted"),
        (f"  ✓{counts['deployed']}" if not wide else f"  ✓Done {counts['deployed']}", "muted"),
    ]
    policy: list[tuple[str, str]] = [
        (" Policy ", "header"),
        _toggle_seg("AutoFix", cfg.auto_remediate_failures),
        (" ", "normal"),
        _toggle_seg("Dev", cfg.auto_deploy_dev),
        (" ", "normal"),
        _toggle_seg("Prod", cfg.auto_deploy_prod, "warn"),
    ]
    if cfg.bypass_risk_gates:
        policy.append((" RiskGates:BYPASS", "error"))
    if state.fleet_hosts:
        policy.append(("  Fleet ", "header"))
        for idx, host in enumerate(state.fleet_hosts):
            if idx:
                policy.append((" · ", "muted"))
            m = str(host.get("machine") or "?")
            ok = bool(host.get("ok"))
            policy.append((m if ok else f"{m}(off)", "accent" if ok else "warn"))

    lines = [_segments_line([*segs, ("  |", "divider"), *policy])] if wide else [_segments_line(segs), _segments_line(policy)]
    filter_counts = {"in_flight": counts["in_flight"], "failed": counts["failed"], "awaiting": counts["awaiting"], "all": counts["total"]}
    short = {"in_flight": "Live", "failed": "Fail", "awaiting": "Await", "all": "All"}
    filter_segs: list[tuple[str, str]] = [(" ◀ " if w < 80 else " VIEW ◀ ", "header")]
    for idx, (fkey, flbl) in enumerate(VIEW_FILTERS, start=1):
        label = flbl if w >= 80 else short[fkey]
        active = state.view_filter == fkey
        txt = f"{idx} {label} {filter_counts[fkey]}"
        filter_segs.append((f"[{txt}]" if active else f" {txt} ", "tab_active" if active else "muted"))
    filter_segs.append((" ▶", "header"))
    return [*lines, _segments_line(filter_segs), _divider(w)]


def _empty_message(view_filter: str, counts: Mapping[str, int]) -> list[tuple[str, str]]:
    head = {
        "failed": "  ✓ No failed deployments.",
        "awaiting": "  ✓ Nothing awaiting deploy approval.",
        "in_flight": "  ✓ Nothing in flight.",
    }.get(view_filter, "  No tracked releases yet — merged lanes with deploy targets appear here.")
    out = [(head, "muted")]
    if view_filter != "all" and counts.get("total"):
        extra = f", {counts['ci_only']} CI-only" if counts.get("ci_only") else ""
        out.append((f"  ←/→ views · 4 history ({counts['total']}{extra}) · t poll", "muted"))
    return out


def _release_row(state: DeploymentsTuiState, rel: ReleaseRecord, is_sel: bool, w: int, now: float) -> RenderedLine:
    tag_label = (rel.tag or (rel.commit_sha or "")[:8] or "?")[:14]
    st = rel.current_stage
    stage_s = f"{rel.current_stage_idx + 1}/{len(rel.stages)}:{st.get('name', '?')}" if (st and rel.stages) else "-"
    rem = _release_remediation(state, rel)
    fix_tag = ""
    if rem:
        fix_tag = f" [⚙FIX:{rem.get('issue_id') or rem.get('lane_id') or 'active'}]" if rem.get("lane_active") else f" [fix:{rem.get('issue_id') or 'done'}]"
    age_s = _fmt_age(now - float(rel.updated_at or rel.created_at or now))
    detail = _one_line(rel.error_summary or rel.rollout_detail)
    mach_tag = f"@{rel.machine} " if rel.machine else ""
    status_s = _status_label(rel)
    if w < 90:
        row_txt = f" {'▸' if is_sel else ' '} {mach_tag}{rel.repo_name[:16]:<16} {tag_label[:10]:<10} {status_s[:19]:<19}{fix_tag}"
    else:
        row_txt = f" {'▸' if is_sel else ' '} {mach_tag}{rel.repo_name[:18]:<18} {tag_label:<12} {status_s[:20]:<20} {stage_s[:16]:<16}{fix_tag} {detail}"
    if age_s and len(row_txt) + len(age_s) + 2 <= w:
        row_txt = f"{row_txt}{' ' * (w - len(row_txt) - len(age_s) - 1)}{age_s}"
    return RenderedLine(clamp_text(row_txt, w), "selected" if is_sel else _release_style(rel.status))


def _render_release_list(state: DeploymentsTuiState, rows: Sequence[ReleaseRecord], body_h: int, w: int, now: float) -> list[RenderedLine]:
    max_rows = min(len(rows), max(4, body_h // 3))
    max_start = max(0, len(rows) - max_rows)
    start_idx = max(0, min(state.list_offset, max_start))
    if state.selected_index < start_idx:
        start_idx = state.selected_index
    elif state.selected_index >= start_idx + max_rows:
        start_idx = state.selected_index - max_rows + 1
    state.list_offset = max(0, min(start_idx, max_start))
    start_idx = state.list_offset
    out = [_release_row(state, rel, start_idx + off == state.selected_index, w, now) for off, rel in enumerate(rows[start_idx : start_idx + max_rows])]
    hidden = len(rows) - max_rows
    if hidden > 0:
        below = hidden - start_idx
        bits = [b for b in (f"{start_idx} above" if start_idx else "", f"{below} below" if below else "") if b]
        out.append(RenderedLine(clamp_text(f"   … {' · '.join(bits)} (j/k to move)", w), "muted"))
    return out


def _render_stages(sel: ReleaseRecord, w: int) -> list[RenderedLine]:
    if not sel.stages:
        return []
    lines = [RenderedLine(clamp_text(" STAGES:", w), "header")]
    for sidx, st in enumerate(sel.stages):
        done = sidx < sel.current_stage_idx or sel.status == "deployed"
        cur = sidx == sel.current_stage_idx and sel.status not in RELEASE_SETTLED_STATUSES
        failed_here = cur and sel.status in STAGE_FAILED_STATUSES
        mark = "✓" if done else ("✗" if failed_here else ("●" if cur else "·"))
        st_style = "error" if failed_here else ("accent" if (done or cur) else "muted")
        imgs = ", ".join(str(im) for im in (st.get("images") or []))
        hold_tag = " [HOLD]" if st.get("hold") else (" [auto]" if st.get("auto_deploy") else "")
        st_line = (
            f"  {mark} {sidx + 1}. {st.get('name', '?')}  cluster={st.get('cluster', '?')}  ns={st.get('namespace', '?')}  "
            f"overlay={st.get('overlay', '?')}  images={imgs}{hold_tag}"
        )
        lines.append(RenderedLine(clamp_text(st_line, w), st_style))
    return lines


def _render_remediation(state: DeploymentsTuiState, sel: ReleaseRecord, w: int) -> list[RenderedLine]:
    rem = _release_remediation(state, sel)
    if rem:
        rem_state = "ACTIVE" if rem.get("lane_active") else str(rem.get("lane_status") or "recorded").upper()
        rem_line = (
            f" REMEDIATION ({rem_state}): bead={rem.get('issue_id') or '-'}  lane={rem.get('lane_id') or '-'}  "
            f"stage={rem.get('lane_stage') or '-'}  repo={rem.get('target_repo_name') or rem.get('target_repo') or '-'}  "
            f"mode={'auto' if rem.get('auto') else 'manual'}  attempts={rem.get('attempts', 1)}"
        )
        return [RenderedLine(clamp_text(rem_line, w), "accent" if rem.get("lane_active") else "header")]
    if sel.status in RELEASE_FAILED_STATUSES:
        return [RenderedLine(clamp_text("  Tip: press f (or Enter) to create a new bead and spawn an autonomous persistent-fix factory lane.", w), "warn")]
    return []


def _render_inspector(state: DeploymentsTuiState, sel: ReleaseRecord, w: int) -> list[RenderedLine]:
    mach_bit = f"machine={sel.machine}" if sel.machine else "local"
    lines = [
        _divider(w),
        RenderedLine(
            clamp_text(f" SELECTED: {sel.release_id} · {sel.repo_name} {_release_label(sel)} · {sel.status} · ci={sel.ci_state} · {mach_bit}", w),
            _release_style(sel.status),
        ),
        RenderedLine(
            clamp_text(f"  Branch: {sel.base_branch} @ {(sel.commit_sha or '')[:12]}   Mode: {sel.deploy_mode}   Issue: {sel.issue_id or '-'}", w),
            "detail",
        ),
    ]
    pr_bits = [b for b in (f"PR: {sel.pr_url}" if sel.pr_url else "", f"Kube PR: {sel.kube_pr_url}" if sel.kube_pr_url else "") if b]
    if pr_bits:
        lines.append(RenderedLine(clamp_text(f"  {'  |  '.join(pr_bits)}", w), "detail"))
    if sel.risk_flags:
        lines.append(RenderedLine(clamp_text(f"  Risk flags: {', '.join(sel.risk_flags)}", w), "warn"))
    if sel.failed_checks:
        lines.append(RenderedLine(clamp_text(f"  Failed CI: {', '.join(sel.failed_checks)}", w), "error"))
    if sel.error_summary:
        lines.extend(RenderedLine(clamp_text(f"  {wl}", w), "error") for wl in wrap_lines(f"Error: {sel.error_summary}", max(10, w - 2)))
    if sel.rollout_detail and sel.rollout_detail != sel.error_summary:
        lines.extend(RenderedLine(clamp_text(f"  {wl}", w), "detail") for wl in wrap_lines(f"Detail: {sel.rollout_detail}", max(10, w - 2)))
    if sel.rollback_cmd:
        lines.append(RenderedLine(clamp_text(f"  Rollback: {sel.rollback_cmd}", w), "warn"))
    lines.extend(_render_stages(sel, w))
    lines.extend(_render_remediation(state, sel, w))
    log_tail = _log_tail_for(state, sel)
    if log_tail:
        lines.append(RenderedLine(clamp_text(" DEPLOY LOG TAIL:", w), "header"))
        lines.extend(RenderedLine(clamp_text(f"  {raw_ln}", w), "muted") for raw_ln in log_tail.splitlines()[-LOG_TAIL_LINES:])
    return lines


def _render_events(state: DeploymentsTuiState, w: int, now: float) -> list[RenderedLine]:
    rel_events: list[EventRecord] = []
    seen_txt: set[str] = set()
    for ev in reversed(state.recent_events):
        if not str(ev.kind or "").startswith("release_"):
            continue
        sig = str(summarize_event(ev)[0] or ev.kind)
        if sig in seen_txt:
            continue
        seen_txt.add(sig)
        rel_events.append(ev)
        if len(rel_events) >= RECENT_EVENTS_LIMIT:
            break
    if not rel_events:
        return []
    lines = [_divider(w), RenderedLine(clamp_text(f" RECENT DEPLOYMENT EVENTS ({len(rel_events)})", w), "header")]
    for ev in rel_events:
        age_s = _fmt_age(now - float(ev.created_at or now))
        ev_style = "error" if "failed" in ev.kind else ("accent" if "remediation" in ev.kind or "recovered" in ev.kind else "muted")
        text, style = summarize_event(ev)
        text = str(text or ev.kind).removeprefix("release ").strip()
        if style not in ("error", "accent", "warn", "muted"):
            style = ev_style
        lines.append(RenderedLine(clamp_text(f"  {age_s:>5}  {text}", w), "error" if "failed" in ev.kind else style))
    return lines


def _auto_view(state: DeploymentsTuiState) -> None:
    """Until the operator picks a view, show In-Flight when anything is live, otherwise the release history."""
    if state.filter_user_set:
        return
    want = "in_flight" if any(not is_release_settled(r) for r in state.releases) or not state.releases else "all"
    if want != state.view_filter:
        state.view_filter = want
        state.selected_index = 0
        state.selected_release_id = ""
        state.list_offset = 0
        state.scroll = 0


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
    _auto_view(state)
    rows = visible_releases(state)
    sel = _resolve_selection(state, rows)
    counts = deployment_counts(state)
    top_line = _render_top_line(state, counts, w, tz)
    footer_line = _render_footer(state, w)
    body_h = max(1, h - 2)

    if state.fix_open:
        return [top_line, *_render_fix_composer(state, w, body_h), footer_line][:h]

    lines = _render_status_section(state, counts, w)
    if sel is None:
        lines.extend(RenderedLine(clamp_text(txt, w), style) for txt, style in _empty_message(state.view_filter, counts))
    else:
        lines.extend(_render_release_list(state, rows, body_h, w, now))
        lines.extend(_render_inspector(state, sel, w))
    lines.extend(_render_events(state, w, now))

    state.scroll = max(0, min(state.scroll, max(0, len(lines) - body_h)))
    visible_body = lines[state.scroll : state.scroll + body_h]
    visible_body.extend(RenderedLine("", "normal") for _ in range(body_h - len(visible_body)))
    return [top_line, *visible_body, footer_line][:h]


def _handle_fix_key(state: DeploymentsTuiState, k: str) -> set[str]:
    actions: set[str] = set()
    if k == "\x1b":
        state.fix_open = False
        state.status_message = "Cancelled fix spawn"
    elif k in ("\t", "KEY_DOWN", "KEY_RIGHT"):
        state.fix_target_idx = (state.fix_target_idx + 1) % len(FIX_TARGET_MODES)
    elif k in ("KEY_BTAB", "KEY_UP", "KEY_LEFT"):
        state.fix_target_idx = (state.fix_target_idx - 1) % len(FIX_TARGET_MODES)
    elif k == FORCE_TOGGLE_KEY:
        state.fix_force = not state.fix_force
    elif k in ENTER_KEYS:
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
    elif k in BACKSPACE_KEYS:
        state.fix_note = state.fix_note[:-1]
    elif len(k) == 1 and k.isprintable():
        state.fix_note += k
    return actions


def _confirm(state: DeploymentsTuiState, kind: str, target: str, key_label: str, *, what: str = "") -> bool:
    now = time.time()
    if state.confirm_action is not None:
        ck, ctarget, cts = state.confirm_action
        if ck == kind and ctarget == target and (now - cts) <= CONFIRM_TTL_S:
            state.confirm_action = None
            return True
    state.confirm_action = (kind, target, now)
    state.status_message = f"Press {key_label} again within {int(CONFIRM_TTL_S)}s to confirm {what or kind} on {target}"
    return False


def _set_filter(state: DeploymentsTuiState, idx: int) -> None:
    fkey, flbl = VIEW_FILTERS[idx % len(VIEW_FILTERS)]
    state.view_filter = fkey
    state.filter_user_set = True
    state.selected_index = 0
    state.selected_release_id = ""
    state.list_offset = 0
    state.scroll = 0
    state.status_message = f"Filter: {flbl}"


def _release_action(kind: str, rel: ReleaseRecord) -> dict[str, Any]:
    return {"kind": kind, "release_id": rel.release_id, "machine": rel.machine or ""}


def handle_deployments_key(
    state: DeploymentsTuiState,
    ch: int | str,
    *,
    page_size: int = 10,
) -> tuple[bool, set[str]]:
    """Process one keystroke; returns `(should_quit, triggered_actions)`."""
    k = _normalize_key(ch)
    if not k or k == "KEY_RESIZE":
        return (False, set())
    if state.fix_open:
        return (False, _handle_fix_key(state, k))

    actions: set[str] = set()
    state.status_message = ""
    if k in ("q", "Q"):
        return (True, actions)
    if k == "\x1b":
        state.confirm_action = None
        return (False, actions)

    _auto_view(state)
    rows = visible_releases(state)
    sel = _resolve_selection(state, rows)
    step = max(1, int(page_size))

    if k == "r":
        state.status_message = "Refreshing deployments..."
        actions.add("refresh")
    elif k in ("j", "KEY_DOWN"):
        if rows:
            _select_index(state, rows, state.selected_index + 1)
        else:
            state.scroll += 1
    elif k in ("k", "KEY_UP"):
        if rows:
            _select_index(state, rows, state.selected_index - 1)
        else:
            state.scroll = max(0, state.scroll - 1)
    elif k == "J":
        state.scroll += 1
    elif k == "K":
        state.scroll = max(0, state.scroll - 1)
    elif k in ("g", "KEY_HOME"):
        if rows:
            _select_index(state, rows, 0)
        else:
            state.scroll = 0
    elif k in ("G", "KEY_END"):
        if rows:
            _select_index(state, rows, len(rows) - 1)
        else:
            state.scroll = 10**9
    elif k in ("KEY_NPAGE", "\x04"):
        state.scroll += step
    elif k in ("KEY_PPAGE", "\x15"):
        state.scroll = max(0, state.scroll - step)
    elif k in ("1", "2", "3", "4"):
        _set_filter(state, int(k) - 1)
    elif k in ("v", "KEY_RIGHT", "l", "\t", "KEY_LEFT", "h", "KEY_BTAB"):
        cur_idx = next((i for i, (fk, _) in enumerate(VIEW_FILTERS) if fk == state.view_filter), 0)
        _set_filter(state, cur_idx + (-1 if k in ("KEY_LEFT", "h", "KEY_BTAB") else 1))
    elif k == "t":
        state.pending_action = {"kind": "tick"}
        state.status_message = "Running release poll tick..."
        actions.add("action")
    elif k == "A":
        nxt_val = not bool(state.releases_config.auto_remediate_failures)
        if not nxt_val or _confirm(state, "auto-fix", "all failed releases", "A", what="enable auto-remediation"):
            state.pending_action = {"kind": "toggle_auto_remediate", "enabled": nxt_val}
            state.status_message = f"Setting auto-remediate failures -> {'ON' if nxt_val else 'OFF'}..."
            actions.add("action")
    elif sel is None:
        if k in ("f", "d", "s", "c", *ENTER_KEYS):
            state.status_message = "No release selected"
    elif k in ("f", *ENTER_KEYS):
        _open_fix_composer(state, sel)
    elif k == "d":
        if sel.status not in DEPLOYABLE_STATUSES:
            state.status_message = f"Cannot deploy release in status '{sel.status}'"
        elif _confirm(state, "deploy", sel.release_id, "d"):
            state.pending_action = _release_action("deploy", sel)
            state.status_message = f"Deploying {sel.repo_name} ({sel.release_id})..."
            actions.add("action")
    elif k == "s":
        if is_release_settled(sel):
            state.status_message = f"Release is already {_status_label(sel)}"
        elif _confirm(state, "skip", sel.release_id, "s"):
            state.pending_action = _release_action("skip", sel)
            state.status_message = f"Skipping {sel.repo_name} ({sel.release_id})..."
            actions.add("action")
    elif k == "c":
        state.pending_action = _release_action("recheck", sel)
        state.status_message = f"Rechecking {sel.repo_name} ({sel.release_id})..."
        actions.add("action")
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

        state = DeploymentsTuiState(hq_machine=hq_machine)
        state_lock = threading.Lock()
        stop_event = threading.Event()
        worker_wake = threading.Event()
        force_refresh = threading.Event()
        force_refresh.set()

        def _run_action(pending: dict[str, Any]) -> bool:
            try:
                if action_fn is None:
                    raise RuntimeError("deployment action handler unavailable")
                msg = action_fn(pending)
            except Exception as exc:
                with state_lock:
                    state.status_message = f"Action failed: {exc}"
                return False
            with state_lock:
                state.status_message = msg or "Done"
            return True

        def _refresh() -> None:
            t0 = time.monotonic()
            with state_lock:
                state.refresh_in_flight = True
            try:
                if remote_snapshot_fn is not None:
                    payload = remote_snapshot_fn()
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    with state_lock:
                        hydrate_deployments_from_snapshot(state, payload, hq_machine=hq_machine)
                        state.last_refreshed_at = datetime.now()
                        state.last_refresh_ms = elapsed_ms
                        state.refresh_in_flight = False
                    return
                snap = load_local_deployments_snapshot(ledger_factory=ledger_factory, fleet_snapshots_fn=fleet_snapshots_fn)
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                with state_lock:
                    apply_local_deployments_snapshot(state, snap, elapsed_ms=elapsed_ms)
            except Exception as exc:
                prefix = "HQ sync error" if remote_snapshot_fn is not None else "Refresh error"
                with state_lock:
                    state.refresh_in_flight = False
                    state.status_message = f"{prefix}: {exc}"

        def _worker() -> None:
            last_refresh = 0.0
            while not stop_event.is_set():
                with state_lock:
                    pending, state.pending_action = state.pending_action, None
                if pending is not None and _run_action(pending):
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
                    frame = render_deployments_tui_frame(state, w, h)
                _draw_deployments_frame(stdscr, frame, attrs)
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
                    quit_flag, actions = handle_deployments_key(state, ch, page_size=max(1, h - 6))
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
