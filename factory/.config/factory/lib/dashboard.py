"""Pure renderer for the factory-hq Dashboard tab: attention queue, KPI tiles, pipeline, backlog, releases, activity."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import tzinfo
import re
import textwrap
import time
from typing import Any, Mapping, Sequence

from .beads import BeadIssue, _invert_timestamp, canonical_repo_name, format_epoch_timestamp, format_iso_timestamp, order_bd_error_lines
from .graphs import _fmt_cost, _fmt_dur, _fmt_tokens, _sparkline
from .ledger import AlertRecord, EventRecord, LaneRecord, ProactiveProposalRecord, ReleaseRecord
from .progress import ProgressSnapshot
from .stats import format_lane_sidebar_badge, is_cleanup_hold
from .tui_kit import DashLine, Segment, clamp_segments, kpi_tiles, line_text, merge_columns, pad_segments, section_title

__all__ = [
    "AttentionItem",
    "DashboardFrame",
    "LANE_FILTER_MODES",
    "LANE_SORT_MODES",
    "LaneStatusMeta",
    "attention_key",
    "clamp_segments",
    "collect_attention",
    "describe_lane_status",
    "filter_and_sort_lanes",
    "is_spinner_or_status_line",
    "line_text",
    "pad_segments",
    "render_dashboard",
    "summarize_blocked_pane_output",
    "summarize_event",
    "summarize_lane_statuses",
]

PIPELINE_STAGES: tuple[str, ...] = ("plan", "implement", "review", "deliver", "closeout")
STAGE_SHORT: dict[str, str] = {
    "plan": "plan",
    "implement": "impl",
    "review": "rev",
    "deliver": "deliv",
    "closeout": "close",
    "done": "done",
}
TERMINAL_LANE_STATUSES: frozenset[str] = frozenset({"DONE", "CLEANED", "CANCELLED"})
RELEASE_FAILED: frozenset[str] = frozenset({"ci_failed", "deploy_failed", "rollout_failed"})
RELEASE_SETTLED: frozenset[str] = frozenset({"ci_green", "deployed", "skipped"})
TWO_COLUMN_MIN_WIDTH = 120
MAX_ATTENTION_ROWS = 6
_PANE_GLYPHS: dict[str, str] = {"working": "●", "idle": "○", "blocked": "!", "done": "✓"}
LANE_SORT_MODES: tuple[str, ...] = ("urgency", "updated", "created", "stage", "elapsed", "lane")
LANE_FILTER_MODES: tuple[str, ...] = ("all", "active", "attention", "running", "done")


@dataclass(frozen=True)
class LaneStatusMeta:
    """Human-readable status metadata for a factory lane."""

    code: str
    label: str
    short: str
    icon: str
    tone: str
    tui_style: str
    urgency: int
    bucket: str


def describe_lane_status(
    lane: LaneRecord,
    *,
    progress: ProgressSnapshot | None = None,
    agent_statuses: Mapping[str, str] | None = None,
    panes: Sequence[tuple[str, str]] | None = None,
    now: float | None = None,
) -> LaneStatusMeta:
    """Map raw lane status, live pane states, and progress into an intuitive status."""
    ref_now = time.time() if now is None else now
    raw = str(lane.status or "").strip().upper()
    pane_list = list(panes) if panes is not None else (lane_pane_statuses(lane, agent_statuses) if agent_statuses is not None else [])
    pane_states = [st for _role, st in pane_list]

    if raw == "AWAIT_INTAKE":
        return LaneStatusMeta("needs_intake", "Needs intake", "intake", "▲", "alert", "error", 0, "attention")
    if raw == "NEEDS_USER" and str(lane.failure_category or "").strip().lower() == "permission_blocked":
        return LaneStatusMeta("permission", "Needs perm", "perm", "🔑", "perm", "warn", 0, "attention")
    if raw == "NEEDS_USER":
        return LaneStatusMeta("needs_user", "Needs you", "user", "▲", "alert", "error", 0, "attention")
    if raw in ("RUN", "RUNNING") and "blocked" in pane_states:
        return LaneStatusMeta("pane_blocked", "Pane blocked", "blocked", "▲", "alert", "error", 0, "attention")
    if raw == "BLOCKED_LANE" or "BLOCK" in raw or "FAIL" in raw:
        return LaneStatusMeta("blocked", "Blocked", "blocked", "▲", "alert", "error", 0, "attention")
    if raw == "DONE" and is_cleanup_hold(lane):
        return LaneStatusMeta("cleanup_hold", "Cleanup hold", "hold", "▲", "alert", "error", 0, "attention")
    if raw == "DONE" and str(lane.blocker_summary or "").strip().startswith("deploy_failed:"):
        return LaneStatusMeta("deploy_failed", "Deploy fail", "depfail", "▲", "alert", "error", 0, "attention")
    if raw == "DONE" and str(lane.blocker_summary or "").strip().startswith("awaiting_deploy:"):
        return LaneStatusMeta("deploying", "Deploying", "deploy", "●", "working", "header", 2, "waiting")
    if raw in ("RUN", "RUNNING") and progress is not None and progress.is_failed:
        return LaneStatusMeta("failed", "Failed", "failed", "▲", "alert", "error", 0, "attention")
    if raw == "NEEDS_CEO":
        return LaneStatusMeta("needs_ceo", "Needs CEO", "ceo", "▲", "warn", "warn", 1, "waiting")
    if raw == "HELD":
        return LaneStatusMeta("held", "Held", "held", "⏸", "info", "muted", 2, "waiting")
    if raw == "WAIT_WIKI_LOCK":
        return LaneStatusMeta("wiki_wait", "Wiki wait", "wiki", "⏱", "warn", "warn", 1, "waiting")
    if raw in ("RUN", "RUNNING") and progress is not None and progress.is_stalled(now=ref_now):
        return LaneStatusMeta("stalled", "Stalled", "stalled", "⏱", "warn", "warn", 1, "waiting")
    if raw == "DONE":
        return LaneStatusMeta("ready", "Ready", "ready", "✓", "ok", "accent", 3, "done")
    if raw == "CLEANED":
        return LaneStatusMeta("cleaned", "Cleaned", "cleaned", "·", "idle", "muted", 4, "done")
    if raw == "CANCELLED":
        return LaneStatusMeta("cancelled", "Cancelled", "cancel", "×", "idle", "muted", 4, "done")
    if raw in ("RUN", "RUNNING"):
        if "working" in pane_states:
            return LaneStatusMeta("working", "Working", "working", "●", "working", "header", 2, "running")
        if pane_states:
            return LaneStatusMeta("idle", "Idle", "idle", "○", "info", "normal", 2, "running")
        return LaneStatusMeta("running", "Running", "running", "●", "working", "header", 2, "running")
    if is_lane_active(lane):
        return LaneStatusMeta("running", raw.title() or "Running", "running", "●", "info", "normal", 2, "running")
    return LaneStatusMeta("done", raw.title() or "Done", "done", "·", "idle", "muted", 4, "done")


def summarize_lane_statuses(
    lanes: Sequence[LaneRecord],
    *,
    progress: Mapping[str, ProgressSnapshot] | None = None,
    agent_statuses: Mapping[str, str] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Summarize intuitive lane status counts and active stage occupancy."""
    ref_now = time.time() if now is None else now
    prog_map = progress or {}
    counts: dict[str, Any] = {
        "total": len(lanes),
        "active": 0,
        "held": 0,
        "attention": 0,
        "waiting": 0,
        "working": 0,
        "idle": 0,
        "ready": 0,
        "done": 0,
        "stage_occupancy": {st: 0 for st in PIPELINE_STAGES},
    }
    for ln in lanes:
        if ln.status == "HELD":
            counts["held"] += 1
        elif is_lane_slot_active(ln):
            counts["active"] += 1
            if ln.stage in counts["stage_occupancy"]:
                counts["stage_occupancy"][ln.stage] += 1
        meta = describe_lane_status(ln, progress=prog_map.get(ln.lane_id), agent_statuses=agent_statuses, now=ref_now)
        if meta.code == "held":
            continue
        if meta.bucket == "attention":
            counts["attention"] += 1
        elif meta.bucket == "waiting":
            counts["waiting"] += 1
        elif meta.bucket == "running":
            if meta.code == "idle":
                counts["idle"] += 1
            else:
                counts["working"] += 1
        elif meta.bucket == "done":
            counts["done"] += 1
            if meta.code == "ready":
                counts["ready"] += 1
    return counts


