"""JSON snapshot of every factory-hq tab for GUI clients such as the herdr-app `factory-hq` mod."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, is_dataclass
from pathlib import Path
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

from .artifacts import FACTORY_DIR_NAME
from .beads import (
    BeadIssue,
    canonical_repo_name,
    normalize_issue_title_key,
    select_semantic_dedupe_candidates,
)
from .controller import (
    _short_sha_if_hex40,
    decision_target_agent,
    extract_recommended_option,
    format_blocker_decision_card,
    merge_blocker_card_fields,
    normalize_decision_text,
    parse_blocker_card_fields,
    parse_decision_options,
    read_lane_blocker_context,
    read_lane_blocker_fields,
)
from .dashboard import (
    PIPELINE_STAGES,
    AttentionItem,
    collect_attention,
    describe_lane_status,
    is_lane_active,
    is_lane_slot_active,
    lane_pane_statuses,
    summarize_event,
    summarize_lane_statuses,
)
from .fleet import (
    DEFAULT_MAX_LANES,
    FleetConfig,
    RemoteHostSnapshot,
    _normalize_closed_map,
    enrich_fleet_agents,
    merge_beads_snapshots,
    resolve_fleet_max_lanes,
    split_machine_key,
    summarize_fleet_agents,
)
from .agy_watch import summarize_agy_startup_errors
from .kube_watch import KubeWatchConfig
from .ledger import (
    AgentTaskRecord,
    AgyStartupErrorRecord,
    AgyWatchItem,
    AlertRecord,
    EventRecord,
    FactoryLedger,
    LaneRecord,
    PermissionRequestRecord,
    ProactiveProposalRecord,
    ReleaseRecord,
    SkillAttemptTotalRecord,
    SkillEvaluationRecord,
    SkillObservationRecord,
    TokenUsageRecord,
    compute_agent_task_stats,
    compute_model_breakdown,
    extract_alert_bead_refs,
)
from .permissions_stats import compute_permission_stats
from .proactive import (
    ProactiveConfig,
    build_autospawn_repos,
    effective_master_work_lanes,
    effective_worker_auto_lanes,
    effective_worker_work_lanes,
)
from .progress import ProgressSnapshot, resolve_lane_progress
from .releases import (
    DEFAULT_APPROVAL_REMINDER_SECONDS,
    RELEASE_FAILED_STATUSES,
    RELEASE_SETTLED_STATUSES,
    is_release_ci_only,
    is_release_settled,
    ReleasesConfig,
    is_release_approval_stalled,
    is_release_needs_operator_decision,
    read_deploy_log_tail,
    should_auto_deploy_stage,
)

SCHEMA_VERSION = 1
EVENT_FEED_WINDOW_SECONDS = 7 * 86400
EVENT_FEED_LIMIT = 60
DESCRIPTION_LIMIT = 400
STATS_KEYS: tuple[str, ...] = ("filters", "summary", "stages", "verdicts", "failures", "tokens", "permissions", "timeseries", "agent_tasks", "jev")
_PERMISSION_ALERT_SOURCES: frozenset[str] = frozenset({"permission_blocked", "ceo_permission", "proactive_permission"})
_NON_DECISION_ALERT_SOURCES: frozenset[str] = frozenset({"git_freshness", "git_freshness_fallback"})


def _jsonable(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return _jsonable(asdict(value))
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _progress_dict(prog: ProgressSnapshot, *, now: float | None = None) -> dict[str, Any]:
    data = _jsonable(prog)
    data["is_done"] = prog.is_done
    data["is_failed"] = prog.is_failed
    data["is_stalled"] = prog.is_stalled(now=now)
    try:
        data["count_label"] = prog.count_label()
    except Exception:
        data["count_label"] = ""
    return data


def _lane_dict(
    lane: LaneRecord,
    *,
    progress: Mapping[str, ProgressSnapshot],
    agent_statuses: Mapping[str, str],
    attention: Mapping[str, str],
    now: float | None = None,
) -> dict[str, Any]:
    data = lane.to_dict()
    data["active"] = is_lane_slot_active(lane)
    data["held"] = lane.status == "HELD"
    panes = lane_pane_statuses(lane, agent_statuses)
    data["panes"] = [{"role": role, "status": status} for role, status in panes]
    prog = progress.get(lane.lane_id)
    data["progress"] = _progress_dict(prog, now=now) if prog is not None else None
    data["attention"] = attention.get(lane.lane_id)
    meta = describe_lane_status(lane, progress=prog, panes=panes, now=now)
    data["status_meta"] = {
        "code": meta.code,
        "label": meta.label,
        "short": meta.short,
        "icon": meta.icon,
        "tone": meta.tone,
        "bucket": meta.bucket,
        "urgency": meta.urgency,
    }
    return data


def _issue_dict(issue: BeadIssue) -> dict[str, Any]:
    data = _jsonable(issue)
    desc = str(data.get("description") or "")
    data["description"] = desc if len(desc) <= DESCRIPTION_LIMIT else desc[: DESCRIPTION_LIMIT - 1] + "…"
    return data


def _recommended_option_key(recommended: str | None, options: Sequence[tuple[str, str]]) -> str | None:
    if not options:
        return None
    if recommended:
        low = recommended.strip().lower()
        for key, _lbl in options:
            kl = key.lower()
            if low.startswith(f"option {kl}") or low.startswith(f"{kl})") or low.startswith(f"{kl}.") or low == kl:
                return key
    for key, lbl in options:
        if "(recommended)" in lbl.lower() or "[recommended]" in lbl.lower():
            return key
    return None


_UNVERIFIED_TIMEOUT_SOURCES: frozenset[str] = frozenset(
    {
        "proactive_timeout",
        "proactive_fallback",
        "proactive_undelivered",
    }
)


def _alert_decision_richness(source: str, has_options: bool) -> int:
    src = (source or "").strip().lower()
    if src in ("ceo_notify", "proactive_notify", "repo_init_blocked") and has_options:
        return 0
    if src in ("ceo_notify", "proactive_notify", "proactive_stalled", "blocker", "repo_init_blocked"):
        return 1
    return 2


def _coerce_releases_config(
    releases_cfg: ReleasesConfig | Mapping[str, Any] | None,
) -> ReleasesConfig | None:
    if isinstance(releases_cfg, ReleasesConfig):
        return releases_cfg
    if isinstance(releases_cfg, Mapping):
        try:
            reminder_s = max(
                0.0,
                float(releases_cfg.get("approval_reminder_seconds", DEFAULT_APPROVAL_REMINDER_SECONDS)),
            )
        except (TypeError, ValueError):
            reminder_s = DEFAULT_APPROVAL_REMINDER_SECONDS
        return ReleasesConfig(
            auto_deploy_dev=bool(releases_cfg.get("auto_deploy_dev", False)),
            auto_deploy_prod=bool(releases_cfg.get("auto_deploy_prod", False)),
            bypass_risk_gates=bool(releases_cfg.get("bypass_risk_gates", False)),
            auto_remediate_failures=bool(releases_cfg.get("auto_remediate_failures", False)),
            approval_reminder_seconds=reminder_s,
            auto_open_deployments=bool(releases_cfg.get("auto_open_deployments", True)),
        )
    return None


def load_release_events(ledger: FactoryLedger, *, window_s: float = EVENT_FEED_WINDOW_SECONDS, limit: int = 80) -> list[EventRecord]:
    """Load recent release remediation & lifecycle events."""
    since = time.time() - max(60.0, float(window_s))
    out: list[EventRecord] = []
    for kind in (
        "release_remediation_spawned",
        "release_remediation_failed",
        "release_deploy_started",
        "release_deploy_auto_retry",
        "release_deploy_recovered",
        "release_rollout_recovered",
        "release_superseded",
    ):
        try:
            out.extend(ledger.list_events(kind=kind, since=since, limit=limit))
        except Exception:
            continue
    out.sort(key=lambda ev: (ev.created_at, ev.id))
    return out[-limit:]


def build_release_remediations(
    events: Sequence[EventRecord],
    lanes: Sequence[LaneRecord],
) -> dict[str, dict[str, Any]]:
    """Map release_id (and raw release_id) to its latest spawned remediation bead/lane state."""
    lanes_by_id: dict[str, LaneRecord] = {}
    for ln in lanes:
        lanes_by_id[ln.lane_id] = ln
        _, raw_lid = split_machine_key(ln.lane_id)
        if raw_lid:
            lanes_by_id.setdefault(raw_lid, ln)

    attempts_by_rid: dict[str, int] = {}
    latest_by_rid: dict[str, tuple[float, int, dict[str, Any]]] = {}
    for ev in events:
        if ev.kind != "release_remediation_spawned" or not isinstance(ev.payload, dict):
            continue
        p = ev.payload
        rid = str(p.get("release_id") or "").strip()
        raw_rid = str(p.get("raw_release_id") or split_machine_key(rid)[1] or rid).strip()
        if not rid and not raw_rid:
            continue
        lid = str(p.get("lane_id") or ev.lane_id or "").strip()
        ln = lanes_by_id.get(lid) or lanes_by_id.get(split_machine_key(lid)[1])
        entry = {
            "release_id": rid or raw_rid,
            "issue_id": str(p.get("issue_id") or (ln.issue_id if ln else "") or ""),
            "lane_id": (ln.lane_id if ln else lid),
            "lane_status": (ln.status if ln else ""),
            "lane_stage": (ln.stage if ln else ""),
            "lane_active": bool(ln is not None and is_lane_active(ln)),
            "workspace_id": (ln.workspace_id if ln else None),
            "target_repo": str(p.get("target_repo") or (ln.repo_root if ln else "") or ""),
            "target_repo_name": str(p.get("target_repo_name") or (ln.repo_name if ln else "") or ""),
            "target_kind": str(p.get("target_kind") or ""),
            "rationale": str(p.get("rationale") or ""),
            "auto": bool(p.get("auto", False)),
            "machine": str((ln.machine if ln else "") or p.get("machine") or ""),
            "created_at": float(ev.created_at or 0.0),
        }
        for key in {k for k in (rid, raw_rid) if k}:
            attempts_by_rid[key] = attempts_by_rid.get(key, 0) + 1
            prev = latest_by_rid.get(key)
            if prev is None or (ev.created_at, ev.id) >= (prev[0], prev[1]):
                latest_by_rid[key] = (float(ev.created_at or 0.0), int(ev.id or 0), entry)

    out: dict[str, dict[str, Any]] = {}
    for key, (_ts, _eid, entry) in latest_by_rid.items():
        copied = dict(entry)
        copied["attempts"] = attempts_by_rid.get(key, 1)
        out[key] = copied
    return out


def build_deployments_summary(
    release_rows: Sequence[Mapping[str, Any]],
    events: Sequence[EventRecord],
    releases_cfg: ReleasesConfig | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize deployment pipeline health, counts, policy, and recent release events."""
    counts = {
        "total": len(release_rows),
        "in_flight": 0,
        "failed": 0,
        "awaiting": 0,
        "deploying": 0,
        "verifying": 0,
        "ci": 0,
        "deployed": 0,
        "skipped": 0,
        "ci_only": 0,
        "remediating": 0,
        "stalled_approvals": 0,
    }
    for row in release_rows:
        st = str(row.get("status") or "")
        if not is_release_settled(row):
            counts["in_flight"] += 1
        if st in RELEASE_FAILED_STATUSES:
            counts["failed"] += 1
        elif st == "await_deploy_approval":
            counts["awaiting"] += 1
            if row.get("approval_stalled"):
                counts["stalled_approvals"] += 1
        elif st in ("deploying", "watching_autodeploy"):
            counts["deploying"] += 1
        elif st == "verifying_rollout":
            counts["verifying"] += 1
        elif is_release_ci_only(row):
            counts["ci_only"] += 1
        elif st in ("post_merge_ci", "ci_green"):
            counts["ci"] += 1
        elif st == "deployed":
            counts["deployed"] += 1
        elif st == "skipped":
            counts["skipped"] += 1
        rem = row.get("remediation")
        if isinstance(rem, Mapping) and rem.get("lane_active"):
            counts["remediating"] += 1

    seen_ev: set[tuple[str, float, str]] = set()
    rel_events: list[dict[str, Any]] = []
    for ev in reversed(list(events)):
        if not str(ev.kind or "").startswith("release_"):
            continue
        p = ev.payload if isinstance(ev.payload, dict) else {}
        sig = (ev.kind, round(float(ev.created_at or 0.0), 3), str(p.get("release_id") or ev.lane_id or ""))
        if sig in seen_ev:
            continue
        seen_ev.add(sig)
        rel_events.append(_event_dict(ev))
        if len(rel_events) >= 25:
            break

    eff_cfg = _coerce_releases_config(releases_cfg) or ReleasesConfig()
    return {
        "counts": counts,
        "config": eff_cfg.to_dict(),
        "recent_events": rel_events,
    }


