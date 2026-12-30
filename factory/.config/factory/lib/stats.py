"""Pipeline statistics, stage-duration aggregation, and Jev telemetry for factory-ctl."""

from __future__ import annotations

import json
import math
import re
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .experiments import compute_experiment_stats, load_experiments_config
from .jev_questions import DEFAULT_CALIBRATION_LOG, load_gate_modes
from .ledger import (
    AgentTaskRecord,
    FactoryLedger,
    LaneRecord,
    PermissionRequestRecord,
    TokenUsageRecord,
    compute_model_breakdown,
)
from .permissions_stats import compute_permission_stats
from .progress import ProgressSnapshot
from .telemetry import (
    classify_failure_category,
    collect_lane_token_usage,
    sync_hq_singleton_tokens,
    sync_incremental_tokens,
    sync_jev_token_usage,
)

CANONICAL_STAGES = ("plan", "implement", "review", "deliver", "closeout")
JEV_GATES = (
    "intake",
    "watchdog",
    "escalation",
    "diff_risk",
    "ci_failure",
    "cleanup_ready",
    "pipeline_advisor",
    "kube_alert_triage",
    "renovate_pr_safety",
    "subagent_tier",
    "semantic_dedupe",
    "decision_readiness",
    "thinker_stage1",
    "thinker_stage2",
    "portfolio_materiality",
    "bead_auto_label",
)
_JEV_075_QUESTIONS: frozenset[str] = frozenset(
    {
        "is_transient_flake_or_infra",
        "is_delivery_verified_on_remote",
        "is_closeout_and_bead_complete",
        "has_uncommitted_or_unmerged_work_at_risk",
        "is_pipeline_regressed",
        "is_experiment_ready_to_promote",
        "needs_prompt_or_workflow_fix",
        "needs_model_tier_adjustment",
        "is_routine_update_or_hygiene",
        "is_safe_gitops_remediation",
        "touches_critical_infra_or_data",
        "needs_human_investigation",
        "is_pure_dependency_pin_bump",
        "mentions_breaking_or_migration",
        "touches_stateful_or_auth_runtime",
        "has_unexplained_scope_changes",
        "is_same_underlying_issue",
        "needs_human_judgment",
        "has_clear_options_or_action",
        "is_raw_unverified_backlog",
        "has_material_narrative_milestone",
        "is_routine_chore_only",
        "has_significant_metric_drift",
        "auto_label_decision",
        "has_concrete_scope_and_acceptance",
        "has_high_risk_or_human_gate",
    }
)
TOKEN_SCOPES = (
    "lane_agent",
    "hq_singleton",
    "jev_gate",
    "advisor_llm",
    "cold_audit",
    "kube_watch_triage",
    "skill_eval",
)
BREAKDOWN_DIMENSIONS = ("repo", "model", "delivery_mode", "lanes", "pipeline_version", "experiment")