def filter_and_sort_lanes(
    lanes: Sequence[LaneRecord],
    *,
    filter_mode: str = "all",
    sort_by: str = "urgency",
    search_query: str = "",
    repo_filter: str | None = None,
    progress: Mapping[str, ProgressSnapshot] | None = None,
    agent_statuses: Mapping[str, str] | None = None,
    now: float | None = None,
) -> list[LaneRecord]:
    """Filter and sort lanes using shared watcher filter/sort semantics."""
    ref_now = time.time() if now is None else now
    prog_map = progress or {}
    mode = filter_mode if filter_mode in LANE_FILTER_MODES else "all"
    sort_key_name = sort_by if sort_by in LANE_SORT_MODES else "urgency"
    q = search_query.strip().lower()

    meta_cache: dict[str, LaneStatusMeta] = {}
    filtered: list[LaneRecord] = []
    for ln in lanes:
        if repo_filter and ln.repo_name != repo_filter:
            continue
        meta = describe_lane_status(ln, progress=prog_map.get(ln.lane_id), agent_statuses=agent_statuses, now=ref_now)
        if mode == "active" and not is_lane_active(ln):
            continue
        if mode == "attention" and meta.bucket != "attention":
            continue
        if mode == "running" and meta.bucket != "running":
            continue
        if mode == "done" and meta.bucket != "done":
            continue
        if q:
            haystack = " ".join(
                str(part or "")
                for part in (
                    ln.lane_id,
                    ln.issue_id,
                    ln.repo_name,
                    ln.stage,
                    ln.status,
                    meta.label,
                    ln.builder_model,
                    ln.blocker_summary,
                    ln.branch,
                )
            ).lower()
            if q not in haystack:
                continue
        meta_cache[ln.lane_id] = meta
        filtered.append(ln)

    def _key(ln: LaneRecord) -> tuple[Any, ...]:
        meta = meta_cache[ln.lane_id]
        if sort_key_name == "updated":
            return (not is_lane_active(ln), -ln.updated_at, ln.lane_id)
        if sort_key_name == "created":
            return (-ln.created_at, ln.lane_id)
        if sort_key_name == "stage":
            st_idx = PIPELINE_STAGES.index(ln.stage) if ln.stage in PIPELINE_STAGES else 99
            return (st_idx, meta.urgency, -ln.created_at, ln.lane_id)
        if sort_key_name == "elapsed":
            elapsed = (ln.completed_at or ref_now) - ln.created_at
            return (not is_lane_active(ln), -elapsed, ln.lane_id)
        if sort_key_name == "lane":
            return (ln.lane_id.lower(), -ln.created_at)
        return (meta.urgency, -ln.created_at, ln.lane_id)

    return sorted(filtered, key=_key)


@dataclass(frozen=True)
class AttentionItem:
    """Single actionable item surfaced at the top of the dashboard."""

    severity: str
    kind: str
    target_id: str
    tab: str
    label: str
    detail: str = ""
    sort_ts: float = 0.0


def attention_key(item: AttentionItem) -> str:
    """Stable expansion key for an AttentionItem."""
    return f"{item.kind}:{item.target_id}"


_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_DIVIDER_CHARS = frozenset("─━═▀▄╭╮╰╯│┃├┤┬┴┼-_=·•")

_SPINNER_BRAILLE_LO = "\u2800"
_SPINNER_BRAILLE_HI = "\u28ff"
_SPINNER_STATUS_MARKERS = (
    "editing files",
    "navigate ·",
    "↑/↓ navigate",
    "←/→ navigate",
    "tab amend",
    "tab insert",
    "thinking...",
    "thinking…",
    "working...",
    "working…",
    "loading...",
    "loading…",
    "in progress...",
    "in progress…",
    "generating...",
    "generating…",
    "fetching...",
    "fetching…",
    "writing files",
    "reading files",
    "searching...",
    "searching…",
)

_PERMISSION_PROMPT_LINE_MARKERS = (
    "requesting permission for:",
    "run this command?",
    "approve bash:",
    "always allow in this conversation",
    "persist to settings.json",
    "no, cancel",
)

_AGY_TRUST_OR_QUESTION_MARKERS = (
    "do you trust the contents of this project?",
    "yes, i trust this folder",
    "enter confirm",
    "esc skip",
    "do you want to proceed?",
    "tab amend",
    "edit command",
)

_AGY_NON_BLOCKER_CHROME_MARKERS = (
    "auto is now the default agent mode",
    "esc to dismiss",
    "esc to cancel",
    "? for shortcuts",
    "auto mode: edits & safe commands auto-approved",
    "accept edits",
    "bypass permissions",
    "shift+tab to cycle",
)

_AGY_CONTEXT_COUNTER_RE = re.compile(r"^\d+(?:\.\d+)?[kKmM]?/\d+(?:\.\d+)?[kKmM]?$")
_AGY_CHROME_STATUS_RE = re.compile(
    r"(?:"
    r"^\s*┃"
    r"|\|\s*(?:\[(?:auto|edits|accept-edits|plan|default|normal|insert)\]|(?:gemini|orchestrator)\b|sub:\d+|tasks:\d+|err\b)"
    r"|\b\d+(?:\.\d+)?[kKmM]/\d+(?:\.\d+)?[kKmM]\b"
    r"|Σ\s*\d+(?:\.\d+)?[kKmM]\b"
    r"|↻\s*\d+[dhms]"
    r"|\b[57][hd]\s*\["
    r"|^\s*\[hc\]\s+incomplete\b"
    r")",
    re.IGNORECASE,
)


def _clean(text: Any) -> str:
    return str(text or "").replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()


def is_spinner_or_status_line(text: Any) -> bool:
    """Return True when ``text`` is a spinner/status UI line, not a real prompt.

    Factory panes routinely render transient status lines while an agent is
    actually working (braille spinners, ``Editing files...``, Herdr's
    ``↑/↓ Navigate · tab Amend`` menu, or AGY's dismissible auto-mode banner
    and idle footer). These must never be classified as a blocked prompt.
    """
    line = _clean(text)
    if not line:
        return False
    lowered = line.lower()
    if any(perm in lowered for perm in _PERMISSION_PROMPT_LINE_MARKERS):
        return False
    if any(_SPINNER_BRAILLE_LO <= ch <= _SPINNER_BRAILLE_HI for ch in line):
        return True
    if lowered.startswith(("↑/↓", "←/→", "factory | ", "ctrl+o", "working on ")):
        return True
    if any(marker in lowered for marker in _SPINNER_STATUS_MARKERS):
        return True
    if any(marker in lowered for marker in _AGY_TRUST_OR_QUESTION_MARKERS):
        return False
    if _AGY_CONTEXT_COUNTER_RE.match(line):
        return True
    if _AGY_CHROME_STATUS_RE.search(line):
        return True
    return any(marker in lowered for marker in _AGY_NON_BLOCKER_CHROME_MARKERS)


def summarize_blocked_pane_output(
    raw_output: str,
    *,
    fallback: str = "CEO pane in factory-hq is blocked waiting for input",
    max_len: int = 160,
) -> str:
    """Extract a compact 1-line summary of the active prompt from recent pane output."""
    cleaned = _ANSI_CSI_RE.sub("", raw_output or "")
    candidates: list[str] = []
    saw_spinner = False
    for raw_line in cleaned.splitlines():
        line = _clean(raw_line)
        if not line or set(line) <= _DIVIDER_CHARS:
            continue
        lower = line.lower()
        if line in (">", "❯", "›") or line.startswith("[hc] ") or line.startswith("[░") or " | gemini " in lower:
            continue
        if "ctrl+o to expand" in lower or lower.startswith("factory | "):
            continue
        if is_spinner_or_status_line(line):
            saw_spinner = True
            continue
        candidates.append(line)
    if not candidates:
        return "" if saw_spinner else fallback
    summary = " | ".join(candidates[-2:])
    if len(summary) <= max_len:
        return summary
    return summary[: max_len - 3] + "..."