def _format_auto_deploy_pause_reason(reason: str) -> str:
    if reason == "stage_on_hold":
        return "stage_on_hold (hold: true in auto-deploy.yaml; bypass_risk_gates is OFF)"
    if reason.startswith("high_risk_flags:"):
        return f"{reason} (bypass_risk_gates is OFF)"
    if reason == "auto_deploy_dev_disabled":
        return "auto_deploy_dev_disabled (dev auto-deploy is OFF in HQ Config)"
    if reason == "auto_deploy_prod_disabled":
        return "auto_deploy_prod_disabled (prod auto-deploy is OFF in HQ Config)"
    return reason


def _flatten_evidence_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return normalize_decision_text(value)
    if isinstance(value, list):
        return "\n".join(f"- {normalize_decision_text(str(x))}" for x in value if normalize_decision_text(str(x)))
    if isinstance(value, Mapping):
        return "\n".join(
            f"{str(k).strip()}: {normalize_decision_text(str(v))}"
            for k, v in value.items()
            if str(k).strip() and normalize_decision_text(str(v))
        )
    return normalize_decision_text(str(value))


def _decision_card_meta(fields: Mapping[str, Any] | None) -> dict[str, str]:
    data = fields if isinstance(fields, Mapping) else {}
    return {
        "pr_url": str(data.get("pr_url") or "").strip(),
        "branch": str(data.get("branch") or "").strip(),
        "sha": _short_sha_if_hex40(data.get("sha")),
        "goal": str(data.get("goal") or "").strip(),
        "risk": str(data.get("risk") or "").strip(),
        "suggested_action": str(data.get("suggested_action") or "").strip(),
        "evidence": _flatten_evidence_text(data.get("evidence")),
    }


def _enrich_blocker_alert_body(
    body_text: str,
    *,
    disk_fields: Mapping[str, Any],
    parsed_body: Mapping[str, Any],
    parsed_opts: list[tuple[str, str]],
    recommended: str,
    lane: LaneRecord,
) -> str:
    missing = any(
        disk_fields.get(k) and not parsed_body.get(k)
        for k in ("goal", "pr_url", "branch", "sha", "evidence", "files_changed", "tests_run", "suggested_action", "risk")
    )
    if not missing and not (not parsed_opts and disk_fields.get("options")):
        if not (not recommended and disk_fields.get("recommended")):
            return body_text
    merged_for_card = merge_blocker_card_fields(
        parsed_body,
        disk_fields,
        {"branch": lane.branch, "sha": _short_sha_if_hex40(lane.base_sha)},
    )
    rebuilt = format_blocker_decision_card(merged_for_card, fallback_summary=lane.blocker_summary)
    if not rebuilt:
        return body_text
    lead_lines: list[str] = []
    rebuilt_low = rebuilt.lower()
    for raw_line in body_text.splitlines():
        s = raw_line.strip()
        if not s:
            if lead_lines:
                break
            continue
        s_low = s.lower()
        if s_low in ("blocked", "needs_user", "needs_ceo", "await_intake"):
            continue
        if s_low in rebuilt_low:
            continue
        if s_low == "options:" or parse_decision_options(s):
            break
        if s_low.startswith("recommended:"):
            continue
        if ":" in s and s.split(":", 1)[0].strip().lower() in (
            "goal",
            "stage",
            "pr",
            "branch",
            "sha",
            "risk",
            "suggested action",
            "evidence",
        ):
            continue
        lead_lines.append(s)
    if lead_lines:
        return "\n".join(lead_lines) + "\n\n" + rebuilt
    return rebuilt