_RELATIVE_RE = re.compile(r"^(\d+)([mhdw])$", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UNIT_SECONDS = {
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


def parse_since(spec: str | None, *, now: float | None = None) -> float | None:
    """Parse a --since time specification into an epoch timestamp (or None for all)."""
    if spec is None:
        return None
    text = spec.strip()
    if not text or text.lower() == "all":
        return None

    ref_now = now if now is not None else time.time()
    local_tz = datetime.now().astimezone().tzinfo

    if text.lower() == "today":
        ref_dt = datetime.fromtimestamp(ref_now, tz=local_tz)
        midnight = ref_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight.timestamp()

    rel = _RELATIVE_RE.match(text)
    if rel:
        amount = int(rel.group(1))
        unit = rel.group(2).lower()
        if amount <= 0:
            raise ValueError(
                f"Invalid --since value {spec!r}: relative duration must be positive (e.g. 24h, 7d, 2w, all)"
            )
        return ref_now - (amount * _UNIT_SECONDS[unit])

    if _ISO_DATE_RE.match(text):
        try:
            dt = datetime.fromisoformat(text).replace(tzinfo=local_tz)
            return dt.timestamp()
        except ValueError as exc:
            raise ValueError(
                f"Invalid --since date {spec!r}: expected YYYY-MM-DD, ISO-8601, today, <N>(m|h|d|w), or all"
            ) from exc

    iso_text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError as exc:
        raise ValueError(
            f"Invalid --since value {spec!r}: expected today, <N>(m|h|d|w), YYYY-MM-DD, ISO-8601, or all"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_tz)
    return dt.timestamp()


def _percentile_p90(sorted_vals: list[float]) -> float | None:
    if not sorted_vals:
        return None
    n = len(sorted_vals)
    idx = 0.9 * (n - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)


def _distribution(values: list[float]) -> dict[str, Any]:
    if not values:
        return {
            "sample_count": 0,
            "min": None,
            "median": None,
            "mean": None,
            "p90": None,
            "max": None,
        }
    ordered = sorted(values)
    count = len(ordered)
    p90 = _percentile_p90(ordered)
    return {
        "sample_count": count,
        "min": round(ordered[0], 3),
        "median": round(statistics.median(ordered), 3),
        "mean": round(sum(ordered) / count, 3),
        "p90": round(p90, 3) if p90 is not None else None,
        "max": round(ordered[-1], 3),
    }


def _is_completed(lane: LaneRecord) -> bool:
    return lane.status == "DONE" or (
        lane.status == "CLEANED" and (lane.completed_at is not None or lane.stage == "done")
    )


def _is_active(lane: LaneRecord) -> bool:
    return lane.status not in ("DONE", "CLEANED", "CANCELLED")


def _compute_first_pass_decomposition(
    ledger: FactoryLedger,
    lanes: list[LaneRecord],
    lane_ids: set[str],
) -> dict[str, Any]:
    """Decompose raw first-pass acceptance into true PASS vs. process-only FIX.

    ``code_fix_first_pass`` is the count of lanes whose first candidate passed
    without requiring an actual code change (true PASS + process-only FIX),
    i.e. the first-pass ceiling once process/artifact churn is removed.
    """
    verdicts_by_lane: dict[str, list[Any]] = {}
    if lane_ids:
        for ev in ledger.list_events(kind="review_verdict"):
            if ev.lane_id in lane_ids:
                verdicts_by_lane.setdefault(ev.lane_id, []).append(ev)

    fp_eligible = [ln for ln in lanes if ln.first_pass_accept is not None]
    true_pass = 0
    process_fix_only = 0
    code_fix_required = 0
    never_passed = 0
    for ln in fp_eligible:
        evs = verdicts_by_lane.get(ln.lane_id)
        if not evs:
            if ln.first_pass_accept == 1:
                true_pass += 1
            else:
                code_fix_required += 1
            continue
        first = evs[0]
        if first.payload.get("verdict") == "PASS":
            true_pass += 1
            continue
        passed = next((ev for ev in evs if ev.payload.get("verdict") == "PASS"), None)
        if passed is None:
            never_passed += 1
            continue
        first_sha = first.payload.get("candidate_sha256")
        passed_sha = passed.payload.get("candidate_sha256")
        if first_sha and passed_sha:
            if passed_sha == first_sha:
                process_fix_only += 1
            else:
                code_fix_required += 1
        elif passed.payload.get("process_fix"):
            process_fix_only += 1
        else:
            code_fix_required += 1

    eligible = len(fp_eligible)
    code_fix_first_pass = true_pass + process_fix_only
    return {
        "true_pass": true_pass,
        "process_fix_only": process_fix_only,
        "code_fix_required": code_fix_required,
        "never_passed": never_passed,
        "code_fix_first_pass": code_fix_first_pass,
        "code_fix_first_pass_rate": round(code_fix_first_pass / eligible, 4) if eligible else None,
    }


def _compute_breakdown_rows(
    lanes: list[LaneRecord],
    key_fn: Any,
) -> list[dict[str, Any]]:
    groups: dict[str, list[LaneRecord]] = {}
    for ln in lanes:
        key = str(key_fn(ln))
        groups.setdefault(key, []).append(ln)

    rows: list[dict[str, Any]] = []
    for key, items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        total = len(items)
        completed = sum(1 for ln in items if _is_completed(ln))
        active = sum(1 for ln in items if _is_active(ln))
        fp_eligible = [ln for ln in items if ln.first_pass_accept is not None]
        fp_rate = (
            round(sum(1 for ln in fp_eligible if ln.first_pass_accept == 1) / len(fp_eligible), 4)
            if fp_eligible
            else None
        )
        avg_repairs = round(sum(ln.repair_rounds for ln in items) / total, 4) if total > 0 else None
        lead_times = [
            max(0.0, ln.completed_at - ln.created_at)
            for ln in items
            if _is_completed(ln) and ln.completed_at is not None
        ]
        median_lead = round(statistics.median(lead_times), 3) if lead_times else None
        rows.append(
            {
                "key": key,
                "total_lanes": total,
                "completed_lanes": completed,
                "active_lanes": active,
                "first_pass_rate": fp_rate,
                "avg_repair_rounds": avg_repairs,
                "ceo_wakes": sum(ln.ceo_wakes for ln in items),
                "human_escalations": sum(ln.human_escalations for ln in items),
                "median_lead_time_seconds": median_lead,
            }
        )
    return rows


def _compute_stage_stats(
    ledger: FactoryLedger,
    lanes: list[LaneRecord],
) -> dict[str, dict[str, Any]]:
    lane_ids = {ln.lane_id for ln in lanes}
    events_by_lane: dict[str, list[Any]] = {}
    if lane_ids:
        for ev in ledger.list_events(kind="stage_transition"):
            if ev.lane_id in lane_ids:
                events_by_lane.setdefault(ev.lane_id, []).append(ev)

    lane_totals: dict[str, list[float]] = {st: [] for st in CANONICAL_STAGES}
    visits: dict[str, int] = {st: 0 for st in CANONICAL_STAGES}

    for ln in lanes:
        evs = events_by_lane.get(ln.lane_id)
        if not evs:
            continue
        per_lane_dur: dict[str, float] = {}
        current_stage: str | None = None
        entered_at: float | None = None

        for idx, ev in enumerate(evs):
            from_stage = ev.payload.get("from_stage")
            to_stage = ev.payload.get("to_stage")
            ts = ev.created_at

            if idx == 0 and current_stage is None and from_stage is not None:
                if from_stage in CANONICAL_STAGES:
                    dur = max(0.0, ts - ln.created_at)
                    per_lane_dur[from_stage] = per_lane_dur.get(from_stage, 0.0) + dur
                    visits[from_stage] += 1
            elif current_stage is not None and entered_at is not None:
                dur = max(0.0, ts - entered_at)
                per_lane_dur[current_stage] = per_lane_dur.get(current_stage, 0.0) + dur
                visits[current_stage] += 1

            if to_stage in CANONICAL_STAGES:
                current_stage = str(to_stage)
                entered_at = ts
            else:
                current_stage = None
                entered_at = None

        for st, total_dur in per_lane_dur.items():
            lane_totals[st].append(total_dur)

    result: dict[str, dict[str, Any]] = {}
    for st in CANONICAL_STAGES:
        vals = lane_totals[st]
        dist = _distribution(vals)
        result[st] = {
            "lanes_sampled": dist["sample_count"],
            "visits": visits[st],
            "total_seconds": round(sum(vals), 3),
            "median_seconds": dist["median"],
            "mean_seconds": dist["mean"],
            "p90_seconds": dist["p90"],
            "max_seconds": dist["max"],
        }
    return result


def _compute_jev_stats(
    *,
    calibration_log: Path | None,
    active_gates: Mapping[str, bool] | None,
    since: float | None,
    repo: str | None,
    repo_names: set[str],
    repo_lane_ids: set[str],
) -> dict[str, Any]:
    log_path = calibration_log or DEFAULT_CALIBRATION_LOG
    modes = dict(active_gates) if active_gates is not None else load_gate_modes()

    gates: dict[str, dict[str, Any]] = {
        gate: {
            "active": bool(modes.get(gate, False)),
            "ask_calls": 0,
            "transport_unsure": 0,
            "low_margin_calls": 0,
            "avg_latency_ms": None,
            "p90_latency_ms": None,
            "input_tokens_total": 0,
            "cost_usd_total": 0.0,
            "shadow_comparisons": 0,
            "shadow_agree": 0,
            "shadow_disagree": 0,
            "shadow_errors": 0,
            "shadow_agree_rate": None,
        }
        for gate in JEV_GATES
    }

    if not log_path.exists():
        return {
            "available": False,
            "log_path": str(log_path),
            "total_ask_calls": 0,
            "total_shadow_comparisons": 0,
            "total_input_tokens": 0,
            "total_cost_usd": 0.0,
            "malformed_lines": 0,
            "gates": gates,
        }

    latencies: dict[str, list[float]] = {gate: [] for gate in JEV_GATES}
    last_ask_ts_by_key: dict[tuple[str, str], float] = {}
    last_ask_ts_by_gate: dict[str, float] = {}
    malformed_lines = 0

    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                malformed_lines += 1
                continue
            if not isinstance(row, dict):
                malformed_lines += 1
                continue

            is_shadow = row.get("kind") == "shadow"
            if is_shadow:
                key = str(row.get("key") or "")
                gate = key[len("factory."):] if key.startswith("factory.") else str(row.get("gate") or "")
                ident = str(row.get("lane_id") or row.get("issue_id") or "")
                raw_ts = row.get("ts")
                if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
                    ts: float | None = float(raw_ts)
                else:
                    ts = last_ask_ts_by_key.get((gate, ident)) if ident else None
                    if ts is None:
                        ts = last_ask_ts_by_gate.get(gate)
            else:
                gate = str(row.get("gate") or "")
                ident = str(row.get("lane_id") or row.get("issue_id") or "")
                raw_ts = row.get("ts")
                ts = float(raw_ts) if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) else None
                if ts is not None and gate:
                    if ident:
                        last_ask_ts_by_key[(gate, ident)] = ts
                    last_ask_ts_by_gate[gate] = ts

            if gate not in gates:
                continue

            if since is not None and (ts is None or ts < since):
                continue

            if repo is not None:
                row_repo = row.get("repo")
                row_lane_id = row.get("lane_id")
                matched_repo = row_repo is not None and str(row_repo) in repo_names
                matched_lane = row_lane_id is not None and str(row_lane_id) in repo_lane_ids
                if not (matched_repo or matched_lane):
                    continue

            bucket = gates[gate]
            if is_shadow:
                bucket["shadow_comparisons"] += 1
                if row.get("error") is not None:
                    bucket["shadow_errors"] += 1
                elif row.get("agree") is True:
                    bucket["shadow_agree"] += 1
                elif row.get("agree") is False:
                    bucket["shadow_disagree"] += 1
            else:
                bucket["ask_calls"] += 1
                if row.get("unsure") is not None:
                    bucket["transport_unsure"] += 1
                else:
                    answers = row.get("answers")
                    if isinstance(answers, dict):
                        for q_name, ans in answers.items():
                            if not isinstance(ans, dict):
                                continue
                            margin = ans.get("margin")
                            if isinstance(margin, (int, float)) and not isinstance(margin, bool):
                                thresh = 0.75 if q_name in _JEV_075_QUESTIONS else 0.7
                                if float(margin) < thresh:
                                    bucket["low_margin_calls"] += 1
                                    break
                lat = row.get("latency_ms")
                if isinstance(lat, (int, float)) and not isinstance(lat, bool):
                    latencies[gate].append(float(lat))
                tok = row.get("input_tokens")
                if isinstance(tok, (int, float)) and not isinstance(tok, bool):
                    bucket["input_tokens_total"] += int(tok)
                cost = row.get("cost_usd")
                if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                    bucket["cost_usd_total"] += float(cost)

    for gate, bucket in gates.items():
        lat_vals = sorted(latencies[gate])
        if lat_vals:
            bucket["avg_latency_ms"] = round(sum(lat_vals) / len(lat_vals), 2)
            p90_lat = _percentile_p90(lat_vals)
            bucket["p90_latency_ms"] = round(p90_lat, 2) if p90_lat is not None else None
        bucket["cost_usd_total"] = round(bucket["cost_usd_total"], 8)
        comp_denom = bucket["shadow_agree"] + bucket["shadow_disagree"]
        if comp_denom > 0:
            bucket["shadow_agree_rate"] = round(bucket["shadow_agree"] / comp_denom, 4)

    return {
        "available": True,
        "log_path": str(log_path),
        "total_ask_calls": sum(b["ask_calls"] for b in gates.values()),
        "total_shadow_comparisons": sum(b["shadow_comparisons"] for b in gates.values()),
        "total_input_tokens": sum(b["input_tokens_total"] for b in gates.values()),
        "total_cost_usd": round(sum(b["cost_usd_total"] for b in gates.values()), 8),
        "malformed_lines": malformed_lines,
        "gates": gates,
    }


def _is_terminal_failed(lane: LaneRecord) -> bool:
    if lane.status == "CANCELLED":
        return True
    if lane.status == "CLEANED" and lane.stage != "done" and lane.completed_at is None:
        return True
    return False


def _is_blocked(lane: LaneRecord) -> bool:
    return lane.status in ("NEEDS_CEO", "NEEDS_USER", "BLOCKED_LANE", "WAIT_WIKI_LOCK", "AWAIT_INTAKE")


def _compute_failure_stats(
    ledger: FactoryLedger,
    lanes: list[LaneRecord],
    lane_ids: set[str],
) -> dict[str, Any]:
    terminal_failed = [ln for ln in lanes if _is_terminal_failed(ln)]
    currently_blocked = [ln for ln in lanes if _is_blocked(ln)]
    failed_lanes = terminal_failed + currently_blocked
    by_category: dict[str, int] = {}
    by_stage: dict[str, int] = {}
    for ln in failed_lanes:
        cat = ln.failure_category or classify_failure_category(ln.blocker_summary, stage=ln.stage, status=ln.status)
        by_category[cat] = by_category.get(cat, 0) + 1
        by_stage[ln.stage] = by_stage.get(ln.stage, 0) + 1

    blocker_events = 0
    for kind in ("lane_failed", "lane_cancelled"):
        for ev in ledger.list_events(kind=kind):
            if ev.lane_id in lane_ids:
                blocker_events += 1
    for ev in ledger.list_events(kind="ceo_wake"):
        if ev.lane_id in lane_ids and (ev.payload.get("packet") or {}).get("event") == "BLOCKED":
            blocker_events += 1

    recent = sorted(failed_lanes, key=lambda ln: ln.updated_at, reverse=True)[:10]
    recent_failures = [
        {
            "lane_id": ln.lane_id,
            "issue_id": ln.issue_id,
            "repo_name": ln.repo_name,
            "stage": ln.stage,
            "status": ln.status,
            "failure_category": ln.failure_category
            or classify_failure_category(ln.blocker_summary, stage=ln.stage, status=ln.status),
            "repair_rounds": ln.repair_rounds,
            "blocker_summary": ln.blocker_summary,
            "updated_at": ln.updated_at,
        }
        for ln in recent
    ]
    total = len(lanes)
    return {
        "terminal_failed_lanes": len(terminal_failed),
        "currently_blocked_lanes": len(currently_blocked),
        "failure_rate": round(len(failed_lanes) / total, 4) if total > 0 else None,
        "by_category": by_category,
        "by_stage": by_stage,
        "blocker_events_total": blocker_events,
        "recent_failures": recent_failures,
    }


def _aggregate_task_group(tasks: list[AgentTaskRecord]) -> dict[str, Any]:
    total = len(tasks)
    completed = sum(1 for t in tasks if t.status == "completed")
    failed = sum(1 for t in tasks if t.status in ("failed", "cancelled"))
    blocked = sum(1 for t in tasks if t.status == "blocked")
    rotated = sum(1 for t in tasks if t.status == "rotated")
    durations = [
        max(0.0, t.ended_at - t.started_at)
        for t in tasks
        if t.ended_at is not None
    ]
    return {
        "total": total,
        "completed": completed,
        "failed": failed,
        "blocked": blocked,
        "rotated": rotated,
        "completion_rate": round(completed / total, 4) if total > 0 else None,
        "median_duration_seconds": round(statistics.median(durations), 3) if durations else None,
    }


def _compute_agent_task_stats(
    ledger: FactoryLedger,
    *,
    lane_ids: set[str],
    repo: str | None,
    since: float | None,
) -> dict[str, Any]:
    all_tasks = ledger.list_agent_tasks(since=since)
    tasks = [t for t in all_tasks if t.lane_id in lane_ids] if repo is not None else all_tasks
    by_status: dict[str, int] = {}
    by_role_items: dict[str, list[AgentTaskRecord]] = {}
    by_model_items: dict[str, list[AgentTaskRecord]] = {}
    by_rm_items: dict[str, list[AgentTaskRecord]] = {}
    for t in tasks:
        by_status[t.status] = by_status.get(t.status, 0) + 1
        by_role_items.setdefault(t.role, []).append(t)
        by_model_items.setdefault(t.model, []).append(t)
        by_rm_items.setdefault(f"{t.role}:{t.model}", []).append(t)
    return {
        "total": len(tasks),
        "by_status": by_status,
        "by_role": {k: _aggregate_task_group(v) for k, v in sorted(by_role_items.items())},
        "by_model": {k: _aggregate_task_group(v) for k, v in sorted(by_model_items.items())},
        "by_role_model": {k: _aggregate_task_group(v) for k, v in sorted(by_rm_items.items())},
    }


def _compute_token_stats(
    ledger: FactoryLedger,
    lanes: list[LaneRecord],
    lane_ids: set[str],
    *,
    repo: str | None,
    since: float | None,
    calibration_log: Path | None,
    agy_brain_dir: Path | None,
    sync_tokens: bool | str,
    extra_token_usage: Sequence[TokenUsageRecord] | None = None,
    herdr_agents: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[TokenUsageRecord]]:
    if sync_tokens == "incremental":
        sync_incremental_tokens(
            ledger,
            lanes=lanes,
            calibration_log=calibration_log,
            agy_brain_dir=agy_brain_dir,
            herdr_agents=herdr_agents,
        )
    elif sync_tokens:
        sync_jev_token_usage(ledger, calibration_log)
        for ln in lanes:
            if not getattr(ln, "machine", None):
                collect_lane_token_usage(ledger, ln, herdr_agents=herdr_agents, agy_brain_dir=agy_brain_dir)
        sync_hq_singleton_tokens(ledger, agy_brain_dir=agy_brain_dir, herdr_agents=herdr_agents)

    all_rows = list(ledger.list_token_usage(since=since))
    if extra_token_usage:
        for r in extra_token_usage:
            if since is None or r.recorded_at >= since:
                all_rows.append(r)
    rows = [
        r for r in all_rows
        if (r.lane_id in lane_ids) or (r.lane_id == "" and repo is None)
    ]

    scopes = TOKEN_SCOPES
    by_scope: dict[str, dict[str, Any]] = {sc: {"by_model": []} for sc in scopes}
    grouped: dict[str, dict[tuple[str, str], dict[str, Any]]] = {sc: {} for sc in scopes}
    role_grouped: dict[tuple[str, str], dict[str, Any]] = {}
    unobserved_total = 0

    for r in rows:
        grouped.setdefault(r.scope, {})
        by_scope.setdefault(r.scope, {"by_model": []})
        key = (r.model, r.runtime)
        bucket = grouped[r.scope].setdefault(
            key,
            {
                "model": r.model,
                "runtime": r.runtime,
                "observed_sessions": 0,
                "unobserved_sessions": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "api_calls": 0,
                "cost_usd": 0.0,
                "has_cost": False,
                "cost_status": "unknown",
            },
        )
        role_key = (r.scope, r.role or "unknown")
        role_bucket = role_grouped.setdefault(
            role_key,
            {
                "scope": r.scope,
                "role": r.role or "unknown",
                "observed_sessions": 0,
                "unobserved_sessions": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "api_calls": 0,
                "cost_usd": 0.0,
                "has_cost": False,
                "cost_status": "unknown",
            },
        )
        if r.status == "observed":
            row_total = r.input_tokens + r.cache_read_tokens + r.cache_write_tokens + r.output_tokens
            for target in (bucket, role_bucket):
                target["observed_sessions"] += 1
                target["input_tokens"] += r.input_tokens
                target["cache_read_tokens"] += r.cache_read_tokens
                target["cache_write_tokens"] += r.cache_write_tokens
                target["output_tokens"] += r.output_tokens
                target["reasoning_tokens"] += r.reasoning_tokens
                target["total_tokens"] += row_total
                target["api_calls"] += r.api_calls
                if r.cost_usd is not None:
                    target["cost_usd"] += float(r.cost_usd)
                    target["has_cost"] = True
        else:
            bucket["unobserved_sessions"] += 1
            role_bucket["unobserved_sessions"] += 1
            unobserved_total += 1

    for sc, model_map in grouped.items():
        items: list[dict[str, Any]] = []
        for (_m, _rt), b in sorted(model_map.items()):
            has_cost = bool(b.pop("has_cost"))
            b["cost_usd"] = round(b["cost_usd"], 8) if has_cost else None
            b["cost_status"] = "known" if has_cost else "unknown"
            items.append(b)
        by_scope[sc] = {"by_model": items}

    by_role: list[dict[str, Any]] = []
    for (_sc, _rl), rb in sorted(role_grouped.items()):
        has_cost = bool(rb.pop("has_cost"))
        rb["cost_usd"] = round(rb["cost_usd"], 8) if has_cost else None
        rb["cost_status"] = "known" if has_cost else "unknown"
        by_role.append(rb)

    return (
        {
            "by_scope": by_scope,
            "by_role": by_role,
            "unobserved_total": unobserved_total,
            "accounting_note": (
                f"Scopes ({', '.join(TOKEN_SCOPES)}) are reported separately; "
                "output_tokens includes reported reasoning_tokens; unpriced runtimes report cost_status=unknown."
            ),
        },
        rows,
    )


_BUCKET_GRANULARITIES: tuple[tuple[str, int, str], ...] = (
    ("hour", 3600, "%m-%d %H:00"),
    ("day", 86400, "%m-%d"),
    ("week", 604800, "%m-%d"),
    ("month", 2592000, "%Y-%m"),
)


def _compute_timeseries(
    lanes: list[LaneRecord],
    token_rows: list[TokenUsageRecord],
    *,
    since: float | None,
    now: float,
) -> dict[str, Any]:
    timestamps: list[float] = [ln.created_at for ln in lanes]
    timestamps.extend(r.recorded_at for r in token_rows)
    if not timestamps:
        return {
            "granularity": "day",
            "bucket_seconds": 86400,
            "start_ts": None,
            "end_ts": None,
            "throughput": [],
            "tokens_over_time": [],
        }

    min_ts = min(timestamps)
    max_ts = max(timestamps)
    span_start = min_ts if since is None else min(since, min_ts)
    span_end = max_ts if since is None else max(now, max_ts)

    granularity = "month"
    bucket_seconds = 2592000
    label_fmt = "%Y-%m"
    aligned_start = float(math.floor(span_start / bucket_seconds) * bucket_seconds)
    for cand_gran, cand_sec, cand_fmt in _BUCKET_GRANULARITIES:
        cand_aligned = float(math.floor(span_start / cand_sec) * cand_sec)
        cand_count = int(math.floor(max(0.0, span_end - cand_aligned) / cand_sec)) + 1
        if cand_count <= 60:
            granularity = cand_gran
            bucket_seconds = cand_sec
            label_fmt = cand_fmt
            aligned_start = cand_aligned
            break
    else:
        raw_count = int(math.floor(max(0.0, span_end - aligned_start) / bucket_seconds)) + 1
        if raw_count > 60:
            multiplier = math.ceil(raw_count / 60)
            bucket_seconds *= multiplier
            aligned_start = float(math.floor(span_start / bucket_seconds) * bucket_seconds)

    num_buckets = max(1, int(math.floor(max(0.0, span_end - aligned_start) / bucket_seconds)) + 1)
    local_tz = datetime.now().astimezone().tzinfo

    throughput: list[dict[str, Any]] = []
    tokens_over_time: list[dict[str, Any]] = []
    cost_accum: list[float] = [0.0] * num_buckets
    for idx in range(num_buckets):
        b_start = aligned_start + (idx * bucket_seconds)
        b_end = b_start + bucket_seconds
        label = datetime.fromtimestamp(b_start, tz=local_tz).strftime(label_fmt)
        throughput.append(
            {
                "start_ts": b_start,
                "end_ts": b_end,
                "label": label,
                "completed": 0,
                "failed_blocked": 0,
                "active": 0,
                "total": 0,
            }
        )
        tokens_over_time.append(
            {
                "start_ts": b_start,
                "end_ts": b_end,
                "label": label,
                "by_scope": {},
                "total_tokens": 0,
                "cost_usd": None,
                "known_cost_rows": 0,
                "unobserved_sessions": 0,
            }
        )

    for ln in lanes:
        b_idx = int(math.floor((ln.created_at - aligned_start) / bucket_seconds))
        b_idx = max(0, min(num_buckets - 1, b_idx))
        bucket = throughput[b_idx]
        if _is_completed(ln):
            bucket["completed"] += 1
        elif _is_terminal_failed(ln) or _is_blocked(ln):
            bucket["failed_blocked"] += 1
        else:
            bucket["active"] += 1
        bucket["total"] += 1

    for r in token_rows:
        b_idx = int(math.floor((r.recorded_at - aligned_start) / bucket_seconds))
        b_idx = max(0, min(num_buckets - 1, b_idx))
        tb = tokens_over_time[b_idx]
        if r.status == "observed":
            row_total = r.input_tokens + r.cache_read_tokens + r.cache_write_tokens + r.output_tokens
            tb["by_scope"][r.scope] = tb["by_scope"].get(r.scope, 0) + row_total
            tb["total_tokens"] += row_total
            if r.cost_usd is not None:
                cost_accum[b_idx] += float(r.cost_usd)
                tb["known_cost_rows"] += 1
        else:
            tb["unobserved_sessions"] += 1

    for idx, tb in enumerate(tokens_over_time):
        if tb["known_cost_rows"] > 0:
            tb["cost_usd"] = round(cost_accum[idx], 8)

    return {
        "granularity": granularity,
        "bucket_seconds": bucket_seconds,
        "start_ts": aligned_start,
        "end_ts": aligned_start + (num_buckets * bucket_seconds),
        "throughput": throughput,
        "tokens_over_time": tokens_over_time,
    }


def _compute_pipeline_version_stats(
    ledger: FactoryLedger,
    lanes: list[LaneRecord],
) -> list[dict[str, Any]]:
    changes = ledger.list_pipeline_changes()
    by_ver: dict[str, list[LaneRecord]] = {}
    for ln in lanes:
        ver = ln.pipeline_version or "unversioned"
        by_ver.setdefault(ver, []).append(ln)

    ordered_versions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ch in changes:
        seen.add(ch.version)
        ordered_versions.append(
            {
                "version": ch.version,
                "parent_version": ch.parent_version,
                "factory_git_sha": ch.factory_git_sha,
                "summary": ch.summary,
                "first_seen_at": ch.first_seen_at,
            }
        )
    for ver in sorted(by_ver.keys()):
        if ver not in seen:
            ordered_versions.append(
                {
                    "version": ver,
                    "parent_version": None,
                    "factory_git_sha": None,
                    "summary": "untracked",
                    "first_seen_at": min(ln.created_at for ln in by_ver[ver]),
                }
            )

    rows: list[dict[str, Any]] = []
    prev_row: dict[str, Any] | None = None
    for meta in ordered_versions:
        ver = meta["version"]
        vlanes = by_ver.get(ver, [])
        total = len(vlanes)
        completed = sum(1 for ln in vlanes if _is_completed(ln))
        failed = sum(1 for ln in vlanes if _is_terminal_failed(ln) or _is_blocked(ln))
        fp_eligible = [ln for ln in vlanes if ln.first_pass_accept is not None]
        fp_rate = (
            round(sum(1 for ln in fp_eligible if ln.first_pass_accept == 1) / len(fp_eligible), 4)
            if fp_eligible
            else None
        )
        avg_rep = round(sum(ln.repair_rounds for ln in vlanes) / total, 4) if total > 0 else None
        lead_times = [
            max(0.0, ln.completed_at - ln.created_at)
            for ln in vlanes
            if _is_completed(ln) and ln.completed_at is not None
        ]
        med_lead = round(statistics.median(lead_times), 3) if lead_times else None
        comp_rate = round(completed / total, 4) if total > 0 else None
        fail_rate = round(failed / total, 4) if total > 0 else None

        delta_vs_prev: dict[str, Any] | None = None
        if prev_row is not None and total > 0 and prev_row["lanes"] > 0:
            delta_vs_prev = {
                "completion_rate_delta": round(comp_rate - prev_row["completion_rate"], 4)
                if comp_rate is not None and prev_row["completion_rate"] is not None
                else None,
                "failure_rate_delta": round(fail_rate - prev_row["failure_rate"], 4)
                if fail_rate is not None and prev_row["failure_rate"] is not None
                else None,
                "first_pass_delta": round(fp_rate - prev_row["first_pass_rate"], 4)
                if fp_rate is not None and prev_row["first_pass_rate"] is not None
                else None,
                "repair_rounds_delta": round(avg_rep - prev_row["avg_repair_rounds"], 4)
                if avg_rep is not None and prev_row["avg_repair_rounds"] is not None
                else None,
            }

        row = {
            **meta,
            "lanes": total,
            "completed_lanes": completed,
            "failed_lanes": failed,
            "completion_rate": comp_rate,
            "failure_rate": fail_rate,
            "first_pass_rate": fp_rate,
            "avg_repair_rounds": avg_rep,
            "median_lead_time_seconds": med_lead,
            "delta_vs_prev": delta_vs_prev,
        }
        rows.append(row)
        if total > 0:
            prev_row = row
    return rows


def compute_stats(
    ledger: FactoryLedger,
    *,
    since: float | None = None,
    repo: str | None = None,
    calibration_log: Path | None = None,
    active_gates: Mapping[str, bool] | None = None,
    include_jev: bool = True,
    now: float | None = None,
    experiments_config: Mapping[str, Any] | None = None,
    agy_brain_dir: Path | None = None,
    sync_tokens: bool | str = False,
    extra_lanes: Sequence[LaneRecord] | None = None,
    extra_token_usage: Sequence[TokenUsageRecord] | None = None,
    extra_permission_requests: Sequence[PermissionRequestRecord] | None = None,
    extra_verdicts: Sequence[Mapping[str, Any]] | None = None,
    herdr_agents: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute pipeline KPIs, stage timings, breakdowns, and optional Jev gate telemetry."""
    ref_now = now if now is not None else time.time()
    all_lanes = list(ledger.list_lanes(active_only=False))
    if extra_lanes:
        all_lanes.extend(extra_lanes)

    repo_names: set[str] = set()
    if repo is not None:
        resolved_path = Path(repo).resolve()
        resolved_repo = str(resolved_path)
        repo_matched = [
            ln
            for ln in all_lanes
            if ln.repo_name == repo or ln.repo_root == resolved_repo or ln.repo_root == repo
        ]
        repo_names = {ln.repo_name for ln in repo_matched} | {repo, Path(repo).name, resolved_path.name}
    else:
        repo_matched = all_lanes

    repo_lane_ids = {ln.lane_id for ln in repo_matched}
    lanes = [ln for ln in repo_matched if since is None or ln.created_at >= since]
    lane_ids = {ln.lane_id for ln in lanes}

    total_lanes = len(lanes)
    completed_lanes = sum(1 for ln in lanes if _is_completed(ln))
    active_lanes = sum(1 for ln in lanes if _is_active(ln))
    completion_rate = round(completed_lanes / total_lanes, 4) if total_lanes > 0 else None

    by_status: dict[str, int] = {}
    by_stage: dict[str, int] = {}
    by_delivery_mode: dict[str, int] = {}
    finding_totals: dict[str, int] = {}

    for ln in lanes:
        by_status[ln.status] = by_status.get(ln.status, 0) + 1
        by_stage[ln.stage] = by_stage.get(ln.stage, 0) + 1
        by_delivery_mode[ln.delivery_mode] = by_delivery_mode.get(ln.delivery_mode, 0) + 1
        for k, v in ln.finding_counts.items():
            finding_totals[k] = finding_totals.get(k, 0) + int(v)

    fp_eligible = [ln for ln in lanes if ln.first_pass_accept is not None]
    fp_accepted = sum(1 for ln in fp_eligible if ln.first_pass_accept == 1)
    fp_rate = round(fp_accepted / len(fp_eligible), 4) if fp_eligible else None

    total_repairs = sum(ln.repair_rounds for ln in lanes)
    lanes_with_repairs = sum(1 for ln in lanes if ln.repair_rounds > 0)
    avg_repairs = round(total_repairs / total_lanes, 4) if total_lanes > 0 else None
    top_findings = [
        {"key": k, "count": v}
        for k, v in sorted(finding_totals.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    lead_times = [
        max(0.0, ln.completed_at - ln.created_at)
        for ln in lanes
        if _is_completed(ln) and ln.completed_at is not None
    ]

    verdict_events = [
        ev for ev in ledger.list_events(kind="review_verdict") if ev.lane_id in lane_ids
    ]
    by_verdict: dict[str, int] = {}
    cap_exceeded_count = 0
    seen_verdict_event_ids: set[str] = set()
    total_verdicts = 0
    for ev in verdict_events:
        ev_id = ev.payload.get("event_id") if isinstance(ev.payload, Mapping) else None
        if ev_id is not None and str(ev_id):
            key = str(ev_id)
            if key in seen_verdict_event_ids:
                continue
            seen_verdict_event_ids.add(key)
        total_verdicts += 1
        v = str(ev.payload.get("verdict") or "UNKNOWN")
        by_verdict[v] = by_verdict.get(v, 0) + 1
        if ev.payload.get("cap_exceeded"):
            cap_exceeded_count += 1
    if extra_verdicts:
        for rv in extra_verdicts:
            if not isinstance(rv, Mapping):
                continue
            rv_lane_id = rv.get("lane_id")
            if rv_lane_id not in lane_ids:
                continue
            ev_id = rv.get("event_id")
            if ev_id is not None and str(ev_id):
                key = str(ev_id)
                if key in seen_verdict_event_ids:
                    continue
                seen_verdict_event_ids.add(key)
            total_verdicts += 1
            v = str(rv.get("verdict") or "UNKNOWN")
            by_verdict[v] = by_verdict.get(v, 0) + 1
            if rv.get("cap_exceeded"):
                cap_exceeded_count += 1

    fp_decomp = _compute_first_pass_decomposition(ledger, lanes, lane_ids)

    tokens_report, token_rows = _compute_token_stats(
        ledger,
        lanes,
        lane_ids,
        repo=repo,
        since=since,
        calibration_log=calibration_log,
        agy_brain_dir=agy_brain_dir,
        sync_tokens=sync_tokens,
        extra_token_usage=extra_token_usage,
        herdr_agents=herdr_agents,
    )
    exp_cfg = dict(experiments_config) if experiments_config is not None else load_experiments_config()
    advisor_runs = ledger.list_advisor_runs(limit=1)

    report: dict[str, Any] = {
        "filters": {
            "since": since,
            "repo": repo,
        },
        "summary": {
            "total_lanes": total_lanes,
            "completed_lanes": completed_lanes,
            "active_lanes": active_lanes,
            "completion_rate": completion_rate,
            "by_status": by_status,
            "by_stage": by_stage,
            "by_delivery_mode": by_delivery_mode,
            "first_pass": {
                "eligible": len(fp_eligible),
                "accepted": fp_accepted,
                "rate": fp_rate,
                "code_fix_first_pass": fp_decomp["code_fix_first_pass"],
                "code_fix_first_pass_rate": fp_decomp["code_fix_first_pass_rate"],
                "true_pass": fp_decomp["true_pass"],
                "process_fix_only": fp_decomp["process_fix_only"],
                "code_fix_required": fp_decomp["code_fix_required"],
            },
            "repairs": {
                "total_rounds": total_repairs,
                "lanes_with_repairs": lanes_with_repairs,
                "avg_rounds": avg_repairs,
                "top_findings": top_findings,
            },
            "escalations": {
                "ceo_wakes": sum(ln.ceo_wakes for ln in lanes),
                "human_escalations": sum(ln.human_escalations for ln in lanes),
                "jev_overrides": sum(ln.jev_overrides for ln in lanes),
            },
            "lead_time_seconds": _distribution(lead_times),
        },
        "stages": _compute_stage_stats(ledger, lanes),
        "verdicts": {
            "total": total_verdicts,
            "by_verdict": by_verdict,
            "cap_exceeded_count": cap_exceeded_count,
        },
        "failures": _compute_failure_stats(ledger, lanes, lane_ids),
        "agent_tasks": _compute_agent_task_stats(ledger, lane_ids=lane_ids, repo=repo, since=since),
        "tokens": tokens_report,
        "permissions": compute_permission_stats(
            ledger,
            since=since,
            repo=repo,
            extra_records=extra_permission_requests,
            now=ref_now,
        ),
        "timeseries": _compute_timeseries(lanes, token_rows, since=since, now=ref_now),
        "pipeline_versions": _compute_pipeline_version_stats(ledger, lanes),
        "experiments": compute_experiment_stats(lanes, token_rows=token_rows, experiments_config=exp_cfg),
        "advisor": advisor_runs[0].to_dict() if advisor_runs else None,
        "breakdowns": {
            "repo": _compute_breakdown_rows(lanes, lambda ln: ln.repo_name),
            "model": compute_model_breakdown(lanes),
            "delivery_mode": _compute_breakdown_rows(lanes, lambda ln: ln.delivery_mode),
            "lanes": _compute_breakdown_rows(lanes, lambda ln: ln.lane_count),
            "pipeline_version": _compute_breakdown_rows(lanes, lambda ln: ln.pipeline_version or "unversioned"),
            "experiment": _compute_breakdown_rows(
                lanes,
                lambda ln: ",".join(f"{k}={v}" for k, v in sorted((ln.experiments or {}).items())) or "none",
            ),
        },
    }

    if include_jev:
        report["jev"] = _compute_jev_stats(
            calibration_log=calibration_log,
            active_gates=active_gates,
            since=since,
            repo=repo,
            repo_names=repo_names,
            repo_lane_ids=repo_lane_ids,
        )

    return report


def _fmt_pct(rate: float | None) -> str:
    if rate is None:
        return "n/a"
    return f"{rate * 100:.0f}%"


def _fmt_mm_ss(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def _fmt_dur(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h{mins:02d}m{secs:02d}s"
    return f"{mins:02d}m{secs:02d}s"


SIDEBAR_STALE_IDLE_SECONDS = 300.0
SIDEBAR_TOKENS = ("factory_perm", "factory_alert", "factory_warn", "factory_stats")
SIDEBAR_AUX_TOKENS = ("factory_perm_panes",)

_SIDEBAR_STAGE_SHORT = {
    "plan": "plan",
    "implement": "impl",
    "review": "rev",
    "deliver": "deliv",
    "closeout": "close",
    "done": "done",
}


def _fmt_compact_elapsed(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    mins = total // 60
    if mins < 60:
        return f"{mins}m"
    hours, rem_m = divmod(mins, 60)
    return f"{hours}h{rem_m}m" if rem_m else f"{hours}h"


def _fmt_compact_tokens(tokens: int | None) -> str:
    if not tokens or tokens <= 0:
        return ""
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if tokens >= 1_000:
        return f"{round(tokens / 1_000)}k"
    return str(tokens)


def format_hq_sidebar_stats(report: Mapping[str, Any], *, max_lanes: int = 4, max_width: int = 24) -> str:
    """Format compact KPI text for the factory-hq workspace row in Herdr's sidebar."""
    summary = report["summary"]
    active = int(summary.get("active_lanes") or 0)
    done = int(summary.get("completed_lanes") or 0)
    avg_rep = (summary.get("repairs") or {}).get("avg_rounds")
    comp_rate = summary.get("completion_rate")
    parts = [f"{active}/{max_lanes}act", f"{done}✓"]
    if avg_rep is not None:
        parts.append(f"R{avg_rep:.1f}")
    if comp_rate is not None:
        cand = " ".join([*parts, f"{round(comp_rate * 100)}%"])
        if len(cand) <= max_width:
            return cand
    return " ".join(parts)[:max_width]


def format_lane_sidebar_stats(
    lane: LaneRecord,
    *,
    token_total: int | None = None,
    now: float | None = None,
    max_width: int = 24,
) -> str:
    """Format compact per-lane stage/repair/elapsed/token stats for Herdr's sidebar."""
    stage = _SIDEBAR_STAGE_SHORT.get(lane.stage, lane.stage[:5])
    if lane.status == "NEEDS_USER":
        badge = f"USR:{stage}"
    elif lane.status == "NEEDS_CEO":
        badge = f"CEO:{stage}"
    elif lane.status == "BLOCKED_LANE":
        badge = f"BLK:{stage}"
    elif lane.status == "AWAIT_INTAKE":
        badge = "INTAKE"
    elif lane.status == "WAIT_WIKI_LOCK":
        badge = "WIKI-WAIT"
    elif lane.status == "DONE":
        badge = "DONE"
    else:
        badge = stage
    ref_now = now if now is not None else time.time()
    elapsed = _fmt_compact_elapsed((lane.completed_at or ref_now) - lane.created_at)
    parts = [badge, f"R{lane.repair_rounds}", elapsed]
    tok = _fmt_compact_tokens(token_total)
    if tok:
        cand = " ".join([*parts, tok])
        if len(cand) <= max_width:
            return cand
    return " ".join(parts)[:max_width]


def is_cleanup_hold(lane: LaneRecord) -> bool:
    """Return True when a DONE lane is held on a cleanup_hold blocker."""
    return lane.status == "DONE" and (lane.blocker_summary or "").strip().startswith("cleanup_hold:")


def format_lane_sidebar_badge(
    lane: LaneRecord,
    *,
    token_total: int | None = None,
    now: float | None = None,
    idle_seconds: float | None = None,
    stale_after_seconds: float = SIDEBAR_STALE_IDLE_SECONDS,
    has_blocked_pane: bool = False,
    has_permission_block: bool = False,
    progress: ProgressSnapshot | None = None,
    max_width: int = 24,
) -> tuple[str, str]:
    """Return `(token_name, text)` with perm/alert/warn/normal severity for Herdr's sidebar."""
    stage = _SIDEBAR_STAGE_SHORT.get(lane.stage, lane.stage[:5])
    ref_now = now if now is not None else time.time()
    elapsed = _fmt_compact_elapsed((lane.completed_at or ref_now) - lane.created_at)

    if has_permission_block or (lane.status == "NEEDS_USER" and lane.failure_category == "permission_blocked"):
        return ("factory_perm", f"🔑PERM:{stage} {elapsed}"[:max_width])
    if lane.status == "AWAIT_INTAKE":
        return ("factory_alert", f"▲INTAKE {elapsed}"[:max_width])
    if lane.status == "NEEDS_USER" or has_blocked_pane:
        return ("factory_alert", f"▲USER:{stage} {elapsed}"[:max_width])
    if lane.status == "BLOCKED_LANE":
        return ("factory_alert", f"▲BLK:{stage} R{lane.repair_rounds} {elapsed}"[:max_width])
    if is_cleanup_hold(lane):
        return ("factory_alert", f"▲CLEANUP {elapsed}"[:max_width])

    if lane.status == "NEEDS_CEO":
        return ("factory_warn", f"▲CEO:{stage} R{lane.repair_rounds} {elapsed}"[:max_width])
    if lane.status == "HELD":
        return ("factory_stats", f"⏸HELD:{stage} {elapsed}"[:max_width])
    if lane.status == "WAIT_WIKI_LOCK":
        return ("factory_warn", f"⏱WIKI:{stage} {elapsed}"[:max_width])
    if lane.status == "RUN" and progress is not None:
        if progress.is_stalled(now=ref_now):
            age_str = _fmt_compact_elapsed(progress.age_seconds(now=ref_now))
            return ("factory_warn", f"⏱STALL {progress.count_label()} {age_str}"[:max_width])
        if progress.is_failed:
            return ("factory_alert", f"▲FAIL {progress.count_label()} {stage}"[:max_width])
    if (
        lane.status == "RUN"
        and idle_seconds is not None
        and stale_after_seconds > 0
        and idle_seconds >= stale_after_seconds
    ):
        idle_str = _fmt_compact_elapsed(idle_seconds)
        return ("factory_warn", f"⏱STALE:{stage} {idle_str}"[:max_width])
    if lane.status == "RUN" and progress is not None and not progress.is_done:
        focus = progress.current_target or progress.phase or elapsed
        cand = f"{stage} {progress.count_label()} {focus}".strip()
        return ("factory_stats", cand[:max_width])

    return (
        "factory_stats",
        format_lane_sidebar_stats(lane, token_total=token_total, now=ref_now, max_width=max_width),
    )


def format_hq_sidebar_badge(
    report: Mapping[str, Any],
    *,
    max_lanes: int = 4,
    attention_count: int = 0,
    ceo_count: int = 0,
    stale_count: int = 0,
    warn_count: int = 0,
    ceo_blocked: bool = False,
    permission_count: int = 0,
    ceo_permission: bool = False,
    max_width: int = 24,
) -> tuple[str, str]:
    """Return `(token_name, text)` for `factory-hq` surfacing permission/attention/ceo/stale/warn counts."""
    summary = report["summary"]
    active = int(summary.get("active_lanes") or 0)
    done = int(summary.get("completed_lanes") or 0)

    def _fit(token: str, head: str) -> tuple[str, str]:
        full = f"{head} {active}/{max_lanes}act {done}✓"
        if len(full) <= max_width:
            return (token, full)
        return (token, f"{head} {active}/{max_lanes}act"[:max_width])

    if ceo_permission:
        other_perms = max(0, permission_count - 1)
        head = f"🔑CEO+{other_perms}P" if other_perms > 0 else "🔑CEO PERM"
        return _fit("factory_perm", head)
    if permission_count > 0:
        head = f"🔑{permission_count}P ▲{attention_count}" if attention_count > 0 else f"🔑{permission_count} PERM"
        return _fit("factory_perm", head)
    if ceo_blocked:
        return _fit("factory_alert", f"▲CEO+{attention_count}" if attention_count > 0 else "▲CEO BLOCKED")
    if attention_count > 0:
        return _fit("factory_alert", f"▲{attention_count} ATTN")
    if ceo_count > 0:
        return _fit("factory_warn", f"▲{ceo_count} CEO")
    if stale_count > 0:
        return _fit("factory_warn", f"⏱{stale_count} STALE")
    if warn_count > 0:
        return _fit("factory_warn", f"▲{warn_count} WARN")
    return ("factory_stats", format_hq_sidebar_stats(report, max_lanes=max_lanes, max_width=max_width))


def render_compact_kpis(report: Mapping[str, Any]) -> str:
    """Render a 1-line KPI rollup suitable for the factory-ctl status/watch header."""
    summary = report["summary"]
    done = summary["completed_lanes"]
    total = summary["total_lanes"]
    done_pct = _fmt_pct(summary["completion_rate"])

    fp = summary["first_pass"]
    fp_pct = _fmt_pct(fp["rate"])
    cf_pct = _fmt_pct(fp.get("code_fix_first_pass_rate"))

    avg_rep = summary["repairs"]["avg_rounds"]
    avg_rep_str = f"{avg_rep:.1f}" if avg_rep is not None else "n/a"

    esc = summary["escalations"]
    lead_med = _fmt_mm_ss(summary["lead_time_seconds"]["median"])

    return (
        f"KPIs: done={done}/{total} ({done_pct}) | "
        f"1st-pass={fp['accepted']}/{fp['eligible']} ({fp_pct}) | "
        f"code-fix-pass={cf_pct} | "
        f"avg-rep={avg_rep_str} | "
        f"esc={esc['ceo_wakes']}c/{esc['human_escalations']}h | "
        f"lead-med={lead_med}"
    )


def _render_breakdown_table(title: str, rows: list[Mapping[str, Any]]) -> list[str]:
    lines = [
        f"Breakdown ({title}):",
        f"{'KEY':<24} {'LANES':<7} {'DONE':<6} {'ACT':<5} {'1ST-PASS':<10} {'AVG-REP':<8} {'ESC':<9} {'LEAD-MED':<10}",
        "-" * 86,
    ]
    if not rows:
        lines.append("(no matching lanes)")
        return lines
    for r in rows:
        avg_rep = f"{r['avg_repair_rounds']:.2f}" if r["avg_repair_rounds"] is not None else "n/a"
        esc = f"{r['ceo_wakes']}c/{r['human_escalations']}h"
        lines.append(
            f"{str(r['key'])[:24]:<24} {r['total_lanes']:<7} {r['completed_lanes']:<6} "
            f"{r['active_lanes']:<5} {_fmt_pct(r['first_pass_rate']):<10} {avg_rep:<8} "
            f"{esc:<9} {_fmt_dur(r['median_lead_time_seconds']):<10}"
        )
    return lines


def render_stats(report: Mapping[str, Any], *, group_by: str | None = None) -> str:
    """Render a full plain-ASCII pipeline statistics and telemetry report."""
    filters = report["filters"]
    since = filters.get("since")
    since_label = (
        datetime.fromtimestamp(since).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        if since is not None
        else "all"
    )
    repo_label = filters.get("repo") or "all"

    summary = report["summary"]
    fp = summary["first_pass"]
    repairs = summary["repairs"]
    esc = summary["escalations"]
    lead = summary["lead_time_seconds"]
    verdicts = report["verdicts"]

    avg_rep_str = f"{repairs['avg_rounds']:.2f}" if repairs["avg_rounds"] is not None else "n/a"
    lines = [
        "=== FACTORY PIPELINE STATS ===",
        f"Window: {since_label} | Repo: {repo_label}",
        "",
        "Core KPIs:",
        f"  Lanes:      total={summary['total_lanes']} completed={summary['completed_lanes']} "
        f"active={summary['active_lanes']} completion={_fmt_pct(summary['completion_rate'])}",
        f"  First-Pass: {fp['accepted']}/{fp['eligible']} ({_fmt_pct(fp['rate'])}) "
        f"code-fix-ceiling={_fmt_pct(fp.get('code_fix_first_pass_rate'))}",
        f"  Repairs:    rounds={repairs['total_rounds']} lanes_repaired={repairs['lanes_with_repairs']} avg={avg_rep_str}",
        f"  Escalation: ceo_wakes={esc['ceo_wakes']} human={esc['human_escalations']} jev_overrides={esc['jev_overrides']}",
        f"  Lead Time:  samples={lead['sample_count']} min={_fmt_dur(lead['min'])} "
        f"med={_fmt_dur(lead['median'])} mean={_fmt_dur(lead['mean'])} "
        f"p90={_fmt_dur(lead['p90'])} max={_fmt_dur(lead['max'])}",
        f"  Verdicts:   total={verdicts['total']} cap_exceeded={verdicts['cap_exceeded_count']} "
        f"by_verdict={json.dumps(verdicts['by_verdict'], sort_keys=True)}",
        "",
        "Stage Timings:",
        f"{'STAGE':<12} {'LANES':<7} {'VISITS':<8} {'TOTAL':<10} {'MEDIAN':<10} {'MEAN':<10} {'P90':<10} {'MAX':<10}",
        "-" * 82,
    ]

    stages = report["stages"]
    for st in CANONICAL_STAGES:
        s = stages[st]
        if s["lanes_sampled"] == 0:
            lines.append(f"{st:<12} {0:<7} {0:<8} {'n/a':<10} {'n/a':<10} {'n/a':<10} {'n/a':<10} {'n/a':<10}")
        else:
            lines.append(
                f"{st:<12} {s['lanes_sampled']:<7} {s['visits']:<8} "
                f"{_fmt_dur(s['total_seconds']):<10} {_fmt_dur(s['median_seconds']):<10} "
                f"{_fmt_dur(s['mean_seconds']):<10} {_fmt_dur(s['p90_seconds']):<10} {_fmt_dur(s['max_seconds']):<10}"
            )

    lines.append("")
    lines.append("Top Finding Keys:")
    if repairs["top_findings"]:
        for item in repairs["top_findings"]:
            lines.append(f"  {item['key']}: {item['count']}")
    else:
        lines.append("  (none)")

    dims = (group_by,) if group_by is not None else ("repo", "model")
    for dim in dims:
        lines.append("")
        lines.extend(_render_breakdown_table(dim, report["breakdowns"].get(dim, [])))

    failures = report.get("failures") or {}
    lines.append("")
    lines.append(
        f"Failed & Blocked Runs: terminal={failures.get('terminal_failed_lanes', 0)} "
        f"blocked={failures.get('currently_blocked_lanes', 0)} "
        f"rate={_fmt_pct(failures.get('failure_rate'))} "
        f"events={failures.get('blocker_events_total', 0)}"
    )
    by_cat = failures.get("by_category") or {}
    if by_cat:
        lines.append(f"  Categories: {json.dumps(by_cat, sort_keys=True)}")
    for rf in (failures.get("recent_failures") or [])[:5]:
        lines.append(
            f"  - {rf['lane_id']} [{rf['status']}/{rf['stage']}] {rf['failure_category']}: "
            f"{(rf.get('blocker_summary') or '')[:60]}"
        )

    at = report.get("agent_tasks") or {}
    lines.append("")
    lines.append(f"Agent Tasks (total={at.get('total', 0)}):")
    by_rm = at.get("by_role_model") or {}
    if not by_rm:
        lines.append("  (none)")
    else:
        lines.append(f"  {'ROLE:MODEL':<34} {'TOT':<5} {'DONE':<5} {'FAIL':<5} {'BLK':<4} {'ROT':<4} {'MED-DUR':<10}")
        lines.append("  " + "-" * 72)
        for key, item in by_rm.items():
            lines.append(
                f"  {key[:34]:<34} {item['total']:<5} {item['completed']:<5} {item['failed']:<5} "
                f"{item['blocked']:<4} {item['rotated']:<4} {_fmt_dur(item['median_duration_seconds']):<10}"
            )

    tokens = report.get("tokens") or {}
    lines.append("")
    lines.append(f"Token Usage by Model (unobserved={tokens.get('unobserved_total', 0)}):")
    by_scope = tokens.get("by_scope") or {}
    any_tok = False
    for sc in (*TOKEN_SCOPES, *sorted(k for k in by_scope if k not in TOKEN_SCOPES)):
        models = (by_scope.get(sc) or {}).get("by_model") or []
        if not models:
            continue
        any_tok = True
        lines.append(f"  [{sc}]")
        for m in models:
            cost_str = f"${m['cost_usd']:.6f}" if m.get("cost_status") == "known" and m.get("cost_usd") is not None else "unknown"
            lines.append(
                f"    {m['model']} ({m['runtime']}): obs={m['observed_sessions']} unobs={m['unobserved_sessions']} "
                f"in={m['input_tokens']} cache_r={m['cache_read_tokens']} out={m['output_tokens']} "
                f"reas={m['reasoning_tokens']} calls={m['api_calls']} cost={cost_str}"
            )
    if not any_tok:
        lines.append("  (none)")

    pvs = report.get("pipeline_versions") or []
    lines.append("")
    lines.append("Pipeline Versions & Changes:")
    if not pvs:
        lines.append("  (none)")
    else:
        for pv in pvs[-5:]:
            delta = pv.get("delta_vs_prev") or {}
            delta_str = ""
            if delta:
                delta_str = f" delta_fp={delta.get('first_pass_delta')} delta_fail={delta.get('failure_rate_delta')}"
            lines.append(
                f"  {pv['version']} ({pv.get('summary')}) lanes={pv['lanes']} "
                f"comp={_fmt_pct(pv.get('completion_rate'))} fail={_fmt_pct(pv.get('failure_rate'))}{delta_str}"
            )

    exps = report.get("experiments") or []
    if exps:
        lines.append("")
        lines.append("A/B Experiments:")
        for exp in exps:
            lines.append(f"  {exp['experiment_id']} (dim={exp.get('dimension')}):")
            for v in exp.get("variants") or []:
                lines.append(
                    f"    {v['variant']}: lanes={v['lanes']} 1st-pass={_fmt_pct(v.get('first_pass_rate'))} "
                    f"fail={_fmt_pct(v.get('failure_rate'))} avg-rep={v.get('avg_repair_rounds')}"
                )
            for c in exp.get("comparisons") or []:
                lines.append(
                    f"    vs {c['control']} -> {c['treatment']} [{c['readiness']}]: "
                    f"fp_delta={c.get('first_pass_delta')} fail_delta={c.get('failure_rate_delta')}"
                )

    adv = report.get("advisor")
    if adv is not None:
        lines.append("")
        lines.append(f"Latest Advisor Digest (#{adv.get('id')} {adv.get('status')}): {adv.get('digest')}")

    jev = report.get("jev")
    if jev is not None:
        lines.append("")
        lines.append(
            f"Jev Gate Telemetry (available={jev['available']}, log={jev['log_path']}, "
            f"asks={jev['total_ask_calls']}, shadows={jev['total_shadow_comparisons']}, "
            f"tokens={jev['total_input_tokens']}, cost=${jev['total_cost_usd']:.6f}, "
            f"malformed={jev['malformed_lines']}):"
        )
        lines.append(
            f"{'GATE':<22} {'MODE':<8} {'ASKS':<6} {'UNSURE':<7} {'LOW-M':<6} "
            f"{'AVG-MS':<8} {'P90-MS':<8} {'TOKENS':<9} {'COST($)':<10} {'SHADOW':<7} {'AGREE':<8}"
        )
        lines.append("-" * 108)
        for gate in JEV_GATES:
            g = jev["gates"][gate]
            mode = "active" if g["active"] else "shadow"
            avg_ms = f"{g['avg_latency_ms']:.1f}" if g["avg_latency_ms"] is not None else "n/a"
            p90_ms = f"{g['p90_latency_ms']:.1f}" if g["p90_latency_ms"] is not None else "n/a"
            agree_str = _fmt_pct(g["shadow_agree_rate"])
            lines.append(
                f"{gate:<22} {mode:<8} {g['ask_calls']:<6} {g['transport_unsure']:<7} {g['low_margin_calls']:<6} "
                f"{avg_ms:<8} {p90_ms:<8} {g['input_tokens_total']:<9} {g['cost_usd_total']:<10.6f} "
                f"{g['shadow_comparisons']:<7} {agree_str:<8}"
            )

    return "\n".join(lines)


def build_pipeline_snapshot(
    ledger: FactoryLedger,
    *,
    since: float | None = None,
    repo: str | None = None,
    calibration_log: Path | None = DEFAULT_CALIBRATION_LOG,
    active_gates: Mapping[str, bool] | None = None,
    include_jev: bool = True,
    beads_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable pipeline snapshot for stats-tracking consumers."""
    stats_report = compute_stats(
        ledger,
        since=since,
        repo=repo,
        calibration_log=calibration_log,
        active_gates=active_gates,
        include_jev=include_jev,
    )
    active_lanes = ledger.list_lanes(active_only=True)
    if repo:
        resolved_path = Path(repo).expanduser().resolve()
        resolved_repo = str(resolved_path)
        active_lanes = [
            ln
            for ln in active_lanes
            if ln.repo_name == repo or ln.repo_root == resolved_repo or ln.repo_root == repo
        ]

    beads_summary: dict[str, Any] | None = None
    if beads_snapshot is not None:
        issues = beads_snapshot.get("issues") or []
        status_counts = dict(beads_snapshot.get("status_counts") or {})
        errors = beads_snapshot.get("errors") or {}
        beads_summary = {
            "repos_scanned": int(beads_snapshot.get("repos_scanned") or 0),
            "repos_with_beads": int(beads_snapshot.get("repos_with_beads") or 0),
            "status_counts": {str(k): int(v) for k, v in status_counts.items()},
            "open_total": len(issues),
            "error_count": len(errors),
        }

    return {
        "schema_version": 1,
        "generated_at": round(time.time(), 3),
        "stats": stats_report,
        "wiki_lock": ledger.lock_status("wiki"),
        "active_lanes": [ln.to_dict() for ln in active_lanes],
        "beads_summary": beads_summary,
    }
