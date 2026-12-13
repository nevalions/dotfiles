"""Read-only skill telemetry & evaluation aggregation, maintenance decisions, and TUI/CLI renderers."""

from __future__ import annotations

import statistics
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .ledger import (
    FactoryLedger,
    SkillAttemptTotalRecord,
    SkillEvaluationRecord,
    SkillObservationRecord,
)
from .skills_inventory import load_skills_config
from .stats import parse_since
from .tui_kit import DashLine, Segment, clamp_segments, empty_state, fact_grid, grid, kpi_tiles, page_header, summary_segments, toolbar

SORT_MODES: tuple[str, ...] = ("loads", "pass_rate", "delta", "name")


def _median_or_none(values: Sequence[int | float | None]) -> float | None:
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return None
    return float(statistics.median(clean))


def _sum_optional_ints(records: Sequence[Any], attr: str) -> int | None:
    vals = [getattr(r, attr) for r in records if getattr(r, attr) is not None]
    if not vals:
        return None
    return int(sum(int(v) for v in vals))


def _fmt_num(val: int | float | None, *, unavailable: str = "[UNAVAIL]") -> str:
    if val is None:
        return unavailable
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    if isinstance(val, float):
        return f"{val:.1f}"
    return str(val)


def _fmt_status_badge(status: str) -> str:
    low = (status or "").strip().lower()
    if low == "not_run":
        return "[NOT_RUN]"
    if low == "blocked":
        return "[BLOCKED]"
    if low == "incomplete":
        return "[INCOMP]"
    if low == "unknown":
        return "[UNKNOWN]"
    if low == "unobserved":
        return "[UNOBS]"
    if low == "ok":
        return "[OK]"
    if low == "fail":
        return "[FAIL]"
    return f"[{low.upper()}]" if low else "[UNKNOWN]"