def _ago(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    if total < 86400:
        return f"{total // 3600}h"
    return f"{total // 86400}d"


def _pct(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate * 100:.0f}%"


def is_lane_active(lane: LaneRecord) -> bool:
    """Return True when `lane` is not in a terminal status (includes HELD)."""
    return lane.status not in TERMINAL_LANE_STATUSES


def is_lane_slot_active(lane: LaneRecord) -> bool:
    """Return True when `lane` occupies an active concurrency slot (non-terminal and not HELD)."""
    return lane.status not in TERMINAL_LANE_STATUSES and lane.status != "HELD"


def lane_pane_statuses(lane: LaneRecord, agent_statuses: Mapping[str, str]) -> list[tuple[str, str]]:
    """Return `(role, status)` for the lane's orch/brain/build panes known to Herdr."""
    out: list[tuple[str, str]] = []
    for role, pane in (("orch", lane.orch_pane), ("brain", lane.brain_pane), ("build", lane.build_pane)):
        if pane and pane in agent_statuses:
            out.append((role, str(agent_statuses[pane])))
    return out


def collect_attention(
    *,
    lanes: Sequence[LaneRecord],
    releases: Sequence[ReleaseRecord],
    progress: Mapping[str, ProgressSnapshot],
    alerts: Sequence[AlertRecord] | None = None,
    proactive_proposals: Sequence[ProactiveProposalRecord] | None = None,
    agent_statuses: Mapping[str, str] | None = None,
    beads_errors: Mapping[str, str] | None = None,
    git_freshness: Mapping[str, Any] | None = None,
    ceo_blocked: bool = False,
    ceo_detail: str = "",
    ceo_ts: float | None = None,
    approval_reminder_seconds: float = 1800.0,
    stage_entered_by_rel: Mapping[str, float] | None = None,
    now: float | None = None,
) -> list[AttentionItem]:
    """Collect CEO, lane, release, alert, and scan items needing a human, alerts first then oldest first."""
    ref_now = time.time() if now is None else now
    statuses = agent_statuses or {}
    items: list[AttentionItem] = []
    lane_alert_items: dict[str, int] = {}

    if ceo_blocked:
        items.append(
            AttentionItem(
                severity="alert",
                kind="ceo",
                target_id="ceo",
                tab="dash",
                label="CEO BLOCKED",
                detail=_clean(ceo_detail) or "factory-hq chat needs input",
                sort_ts=ref_now if ceo_ts is None else ceo_ts,
            )
        )

    for lane in lanes:
        if not is_lane_active(lane) and not is_cleanup_hold(lane):
            continue
        has_blocked = any(st == "blocked" for _role, st in lane_pane_statuses(lane, statuses))
        token, text = format_lane_sidebar_badge(
            lane,
            now=ref_now,
            has_blocked_pane=has_blocked,
            progress=progress.get(lane.lane_id),
            max_width=40,
        )
        if token == "factory_perm":
            severity = "perm"
        elif token == "factory_alert":
            severity = "alert"
        elif token == "factory_warn":
            severity = "warn"
        else:
            continue
        prog = progress.get(lane.lane_id)
        detail = _clean(lane.blocker_summary)
        if not detail and prog is not None and prog.detail:
            detail = _clean(prog.detail)
        if severity in ("perm", "alert"):
            lane_alert_items[lane.lane_id] = len(items)
        items.append(
            AttentionItem(
                severity=severity,
                kind="permission" if severity == "perm" else "lane",
                target_id=lane.lane_id,
                tab="lanes",
                label=text.lstrip("🔑▲⏱ "),
                detail=detail,
                sort_ts=lane.updated_at,
            )
        )

    for alert in alerts or ():
        if alert.status != "open":
            continue
        if alert.lane_id and alert.lane_id in lane_alert_items:
            idx = lane_alert_items[alert.lane_id]
            existing = items[idx]
            if not existing.detail:
                items[idx] = AttentionItem(
                    severity=existing.severity,
                    kind=existing.kind,
                    target_id=existing.target_id,
                    tab=existing.tab,
                    label=existing.label,
                    detail=_clean(alert.body or alert.title),
                    sort_ts=min(existing.sort_ts, alert.created_at),
                )
            continue
        is_perm_alert = alert.source in ("permission_blocked", "ceo_permission", "proactive_permission")
        is_freshness_warn = alert.source in ("git_freshness", "git_freshness_fallback")
        items.append(
            AttentionItem(
                severity="perm" if is_perm_alert else ("warn" if is_freshness_warn else "alert"),
                kind="permission" if is_perm_alert else "alert",
                target_id=alert.alert_id,
                tab="dash",
                label=_clean(alert.title) or ("PERMISSION NEEDED" if is_perm_alert else "HUMAN ALERT"),
                detail=_clean(alert.body),
                sort_ts=alert.created_at,
            )
        )

    open_alert_ids = {a.alert_id for a in (alerts or ()) if a.status == "open"}
    open_alert_keys = {a.dedupe_key for a in (alerts or ()) if a.status == "open" and a.dedupe_key}
    open_alert_issues = {a.issue_id for a in (alerts or ()) if a.status == "open" and a.issue_id}
    for prop in proactive_proposals or ():
        if prop.status != "pending":
            continue
        if (prop.alert_id and prop.alert_id in open_alert_ids) or (
            prop.dedupe_key and prop.dedupe_key in open_alert_keys
        ) or (prop.issue_id and prop.issue_id in open_alert_issues):
            continue
        repo_lbl = f"{prop.machine}/{prop.repo}" if prop.machine and prop.repo else (prop.repo or prop.machine or "repo")
        items.append(
            AttentionItem(
                severity="warn",
                kind="proactive",
                target_id=prop.issue_id,
                tab="beads",
                label=f"PROPOSE P{prop.priority} {repo_lbl}",
                detail=_clean(prop.title),
                sort_ts=prop.proposed_at,
            )
        )

    if releases:
        from .releases import is_release_approval_stalled

    for rel in releases:
        if rel.status == "await_deploy_approval":
            stage = rel.current_stage or {}
            stage_entered_at = None
            if stage_entered_by_rel:
                stage_entered_at = stage_entered_by_rel.get(rel.release_id)
                if stage_entered_at is None and ":" in rel.release_id:
                    stage_entered_at = stage_entered_by_rel.get(rel.release_id.split(":", 1)[1])
            stalled, wait_s = is_release_approval_stalled(
                rel,
                now=ref_now,
                reminder_seconds=approval_reminder_seconds,
                stage_entered_at=stage_entered_at,
            )
            parts: list[str] = []
            if bool(stage.get("hold")):
                parts.append("[hold]")
            if stalled:
                parts.append(f"stalled {_fmt_dur(wait_s)}" if wait_s >= 1.0 else "stalled")
            if rel.risk_flags:
                parts.append(f"risk: {', '.join(rel.risk_flags)}")
            prefix = f"{' · '.join(parts)} — " if parts else ""
            items.append(
                AttentionItem(
                    severity="warn",
                    kind="release",
                    target_id=rel.release_id,
                    tab="releases",
                    label=f"DEPLOY? {rel.tag or rel.commit_sha[:8]}",
                    detail=f"{prefix}d=deploy s=skip",
                    sort_ts=rel.updated_at,
                )
            )
        elif rel.status in RELEASE_FAILED:
            items.append(
                AttentionItem(
                    severity="alert",
                    kind="release",
                    target_id=rel.release_id,
                    tab="releases",
                    label=rel.status.replace("_", " ").upper(),
                    detail=_clean(rel.error_summary or rel.rollout_detail),
                    sort_ts=rel.updated_at,
                )
            )

    if beads_errors:
        repos = ", ".join(sorted(beads_errors))
        items.append(
            AttentionItem(
                severity="warn",
                kind="beads",
                target_id="",
                tab="beads",
                label=f"BEADS SCAN {len(beads_errors)} repo error(s)",
                detail=repos,
                sort_ts=ref_now,
            )
        )

    has_open_freshness_alert = any(a.status == "open" and a.source == "git_freshness" for a in (alerts or ()))
    if isinstance(git_freshness, Mapping) and not has_open_freshness_alert:
        breaking_entries = [
            entry
            for entry in (git_freshness.get("breaking_repos") or ())
            if isinstance(entry, Mapping)
        ]
        diverged_entries = [
            entry
            for entry in (git_freshness.get("diverged_repos") or ())
            if isinstance(entry, Mapping)
        ]
        if not diverged_entries:
            diverged_entries = [
                entry
                for entry in (git_freshness.get("stale_repos") or ())
                if isinstance(entry, Mapping)
                and int(entry.get("behind_count") or 0) > 0
                and int(entry.get("ahead_count") or 0) > 0
            ]
        error_entries = [
            entry
            for entry in (git_freshness.get("error_repos") or ())
            if isinstance(entry, Mapping)
        ]
        offline_entries = [
            entry
            for entry in (git_freshness.get("offline_repos") or ())
            if isinstance(entry, Mapping)
        ]
        breaking_n = int(git_freshness.get("breaking_count") or len(breaking_entries))
        diverged_n = len(diverged_entries)
        error_n = int(git_freshness.get("error_count") or len(error_entries))
        offline_n = int(git_freshness.get("offline_count") or len(offline_entries))
        breaking_names = {str(e.get("repo_name") or "") for e in breaking_entries if e.get("repo_name")}
        extra_diverged_n = sum(
            1 for e in diverged_entries if str(e.get("repo_name") or "") not in breaking_names
        )
        if breaking_n > 0 or diverged_n > 0 or error_n > 0 or offline_n > 0:
            label_parts: list[str] = []
            if breaking_n > 0:
                label_parts.append(f"{breaking_n} blocked")
            if extra_diverged_n > 0:
                label_parts.append(f"{extra_diverged_n} diverged")
            if error_n > 0:
                label_parts.append(f"{error_n} error")
            if offline_n > 0:
                label_parts.append(f"{offline_n} offline")
            detail_parts: list[str] = []
            seen_repos: set[str] = set()
            for entry in breaking_entries:
                rname = str(entry.get("repo_name") or "")
                if not rname or rname in seen_repos:
                    continue
                seen_repos.add(rname)
                reason = str(entry.get("reason") or "blocked")
                detail_parts.append(f"{rname}({reason})")
            for entry in diverged_entries:
                rname = str(entry.get("repo_name") or "")
                if not rname or rname in seen_repos:
                    continue
                seen_repos.add(rname)
                detail_parts.append(f"{rname}(diverged +{entry.get('ahead_count')}/-{entry.get('behind_count')})")
            for entry in error_entries:
                rname = str(entry.get("repo_name") or "")
                if not rname or rname in seen_repos:
                    continue
                seen_repos.add(rname)
                detail_parts.append(f"{rname}(error)")
            for entry in offline_entries:
                rname = str(entry.get("repo_name") or "")
                if not rname or rname in seen_repos:
                    continue
                seen_repos.add(rname)
                b = entry.get("behind_count")
                if isinstance(b, int) and b > 0:
                    detail_parts.append(f"{rname}(offline, -{b})")
                else:
                    detail_parts.append(f"{rname}(offline)")
            items.append(
                AttentionItem(
                    severity="warn",
                    kind="git_freshness",
                    target_id="git_freshness",
                    tab="dash",
                    label=f"GIT FRESHNESS {', '.join(label_parts)}",
                    detail=", ".join(detail_parts) or "run factory-ctl fleet capabilities --fetch",
                    sort_ts=ref_now,
                )
            )

    items.sort(key=lambda it: (0 if it.severity == "alert" else 1, it.sort_ts, it.target_id))
    return items


def _attention_detail_lines(
    item: AttentionItem,
    width: int,
    *,
    alerts: Sequence[AlertRecord] | None = None,
    proactive_proposals: Sequence[ProactiveProposalRecord] | None = None,
    beads_errors: Mapping[str, str] | None = None,
    git_freshness: Mapping[str, Any] | None = None,
    ceo_detail: str = "",
) -> list[DashLine]:
    raw_lines: list[str] = []
    meta_bits: list[str] = []
    if item.kind == "alert":
        al = next((a for a in (alerts or ()) if a.alert_id == item.target_id), None)
        if al is not None:
            if al.title:
                raw_lines.append(al.title)
            if al.body:
                raw_lines.extend(ln for ln in str(al.body).splitlines() if ln.strip())
            if al.source:
                meta_bits.append(f"source={al.source}")
            if al.machine:
                meta_bits.append(f"machine={al.machine}")
            if al.repo_path or al.repo:
                meta_bits.append(f"repo={al.repo_path or al.repo}")
            if al.issue_id:
                meta_bits.append(f"issue={al.issue_id}")
            if al.lane_id:
                meta_bits.append(f"lane={al.lane_id}")
    elif item.kind == "ceo":
        raw_lines.extend(ln for ln in str(ceo_detail or item.detail).splitlines() if ln.strip())
    elif item.kind == "proactive":
        prop = next((p for p in (proactive_proposals or ()) if p.issue_id == item.target_id), None)
        if prop is not None:
            if prop.title:
                raw_lines.append(prop.title)
            if prop.reason:
                raw_lines.append(prop.reason)
            if prop.tier_reason:
                raw_lines.append(prop.tier_reason)
            if prop.machine:
                meta_bits.append(f"machine={prop.machine}")
            if prop.repo_path or prop.repo:
                meta_bits.append(f"repo={prop.repo_path or prop.repo}")
            if prop.recommended_model:
                meta_bits.append(f"model={prop.recommended_model}")
    elif item.kind == "beads":
        for repo_key, err_msg in sorted((beads_errors or {}).items()):
            ordered = order_bd_error_lines(err_msg)
            if not ordered:
                raw_lines.append(f"{repo_key}: {err_msg}")
            else:
                raw_lines.append(f"{repo_key}: {ordered[0]}")
                raw_lines.extend(ordered[1:])
    elif item.kind == "git_freshness":
        if isinstance(git_freshness, Mapping):
            seen_repos: set[str] = set()
            for entry in git_freshness.get("breaking_repos") or ():
                if not isinstance(entry, Mapping):
                    continue
                rname = str(entry.get("repo_name") or "")
                if not rname or rname in seen_repos:
                    continue
                seen_repos.add(rname)
                reason = str(entry.get("reason") or "blocked")
                det = str(entry.get("detail") or "").strip()
                suffix = f": {det}" if det else ""
                if rname == "dotfiles":
                    raw_lines.append(
                        f"dotfiles: auto-pull blocked ({reason}{suffix}) — resolve then run factory-ctl fleet sync-dotfiles"
                    )
                elif rname == "wiki":
                    raw_lines.append(
                        f"wiki: auto-pull blocked ({reason}{suffix}) — resolve then run factory-ctl wiki sync"
                    )
                else:
                    raw_lines.append(f"{rname}: auto-pull blocked ({reason}{suffix})")
            diverged_entries = [
                entry
                for entry in (git_freshness.get("diverged_repos") or ())
                if isinstance(entry, Mapping)
            ]
            if not diverged_entries:
                diverged_entries = [
                    entry
                    for entry in (git_freshness.get("stale_repos") or ())
                    if isinstance(entry, Mapping)
                    and int(entry.get("behind_count") or 0) > 0
                    and int(entry.get("ahead_count") or 0) > 0
                ]
            for entry in diverged_entries:
                rname = str(entry.get("repo_name") or "")
                if not rname or rname in seen_repos:
                    continue
                seen_repos.add(rname)
                raw_lines.append(
                    f"{rname}: diverged (ahead {entry.get('ahead_count')}, behind {entry.get('behind_count')})"
                )
            for entry in git_freshness.get("error_repos") or ():
                if not isinstance(entry, Mapping):
                    continue
                rname = str(entry.get("repo_name") or "")
                if not rname or rname in seen_repos:
                    continue
                seen_repos.add(rname)
                raw_lines.append(f"{rname}: error ({entry.get('fetch_error') or 'git error'})")
            for entry in git_freshness.get("offline_repos") or ():
                if not isinstance(entry, Mapping):
                    continue
                rname = str(entry.get("repo_name") or "")
                if not rname or rname in seen_repos:
                    continue
                seen_repos.add(rname)
                b = entry.get("behind_count")
                err = entry.get("fetch_error") or "fetch failed"
                if isinstance(b, int) and b > 0:
                    raw_lines.append(f"{rname}: offline (behind {b}, {err})")
                else:
                    raw_lines.append(f"{rname}: offline ({err})")
    if not raw_lines:
        raw_lines.append(item.detail or item.label)

    out: list[DashLine] = []
    wrap_w = max(20, width - 6)
    if meta_bits:
        out.append(clamp_segments((("     " + "  ".join(meta_bits), "muted"),), width))
    for text in raw_lines:
        wrapped = textwrap.wrap(text.strip(), width=wrap_w) or [text.strip()]
        for chunk in wrapped:
            out.append(clamp_segments((("     " + chunk, "detail"),), width))
    return out


def _attention_section(
    items: Sequence[AttentionItem],
    width: int,
    *,
    selected: int,
    active_lanes: int,
    pending_releases: int,
    open_beads: int,
    expanded_attention: frozenset[str] = frozenset(),
    alerts: Sequence[AlertRecord] | None = None,
    proactive_proposals: Sequence[ProactiveProposalRecord] | None = None,
    beads_errors: Mapping[str, str] | None = None,
    git_freshness: Mapping[str, Any] | None = None,
    ceo_detail: str = "",
) -> tuple[list[DashLine], int | None]:
    lines: list[DashLine] = []
    alerts_count = sum(1 for it in items if it.severity == "alert")
    warns = len(items) - alerts_count
    right = f"▲{alerts_count} alert  ⏱{warns} warn" if items else "all clear"
    lines.append(section_title("NEEDS YOU", width, right))
    if not items:
        msg = f"✓ Nothing needs you — {active_lanes} lane(s) running, {pending_releases} release(s) in flight, {open_beads} open bead(s)"
        lines.append(clamp_segments(((msg, "accent"),), width))
        return lines, None

    sel_idx = max(0, min(selected, len(items) - 1))
    start = 0
    if sel_idx >= MAX_ATTENTION_ROWS:
        start = sel_idx - MAX_ATTENTION_ROWS + 1
    shown = items[start : start + MAX_ATTENTION_ROWS]
    selected_line: int | None = None
    label_w = max(len(it.label) for it in shown)
    label_w = min(label_w, 30)
    id_w = min(max((len(it.target_id) for it in shown), default=0), 20)
    for offset, it in enumerate(shown):
        idx = start + offset
        is_sel = idx == sel_idx
        is_exp = attention_key(it) in expanded_attention
        icon = "▲" if it.severity == "alert" else "⏱"
        sev_style = "error" if it.severity == "alert" else "warn"
        cursor = "›" if is_sel else " "
        exp_mark = "v" if is_exp else " "
        jump = f"[{'3' if it.tab == 'lanes' else '5' if it.tab == 'releases' else '1'}]"
        segs: list[Segment] = [
            (f"{cursor}{exp_mark}{icon} ", sev_style),
            (f"{it.label[:label_w]:<{label_w}} ", sev_style),
        ]
        if id_w:
            segs.append((f"{it.target_id[:id_w]:<{id_w}} ", "normal"))
        segs.append((f"{jump} ", "muted"))
        if it.detail:
            segs.append((it.detail, "detail"))
        line = clamp_segments(tuple(segs), width)
        if is_sel:
            line = tuple((text, "selected") for text, _ in line)
            selected_line = len(lines)
        lines.append(line)
        if is_exp:
            lines.extend(
                _attention_detail_lines(
                    it,
                    width,
                    alerts=alerts,
                    proactive_proposals=proactive_proposals,
                    beads_errors=beads_errors,
                    git_freshness=git_freshness,
                    ceo_detail=ceo_detail,
                )
            )
    hidden = len(items) - len(shown)
    if hidden > 0:
        lines.append(clamp_segments(((f"  +{hidden} more (j/k to scroll)", "muted"),), width))
    return lines, selected_line


def _kpi_section(
    *,
    width: int,
    stats_report: Mapping[str, Any] | None,
    active_lanes: int,
    max_lanes: int,
    open_beads: int,
    in_progress_beads: int,
    since_label: str,
    held_lanes: int = 0,
) -> list[DashLine]:
    lines: list[DashLine] = [section_title("KPIs", width, f"window {since_label} [w]")]
    tiles: list[tuple[str, str, str]] = [
        ("ACTIVE", f"{active_lanes}/{max_lanes}", "accent" if active_lanes else "normal"),
    ]
    if held_lanes > 0:
        tiles.append(("HELD", str(held_lanes), "warn"))
    tiles.append(("BEADS", f"{open_beads} ({in_progress_beads} wip)", "normal"))
    if stats_report is None:
        tiles.append(("STATS", "loading…", "muted"))
        lines.extend(kpi_tiles(tiles, width))
        return lines

    summary = stats_report.get("summary") or {}
    fp = summary.get("first_pass") or {}
    repairs = summary.get("repairs") or {}
    esc = summary.get("escalations") or {}
    lead = summary.get("lead_time_seconds") or {}
    avg_rep = repairs.get("avg_rounds")
    ts = stats_report.get("timeseries") or {}
    tok_buckets = ts.get("tokens_over_time") or []
    tok_total = sum(int(b.get("total_tokens") or 0) for b in tok_buckets)
    known_costs = [float(b["cost_usd"]) for b in tok_buckets if b.get("cost_usd") is not None]
    cost_str = _fmt_cost(sum(known_costs), "known") if known_costs else ""
    fp_rate = fp.get("rate")
    fp_style = "normal" if fp_rate is None else ("accent" if fp_rate >= 0.7 else "warn" if fp_rate >= 0.4 else "error")
    human = int(esc.get("human_escalations") or 0)
    tiles.extend(
        [
            ("DONE", f"{int(summary.get('completed_lanes') or 0)}/{int(summary.get('total_lanes') or 0)} {_pct(summary.get('completion_rate'))}", "normal"),
            ("1ST-PASS", _pct(fp_rate), fp_style),
            ("AVG REP", f"{avg_rep:.1f}" if avg_rep is not None else "n/a", "normal"),
            ("LEAD p50", _fmt_dur(lead.get("median")), "normal"),
            ("ESC c/h", f"{int(esc.get('ceo_wakes') or 0)}/{human}", "warn" if human else "normal"),
            ("TOKENS", f"{_fmt_tokens(tok_total)}{' ' + cost_str if cost_str else ''}", "normal"),
        ]
    )
    lines.extend(kpi_tiles(tiles, width))

    thr = ts.get("throughput") or []
    if len(thr) >= 2:
        gran = str(ts.get("granularity") or "")
        spark_w = max(6, min(30, (width - 30) // 2))
        lane_vals = [float(b.get("total") or 0) for b in thr]
        tok_vals = [float(b.get("total_tokens") or 0) for b in tok_buckets]
        segs: list[Segment] = [(f" trend/{gran} ", "muted"), ("lanes ", "muted"), (_sparkline(lane_vals, spark_w), "accent")]
        if any(tok_vals):
            segs.extend([("  tokens ", "muted"), (_sparkline(tok_vals, spark_w), "header")])
        lines.append(clamp_segments(tuple(segs), width))
    return lines


def _stage_track(stage: str) -> list[Segment]:
    try:
        cur = PIPELINE_STAGES.index(stage)
    except ValueError:
        cur = len(PIPELINE_STAGES) if stage == "done" else -1
    segs: list[Segment] = []
    for idx in range(len(PIPELINE_STAGES)):
        if idx < cur:
            segs.append(("■", "accent"))
        elif idx == cur:
            segs.append(("◆", "header"))
        else:
            segs.append(("·", "muted"))
    return segs


def _pipeline_section(
    *,
    width: int,
    lanes: Sequence[LaneRecord],
    progress: Mapping[str, ProgressSnapshot],
    agent_statuses: Mapping[str, str],
    attention_ids: Mapping[str, str],
    now: float,
    tz: tzinfo | None = None,
) -> list[DashLine]:
    active = [ln for ln in lanes if is_lane_slot_active(ln)]
    held = [ln for ln in lanes if ln.status == "HELD"]
    occupancy = {st: 0 for st in PIPELINE_STAGES}
    for ln in active:
        if ln.stage in occupancy:
            occupancy[ln.stage] += 1
    occ_text = " · ".join(f"{STAGE_SHORT[st]} {n}" for st, n in occupancy.items())
    right_lbl = f"{len(active)} active · {len(held)} held" if held else f"{len(active)} active"
    lines: list[DashLine] = [section_title("PIPELINE", width, right_lbl)]
    lines.append(clamp_segments(((f" {occ_text}", "muted"),), width))
    visible = [*active, *held]
    if not visible:
        lines.append(clamp_segments((("  (idle — no lanes running; ceo pane spawns new work)", "muted"),), width))
        return lines

    visible.sort(
        key=lambda ln: (
            1 if ln.status == "HELD" else 0,
            PIPELINE_STAGES.index(ln.stage) if ln.stage in PIPELINE_STAGES else 99,
            -ln.created_at,
            ln.lane_id,
        )
    )
    id_w = min(18, max(len(ln.lane_id) for ln in visible))
    for ln in visible:
        sev = attention_ids.get(ln.lane_id)
        row_style = "error" if sev == "alert" else "warn" if sev == "warn" else "normal"
        elapsed = _ago((ln.completed_at or now) - ln.created_at)
        segs: list[Segment] = [(f" {ln.lane_id[:id_w]:<{id_w}} ", row_style)]
        segs.extend(_stage_track(ln.stage))
        segs.append((f" {STAGE_SHORT.get(ln.stage, ln.stage[:5]):<5} ", "header"))
        meta = describe_lane_status(ln, progress=progress.get(ln.lane_id), agent_statuses=agent_statuses, now=now)
        status_text = f"{meta.icon} {meta.label}"
        segs.append((f"{status_text[:14]:<14} ", meta.tui_style))
        segs.append((f"R{ln.repair_rounds} {elapsed:>4} ", "muted"))
        if width >= 66:
            segs.append((f"{format_epoch_timestamp(ln.created_at, tz=tz, compact=True)} ", "muted"))
        panes = lane_pane_statuses(ln, agent_statuses)
        if panes:
            glyphs = "".join(_PANE_GLYPHS.get(st, "?") for _role, st in panes)
            pane_style = "error" if "!" in glyphs else "accent" if "●" in glyphs else "muted"
            segs.append((f"{glyphs:<3} ", pane_style))
        prog = progress.get(ln.lane_id)
        if prog is not None and not prog.is_done:
            focus = prog.current_target or prog.phase
            segs.append((f"{prog.count_label()} {_clean(focus)}".strip(), "detail"))
        elif ln.blocker_summary:
            segs.append((_clean(ln.blocker_summary), row_style if row_style != "normal" else "warn"))
        else:
            segs.append((ln.repo_name, "muted"))
        lines.append(clamp_segments(tuple(segs), width))
    return lines


def _next_up_beads(issues: Sequence[BeadIssue], lanes: Sequence[LaneRecord], limit: int) -> list[BeadIssue]:
    busy = {(canonical_repo_name(ln.repo_name, ln.repo_root, ln.machine), ln.issue_id) for ln in lanes if is_lane_active(ln)}
    ready = [
        i
        for i in issues
        if i.status == "open" and (canonical_repo_name(i.repo, i.repo_path, i.machine), i.id) not in busy
    ]
    ready.sort(key=lambda i: (i.priority, _invert_timestamp(i.created_at or i.updated_at), i.repo, i.id))
    return ready[:limit]


def _backlog_section(
    *,
    width: int,
    beads_snapshot: Mapping[str, Any],
    lanes: Sequence[LaneRecord],
    next_limit: int,
    tz: tzinfo | None = None,
) -> list[DashLine]:
    issues: list[BeadIssue] = list(beads_snapshot.get("issues") or [])
    counts: dict[str, int] = dict(beads_snapshot.get("status_counts") or {})
    repos = len({i.repo for i in issues if i.repo})
    lines: list[DashLine] = [section_title("BACKLOG", width, f"{len(issues)} open · {repos} repos")]
    if not issues:
        lines.append(clamp_segments((("  (no open beads found)", "muted"),), width))
        return lines

    order = [("in_progress", "█", "accent"), ("open", "▓", "normal"), ("blocked", "░", "warn")]
    extra = sorted(k for k in counts if k not in {o[0] for o in order})
    total = max(1, sum(counts.values()))
    legend: list[Segment] = [(" ", "normal")]
    for name, glyph, style in order:
        legend.append((f"{glyph} {name} {counts.get(name, 0)}  ", style))
    for name in extra:
        legend.append((f"{name} {counts[name]}  ", "muted"))
    lines.append(clamp_segments(tuple(legend), width))

    bar_w = max(8, width - 2)
    bar: list[Segment] = [(" ", "normal")]
    used = 0
    for name, glyph, style in order:
        n = counts.get(name, 0)
        cells = int(round(bar_w * n / total)) if n else 0
        cells = min(cells, bar_w - used)
        if cells:
            bar.append((glyph * cells, style))
            used += cells
    if used < bar_w:
        bar.append(("·" * (bar_w - used), "muted"))
    lines.append(clamp_segments(tuple(bar), width))

    prio: dict[int, int] = {}
    for i in issues:
        prio[i.priority] = prio.get(i.priority, 0) + 1
    prio_segs: list[Segment] = [(" priority ", "muted")]
    for p in sorted(prio):
        prio_segs.append((f"P{p} {prio[p]}  ", "error" if p == 0 else "warn" if p == 1 else "normal"))
    lines.append(clamp_segments(tuple(prio_segs), width))

    nxt = _next_up_beads(issues, lanes, next_limit)
    if nxt:
        lines.append(clamp_segments(((" next up · open, no lane, by priority:", "muted"),), width))
        id_w = min(18, max(len(i.id) for i in nxt))
        for i in nxt:
            p_style = "error" if i.priority == 0 else "warn" if i.priority == 1 else "normal"
            row_segs: list[Segment] = [
                (f"  P{i.priority} ", p_style),
                (f"{i.id[:id_w]:<{id_w}} ", "normal"),
            ]
            if width >= 56:
                row_segs.append((f"{format_iso_timestamp(i.created_at, tz=tz, compact=True)} ", "muted"))
            row_segs.append((_clean(i.title), "detail"))
            lines.append(clamp_segments(tuple(row_segs), width))
    return lines


def _release_icon(status: str) -> tuple[str, str]:
    if status in RELEASE_FAILED:
        return ("✗", "error")
    if status == "await_deploy_approval":
        return ("?", "warn")
    if status in ("deployed", "ci_green"):
        return ("✓", "accent")
    if status == "skipped":
        return ("-", "muted")
    return ("◌", "normal")


def _releases_section(
    *,
    width: int,
    releases: Sequence[ReleaseRecord],
    active_gates: Mapping[str, bool],
    wiki_lock: Mapping[str, Any] | None,
    stats_report: Mapping[str, Any] | None,
    limit: int,
    wiki_queue: Mapping[str, Any] | None = None,
) -> list[DashLine]:
    in_flight = sum(1 for r in releases if r.status not in RELEASE_SETTLED)
    lines: list[DashLine] = [section_title("RELEASES & GATES", width, f"{in_flight} in flight")]
    if not releases:
        lines.append(clamp_segments((("  (no tracked releases)", "muted"),), width))
    for rel in list(releases)[:limit]:
        icon, style = _release_icon(rel.status)
        stage = rel.current_stage
        stg = f"{stage.get('name', '?')} {rel.current_stage_idx + 1}/{len(rel.stages)}" if stage and rel.stages else ""
        lines.append(
            clamp_segments(
                (
                    (f" {icon} ", style),
                    (f"{rel.repo_name[:12]:<12} ", "normal"),
                    (f"{(rel.tag or rel.commit_sha[:8])[:12]:<12} ", "muted"),
                    (f"{rel.status[:21]:<21} ", style),
                    (stg, "detail"),
                ),
                width,
            )
        )

    gate_segs: list[Segment] = [(" jev ", "muted")]
    if active_gates:
        for name, on in sorted(active_gates.items()):
            gate_segs.append((f"{'●' if on else '○'}{name} ", "accent" if on else "muted"))
    else:
        gate_segs.append(("(no gate config)", "muted"))
    jev = (stats_report or {}).get("jev") or {}
    if jev.get("available"):
        gate_segs.append((f" asks {int(jev.get('total_ask_calls') or 0)}", "muted"))
    lines.append(clamp_segments(tuple(gate_segs), width))
    holder = (wiki_lock or {}).get("holder")
    if holder:
        lines.append(
            clamp_segments(
                ((" wiki lock ", "muted"), (str(holder), "warn")),
                width,
            )
        )
    if wiki_queue is not None:
        pending = int(wiki_queue.get("pending") or 0) + int(wiki_queue.get("pending_relay") or 0)
        applied = int(wiki_queue.get("applied") or 0)
        failed = int(wiki_queue.get("failed") or 0)
        q_segs: list[Segment] = [
            (" wiki queue ", "muted"),
            (f"{pending} pending", "warn" if pending > 0 else "muted"),
            (f" · {applied} applied", "muted"),
        ]
        if failed > 0:
            q_segs.append((f" · {failed} failed", "alert"))
        lines.append(clamp_segments(tuple(q_segs), width))
    elif not holder:
        lines.append(clamp_segments(((" wiki lock ", "muted"), ("free", "muted")), width))
    return lines


def summarize_event(ev: EventRecord) -> tuple[str, str]:
    """Return a short `(text, style)` summary for an activity-feed event."""
    p = ev.payload or {}
    kind = ev.kind
    if kind == "stage_transition":
        src = STAGE_SHORT.get(str(p.get("from_stage") or ""), str(p.get("from_stage") or "∅"))
        dst = STAGE_SHORT.get(str(p.get("to_stage") or ""), str(p.get("to_stage") or "?"))
        reason = str(p.get("reason") or "")
        style = "warn" if reason in ("review_fix", "blocked") else "accent" if dst == "done" else "normal"
        return (f"{src}→{dst} {reason}".strip(), style)
    if kind == "review_verdict":
        verdict = str(p.get("verdict") or ("PASS" if p.get("first_pass_accept") else "verdict"))
        fp = " 1st-pass" if p.get("first_pass_accept") else ""
        return (f"review {verdict}{fp}", "accent" if p.get("first_pass_accept") else "normal")
    if kind == "ceo_wake":
        packet = p.get("packet") if isinstance(p.get("packet"), Mapping) else {}
        evt = str(packet.get("event") or "") if packet else ""
        return (f"ceo wake {evt}".strip(), "warn" if p.get("notify_user") else "muted")
    if kind == "ceo_blocked":
        detail = _clean(p.get("detail") or "factory-hq needs input")
        prefix = "ceo perm" if p.get("is_permission") else "ceo blocked"
        return (f"{prefix}: {detail}"[:48], "warn" if p.get("is_permission") else "error")
    if kind == "ceo_unblocked":
        return ("ceo unblocked", "accent")
    if kind == "permission_requested":
        pat = _clean(p.get("normalized_pattern") or p.get("excerpt") or "permission")
        role = _clean(p.get("role") or "")
        head = f"perm ({role})" if role else "perm"
        return (f"{head}: {pat}"[:48], "warn")
    if kind == "permission_resolved":
        pat = _clean(p.get("normalized_pattern") or "permission")
        out = _clean(p.get("outcome") or "resolved")
        return (f"perm {out}: {pat}"[:48], "accent" if out == "approved" else "error")
    if kind == "human_alert_opened":
        title = _clean(p.get("title") or "human alert")
        return (f"alert: {title}"[:48], "error")
    if kind == "human_alert_resolved":
        by = str(p.get("resolved_by") or "resolved")
        return (f"alert resolved ({by})"[:48], "accent")
    if kind == "blocker_cleared":
        return (f"unblocked (was {p.get('previous_status') or '?'})", "accent")
    if kind == "lane_spawned":
        return (f"spawned on {p.get('branch') or '-'}", "header")
    if kind == "lane_cleaned":
        return ("cleaned", "muted")
    if kind == "hq_approved":
        return ("hq approved", "accent")
    if kind == "proactive_spawn":
        return (f"proactive spawned {p.get('issue_id') or ''}".strip(), "header")
    if kind == "proactive_triage":
        return (f"triaged {p.get('issue_id') or ''} ({p.get('verdict') or '?'})".strip(), "accent")
    if kind == "proactive_escalated":
        return (f"proactive escalated {p.get('issue_id') or ''}".strip(), "error")
    if kind == "proactive_proposal":
        return (f"proposed {p.get('issue_id') or ''} ({p.get('repo') or ''})".strip(), "warn")
    if kind == "agy_version_changed":
        host = _clean(p.get("host") or "")
        prev_v = _clean(p.get("previous_version") or "?")
        cur_v = _clean(p.get("version") or "?")
        return (f"agy updated {host}: {prev_v}→{cur_v}"[:48], "warn")
    if kind == "agy_watch_signal":
        host = _clean(p.get("host") or "")
        err_kind = _clean(p.get("error_kind") or p.get("status") or "alert")
        bid = _clean(p.get("bead_id") or "")
        suffix = f" ({bid})" if bid else ""
        return (f"agy-watch {host}: {err_kind}{suffix}"[:48], "error")
    if kind in ("startup_bootstrap_restart", "startup_auto_mode_restart", "pane_bootstrap_preprompt_rotate"):
        role = _clean(p.get("role") or "")
        reason = _clean(p.get("reason") or ("auto_mode" if "auto_mode" in kind else "bootstrap"))
        return (f"agy rotate {role} ({reason})"[:48], "warn")
    if kind in ("startup_bootstrap_failed", "startup_auto_mode_failed"):
        role = _clean(p.get("role") or "")
        reason = _clean(p.get("reason") or "auto_mode_missing")
        return (f"agy startup failed {role} ({reason})"[:48], "error")
    if kind in ("startup_model_error_recovered", "stage_model_error_recovered"):
        role = _clean(p.get("role") or "")
        return (f"agy model err recovered ({role})"[:48], "warn")
    if kind.startswith("release_"):
        rid = str(p.get("release_id") or "")
        style = "error" if "fail" in kind else "normal"
        return (f"{kind.replace('release_', 'release ').replace('_', ' ')} {rid}".strip(), style)
    if kind == "dispatcher_spawned":
        return (f"dispatch spawned {p.get('issue_id') or ''}".strip()[:48], "header")
    if kind == "dispatcher_stage_advanced":
        action = _clean(p.get("action") or "advanced")
        return (f"dispatch {action}: {p.get('issue_id') or ''}".strip()[:48], "accent")
    if kind == "dispatcher_pipeline_completed":
        return (f"pipeline done: {p.get('pipeline_id') or ''}".strip()[:48], "accent")
    if kind == "dispatcher_paused_human_decision":
        return (f"dispatch human gate: {p.get('issue_id') or ''}".strip()[:48], "warn")
    if kind == "dispatcher_paused_manual_deploy":
        return (f"dispatch manual deploy: {p.get('issue_id') or ''}".strip()[:48], "warn")
    if kind == "dispatcher_resumed":
        return (f"dispatch resumed: {p.get('issue_id') or ''}".strip()[:48], "accent")
    if kind == "dispatcher_lease_recovered":
        return (f"dispatch lease recovered: {p.get('issue_id') or ''}".strip()[:48], "warn")
    if kind == "dispatcher_spawn_failed":
        return (f"dispatch spawn failed: {p.get('issue_id') or ''}".strip()[:48], "warn")
    if kind == "dispatcher_circuit_opened":
        return (f"dispatch circuit open: {p.get('issue_id') or ''}".strip()[:48], "error")
    if kind == "dispatcher_dead_letter":
        return (f"dispatch dead-letter: {p.get('issue_id') or ''}".strip()[:48], "error")
    if kind == "dispatcher_tick":
        return (
            f"dispatch tick s={p.get('spawned', 0)} a={p.get('advanced', 0)} c={p.get('completed', 0)}"[:48],
            "muted",
        )
    return (kind.replace("_", " "), "muted")


def _activity_section(
    *,
    width: int,
    events: Sequence[EventRecord],
    limit: int,
    now: float,
) -> list[DashLine]:
    lines: list[DashLine] = [section_title("ACTIVITY", width, "newest first")]
    recent = sorted(events, key=lambda ev: (ev.created_at, ev.id), reverse=True)[: max(1, limit)]
    if not recent:
        lines.append(clamp_segments((("  (no recent ledger events)", "muted"),), width))
        return lines
    id_w = min(16, max(len(ev.lane_id or "hq") for ev in recent))
    for ev in recent:
        text, style = summarize_event(ev)
        lines.append(
            clamp_segments(
                (
                    (f" {_ago(now - ev.created_at):>4} ", "muted"),
                    (f"{(ev.lane_id or 'hq')[:id_w]:<{id_w}} ", "normal"),
                    (text, style),
                ),
                width,
            )
        )
    return lines


@dataclass
class DashboardFrame:
    """Rendered dashboard body plus the attention items that keys navigate."""

    lines: list[DashLine]
    attention: list[AttentionItem]
    selected_line: int | None


def _fleet_strip(fleet_hosts: Sequence[Mapping[str, Any]], width: int) -> DashLine:
    segs: list[Segment] = [("FLEET ", "header")]
    for idx, host in enumerate(fleet_hosts):
        if idx > 0:
            segs.append(("  ·  ", "divider"))
        name = str(host.get("machine") or host.get("host_name") or "?")
        ok = bool(host.get("ok", False))
        state = str(host.get("state") or ("ok" if ok else "offline"))
        active = int(host.get("active_lanes") or 0)
        alerts = int(host.get("open_alerts") or 0)
        blocked = int(host.get("blocked_lanes") or 0)
        if not ok:
            segs.append((f"{name}({state})", "warn"))
        elif alerts > 0 or blocked > 0:
            segs.append((f"▲{name}:{active}L/{alerts + blocked}!", "error"))
        else:
            segs.append((f"●{name}:{active}L", "accent"))
    return clamp_segments(tuple(segs), width)


def render_dashboard(
    *,
    width: int,
    height: int,
    lanes: Sequence[LaneRecord],
    releases: Sequence[ReleaseRecord],
    progress: Mapping[str, ProgressSnapshot],
    beads_snapshot: Mapping[str, Any],
    stats_report: Mapping[str, Any] | None,
    events: Sequence[EventRecord],
    active_gates: Mapping[str, bool] | None = None,
    wiki_lock: Mapping[str, Any] | None = None,
    wiki_queue: Mapping[str, Any] | None = None,
    agent_statuses: Mapping[str, str] | None = None,
    alerts: Sequence[AlertRecord] | None = None,
    proactive_proposals: Sequence[ProactiveProposalRecord] | None = None,
    fleet_hosts: Sequence[Mapping[str, Any]] | None = None,
    git_freshness: Mapping[str, Any] | None = None,
    ceo_blocked: bool = False,
    ceo_detail: str = "",
    since_label: str = "all",
    selected_attention: int = 0,
    expanded_attention: frozenset[str] = frozenset(),
    max_lanes: int = 4,
    now: float | None = None,
    tz: tzinfo | None = None,
) -> DashboardFrame:
    """Render the full dashboard stream (unscrolled) for a body of `width` x `height`."""
    w = max(20, width)
    ref_now = time.time() if now is None else now
    statuses = dict(agent_statuses or {})
    issues: list[BeadIssue] = list(beads_snapshot.get("issues") or [])
    counts: dict[str, int] = dict(beads_snapshot.get("status_counts") or {})
    active_lanes = sum(1 for ln in lanes if is_lane_slot_active(ln))
    held_lanes = sum(1 for ln in lanes if ln.status == "HELD")
    pending_releases = sum(1 for r in releases if r.status not in RELEASE_SETTLED)

    attention = collect_attention(
        lanes=lanes,
        releases=releases,
        progress=progress,
        alerts=alerts,
        proactive_proposals=proactive_proposals,
        agent_statuses=statuses,
        beads_errors=beads_snapshot.get("errors") or None,
        git_freshness=git_freshness,
        ceo_blocked=ceo_blocked,
        ceo_detail=ceo_detail,
        now=ref_now,
    )
    attention_ids = {it.target_id: it.severity for it in attention if it.kind == "lane"}

    lines: list[DashLine] = []
    if fleet_hosts:
        lines.append(_fleet_strip(fleet_hosts, w))
    att_lines, att_sel = _attention_section(
        attention,
        w,
        selected=selected_attention,
        active_lanes=active_lanes,
        pending_releases=pending_releases,
        open_beads=len(issues),
        expanded_attention=expanded_attention,
        alerts=alerts,
        proactive_proposals=proactive_proposals,
        beads_errors=beads_snapshot.get("errors") or None,
        git_freshness=git_freshness,
        ceo_detail=ceo_detail,
    )
    offset = len(lines)
    lines.extend(att_lines)
    selected_line = (att_sel + offset) if att_sel is not None else None
    lines.append(())
    lines.extend(
        _kpi_section(
            width=w,
            stats_report=stats_report,
            active_lanes=active_lanes,
            held_lanes=held_lanes,
            max_lanes=max_lanes,
            open_beads=len(issues),
            in_progress_beads=int(counts.get("in_progress") or 0),
            since_label=since_label,
        )
    )
    lines.append(())

    remaining = max(6, height - len(lines))
    if w >= TWO_COLUMN_MIN_WIDTH:
        left_w = (w - 3) // 2
        right_w = w - 3 - left_w
        left = _pipeline_section(
            width=left_w,
            lanes=lanes,
            progress=progress,
            agent_statuses=statuses,
            attention_ids=attention_ids,
            now=ref_now,
            tz=tz,
        )
        left.append(())
        left.extend(
            _backlog_section(
                width=left_w,
                beads_snapshot=beads_snapshot,
                lanes=lanes,
                next_limit=max(3, min(8, remaining - len(left) - 6)),
                tz=tz,
            )
        )
        right = _releases_section(
            width=right_w,
            releases=releases,
            active_gates=active_gates or {},
            wiki_lock=wiki_lock,
            stats_report=stats_report,
            limit=4,
            wiki_queue=wiki_queue,
        )
        right.append(())
        act_limit = max(5, remaining - len(right) - 1)
        right.extend(_activity_section(width=right_w, events=events, limit=act_limit, now=ref_now))
        lines.extend(merge_columns(left, right, left_w, right_w))
    else:
        lines.extend(
            _pipeline_section(
                width=w,
                lanes=lanes,
                progress=progress,
                agent_statuses=statuses,
                attention_ids=attention_ids,
                now=ref_now,
                tz=tz,
            )
        )
        lines.append(())
        lines.extend(_backlog_section(width=w, beads_snapshot=beads_snapshot, lanes=lanes, next_limit=3, tz=tz))
        lines.append(())
        lines.extend(
            _releases_section(
                width=w,
                releases=releases,
                active_gates=active_gates or {},
                wiki_lock=wiki_lock,
                stats_report=stats_report,
                limit=3,
                wiki_queue=wiki_queue,
            )
        )
        lines.append(())
        lines.extend(_activity_section(width=w, events=events, limit=8, now=ref_now))

    return DashboardFrame(lines=[clamp_segments(ln, w) if ln else ln for ln in lines], attention=attention, selected_line=selected_line)

