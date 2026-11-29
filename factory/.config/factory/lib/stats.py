"""Pipeline statistics, stage-duration aggregation, and Jev telemetry for factory-ctl."""

from __future__ import annotations

import json
import math
import re
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from .jev_questions import DEFAULT_CALIBRATION_LOG, load_gate_modes
from .ledger import FactoryLedger, LaneRecord

CANONICAL_STAGES = ("plan", "implement", "review", "deliver", "closeout")
JEV_GATES = ("intake", "watchdog", "escalation", "diff_risk", "ci_failure", "cleanup_ready")
BREAKDOWN_DIMENSIONS = ("repo", "model", "delivery_mode", "lanes")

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
                                thresh = 0.75 if q_name == "is_transient_flake_or_infra" else 0.7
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


def compute_stats(
    ledger: FactoryLedger,
    *,
    since: float | None = None,
    repo: str | None = None,
    calibration_log: Path | None = None,
    active_gates: Mapping[str, bool] | None = None,
    include_jev: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute pipeline KPIs, stage timings, breakdowns, and optional Jev gate telemetry."""
    _ = now if now is not None else time.time()
    all_lanes = ledger.list_lanes(active_only=False)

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
    for ev in verdict_events:
        v = str(ev.payload.get("verdict") or "UNKNOWN")
        by_verdict[v] = by_verdict.get(v, 0) + 1
        if ev.payload.get("cap_exceeded"):
            cap_exceeded_count += 1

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
            "total": len(verdict_events),
            "by_verdict": by_verdict,
            "cap_exceeded_count": cap_exceeded_count,
        },
        "breakdowns": {
            "repo": _compute_breakdown_rows(lanes, lambda ln: ln.repo_name),
            "model": _compute_breakdown_rows(lanes, lambda ln: ln.builder_model),
            "delivery_mode": _compute_breakdown_rows(lanes, lambda ln: ln.delivery_mode),
            "lanes": _compute_breakdown_rows(lanes, lambda ln: ln.lane_count),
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


def render_compact_kpis(report: Mapping[str, Any]) -> str:
    """Render a 1-line KPI rollup suitable for the factory-ctl status/watch header."""
    summary = report["summary"]
    done = summary["completed_lanes"]
    total = summary["total_lanes"]
    done_pct = _fmt_pct(summary["completion_rate"])

    fp = summary["first_pass"]
    fp_pct = _fmt_pct(fp["rate"])

    avg_rep = summary["repairs"]["avg_rounds"]
    avg_rep_str = f"{avg_rep:.1f}" if avg_rep is not None else "n/a"

    esc = summary["escalations"]
    lead_med = _fmt_mm_ss(summary["lead_time_seconds"]["median"])

    return (
        f"KPIs: done={done}/{total} ({done_pct}) | "
        f"1st-pass={fp['accepted']}/{fp['eligible']} ({fp_pct}) | "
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
        f"  First-Pass: {fp['accepted']}/{fp['eligible']} ({_fmt_pct(fp['rate'])})",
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
            f"{'GATE':<12} {'MODE':<8} {'ASKS':<6} {'UNSURE':<7} {'LOW-M':<6} "
            f"{'AVG-MS':<8} {'P90-MS':<8} {'TOKENS':<9} {'COST($)':<10} {'SHADOW':<7} {'AGREE':<8}"
        )
        lines.append("-" * 98)
        for gate in JEV_GATES:
            g = jev["gates"][gate]
            mode = "active" if g["active"] else "shadow"
            avg_ms = f"{g['avg_latency_ms']:.1f}" if g["avg_latency_ms"] is not None else "n/a"
            p90_ms = f"{g['p90_latency_ms']:.1f}" if g["p90_latency_ms"] is not None else "n/a"
            agree_str = _fmt_pct(g["shadow_agree_rate"])
            lines.append(
                f"{gate:<12} {mode:<8} {g['ask_calls']:<6} {g['transport_unsure']:<7} {g['low_margin_calls']:<6} "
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