def _fmt_ts(ts: float | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _decide_recommendation(
    tier1: Mapping[str, Any],
    tier2: Mapping[str, Any],
    tier3: Mapping[str, Any],
    thresholds: Mapping[str, Any],
) -> dict[str, Any]:
    min_sample = int(thresholds.get("min_sample_size", 3))
    min_delta = float(thresholds.get("min_pass_delta_pp", 5.0))
    quality_floor = float(thresholds.get("quality_floor_pass_rate", 0.8))
    max_tok_oh = float(thresholds.get("max_token_overhead_pct", 25.0))
    max_lat_oh = float(thresholds.get("max_latency_overhead_pct", 25.0))
    t3_status = str(tier3.get("status") or "not_run")
    t1_status = str(tier1.get("status") or "not_run")

    if t3_status == "not_run" and t1_status == "not_run" and str(tier2.get("status") or "not_run") == "not_run":
        return {
            "action": "not_evaluated",
            "reason": "no_evaluations_recorded",
            "requires_human_review": True,
        }
    if t3_status in {"not_run", "blocked", "incomplete"}:
        return {
            "action": "collect_more_evidence",
            "reason": f"tier3_{t3_status}",
            "requires_human_review": True,
        }
    sample_size = int(tier3.get("sample_size") or 0)
    if sample_size < min_sample:
        return {
            "action": "collect_more_evidence",
            "reason": f"sample_size_below_min_{min_sample}",
            "requires_human_review": True,
        }
    missed_loads = int(tier3.get("missed_loads") or 0)
    if missed_loads > 0:
        return {
            "action": "revise_description",
            "reason": "automatic_routing_misses",
            "requires_human_review": True,
        }
    t3_metrics = tier3.get("metrics") if isinstance(tier3.get("metrics"), Mapping) else {}
    with_pass_rate = t3_metrics.get("with_pass_rate")
    if isinstance(with_pass_rate, (int, float)) and float(with_pass_rate) < quality_floor:
        return {
            "action": "revise_instructions",
            "reason": "below_quality_floor",
            "requires_human_review": True,
        }
    tok_oh = t3_metrics.get("token_overhead_pct")
    lat_oh = t3_metrics.get("latency_overhead_pct")
    if (isinstance(tok_oh, (int, float)) and float(tok_oh) > max_tok_oh) or (
        isinstance(lat_oh, (int, float)) and float(lat_oh) > max_lat_oh
    ):
        return {
            "action": "revise_instructions",
            "reason": "overhead_exceeds_threshold",
            "requires_human_review": True,
        }
    pass_delta = tier3.get("pass_delta_pp")
    if tier3.get("deterministic_pass") is False or (pass_delta is not None and float(pass_delta) < min_delta):
        return {
            "action": "revise_instructions",
            "reason": "behavior_or_pass_delta_below_threshold",
            "requires_human_review": True,
        }
    if pass_delta is not None and float(pass_delta) >= min_delta:
        return {
            "action": "keep",
            "reason": "verified_pass_delta_above_threshold",
            "requires_human_review": True,
        }
    return {
        "action": "collect_more_evidence",
        "reason": "inconclusive_tier3_metrics",
        "requires_human_review": True,
    }


def _summarize_tier(evals: Sequence[SkillEvaluationRecord], *, tier: int = 0) -> dict[str, Any]:
    if not evals:
        base: dict[str, Any] = {"status": "not_run", "count": 0}
        if tier == 1:
            base.update({"finding_codes": [], "nvidia_status": "not_run", "nvidia_blocked_reason": "", "last_evaluated_at": None})
        elif tier == 2:
            base.update({"candidates": [], "last_evaluated_at": None})
        elif tier == 3:
            base.update({"by_model": [], "last_evaluated_at": None})
        return base

    latest = evals[-1]
    summary: dict[str, Any] = {
        "status": latest.status,
        "count": len(evals),
        "latest_eval_id": latest.eval_id,
        "runtime": latest.runtime,
        "model": latest.model,
        "effort": latest.effort,
        "method": latest.method,
        "blocked_reason": latest.blocked_reason,
        "verdict": latest.verdict,
        "sample_size": latest.sample_size,
        "pass_delta_pp": latest.pass_delta_pp,
        "median_elapsed_delta_ms": latest.median_elapsed_delta_ms,
        "median_token_delta": latest.median_token_delta,
        "disagreement_count": latest.disagreement_count,
        "expected_loads": latest.expected_loads,
        "missed_loads": latest.missed_loads,
        "unexpected_loads": latest.unexpected_loads,
        "explicit_loads": latest.explicit_loads,
        "deterministic_pass": latest.deterministic_pass,
        "rubric_verdict": latest.rubric_verdict,
        "peer_skill_id": latest.peer_skill_id,
        "peer_skill_revision": latest.peer_skill_revision,
        "metrics": dict(latest.metrics),
        "recorded_at": latest.recorded_at,
        "last_evaluated_at": latest.recorded_at,
    }
    if tier == 1:
        summary["finding_codes"] = list(latest.metrics.get("finding_codes") or [])
        summary["nvidia_status"] = str(latest.metrics.get("nvidia_status") or "not_run")
        summary["nvidia_blocked_reason"] = str(latest.metrics.get("nvidia_blocked_reason") or "")
    elif tier == 2:
        by_peer: dict[str, SkillEvaluationRecord] = {}
        for ev in evals:
            by_peer[ev.peer_skill_id] = ev
        summary["candidates"] = [
            {
                "peer_skill_id": ev.peer_skill_id,
                "peer_skill_revision": ev.peer_skill_revision,
                "method": ev.method,
                "model": ev.model,
                "status": ev.status,
                "verdict": ev.verdict,
                "blocked_reason": ev.blocked_reason,
                "recorded_at": ev.recorded_at,
            }
            for ev in by_peer.values()
        ]
    elif tier == 3:
        by_m: dict[tuple[str, str, str], SkillEvaluationRecord] = {}
        for ev in evals:
            by_m[(ev.runtime, ev.model, ev.effort)] = ev
        summary["by_model"] = [
            {
                "runtime": ev.runtime,
                "model": ev.model,
                "effort": ev.effort,
                "status": ev.status,
                "blocked_reason": ev.blocked_reason,
                "sample_size": ev.sample_size,
                "pass_delta_pp": ev.pass_delta_pp,
                "median_elapsed_delta_ms": ev.median_elapsed_delta_ms,
                "median_token_delta": ev.median_token_delta,
                "disagreement_count": ev.disagreement_count,
                "expected_loads": ev.expected_loads,
                "missed_loads": ev.missed_loads,
                "unexpected_loads": ev.unexpected_loads,
                "explicit_loads": ev.explicit_loads,
                "deterministic_pass": ev.deterministic_pass,
                "rubric_verdict": ev.rubric_verdict,
                "recorded_at": ev.recorded_at,
                "last_evaluated_at": ev.recorded_at,
            }
            for ev in by_m.values()
        ]
    return summary


def _filter_extra_skill_records(
    rows: Sequence[Any],
    *,
    since_ts: float | None = None,
    skill: str | None = None,
    revision: str | None = None,
    runtime: str | None = None,
    model: str | None = None,
    role: str | None = None,
    source: str | None = None,
) -> list[Any]:
    out: list[Any] = []
    for r in rows:
        if since_ts is not None and r.recorded_at < since_ts:
            continue
        if skill is not None and getattr(r, "skill_id", None) != skill:
            continue
        if revision is not None and getattr(r, "skill_revision", None) != revision:
            continue
        if runtime is not None and r.runtime != runtime:
            continue
        if model is not None and r.model != model:
            continue
        if role is not None and getattr(r, "role", None) != role:
            continue
        if source is not None and source != "all" and r.source != source:
            continue
        out.append(r)
    return out


def compute_skills_report(
    ledger: FactoryLedger,
    *,
    since: str | float | None = None,
    skill: str | None = None,
    revision: str | None = None,
    runtime: str | None = None,
    model: str | None = None,
    role: str | None = None,
    source: str | None = None,
    config_path: Path | str | None = None,
    now: float | None = None,
    extra_skill_observations: Sequence[SkillObservationRecord] | None = None,
    extra_skill_attempt_totals: Sequence[SkillAttemptTotalRecord] | None = None,
    extra_skill_evaluations: Sequence[SkillEvaluationRecord] | None = None,
) -> dict[str, Any]:
    """Build a strictly read-only skills report from state.db plus optional fleet records."""
    now_ts = float(now if now is not None else time.time())
    since_ts = float(since) if isinstance(since, (int, float)) else parse_since(since, now=now_ts)
    cfg = load_skills_config(config_path)
    thresholds = cfg.get("thresholds") or {}

    obs_rows = list(
        ledger.list_skill_observations(
            since=since_ts,
            skill_id=skill,
            skill_revision=revision,
            runtime=runtime,
            model=model,
            role=role,
            source=source,
        )
    )
    total_rows = list(
        ledger.list_skill_attempt_totals(
            since=since_ts,
            runtime=runtime,
            model=model,
            role=role,
            source=source,
        )
    )
    eval_rows = list(
        ledger.list_skill_evaluations(
            since=since_ts,
            skill_id=skill,
            skill_revision=revision,
            runtime=runtime,
            model=model,
            source=source,
        )
    )

    if extra_skill_observations:
        obs_rows.extend(
            _filter_extra_skill_records(
                extra_skill_observations,
                since_ts=since_ts,
                skill=skill,
                revision=revision,
                runtime=runtime,
                model=model,
                role=role,
                source=source,
            )
        )
    if extra_skill_attempt_totals:
        total_rows.extend(
            _filter_extra_skill_records(
                extra_skill_attempt_totals,
                since_ts=since_ts,
                runtime=runtime,
                model=model,
                role=role,
                source=source,
            )
        )
    if extra_skill_evaluations:
        eval_rows.extend(
            _filter_extra_skill_records(
                extra_skill_evaluations,
                since_ts=since_ts,
                skill=skill,
                revision=revision,
                runtime=runtime,
                model=model,
                source=source,
            )
        )
        eval_rows.sort(key=lambda r: (r.recorded_at, r.eval_id))

    if skill is not None or revision is not None:
        matching_attempts = {r.attempt_id for r in obs_rows}
        filtered_totals = [t for t in total_rows if t.attempt_id in matching_attempts]
    else:
        filtered_totals = list(total_rows)

    attempt_by_id: dict[str, SkillAttemptTotalRecord] = {t.attempt_id: t for t in filtered_totals}
    distinct_tasks = len({t.task_hash for t in filtered_totals})
    distinct_attempts = len(attempt_by_id)
    retries = sum(1 for t in filtered_totals if t.retry_round > 0)
    verified_passes = sum(1 for t in filtered_totals if t.outcome == "pass")
    evaluated_tasks = sum(1 for t in filtered_totals if t.outcome in {"pass", "fail"})
    unknown_outcomes = sum(1 for t in filtered_totals if t.outcome == "unknown")
    observed_attempts = sum(1 for t in filtered_totals if t.measurement_status == "observed")
    unobserved_attempts = sum(1 for t in filtered_totals if t.measurement_status == "unobserved")

    totals: dict[str, Any] = {
        "distinct_tasks": distinct_tasks,
        "distinct_attempts": distinct_attempts,
        "retries": retries,
        "verified_passes": verified_passes,
        "evaluated_tasks": evaluated_tasks,
        "unknown_outcomes": unknown_outcomes,
        "observed_count": observed_attempts,
        "unobserved_count": unobserved_attempts,
        "input_tokens": _sum_optional_ints(filtered_totals, "input_tokens"),
        "cache_read_tokens": _sum_optional_ints(filtered_totals, "cache_read_tokens"),
        "cache_write_tokens": _sum_optional_ints(filtered_totals, "cache_write_tokens"),
        "output_tokens": _sum_optional_ints(filtered_totals, "output_tokens"),
        "reasoning_tokens": _sum_optional_ints(filtered_totals, "reasoning_tokens"),
    }

    sources_summary: dict[str, dict[str, int]] = {
        src: {"attempts": 0, "observations": 0, "evaluations": 0}
        for src in ("live", "eval", "fixture")
    }
    for t in filtered_totals:
        if t.source in sources_summary:
            sources_summary[t.source]["attempts"] += 1
    for o in obs_rows:
        if o.source in sources_summary:
            sources_summary[o.source]["observations"] += 1
    for e in eval_rows:
        if e.source in sources_summary:
            sources_summary[e.source]["evaluations"] += 1

    obs_by_key: dict[tuple[str, str], list[SkillObservationRecord]] = defaultdict(list)
    for o in obs_rows:
        if o.skill_id == "__subagent__":
            continue
        obs_by_key[(o.skill_id, o.skill_revision)].append(o)

    evals_by_key: dict[tuple[str, str], list[SkillEvaluationRecord]] = defaultdict(list)
    for e in eval_rows:
        evals_by_key[(e.skill_id, e.skill_revision)].append(e)

    all_keys = sorted(set(obs_by_key.keys()) | set(evals_by_key.keys()))
    skills_out: list[dict[str, Any]] = []

    for sk_id, sk_rev in all_keys:
        sk_obs = obs_by_key.get((sk_id, sk_rev), [])
        sk_evals = evals_by_key.get((sk_id, sk_rev), [])

        loaded_obs = [o for o in sk_obs if o.evidence_kind == "loaded"]
        loaded_sessions = {(o.attempt_id, o.session_hash) for o in loaded_obs}
        observed_loads = len(loaded_sessions)
        total_reads = sum(o.read_count for o in loaded_obs)
        repeated_reads = max(0, total_reads - observed_loads)
        denied_reads = sum(o.read_count for o in sk_obs if o.evidence_kind == "denied_read")
        failed_reads = sum(o.read_count for o in sk_obs if o.evidence_kind == "failed_read")
        advertised_count = sum(1 for o in sk_obs if o.evidence_kind == "advertised")
        requested_count = sum(1 for o in sk_obs if o.evidence_kind == "requested")

        loaded_attempt_ids = {o.attempt_id for o in loaded_obs}
        loaded_attempts = [attempt_by_id[aid] for aid in loaded_attempt_ids if aid in attempt_by_id]
        distinct_lanes = len({o.run_id for o in loaded_obs if o.run_id})
        sk_distinct_tasks = len({o.task_hash for o in loaded_obs})
        sk_retries = sum(1 for a in loaded_attempts if a.retry_round > 0)
        sk_verified_passes = sum(1 for a in loaded_attempts if a.outcome == "pass")
        sk_evaluated_tasks = sum(1 for a in loaded_attempts if a.outcome in {"pass", "fail"})
        sk_unknown_outcomes = sum(1 for a in loaded_attempts if a.outcome == "unknown")

        obs_count = sum(1 for o in sk_obs if o.measurement_status == "observed")
        unobs_count = sum(1 for o in sk_obs if o.measurement_status == "unobserved")
        if obs_count > 0 and unobs_count > 0:
            coverage_status = "partial"
        elif obs_count > 0:
            coverage_status = "observed"
        elif unobs_count > 0:
            coverage_status = "unobserved"
        else:
            coverage_status = "not_run"

        rrm_groups: dict[tuple[str, str, str, str], list[SkillObservationRecord]] = defaultdict(list)
        for o in loaded_obs:
            rrm_groups[(o.runtime, o.role, o.model, o.effort)].append(o)
        by_rrm: list[dict[str, Any]] = []
        for (rt, rl, md, ef), group in sorted(rrm_groups.items()):
            g_attempts = {g.attempt_id for g in group}
            g_totals = [attempt_by_id[aid] for aid in g_attempts if aid in attempt_by_id]
            by_rrm.append(
                {
                    "runtime": rt,
                    "role": rl,
                    "model": md,
                    "effort": ef,
                    "observed_loads": len({(g.attempt_id, g.session_hash) for g in group}),
                    "verified_passes": sum(1 for a in g_totals if a.outcome == "pass"),
                    "evaluated_tasks": sum(1 for a in g_totals if a.outcome in {"pass", "fail"}),
                    "median_elapsed_ms": _median_or_none([g.elapsed_ms for g in group]),
                    "median_output_tokens": _median_or_none([g.output_tokens for g in group]),
                }
            )

        tier1 = _summarize_tier([e for e in sk_evals if e.tier == 1], tier=1)
        tier2 = _summarize_tier([e for e in sk_evals if e.tier == 2], tier=2)
        tier3 = _summarize_tier([e for e in sk_evals if e.tier == 3], tier=3)
        recommendation = _decide_recommendation(tier1, tier2, tier3, thresholds)

        tier_label = next((o.skill_tier for o in sk_obs if o.skill_tier), "")
        skills_out.append(
            {
                "skill_id": sk_id,
                "skill_revision": sk_rev,
                "skill_tier": tier_label,
                "observed_loads": observed_loads,
                "total_reads": total_reads,
                "repeated_reads": repeated_reads,
                "denied_reads": denied_reads,
                "failed_reads": failed_reads,
                "advertised_count": advertised_count,
                "requested_count": requested_count,
                "distinct_lanes": distinct_lanes,
                "distinct_tasks": sk_distinct_tasks,
                "retries": sk_retries,
                "verified_passes": sk_verified_passes,
                "evaluated_tasks": sk_evaluated_tasks,
                "unknown_outcomes": sk_unknown_outcomes,
                "observed_count": obs_count,
                "unobserved_count": unobs_count,
                "coverage_status": coverage_status,
                "median_elapsed_ms": _median_or_none([a.elapsed_ms for a in loaded_attempts]),
                "median_tool_calls": _median_or_none([a.tool_calls for a in loaded_attempts]),
                "median_input_tokens": _median_or_none([a.input_tokens for a in loaded_attempts]),
                "median_cache_read_tokens": _median_or_none([a.cache_read_tokens for a in loaded_attempts]),
                "median_cache_write_tokens": _median_or_none([a.cache_write_tokens for a in loaded_attempts]),
                "median_output_tokens": _median_or_none([a.output_tokens for a in loaded_attempts]),
                "median_reasoning_tokens": _median_or_none([a.reasoning_tokens for a in loaded_attempts]),
                "by_runtime_role_model": by_rrm,
                "tier1": tier1,
                "tier2": tier2,
                "tier3": tier3,
                "recommendation": recommendation,
            }
        )

    return {
        "schema_version": 1,
        "generated_at": now_ts,
        "filters": {
            "since": since if isinstance(since, str) else None,
            "skill": skill,
            "revision": revision,
            "runtime": runtime,
            "model": model,
            "role": role,
            "source": source or "all",
        },
        "totals": totals,
        "sources_summary": sources_summary,
        "skills": skills_out,
    }


def _sort_skill_rows(rows: Sequence[Mapping[str, Any]], sort_by: str) -> list[Mapping[str, Any]]:
    if sort_by == "name":
        return sorted(rows, key=lambda r: (str(r["skill_id"]), str(r["skill_revision"])))
    if sort_by == "pass_rate":
        return sorted(
            rows,
            key=lambda r: (
                -(r["verified_passes"] / r["evaluated_tasks"]) if r["evaluated_tasks"] > 0 else 1.0,
                -r["observed_loads"],
                str(r["skill_id"]),
            ),
        )
    if sort_by == "delta":
        return sorted(
            rows,
            key=lambda r: (
                -(float(r["tier3"].get("pass_delta_pp")))
                if r["tier3"].get("pass_delta_pp") is not None
                else 9999.0,
                -r["observed_loads"],
                str(r["skill_id"]),
            ),
        )
    return sorted(rows, key=lambda r: (-int(r["observed_loads"]), str(r["skill_id"]), str(r["skill_revision"])))


def _badge_style(badge: str) -> str:
    low = badge.strip("[]").lower()
    if low in ("ok", "observed", "pass"):
        return "accent"
    if low in ("fail", "blocked", "error"):
        return "error"
    if low in ("partial", "unobs", "incomp", "unknown", "stale"):
        return "warn"
    return "muted"


SKILL_COLUMNS = (
    ("", 1, "<", 1),
    ("SKILL", 22, "<", 1),
    ("REV", 8, "<", 7),
    ("LOADS", 5, ">", 2),
    ("REP", 3, ">", 8),
    ("DEN", 3, ">", 9),
    ("FAIL", 4, ">", 6),
    ("PASS", 6, ">", 3),
    ("COV", 10, "<", 4),
    ("T3", 9, "<", 5),
    ("ΔPASS", 9, ">", 5),
    ("RECOMMENDATION", 30, "<", 0),
)


def render_skills_segments(
    report: Mapping[str, Any],
    width: int,
    *,
    selected_index: int = 0,
    expanded_keys: frozenset[str] = frozenset(),
    sort_by: str = "loads",
    source_filter: str | None = None,
    search_query: str = "",
    since_label: str | None = None,
) -> tuple[list[DashLine], list[tuple[str, str]]]:
    """Render the skills report into tui_kit segments and selectable row keys."""
    w = max(20, int(width))
    totals = report.get("totals") or {}
    sources = report.get("sources_summary") or {}
    raw_rows = list(report.get("skills") or [])

    q = (search_query or "").strip().lower()
    if q:
        raw_rows = [
            r
            for r in raw_rows
            if q in str(r.get("skill_id", "")).lower() or q in str(r.get("skill_revision", "")).lower()
        ]
    sorted_rows = _sort_skill_rows(raw_rows, sort_by)

    lines: list[DashLine] = []
    selectable: list[tuple[str, str]] = []

    src_label = source_filter or str((report.get("filters") or {}).get("source") or "all")
    n_skills = len(report.get("skills") or [])
    head_summary = summary_segments(
        [
            (f"{len(sorted_rows)}/{n_skills} skills" if q else f"{n_skills} skills", "normal"),
            (f"{totals.get('distinct_tasks', 0)} tasks", "muted"),
            (f"✓{totals.get('verified_passes', 0)}/{totals.get('evaluated_tasks', 0)} pass", "accent"),
        ]
    )
    lines.append(page_header("SKILLS TELEMETRY & EVAL", w, head_summary))
    chips = [
        ("s", "sort", sort_by, sort_by != SORT_MODES[0]),
        ("f", "source", src_label, src_label != "all"),
        ("/", "search", search_query or "-", bool(q)),
    ]
    if since_label is not None:
        chips.append(("w", "window", since_label, since_label != "all"))
    lines.append(toolbar(chips, w, "read-only"))
    lines.extend(
        kpi_tiles(
            [
                ("Tasks", str(totals.get("distinct_tasks", 0)), "accent"),
                ("Attempts", str(totals.get("distinct_attempts", 0)), "accent"),
                (
                    "Pass/Eval",
                    f"{totals.get('verified_passes', 0)}/{totals.get('evaluated_tasks', 0)}",
                    "ok",
                ),
                ("Unk", str(totals.get("unknown_outcomes", 0)), "warn"),
                ("Unobs", str(totals.get("unobserved_count", 0)), "warn"),
                ("OutTok", _fmt_num(totals.get("output_tokens")), "muted"),
            ],
            w,
        )
    )

    src_parts: list[Segment] = [(" Sources ", "muted")]
    for sname in ("live", "eval", "fixture"):
        sdata = sources.get(sname) or {}
        src_parts.append((f" {sname} ", "header"))
        src_parts.append(
            (
                f"att:{sdata.get('attempts', 0)}/obs:{sdata.get('observations', 0)}/ev:{sdata.get('evaluations', 0)} ",
                "normal",
            )
        )
    lines.append(clamp_segments(tuple(src_parts), w))

    if not sorted_rows:
        msg = (
            f"No skills match /{search_query} — press c to clear"
            if q
            else "No skill observations or evaluations recorded — run factory-ctl skills collect"
        )
        lines.append(empty_state(msg, w))
        return lines, selectable

    cells: list[list[Segment]] = []
    for idx, row in enumerate(sorted_rows):
        sk_id = str(row["skill_id"])
        sk_rev = str(row["skill_revision"])
        row_key = f"{sk_id}@{sk_rev}"
        is_exp = row_key in expanded_keys
        t3 = row.get("tier3") or {}
        t3_badge = _fmt_status_badge(str(t3.get("status") or "not_run"))
        t3_delta = f"{float(t3['pass_delta_pp']):+.1f}pp" if t3.get("pass_delta_pp") is not None else "-"
        rec = (row.get("recommendation") or {}).get("action") or "not_evaluated"
        cov_str = _fmt_status_badge(str(row.get("coverage_status") or "unknown"))
        fail_n = int(row.get("failed_reads") or 0)
        cells.append(
            [
                ("▾" if is_exp else ("›" if idx == selected_index else " "), "header"),
                (sk_id, "normal"),
                (sk_rev[:8], "muted"),
                (str(row["observed_loads"]), "normal"),
                (str(row["repeated_reads"]), "muted"),
                (str(row["denied_reads"]), "warn" if row["denied_reads"] else "muted"),
                (str(fail_n), "error" if fail_n else "muted"),
                (f"{row['verified_passes']}/{row['evaluated_tasks']}", "normal"),
                (cov_str, _badge_style(cov_str)),
                (t3_badge, _badge_style(t3_badge)),
                (t3_delta, "accent" if t3_delta.startswith("+") else ("error" if t3_delta.startswith("-") else "muted")),
                (str(rec), "muted" if rec in ("not_evaluated", "keep") else "warn"),
            ]
        )
    header_line, row_lines = grid(SKILL_COLUMNS, cells, w, flex_min=14)
    lines.append(header_line)

    for idx, row in enumerate(sorted_rows):
        sk_id = str(row["skill_id"])
        sk_rev = str(row["skill_revision"])
        row_key = f"{sk_id}@{sk_rev}"
        selectable.append((row_key, sk_id))
        row_line = row_lines[idx]
        if idx == selected_index:
            row_line = tuple((t, "selected") for t, _ in row_line)
        lines.append(row_line)
        if row_key not in expanded_keys:
            continue

        t1 = row.get("tier1") or {}
        t2 = row.get("tier2") or {}
        t3 = row.get("tier3") or {}
        facts: list[tuple[str, str, str]] = [
            (
                "Efficiency",
                f"elapsed {_fmt_num(row.get('median_elapsed_ms'))}ms · tools {_fmt_num(row.get('median_tool_calls'))} · "
                f"in {_fmt_num(row.get('median_input_tokens'))} · out {_fmt_num(row.get('median_output_tokens'))} · "
                f"unk {row.get('unknown_outcomes', 0)} · retries {row.get('retries', 0)}",
                "detail",
            )
        ]
        t1_badge = _fmt_status_badge(str(t1.get("status") or "not_run"))
        facts.append(
            (
                "T1 static",
                f"{t1_badge} verdict {t1.get('verdict') or '[NOT_RUN]'} · codes {','.join(t1.get('finding_codes') or []) or '-'} · "
                f"nv {_fmt_status_badge(str(t1.get('nvidia_status') or 'not_run'))} · {_fmt_ts(t1.get('last_evaluated_at'))}",
                _badge_style(t1_badge) if t1_badge != "[NOT_RUN]" else "detail",
            )
        )
        t2_cands = t2.get("candidates") or []
        for cand in t2_cands or [t2]:
            c_badge = _fmt_status_badge(str(cand.get("status") or "not_run"))
            facts.append(
                (
                    "T2 overlap",
                    f"{c_badge} method {cand.get('method') or '-'} · peer {cand.get('peer_skill_id') or '-'} · "
                    f"verdict {cand.get('verdict') or '[NOT_RUN]'}" + (f" · {_fmt_ts(cand.get('recorded_at'))}" if t2_cands else ""),
                    "detail",
                )
            )
        t3_models = t3.get("by_model") or []
        if t3_models:
            for mrow in t3_models:
                m_delta = (
                    f"{float(mrow['pass_delta_pp']):+.1f}pp"
                    if mrow.get("pass_delta_pp") is not None
                    else _fmt_status_badge(str(mrow.get("status") or "unknown"))
                )
                facts.append(
                    (
                        "T3 routing",
                        f"{_fmt_status_badge(str(mrow.get('status') or 'not_run'))} "
                        f"{mrow.get('runtime') or '-'}/{mrow.get('model') or '-'}/{mrow.get('effort') or '-'} · "
                        f"n {mrow.get('sample_size', 0)} · Δ {m_delta} · exp {mrow.get('expected_loads', 0)} · "
                        f"miss {mrow.get('missed_loads', 0)} · {_fmt_ts(mrow.get('last_evaluated_at'))}",
                        "detail",
                    )
                )
        else:
            t3_delta = (
                f"{float(t3['pass_delta_pp']):+.1f}pp"
                if t3.get("pass_delta_pp") is not None
                else _fmt_status_badge(str(t3.get("status") or "not_run"))
            )
            facts.append(
                (
                    "T3 routing",
                    f"{_fmt_status_badge(str(t3.get('status') or 'not_run'))} rt {t3.get('runtime') or '-'} · "
                    f"model {t3.get('model') or '-'} · effort {t3.get('effort') or '-'} · n {t3.get('sample_size', 0)} · "
                    f"Δ {t3_delta} · exp {t3.get('expected_loads', 0)} · miss {t3.get('missed_loads', 0)} · "
                    f"unexp {t3.get('unexpected_loads', 0)}",
                    "detail",
                )
            )
        for rrm in row.get("by_runtime_role_model") or []:
            facts.append(
                (
                    "Runtime",
                    f"{rrm['runtime']}/{rrm['role']}/{rrm['model']} · loads {rrm['observed_loads']} · "
                    f"pass {rrm['verified_passes']}/{rrm['evaluated_tasks']}",
                    "muted",
                )
            )
        lines.extend(fact_grid(facts, w))

    return lines, selectable


def render_skills_table(report: Mapping[str, Any], width: int = 100) -> str:
    """Render the skills report as plain text sharing render_skills_segments."""
    lines, _ = render_skills_segments(report, width, expanded_keys=frozenset())
    return "\n".join("".join(seg for seg, _ in line) for line in lines)