def build_pending_decisions(
    *,
    alerts: Sequence[AlertRecord],
    lanes: Sequence[LaneRecord],
    releases: Sequence[ReleaseRecord] = (),
    releases_cfg: ReleasesConfig | Mapping[str, Any] | None = None,
    closed_issues: Mapping[str, str] | None = None,
    include_unverified_timeouts: bool = False,
    semantic_dedupe_fn: Callable[..., Mapping[str, Any]] | None = None,
    decision_readiness_fn: Callable[..., Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    lane_by_id = {ln.lane_id: ln for ln in lanes}
    rich_ceo_lanes: set[str] = {
        al.lane_id
        for al in alerts
        if al.status == "open" and al.lane_id and al.source == "ceo_notify"
    }
    active_running_issues: set[tuple[str, str]] = set()
    for ln in lanes:
        if is_lane_active(ln) and ln.status not in ("NEEDS_USER", "AWAIT_INTAKE") and ln.issue_id:
            cr = canonical_repo_name(ln.repo_name, ln.repo_root, ln.machine)
            active_running_issues.add((cr, ln.issue_id))
            active_running_issues.add(("", ln.issue_id))

    norm_closed = _normalize_closed_map(closed_issues) if closed_issues else {}
    closed_ids: set[str] = {
        ck.split(":", 1)[1] if ":" in ck else ck
        for ck in norm_closed
    }

    covered_lanes: set[str] = set()
    lane_alert_items: list[dict[str, Any]] = []
    raw_non_lane: list[tuple[int, float, AlertRecord, str, list[tuple[str, str]], str | None, str, str]] = []

    for al in alerts:
        if al.status != "open":
            continue
        if (
            al.source == "ceo_blocked"
            or al.source in _PERMISSION_ALERT_SOURCES
            or al.source in _NON_DECISION_ALERT_SOURCES
        ):
            continue
        if not include_unverified_timeouts and al.source in _UNVERIFIED_TIMEOUT_SOURCES:
            continue
        if al.source == "blocker" and al.lane_id and al.lane_id in rich_ceo_lanes:
            continue
        lane = lane_by_id.get(al.lane_id) if al.lane_id else None
        if al.lane_id:
            covered_lanes.add(al.lane_id)
        body_text = normalize_decision_text(al.body or "")
        disk_fields: dict[str, Any] = {}
        if lane is not None and not lane.machine:
            disk_fields = read_lane_blocker_fields(
                lane.worktree_path,
                fallback_summary=lane.blocker_summary,
                branch=lane.branch,
                base_sha=lane.base_sha,
            )
        parsed_opts = parse_decision_options(body_text)
        recommended = extract_recommended_option(body_text)
        parsed_body = parse_blocker_card_fields(body_text)
        if body_text.lower() in ("", "blocked", "needs_user", "needs_ceo", "await_intake") and lane is not None:
            enriched = read_lane_blocker_context(
                None if lane.machine else lane.worktree_path,
                fallback_summary=lane.blocker_summary,
                branch=lane.branch,
                base_sha=lane.base_sha,
            )
            if enriched:
                body_text = enriched
                parsed_opts = parse_decision_options(body_text)
                recommended = extract_recommended_option(body_text)
                parsed_body = parse_blocker_card_fields(body_text)
        elif al.source == "blocker" and lane is not None and not lane.machine and disk_fields:
            rebuilt = _enrich_blocker_alert_body(
                body_text,
                disk_fields=disk_fields,
                parsed_body=parsed_body,
                parsed_opts=parsed_opts,
                recommended=recommended,
                lane=lane,
            )
            if rebuilt != body_text:
                body_text = rebuilt
                parsed_opts = parse_decision_options(body_text)
                recommended = extract_recommended_option(body_text)
                parsed_body = parse_blocker_card_fields(body_text)
        card_fields = merge_blocker_card_fields(
            parsed_body,
            disk_fields,
            {"branch": lane.branch, "sha": _short_sha_if_hex40(lane.base_sha)} if lane is not None else None,
        )
        card_meta = _decision_card_meta(card_fields)
        parsed_ids, parsed_repo = extract_alert_bead_refs(al.body or "", title=al.title or "")
        eff_issue_id = (al.issue_id or (lane.issue_id if lane else "") or (parsed_ids[0] if parsed_ids else "")).strip()
        eff_repo = (al.repo or (lane.repo_name if lane else "") or parsed_repo or "").strip()
        canon_repo = canonical_repo_name(eff_repo, al.repo_path, al.machine) if (eff_repo or al.repo_path) else ""

        if al.lane_id:
            lane_alert_items.append(
                {
                    "target": al.alert_id,
                    "kind": "alert",
                    "alert_id": al.alert_id,
                    "sibling_alert_ids": [],
                    "lane_id": al.lane_id,
                    "machine": al.machine or (lane.machine if lane else "") or "",
                    "issue_id": eff_issue_id,
                    "repo": eff_repo,
                    "source": al.source,
                    "target_agent": decision_target_agent(al.source, al.lane_id),
                    "lane_status": lane.status if lane else "",
                    "lane_stage": lane.stage if lane else "",
                    "title": al.title,
                    "body": body_text,
                    "options": [{"key": k, "label": lbl} for k, lbl in parsed_opts],
                    "recommended": recommended,
                    "recommended_key": _recommended_option_key(recommended, parsed_opts),
                    **card_meta,
                    "created_at": al.created_at,
                }
            )
            continue

        if eff_issue_id:
            if (canon_repo, eff_issue_id) in active_running_issues or ("", eff_issue_id) in active_running_issues:
                continue
            if norm_closed:
                if canon_repo and f"{canon_repo}:{eff_issue_id}" in norm_closed:
                    continue
                if not canon_repo and eff_issue_id in closed_ids:
                    continue

        richness = _alert_decision_richness(al.source, bool(parsed_opts))
        raw_non_lane.append((richness, -float(al.created_at or 0.0), al, body_text, parsed_opts, recommended, eff_issue_id, canon_repo))

    raw_non_lane.sort(key=lambda row: (row[0], row[1], row[2].alert_id))

    non_lane_items: list[dict[str, Any]] = []
    by_issue_key: dict[tuple[str, str], dict[str, Any]] = {}
    by_title_key: dict[tuple[str, str], dict[str, Any]] = {}
    by_repo_items: dict[str, list[dict[str, Any]]] = {}

    for _rich, _neg_ts, al, body_text, parsed_opts, recommended, eff_issue_id, canon_repo in raw_non_lane:
        norm_t = normalize_issue_title_key(al.title or "")
        matched_parent: dict[str, Any] | None = None
        if eff_issue_id:
            matched_parent = by_issue_key.get((canon_repo, eff_issue_id)) or by_issue_key.get(("", eff_issue_id))
        if matched_parent is None and norm_t:
            matched_parent = by_title_key.get((canon_repo, norm_t))
        if matched_parent is None and semantic_dedupe_fn is not None:
            same_repo = by_repo_items.get(canon_repo) or []
            if same_repo:
                pool = [(it["alert_id"], it["title"], it["body"][:240]) for it in same_repo]
                sem_cands = select_semantic_dedupe_candidates(f"{al.title} {body_text[:240]}", pool, max_candidates=5)
                if sem_cands:
                    try:
                        sem_dec = semantic_dedupe_fn(
                            incoming={
                                "alert_id": al.alert_id,
                                "issue_id": eff_issue_id,
                                "source": al.source,
                                "title": al.title,
                                "summary": body_text[:240],
                            },
                            candidates=sem_cands,
                            repo=canon_repo or (al.repo or ""),
                        )
                        if isinstance(sem_dec, Mapping) and sem_dec.get("is_duplicate"):
                            cid = str(sem_dec.get("canonical_id") or "").strip()
                            matched_parent = next((it for it in same_repo if it["alert_id"] == cid), None)
                    except Exception:
                        matched_parent = None

        if matched_parent is not None:
            sibs = matched_parent.setdefault("sibling_alert_ids", [])
            if al.alert_id not in sibs:
                sibs.append(al.alert_id)
            continue

        if decision_readiness_fn is not None and not parsed_opts and al.source not in ("ceo_notify", "blocker", "proactive_stalled", "repo_init_blocked"):
            try:
                ready_dec = decision_readiness_fn(
                    alert_id=al.alert_id,
                    title=al.title,
                    body=body_text,
                    source=al.source,
                    repo=al.repo or canon_repo,
                    issue_id=eff_issue_id,
                    has_parsed_options=bool(parsed_opts),
                )
                if isinstance(ready_dec, Mapping) and str(ready_dec.get("action") or "") == "route_to_proactive":
                    continue
            except Exception:
                pass

        item = {
            "target": al.alert_id,
            "kind": "alert",
            "alert_id": al.alert_id,
            "sibling_alert_ids": [],
            "lane_id": None,
            "machine": al.machine or "",
            "issue_id": eff_issue_id,
            "repo": al.repo or "",
            "source": al.source,
            "target_agent": decision_target_agent(al.source, None),
            "lane_status": "",
            "lane_stage": "",
            "title": al.title,
            "body": body_text,
            "options": [{"key": k, "label": lbl} for k, lbl in parsed_opts],
            "recommended": recommended,
            "recommended_key": _recommended_option_key(recommended, parsed_opts),
            **_decision_card_meta(parse_blocker_card_fields(body_text)),
            "created_at": al.created_at,
        }
        non_lane_items.append(item)
        if eff_issue_id:
            by_issue_key[(canon_repo, eff_issue_id)] = item
            by_issue_key.setdefault(("", eff_issue_id), item)
        if norm_t:
            by_title_key[(canon_repo, norm_t)] = item
        by_repo_items.setdefault(canon_repo, []).append(item)

    items: list[dict[str, Any]] = list(lane_alert_items) + list(non_lane_items)

    for ln in lanes:
        if ln.status not in ("NEEDS_USER", "AWAIT_INTAKE") or ln.lane_id in covered_lanes:
            continue
        if ln.status == "NEEDS_USER" and str(ln.failure_category or "").strip().lower() == "permission_blocked":
            continue
        ln_disk_fields = (
            {}
            if ln.machine
            else read_lane_blocker_fields(
                ln.worktree_path,
                fallback_summary=ln.blocker_summary,
                branch=ln.branch,
                base_sha=ln.base_sha,
            )
        )
        body_text = read_lane_blocker_context(
            None if ln.machine else ln.worktree_path,
            fallback_summary=ln.blocker_summary,
            branch=ln.branch,
            base_sha=ln.base_sha,
        ) or normalize_decision_text(ln.blocker_summary or "")
        parsed_opts = parse_decision_options(body_text)
        recommended = extract_recommended_option(body_text)
        ln_card_fields = merge_blocker_card_fields(
            ln_disk_fields,
            parse_blocker_card_fields(body_text),
            {"branch": ln.branch, "sha": _short_sha_if_hex40(ln.base_sha)},
        )
        items.append(
            {
                "target": ln.lane_id,
                "kind": "lane",
                "alert_id": None,
                "lane_id": ln.lane_id,
                "machine": ln.machine or "",
                "issue_id": ln.issue_id,
                "repo": ln.repo_name,
                "source": ln.status.lower(),
                "target_agent": "ceo",
                "lane_status": ln.status,
                "lane_stage": ln.stage,
                "title": f"{ln.lane_id} ({ln.status})",
                "body": body_text,
                "options": [{"key": k, "label": lbl} for k, lbl in parsed_opts],
                "recommended": recommended,
                "recommended_key": _recommended_option_key(recommended, parsed_opts),
                **_decision_card_meta(ln_card_fields),
                "created_at": ln.updated_at or ln.created_at,
            }
        )

    # Surface manual deploy approvals (`await_deploy_approval`) persistently in Decisions,
    # keeping only the newest release per `(repo_name, base_branch)` across the fleet.
    latest_release_by_repo: dict[tuple[str, str], ReleaseRecord] = {}
    for rel in releases:
        if not is_release_needs_operator_decision(rel):
            continue
        rkey = (
            (rel.repo_name or "").strip(),
            (rel.base_branch or "main").strip() or "main",
        )
        prev = latest_release_by_repo.get(rkey)
        if prev is None or float(rel.updated_at or rel.created_at or 0.0) > float(prev.updated_at or prev.created_at or 0.0):
            latest_release_by_repo[rkey] = rel

    eff_rel_cfg = _coerce_releases_config(releases_cfg)
    for rel in latest_release_by_repo.values():
        stage = rel.current_stage
        stage_name = str((stage or {}).get("name") or (stage or {}).get("overlay") or "prod").strip()
        tag_label = (rel.tag or rel.commit_sha[:10] or rel.release_id).strip()
        is_failed = rel.status == "deploy_failed"
        stage_hold = bool((stage or {}).get("hold"))
        auto_deploy_reason: str | None = None
        auto_deploy_note = ""
        if not is_failed and stage is not None and eff_rel_cfg is not None:
            eligible, reason = should_auto_deploy_stage(rel, stage, eff_rel_cfg)
            auto_deploy_reason = reason
            if eligible:
                auto_deploy_note = f"Auto-deploy: eligible ({reason}; pending next watcher tick)"
            else:
                auto_deploy_note = f"Auto-deploy paused: {_format_auto_deploy_pause_reason(reason)}"
        risk_str = ", ".join(rel.risk_flags) if rel.risk_flags else ""
        rec_prefix = "" if (rel.risk_flags or is_failed) else "(Recommended) "
        opt1_label = (
            f"Retry deploy {tag_label} to {stage_name}"
            if is_failed
            else f"{rec_prefix}Deploy {tag_label} to {stage_name}"
        )
        opt2_label = f"Skip release {tag_label}"
        body_lines = [
            (
                f"Decision: Deploy of {rel.repo_name} {tag_label} to {stage_name} failed after automatic recovery checks — retry or skip?"
                if is_failed
                else f"Decision: Approve manual deployment of {rel.repo_name} {tag_label} to {stage_name}?"
            ),
            f"Commit: {rel.commit_sha[:12]} ({rel.base_branch})",
            f"CI: {rel.ci_state}",
        ]
        if is_failed and rel.error_summary:
            body_lines.append(f"Error: {rel.error_summary}")
        if rel.rollout_detail:
            body_lines.append(f"Detail: {rel.rollout_detail}")
        if risk_str:
            body_lines.append(f"Risk flags: {risk_str}")
        if stage_hold:
            body_lines.append("Hold: true (stage held in kube-lvl47 auto-deploy.yaml)")
        if auto_deploy_note:
            body_lines.append(auto_deploy_note)
        body_lines.append("Options:")
        body_lines.append(f"1) {opt1_label}")
        body_lines.append(f"2) {opt2_label}")
        if not rel.risk_flags and not is_failed:
            body_lines.append("Recommended: Option 1")
        body_text = "\n".join(body_lines)
        items.append(
            {
                "target": rel.release_id,
                "kind": "release",
                "alert_id": None,
                "release_id": rel.release_id,
                "lane_id": None,
                "machine": rel.machine or "",
                "issue_id": rel.issue_id or "",
                "repo": rel.repo_name,
                "source": "deploy_failed" if is_failed else "await_deploy_approval",
                "target_agent": "deploy",
                "lane_status": rel.status,
                "lane_stage": stage_name,
                "stage_hold": stage_hold,
                "auto_deploy_reason": auto_deploy_reason,
                "title": (
                    f"Retry deploy {rel.repo_name} {tag_label} → {stage_name}"
                    if is_failed
                    else f"Deploy {rel.repo_name} {tag_label} → {stage_name}"
                ),
                "body": body_text,
                "options": [
                    {"key": "1", "label": opt1_label},
                    {"key": "2", "label": opt2_label},
                ],
                "recommended": None if (rel.risk_flags or is_failed) else "Option 1",
                "recommended_key": None if (rel.risk_flags or is_failed) else "1",
                "created_at": rel.updated_at or rel.created_at,
            }
        )

    items.sort(key=lambda d: (0 if d.get("lane_id") else (1 if d.get("kind") == "alert" else 2), -(float(d.get("created_at") or 0.0))))
    return items


def build_recent_decisions(events: Sequence[EventRecord], *, limit: int = 12) -> list[dict[str, Any]]:
    delivered: dict[str, str] = {}
    for ev in events:
        if ev.kind == "human_decision_delivered" and isinstance(ev.payload, dict):
            did = str(ev.payload.get("decision_id") or "").strip()
            if did:
                delivered[did] = str(ev.payload.get("via") or "delivered")
    out: list[dict[str, Any]] = []
    for ev in reversed(list(events)):
        if ev.kind != "human_decision" or not isinstance(ev.payload, dict):
            continue
        p = ev.payload
        did = str(p.get("decision_id") or "").strip()
        via = delivered.get(did, "")
        out.append(
            {
                "decision_id": did,
                "lane_id": ev.lane_id or p.get("lane_id") or "",
                "alert_id": str(p.get("alert_id") or ""),
                "target_agent": str(p.get("target_agent") or "ceo"),
                "option": p.get("option"),
                "decision": str(p.get("decision") or ""),
                "title": str(p.get("title") or ""),
                "actor": str(p.get("actor") or "operator"),
                "created_at": ev.created_at,
                "delivered": bool(via),
                "delivery_via": via or ("skipped" if p.get("notify_ceo") is False else "queued"),
            }
        )
        if len(out) >= limit:
            break
    return out


LANE_DECISION_WINDOW_SECONDS = 6 * 3600
_LANE_DECISION_WAITING = frozenset({"NEEDS_USER", "AWAIT_INTAKE"})
_LANE_DECISION_WITH_CEO = frozenset({"NEEDS_CEO", "HELD", "BLOCKED_LANE", "WAIT_WIKI_LOCK"})
_LANE_DECISION_TERMINAL = frozenset({"DONE", "CLEANED", "CANCELLED"})


def load_decision_events(ledger: FactoryLedger, *, window_s: float = LANE_DECISION_WINDOW_SECONDS) -> list[EventRecord]:
    """Load `human_decision` and `human_decision_delivered` events without the generic event-feed limit."""
    since = time.time() - max(60.0, float(window_s))
    evs = list(ledger.list_events(kind="human_decision", since=since))
    evs.extend(ledger.list_events(kind="human_decision_delivered", since=since))
    evs.sort(key=lambda ev: (ev.created_at, ev.id))
    return evs


def merge_decision_events(*groups: Sequence[EventRecord]) -> list[EventRecord]:
    seen: set[tuple[str, str]] = set()
    out: list[EventRecord] = []
    for group in groups:
        for ev in group:
            if ev.kind not in ("human_decision", "human_decision_delivered") or not isinstance(ev.payload, dict):
                continue
            did = str(ev.payload.get("decision_id") or "").strip()
            key = (ev.kind, did or f"id:{ev.id}")
            if key in seen:
                continue
            seen.add(key)
            out.append(ev)
    out.sort(key=lambda ev: (ev.created_at, ev.id))
    return out


def _lane_match_key(lane_id: str, machine: str = "") -> tuple[str, str]:
    m, raw = split_machine_key(lane_id or "")
    return ((machine or m or "").strip(), raw.strip())


def build_lane_decision_states(
    events: Sequence[EventRecord],
    lanes: Sequence[LaneRecord],
    *,
    now: float | None = None,
    window_s: float = LANE_DECISION_WINDOW_SECONDS,
) -> dict[str, dict[str, Any]]:
    """Map lane id to the follow-up state of its latest operator decision: queued, with_agent or in_work."""
    ref_now = time.time() if now is None else now
    cutoff = ref_now - max(60.0, float(window_s))
    delivered: dict[str, tuple[str, float]] = {}
    for ev in events:
        if ev.kind == "human_decision_delivered" and isinstance(ev.payload, dict):
            did = str(ev.payload.get("decision_id") or "").strip()
            if did:
                delivered[did] = (str(ev.payload.get("via") or "delivered"), float(ev.created_at or 0.0))
    latest: dict[tuple[str, str], EventRecord] = {}
    for ev in events:
        if ev.kind != "human_decision" or not isinstance(ev.payload, dict):
            continue
        if float(ev.created_at or 0.0) < cutoff:
            continue
        raw_lane = str(ev.lane_id or ev.payload.get("lane_id") or "").strip()
        if not raw_lane:
            continue
        key = _lane_match_key(raw_lane, str(ev.payload.get("machine") or ""))
        prev = latest.get(key)
        if prev is None or (ev.created_at, ev.id) >= (prev.created_at, prev.id):
            latest[key] = ev
    if not latest:
        return {}

    out: dict[str, dict[str, Any]] = {}
    for ln in lanes:
        ev = latest.get(_lane_match_key(ln.lane_id, ln.machine or ""))
        if ev is None or ln.status in _LANE_DECISION_TERMINAL:
            continue
        p = ev.payload
        did = str(p.get("decision_id") or "").strip()
        target = str(p.get("target_agent") or "ceo").strip().lower() or "ceo"
        decided_at = float(ev.created_at or 0.0)
        via, delivered_at = delivered.get(did, ("", 0.0))
        lane_upd = float(ln.updated_at or 0.0)
        if not via:
            if p.get("notify_ceo") is False:
                continue
            state, label, tone = "queued", f"◌ DEC queued→{target.upper()}", "warn"
        elif ln.status in _LANE_DECISION_WAITING:
            if lane_upd > max(decided_at, delivered_at) + 5.0:
                continue
            state, label, tone = "with_agent", f"✓ DEC sent→{target.upper()}", "accent"
        elif ln.status in _LANE_DECISION_WITH_CEO:
            state, label, tone = "with_agent", f"✓ DEC sent→{target.upper()}", "accent"
        else:
            state, label, tone = "in_work", "▶ DEC in work", "header"
        out[ln.lane_id] = {
            "decision_id": did,
            "state": state,
            "label": label,
            "tone": tone,
            "target_agent": target,
            "via": via or "queued",
            "option": str(p.get("option") or ""),
            "decision": str(p.get("decision") or "").splitlines()[0] if p.get("decision") else "",
            "decided_at": decided_at,
            "delivered_at": delivered_at or None,
        }
    return out


def _event_dict(ev: EventRecord) -> dict[str, Any]:
    text, style = summarize_event(ev)
    return {"id": ev.id, "lane_id": ev.lane_id, "kind": ev.kind, "created_at": ev.created_at, "text": text, "style": style}


def _kpis(
    stats_report: Mapping[str, Any] | None,
    *,
    active_lanes: int,
    held_lanes: int = 0,
    max_lanes: int,
    status_counts: Mapping[str, int],
    open_alerts: int,
    agent_summary: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    summary = (stats_report or {}).get("summary") or {}
    ts = (stats_report or {}).get("timeseries") or {}
    tok_buckets = ts.get("tokens_over_time") or []
    known_costs = [float(b["cost_usd"]) for b in tok_buckets if b.get("cost_usd") is not None]
    esc = summary.get("escalations") or {}
    ag_sum = agent_summary or {}
    return {
        "active_lanes": active_lanes,
        "held_lanes": held_lanes,
        "max_lanes": max_lanes,
        "open_beads": int(status_counts.get("open", 0)),
        "in_progress_beads": int(status_counts.get("in_progress", 0)),
        "blocked_beads": int(status_counts.get("blocked", 0)),
        "open_alerts": open_alerts,
        "total_lanes": int(summary.get("total_lanes") or 0),
        "completed_lanes": int(summary.get("completed_lanes") or 0),
        "completion_rate": summary.get("completion_rate"),
        "first_pass_rate": (summary.get("first_pass") or {}).get("rate"),
        "avg_repair_rounds": (summary.get("repairs") or {}).get("avg_rounds"),
        "lead_time_p50": (summary.get("lead_time_seconds") or {}).get("median"),
        "ceo_wakes": int(esc.get("ceo_wakes") or 0),
        "human_escalations": int(esc.get("human_escalations") or 0),
        "tokens_total": sum(int(b.get("total_tokens") or 0) for b in tok_buckets),
        "cost_usd": sum(known_costs) if known_costs else None,
        "failure_rate": ((stats_report or {}).get("failures") or {}).get("failure_rate"),
        "agents_working": int(ag_sum.get("working") or 0),
        "agents_online": int(ag_sum.get("online") or 0),
        "agents_hosts_online": int(ag_sum.get("hosts_online") or 0),
    }


def build_config_snapshot(
    *,
    proactive_cfg: ProactiveConfig,
    fleet_cfg: FleetConfig,
    kube_watch_cfg: KubeWatchConfig | None = None,
    thinker_watch_cfg: Any = None,
    dispatcher_cfg: Any = None,
    niche_research_cfg: Mapping[str, Any] | Any = None,
    releases_cfg: ReleasesConfig | None = None,
    gates: Mapping[str, bool] | None = None,
    fleet_hosts: Sequence[Mapping[str, Any]] = (),
    lanes: Sequence[LaneRecord] = (),
) -> dict[str, Any]:
    """Assemble unified HQ/proactive/worker/kube-watch/gates configuration payload."""
    local_host = fleet_cfg.resolved_host_name()
    local_active = sum(1 for ln in lanes if not (ln.machine or "").strip() and is_lane_slot_active(ln))
    local_held = sum(1 for ln in lanes if not (ln.machine or "").strip() and ln.status == "HELD")
    local_max = fleet_cfg.resolved_max_lanes()
    local_held_cap = fleet_cfg.resolved_max_held_lanes(max_lanes=local_max)

    hosts: list[dict[str, Any]] = [
        {
            "host": local_host,
            "role": fleet_cfg.role,
            "is_local": True,
            "online": True,
            "state": "local",
            "active_lanes": local_active,
            "held_lanes": local_held,
            "max_lanes": local_max,
            "max_held_lanes": local_held_cap,
            "max_held_lanes_override": fleet_cfg.max_held_lanes,
            "auto_lanes": proactive_cfg.master_max_auto_lanes,
            "auto_lanes_override": proactive_cfg.master_max_auto_lanes,
            "work_lanes": effective_master_work_lanes(proactive_cfg),
            "work_lanes_override": proactive_cfg.master_max_work_lanes,
            "master_spawn_policy": proactive_cfg.master_spawn_policy,
        }
    ]

    snap_by_host: dict[str, Mapping[str, Any]] = {}
    worker_names: list[str] = []
    for entry in fleet_hosts or ():
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("machine") or entry.get("host_name") or "").strip()
        if not name or name == local_host:
            continue
        snap_by_host[name] = entry
        if name not in worker_names:
            worker_names.append(name)
    for name in (
        *fleet_cfg.machines,
        *proactive_cfg.worker_auto_lanes.keys(),
        *proactive_cfg.worker_work_lanes.keys(),
        *([proactive_cfg.preferred_worker] if proactive_cfg.preferred_worker else ()),
    ):
        cleaned = str(name or "").strip()
        if cleaned and cleaned != local_host and cleaned not in worker_names:
            worker_names.append(cleaned)

    for mach in worker_names:
        snap = snap_by_host.get(mach)
        online = bool(snap.get("ok")) if snap is not None else False
        state = str(snap.get("state") or ("connected" if online else "offline")) if snap is not None else "offline"
        role = str(snap.get("role") or "worker") if snap is not None else "worker"
        w_active = (
            int(snap.get("active_lanes"))
            if (snap is not None and snap.get("active_lanes") is not None)
            else sum(1 for ln in lanes if (ln.machine or "").strip() == mach and is_lane_slot_active(ln))
        )
        w_held = (
            int(snap.get("held_lanes"))
            if (snap is not None and snap.get("held_lanes") is not None)
            else sum(1 for ln in lanes if (ln.machine or "").strip() == mach and ln.status == "HELD")
        )
        raw_max = snap.get("max_lanes") if snap is not None else None
        w_max = int(raw_max) if (raw_max is not None and not isinstance(raw_max, bool)) else None
        raw_held_cap = snap.get("max_held_lanes") if snap is not None else None
        if raw_held_cap is not None and not isinstance(raw_held_cap, bool):
            w_held_cap: int | None = None if int(raw_held_cap) <= 0 else int(raw_held_cap)
            w_held_override: int | None = int(raw_held_cap)
        else:
            w_held_cap = max(2, w_max) if (w_max is not None and w_max > 0) else None
            w_held_override = None
        hosts.append(
            {
                "host": mach,
                "role": role,
                "is_local": False,
                "online": online,
                "state": state,
                "active_lanes": w_active,
                "held_lanes": w_held,
                "max_lanes": w_max,
                "max_held_lanes": w_held_cap,
                "max_held_lanes_override": w_held_override,
                "auto_lanes": effective_worker_auto_lanes(proactive_cfg, mach),
                "auto_lanes_override": proactive_cfg.worker_auto_lanes.get(mach),
                "work_lanes": effective_worker_work_lanes(proactive_cfg, mach),
                "work_lanes_override": proactive_cfg.worker_work_lanes.get(mach),
            }
        )

    fleet_out = fleet_cfg.to_dict()
    fleet_out["resolved_max_lanes"] = local_max
    fleet_out["resolved_max_held_lanes"] = local_held_cap

    kube_out: dict[str, Any] | None = None
    if kube_watch_cfg is not None:
        kube_out = {
            "enabled": kube_watch_cfg.enabled,
            "paused": kube_watch_cfg.paused,
            "mode": kube_watch_cfg.mode,
            "clusters": list(kube_watch_cfg.clusters),
            "watch_alerts": kube_watch_cfg.watch_alerts,
            "watch_renovate": kube_watch_cfg.watch_renovate,
            "watch_cves": kube_watch_cfg.watch_cves,
            "auto_close_resolved_alerts": kube_watch_cfg.auto_close_resolved_alerts,
            "use_jev": kube_watch_cfg.use_jev,
            "use_flash": kube_watch_cfg.use_flash,
            "max_beads_per_tick": kube_watch_cfg.max_beads_per_tick,
            "sync_dolt": kube_watch_cfg.sync_dolt,
            "alert_poll_interval_s": kube_watch_cfg.alert_poll_interval_s,
            "renovate_poll_interval_s": kube_watch_cfg.renovate_poll_interval_s,
            "cve_poll_interval_s": kube_watch_cfg.cve_poll_interval_s,
            "flap_window_s": kube_watch_cfg.flap_window_s,
            "flap_cooldown_s": kube_watch_cfg.flap_cooldown_s,
            "flap_threshold": kube_watch_cfg.flap_threshold,
            "flap_action": kube_watch_cfg.flap_action,
        }

    rel_out = (releases_cfg or ReleasesConfig()).to_dict()

    out: dict[str, Any] = {
        "proactive": proactive_cfg.to_dict(),
        "fleet": fleet_out,
        "kube_watch": kube_out,
        "releases": rel_out,
        "gates": dict(gates or {}),
        "hosts": hosts,
    }
    if thinker_watch_cfg is not None:
        tw_out = thinker_watch_cfg.to_dict() if hasattr(thinker_watch_cfg, "to_dict") else dict(thinker_watch_cfg)
        if isinstance(tw_out, dict):
            tw_out = {k: v for k, v in tw_out.items() if "token" not in str(k).lower() or k == "token_configured"}
        out["thinker_watch"] = tw_out
    if dispatcher_cfg is not None:
        dp_out = dispatcher_cfg.to_dict() if hasattr(dispatcher_cfg, "to_dict") else dict(dispatcher_cfg)
        if isinstance(dp_out, dict):
            dp_out = {k: v for k, v in dp_out.items() if "token" not in str(k).lower()}
        out["dispatcher"] = dp_out
    if niche_research_cfg is not None:
        nr_out = niche_research_cfg.to_dict() if hasattr(niche_research_cfg, "to_dict") else dict(niche_research_cfg)
        if isinstance(nr_out, dict):
            nr_out = {k: v for k, v in nr_out.items() if "token" not in str(k).lower() or k == "token_configured"}
        out["niche_research"] = nr_out
    return out


def _filter_lanes_for_stats(
    lanes: Sequence[LaneRecord],
    *,
    since: float | None = None,
    repo: str | None = None,
) -> list[LaneRecord]:
    matched: list[LaneRecord]
    if repo is not None:
        resolved_repo = str(Path(str(repo)).resolve())
        matched = [
            ln
            for ln in lanes
            if ln.repo_name == repo or ln.repo_root == resolved_repo or ln.repo_root == repo
        ]
    else:
        matched = list(lanes)
    if since is not None:
        return [ln for ln in matched if ln.created_at >= since]
    return matched


def _resolve_stats_model_breakdown(
    stats_report: Mapping[str, Any],
    lanes: Sequence[LaneRecord],
) -> list[dict[str, Any]]:
    raw_breakdowns = stats_report.get("breakdowns")
    existing = (
        list(raw_breakdowns.get("model") or [])
        if isinstance(raw_breakdowns, Mapping) and isinstance(raw_breakdowns.get("model"), list)
        else []
    )
    if existing and isinstance(existing[0], Mapping) and "upgraded_to" in existing[0]:
        return existing
    if any(
        isinstance(ln.pipeline_meta, Mapping) and str(ln.pipeline_meta.get("initial_builder_model") or "").strip()
        for ln in lanes
    ):
        filters = stats_report.get("filters") if isinstance(stats_report.get("filters"), Mapping) else {}
        filtered = _filter_lanes_for_stats(
            lanes,
            since=filters.get("since"),
            repo=filters.get("repo"),
        )
        return compute_model_breakdown(filtered)
    return existing


def build_hq_snapshot(
    *,
    beads_snapshot: Mapping[str, Any],
    lanes: Sequence[LaneRecord],
    releases: Sequence[ReleaseRecord],
    events: Sequence[EventRecord],
    alerts: Sequence[AlertRecord],
    proactive_proposals: Sequence[ProactiveProposalRecord] | None = None,
    stats_report: Mapping[str, Any] | None,
    skills_report: Mapping[str, Any] | None = None,
    progress: Mapping[str, ProgressSnapshot] | None = None,
    agent_statuses: Mapping[str, str] | None = None,
    wiki_lock: Mapping[str, Any] | None = None,
    wiki_queue: Mapping[str, Any] | None = None,
    wiki_hub: Mapping[str, Any] | None = None,
    git_freshness: Mapping[str, Any] | None = None,
    gates: Mapping[str, bool] | None = None,
    fleet_hosts: Sequence[Mapping[str, Any]] | None = None,
    proactive_summary: Mapping[str, Any] | None = None,
    dispatcher_summary: Mapping[str, Any] | None = None,
    niche_research_summary: Mapping[str, Any] | None = None,
    config_summary: Mapping[str, Any] | None = None,
    ceo_blocked: bool = False,
    ceo_detail: str = "",
    permission_requests: Sequence[PermissionRequestRecord] | None = None,
    agy_watch_items: Sequence[AgyWatchItem] | None = None,
    agy_startup_errors: Sequence[AgyStartupErrorRecord] | None = None,
    max_lanes: int = DEFAULT_MAX_LANES,
    since: str = "all",
    errors: Mapping[str, str] | None = None,
    now: float | None = None,
    decision_events: Sequence[EventRecord] | None = None,
    release_events: Sequence[EventRecord] | None = None,
    closed_lane_ids: Iterable[str] | None = None,
    live_agents: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble a pure JSON-serializable snapshot of Dash, Beads, Stats, Lanes, Graphs, Releases and Skills."""
    ref_now = time.time() if now is None else now
    prog_map = dict(progress or {})
    statuses = dict(agent_statuses or {})
    issues: list[BeadIssue] = list(beads_snapshot.get("issues") or [])
    status_counts = dict(beads_snapshot.get("status_counts") or {})
    beads_errors = dict(beads_snapshot.get("errors") or {})
    active_lane_issues = {ln.issue_id for ln in lanes if is_lane_active(ln)}
    active_proposals = [
        p
        for p in (proactive_proposals or ())
        if p.status == "pending" and p.issue_id not in active_lane_issues
    ]
    rel_cfg_raw = config_summary.get("releases") if isinstance(config_summary, Mapping) else None
    eff_rel_cfg = _coerce_releases_config(rel_cfg_raw)
    all_rel_events = list(release_events or ()) + [ev for ev in events if str(ev.kind or "").startswith("release_")]
    all_rel_events.sort(key=lambda ev: (ev.created_at, ev.id))
    remediations_by_rel = build_release_remediations(all_rel_events, lanes)
    stage_entered_by_rel: dict[str, float] = {}
    for ev in all_rel_events:
        if ev.kind not in ("release_stage_entered", "release_recheck"):
            continue
        payload = ev.payload if isinstance(ev.payload, Mapping) else {}
        ev_rid = str(payload.get("release_id") or "").strip()
        if not ev_rid:
            continue
        ev_ts = float(ev.created_at or 0.0)
        for key in (ev_rid, split_machine_key(ev_rid)[1] or ev_rid):
            if ev_ts > stage_entered_by_rel.get(key, 0.0):
                stage_entered_by_rel[key] = ev_ts

    reminder_s = eff_rel_cfg.approval_reminder_seconds if eff_rel_cfg is not None else DEFAULT_APPROVAL_REMINDER_SECONDS
    attention: list[AttentionItem] = collect_attention(
        lanes=lanes,
        releases=releases,
        progress=prog_map,
        alerts=alerts,
        proactive_proposals=active_proposals,
        agent_statuses=statuses,
        beads_errors=beads_errors,
        git_freshness=git_freshness,
        ceo_blocked=ceo_blocked,
        ceo_detail=ceo_detail,
        approval_reminder_seconds=reminder_s,
        stage_entered_by_rel=stage_entered_by_rel,
        now=ref_now,
    )
    attention_by_lane: dict[str, str] = {}
    for item in attention:
        if item.tab == "lanes" and item.target_id not in attention_by_lane:
            attention_by_lane[item.target_id] = item.severity

    dec_events = merge_decision_events(decision_events or (), events)
    lane_decisions = build_lane_decision_states(dec_events, lanes, now=ref_now)
    lane_rows = [_lane_dict(ln, progress=prog_map, agent_statuses=statuses, attention=attention_by_lane, now=ref_now) for ln in lanes]
    for row in lane_rows:
        row["decision"] = lane_decisions.get(str(row.get("lane_id") or ""))
    lane_rows.sort(key=lambda d: (not (d["active"] or d["held"]), not d["active"], -(d.get("updated_at") or 0.0)))
    active_count = sum(1 for d in lane_rows if d["active"])
    held_count = sum(1 for d in lane_rows if d["held"])
    lane_summary = summarize_lane_statuses(lanes, progress=prog_map, agent_statuses=statuses, now=ref_now)
    occupancy = dict(lane_summary.get("stage_occupancy") or {st: 0 for st in PIPELINE_STAGES})

    release_rows: list[dict[str, Any]] = []
    for r in releases:
        rd = _jsonable(r)
        raw_rid = split_machine_key(r.release_id)[1] or r.release_id
        rd["remediation"] = remediations_by_rel.get(r.release_id) or remediations_by_rel.get(raw_rid)
        if r.status not in RELEASE_SETTLED_STATUSES and r.deploy_log_path and not r.machine:
            tail = read_deploy_log_tail(r.deploy_log_path, max_lines=25, max_chars=2500)
            if tail:
                rd["deploy_log_tail"] = tail
        if r.status == "await_deploy_approval":
            stage_entered_ts = stage_entered_by_rel.get(r.release_id) or stage_entered_by_rel.get(raw_rid)
            stalled, wait_s = is_release_approval_stalled(
                r,
                now=ref_now,
                reminder_seconds=reminder_s,
                stage_entered_at=stage_entered_ts,
            )
            rd["stage_hold"] = bool((r.current_stage or {}).get("hold"))
            rd["stage_entered_at"] = stage_entered_ts
            rd["approval_wait_seconds"] = round(wait_s, 1)
            rd["approval_stalled"] = bool(stalled)
            if r.current_stage is not None and eff_rel_cfg is not None:
                eligible, reason = should_auto_deploy_stage(r, r.current_stage, eff_rel_cfg)
                rd["auto_deploy_eligible"] = bool(eligible)
                rd["auto_deploy_reason"] = reason
        release_rows.append(rd)
    release_rows.sort(key=lambda d: -(d.get("updated_at") or d.get("created_at") or 0.0))
    deployments_summary = build_deployments_summary(release_rows, all_rel_events, rel_cfg_raw)

    proactive_out = _jsonable(proactive_summary) if proactive_summary is not None else None
    if isinstance(proactive_out, dict):
        proactive_out.setdefault("pending_proposals", len(active_proposals))

    if isinstance(proactive_out, dict):
        eff_pcfg = ProactiveConfig(
            enabled=bool(proactive_out.get("enabled", False)),
            paused=bool(proactive_out.get("paused", False)),
            mode=str(proactive_out.get("mode") or "propose_and_labeled"),
            allow_repos=tuple(str(r) for r in (proactive_out.get("allow_repos") or ()) if str(r or "").strip()),
            disabled_repos=tuple(str(r) for r in (proactive_out.get("disabled_repos") or ()) if str(r or "").strip()),
            repo_priority=tuple(str(r) for r in (proactive_out.get("repo_priority") or ()) if str(r or "").strip()),
            master_allow_repos=tuple(str(r) for r in (proactive_out.get("master_allow_repos") or ()) if str(r or "").strip()),
        )
    else:
        eff_pcfg = ProactiveConfig()
    autospawn_repos = build_autospawn_repos(
        eff_pcfg,
        beads_snapshot=beads_snapshot,
        lanes=lanes,
        releases=releases,
    )

    decisions_rows = build_pending_decisions(
        alerts=alerts,
        lanes=lanes,
        releases=releases,
        releases_cfg=rel_cfg_raw,
        closed_issues=beads_snapshot.get("closed_issues"),
    )
    recent_decisions_rows = build_recent_decisions(dec_events)

    closed_perm_lane_ids: set[str] = {
        ln.lane_id for ln in lanes if ln.status in ("CLEANED", "CANCELLED")
    }
    if closed_lane_ids is not None:
        closed_perm_lane_ids.update(str(lid) for lid in closed_lane_ids if lid)

    open_perm_rows: list[dict[str, Any]] = []
    seen_perm_ids: set[str] = set()
    for req in permission_requests or ():
        if req.status != "open":
            continue
        if req.lane_id and req.lane_id in closed_perm_lane_ids:
            continue
        if req.request_id in seen_perm_ids:
            continue
        seen_perm_ids.add(req.request_id)
        d = req.to_dict()
        d["wait_seconds"] = round(max(0.0, ref_now - float(req.requested_at or ref_now)), 1)
        open_perm_rows.append(d)
    open_perm_rows.sort(key=lambda item: float(item.get("requested_at") or 0.0))

    ceo_permission = any(
        r.get("role") == "ceo" for r in open_perm_rows
    ) or any(
        al.status == "open" and al.source == "ceo_permission" for al in alerts
    )
    proactive_permission = any(
        r.get("role") == "proactive" for r in open_perm_rows
    ) or any(
        al.status == "open" and al.source == "proactive_permission" for al in alerts
    )
    if isinstance(proactive_out, dict):
        proactive_out["permission_blocked"] = bool(proactive_permission)

    enriched_agents = enrich_fleet_agents(live_agents or (), lanes)
    agent_summary = summarize_fleet_agents(enriched_agents)

    return {
        "schema": SCHEMA_VERSION,
        "generated_at": ref_now,
        "since": since,
        "max_lanes": max_lanes,
        "ceo": {"blocked": bool(ceo_blocked), "permission": bool(ceo_permission), "detail": ceo_detail or ""},
        "permission_blocks": open_perm_rows,
        "agents": enriched_agents,
        "agent_summary": agent_summary,
        "kpis": _kpis(
            stats_report,
            active_lanes=active_count,
            held_lanes=held_count,
            max_lanes=max_lanes,
            status_counts=status_counts,
            open_alerts=len(alerts),
            agent_summary=agent_summary,
        ),
        "attention": [_jsonable(a) for a in attention],
        "decisions": decisions_rows,
        "recent_decisions": recent_decisions_rows,
        "lane_decisions": lane_decisions,
        "pipeline": {"stages": list(PIPELINE_STAGES), "occupancy": occupancy},
        "lane_summary": lane_summary,
        "lanes": lane_rows,
        "releases": release_rows,
        "deployments": deployments_summary,
        "beads": {
            "repos_scanned": beads_snapshot.get("repos_scanned", 0),
            "repos_with_beads": beads_snapshot.get("repos_with_beads", 0),
            "status_counts": status_counts,
            "errors": beads_errors,
            "issues": [_issue_dict(i) for i in issues],
        },
        "events": [_event_dict(ev) for ev in reversed(list(events))],
        "alerts": [a.to_dict() for a in alerts],
        "proactive_proposals": [p.to_dict() for p in active_proposals],
        "stats": (
            {
                **{k: _jsonable(stats_report.get(k)) for k in STATS_KEYS},
                "model_breakdown": _jsonable(_resolve_stats_model_breakdown(stats_report, lanes)),
            }
            if stats_report
            else None
        ),
        "skills": _jsonable(skills_report) if skills_report is not None else None,
        "wiki_lock": _jsonable(wiki_lock) if wiki_lock else None,
        "wiki_queue": _jsonable(wiki_queue) if wiki_queue is not None else None,
        "wiki_hub": _jsonable(wiki_hub) if wiki_hub is not None else None,
        "git_freshness": _jsonable(git_freshness) if git_freshness is not None else None,
        "gates": dict(gates or {}),
        "fleet": [_jsonable(h) for h in (fleet_hosts or ())],
        "agy_watch": {
            "host_states": [
                item.to_dict() for item in (agy_watch_items or ()) if item.source_type == "agy_host_state"
            ],
            "open_items": [
                item.to_dict()
                for item in (agy_watch_items or ())
                if item.source_type != "agy_host_state" and item.status == "open"
            ],
            "startup_errors_24h": summarize_agy_startup_errors(
                list(agy_startup_errors or ()),
                now=ref_now,
                window_s=86400.0,
                recent_limit=10,
            ),
        },
        "proactive": proactive_out,
        "dispatcher": _jsonable(dispatcher_summary) if dispatcher_summary is not None else None,
        "niche_research": _jsonable(niche_research_summary) if niche_research_summary is not None else None,
        "autospawn_repos": autospawn_repos,
        "config": _jsonable(config_summary) if config_summary is not None else None,
        "errors": dict(errors or {}),
    }


def collect_hq_snapshot(
    *,
    beads_fn: Callable[[], Mapping[str, Any]],
    ledger: FactoryLedger,
    since: str = "all",
    stats_fn: Callable[[float | None], Mapping[str, Any] | None] | None = None,
    stats_with_lanes_fn: Callable[[float | None, Sequence[LaneRecord]], Mapping[str, Any] | None] | None = None,
    stats_with_fleet_fn: Callable[[float | None, Sequence[LaneRecord], Sequence[TokenUsageRecord]], Mapping[str, Any] | None] | None = None,
    skills_fn: Callable[[float | None], Mapping[str, Any] | None] | None = None,
    skills_with_fleet_fn: Callable[
        [
            float | None,
            Sequence[SkillObservationRecord],
            Sequence[SkillAttemptTotalRecord],
            Sequence[SkillEvaluationRecord],
        ],
        Mapping[str, Any] | None,
    ]
    | None = None,
    gates_fn: Callable[[], Mapping[str, bool]] | None = None,
    agents_fn: Callable[[], tuple[Mapping[str, str], bool, str]] | None = None,
    live_agents_fn: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
    fleet_snapshots_fn: Callable[[], Sequence[RemoteHostSnapshot]] | None = None,
    proactive_fn: Callable[[Sequence[RemoteHostSnapshot]], Mapping[str, Any] | None] | None = None,
    config_fn: Callable[[Sequence[RemoteHostSnapshot], Sequence[LaneRecord], Mapping[str, bool]], Mapping[str, Any] | None] | None = None,
    wiki_queue_fn: Callable[[], Mapping[str, Any] | None] | None = None,
    wiki_hub_fn: Callable[[], Mapping[str, Any] | None] | None = None,
    git_freshness_fn: Callable[[], Mapping[str, Any] | None] | None = None,
    niche_research_fn: Callable[[], Mapping[str, Any] | None] | None = None,
    parse_since_fn: Callable[[str], float | None] | None = None,
    max_lanes: int = DEFAULT_MAX_LANES,
    is_master: bool = False,
    active_only_lanes: bool = False,
) -> dict[str, Any]:
    """Gather live sources best-effort, recording failures in `errors` instead of raising."""
    errors: dict[str, str] = {}

    def _try(name: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception as exc:
            errors[name] = f"{type(exc).__name__}: {exc}"
            return default

    since_ts = parse_since_fn(since) if parse_since_fn is not None else None

    async_tasks: dict[str, Callable[[], Any]] = {}
    if beads_fn is not None:
        async_tasks["beads"] = beads_fn
    if fleet_snapshots_fn is not None:
        async_tasks["fleet"] = lambda: list(fleet_snapshots_fn() or [])
    if agents_fn is not None:
        async_tasks["agents"] = agents_fn
    if live_agents_fn is not None:
        async_tasks["live_agents"] = lambda: list(live_agents_fn() or [])
    if wiki_hub_fn is not None:
        async_tasks["wiki_hub"] = wiki_hub_fn
    if git_freshness_fn is not None:
        async_tasks["git_freshness"] = git_freshness_fn

    async_results: dict[str, Any] = {}
    if len(async_tasks) > 1:
        with ThreadPoolExecutor(max_workers=min(6, len(async_tasks))) as pool:
            futs = {name: pool.submit(_try, name, fn, None) for name, fn in async_tasks.items()}
            for name, fut in futs.items():
                async_results[name] = fut.result()
    else:
        for name, fn in async_tasks.items():
            async_results[name] = _try(name, fn, None)

    beads_snapshot = async_results.get("beads") if isinstance(async_results.get("beads"), Mapping) else {}
    all_local_lanes = list(_try("lanes", lambda: ledger.list_lanes(active_only=False), []))
    closed_lane_ids: set[str] = {
        ln.lane_id for ln in all_local_lanes if ln.status in ("CLEANED", "CANCELLED")
    }
    lanes = (
        [ln for ln in all_local_lanes if ln.status not in ("CLEANED", "CANCELLED")]
        if active_only_lanes
        else list(all_local_lanes)
    )
    releases = list(_try("releases", lambda: ledger.list_releases(active_only=False), []))
    events = list(_try("events", lambda: ledger.list_events(since=time.time() - EVENT_FEED_WINDOW_SECONDS, limit=EVENT_FEED_LIMIT), []))
    decision_events = list(_try("decision_events", lambda: load_decision_events(ledger), []))
    release_events = list(_try("release_events", lambda: load_release_events(ledger), []))
    alerts = list(_try("alerts", lambda: ledger.list_alerts(open_only=True), []))
    permission_requests = list(_try("permission_requests", lambda: ledger.list_permission_requests(limit=500), []))
    agy_watch_items = list(_try("agy_watch_items", lambda: ledger.list_agy_watch_items(limit=200), []))
    agy_startup_errors = list(
        _try("agy_startup_errors", lambda: ledger.list_agy_startup_errors(since=time.time() - 86400.0, limit=500), [])
    )
    proactive_proposals = list(_try("proactive_proposals", lambda: ledger.list_proactive_proposals(status="pending"), []))
    wiki_lock = _try("wiki_lock", lambda: ledger.lock_status("wiki"), None)
    wiki_queue = _try("wiki_queue", wiki_queue_fn, None) if wiki_queue_fn is not None else _try("wiki_queue", ledger.wiki_queue_summary, None)
    wiki_hub = async_results.get("wiki_hub") if wiki_hub_fn is not None else None
    git_freshness_raw = async_results.get("git_freshness") if git_freshness_fn is not None else None
    git_freshness = git_freshness_raw if isinstance(git_freshness_raw, Mapping) else None
    gates = _try("gates", gates_fn, {}) if gates_fn is not None else {}
    agents_res = async_results.get("agents")
    if isinstance(agents_res, tuple) and len(agents_res) == 3:
        statuses_raw, ceo_blocked, ceo_detail = agents_res
    else:
        statuses_raw, ceo_blocked, ceo_detail = ({}, False, "")
    statuses = dict(statuses_raw)

    progress: dict[str, ProgressSnapshot] = {}
    for ln in lanes:
        if not is_lane_active(ln):
            continue
        try:
            prog = resolve_lane_progress(ln.worktree_path, lane_id=ln.lane_id)
        except Exception:
            prog = None
        if prog is not None:
            progress[ln.lane_id] = prog

    local_active_lanes = sum(1 for ln in lanes if is_lane_slot_active(ln))
    fleet_hosts: list[dict[str, Any]] = []
    fleet_snaps: list[RemoteHostSnapshot] = []
    remote_lanes: list[LaneRecord] = []
    remote_token_usage: list[TokenUsageRecord] = []
    remote_agent_tasks: list[AgentTaskRecord] = []
    remote_skill_observations: list[SkillObservationRecord] = []
    remote_skill_attempt_totals: list[SkillAttemptTotalRecord] = []
    remote_skill_evaluations: list[SkillEvaluationRecord] = []
    remote_permission_requests: list[PermissionRequestRecord] = []
    if fleet_snapshots_fn is not None:
        fleet_snaps = list(async_results.get("fleet") or [])
        if fleet_snaps:
            beads_snapshot = merge_beads_snapshots(beads_snapshot, fleet_snaps)
            seen_agy_err = {(r.machine or "local", r.error_id) for r in agy_startup_errors}
            for rsnap in fleet_snaps:
                fleet_hosts.append(rsnap.summary_dict())
                if not rsnap.ok:
                    continue
                remote_lanes.extend(rsnap.lanes)
                remote_token_usage.extend(rsnap.token_usage)
                remote_agent_tasks.extend(getattr(rsnap, "agent_tasks", ()) or ())
                remote_skill_observations.extend(rsnap.skill_observations)
                remote_skill_attempt_totals.extend(rsnap.skill_attempt_totals)
                remote_skill_evaluations.extend(rsnap.skill_evaluations)
                remote_permission_requests.extend(rsnap.permission_requests)
                closed_lane_ids.update(
                    ln.lane_id for ln in rsnap.lanes if ln.status in ("CLEANED", "CANCELLED")
                )
                lanes.extend(rsnap.lanes)
                releases.extend(rsnap.releases)
                alerts.extend(rsnap.open_alerts)
                permission_requests.extend(rsnap.permission_requests)
                for aerr in getattr(rsnap, "agy_startup_errors", ()) or ():
                    akey = (aerr.machine or rsnap.machine, aerr.error_id)
                    if akey not in seen_agy_err:
                        seen_agy_err.add(akey)
                        agy_startup_errors.append(aerr)
                events.extend(rsnap.recent_events)
                progress.update(rsnap.progress)
                statuses.update(rsnap.agent_statuses)
            events.sort(key=lambda ev: ev.created_at)
            events = events[-EVENT_FEED_LIMIT:]

    if stats_with_fleet_fn is not None:
        stats_report = _try("stats", lambda: stats_with_fleet_fn(since_ts, remote_lanes, remote_token_usage), None)
    elif stats_with_lanes_fn is not None:
        stats_report = _try("stats", lambda: stats_with_lanes_fn(since_ts, remote_lanes), None)
    elif stats_fn is not None:
        stats_report = _try("stats", lambda: stats_fn(since_ts), None)
    else:
        stats_report = None
    if isinstance(stats_report, Mapping):
        stats_copy: dict[str, Any] | None = None
        if remote_permission_requests:
            stats_copy = dict(stats_report) if stats_copy is None else stats_copy
            stats_copy["permissions"] = compute_permission_stats(
                permission_requests,
                since=since_ts,
            )

        filters = stats_report.get("filters") if isinstance(stats_report.get("filters"), Mapping) else {}
        repo_filter = filters.get("repo")
        eff_since = filters.get("since") if "since" in filters else since_ts
        all_stats_lanes = _filter_lanes_for_stats(
            list(all_local_lanes) + list(remote_lanes),
            since=eff_since,
            repo=repo_filter,
        )

        if remote_agent_tasks:
            local_agent_tasks = list(_try("agent_tasks", lambda: ledger.list_agent_tasks(since=eff_since), []))
            all_tasks = local_agent_tasks + [
                t for t in remote_agent_tasks
                if eff_since is None or t.started_at >= eff_since
            ]
            task_lane_ids = {ln.lane_id for ln in all_stats_lanes} if repo_filter is not None else None
            stats_copy = dict(stats_report) if stats_copy is None else stats_copy
            stats_copy["agent_tasks"] = compute_agent_task_stats(
                all_tasks,
                lane_ids=task_lane_ids,
                since=eff_since,
            )

        if all_stats_lanes:
            stats_copy = dict(stats_report) if stats_copy is None else stats_copy
            raw_breakdowns = stats_copy.get("breakdowns")
            breakdowns = dict(raw_breakdowns) if isinstance(raw_breakdowns, Mapping) else {}
            breakdowns["model"] = compute_model_breakdown(all_stats_lanes)
            stats_copy["breakdowns"] = breakdowns

        if stats_copy is not None:
            stats_report = stats_copy
    if skills_with_fleet_fn is not None:
        skills_report = _try(
            "skills",
            lambda: skills_with_fleet_fn(
                since_ts,
                remote_skill_observations,
                remote_skill_attempt_totals,
                remote_skill_evaluations,
            ),
            None,
        )
    else:
        skills_report = _try("skills", lambda: skills_fn(since_ts), None) if skills_fn is not None else None
    proactive_summary = _try("proactive", lambda: proactive_fn(fleet_snaps), None) if proactive_fn is not None else None
    config_summary = _try("config", lambda: config_fn(fleet_snaps, lanes, gates), None) if config_fn is not None else None
    dispatcher_summary = None
    if hasattr(ledger, "list_dispatch_items"):
        try:
            from .dispatcher import summarize_dispatcher_state

            dispatcher_summary = summarize_dispatcher_state(ledger)
        except Exception as exc:
            errors["dispatcher"] = f"{type(exc).__name__}: {exc}"
    niche_research_summary = None
    if niche_research_fn is not None:
        niche_research_summary = _try("niche_research", niche_research_fn, None)
    else:
        try:
            from .niche_researcher import summarize_niche_researcher_state

            niche_research_summary = summarize_niche_researcher_state(ledger)
        except Exception as exc:
            errors["niche_research"] = f"{type(exc).__name__}: {exc}"

    effective_max_lanes = resolve_fleet_max_lanes(
        max_lanes,
        fleet_snaps,
        is_master=is_master,
        local_active_lanes=local_active_lanes,
    )

    return build_hq_snapshot(
        beads_snapshot=beads_snapshot,
        lanes=lanes,
        releases=releases,
        events=events,
        alerts=alerts,
        proactive_proposals=proactive_proposals,
        stats_report=stats_report,
        skills_report=skills_report,
        progress=progress,
        agent_statuses=statuses,
        wiki_lock=wiki_lock,
        wiki_queue=wiki_queue,
        wiki_hub=wiki_hub,
        git_freshness=git_freshness,
        gates=gates,
        fleet_hosts=fleet_hosts,
        proactive_summary=proactive_summary,
        dispatcher_summary=dispatcher_summary,
        niche_research_summary=niche_research_summary,
        config_summary=config_summary,
        ceo_blocked=ceo_blocked,
        ceo_detail=ceo_detail,
        permission_requests=permission_requests,
        agy_watch_items=agy_watch_items,
        agy_startup_errors=agy_startup_errors,
        max_lanes=effective_max_lanes,
        since=since,
        errors=errors,
        decision_events=decision_events,
        release_events=release_events,
        closed_lane_ids=closed_lane_ids,
        live_agents=async_results.get("live_agents") if isinstance(async_results.get("live_agents"), list) else None,
    )
