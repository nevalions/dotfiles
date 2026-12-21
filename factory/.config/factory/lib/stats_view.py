"""Segmented (multi-style) renderer for the factory-hq Stats tab: exact numbers in dash-style tables."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .graphs import _clamp, _fmt_cost, _fmt_dur, _fmt_tokens, _hbar
from .tui_kit import DashLine, Segment, clamp_segments, kpi_tiles, merge_columns, page_header, section_title, summary_segments, table, toolbar

CANONICAL_STAGES: tuple[str, ...] = ("plan", "implement", "review", "deliver", "closeout")
TWO_COLUMN_MIN_WIDTH = 120
LONG_TAIL_RATIO = 5.0


def _pct(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate * 100:.0f}%"


def _rate_style(rate: float | None, *, good: float = 0.7, ok: float = 0.4, invert: bool = False) -> str:
    if rate is None:
        return "muted"
    if invert:
        return "accent" if rate <= 1 - good else "warn" if rate <= 1 - ok else "error"
    return "accent" if rate >= good else "warn" if rate >= ok else "error"


def _rate_cell(rate: float | None, bar_w: int = 5) -> tuple[str, str]:
    if rate is None:
        return ("n/a", "muted")
    bar = _hbar(rate, 1.0, bar_w).ljust(bar_w, "·")
    return (f"{bar} {_pct(rate):>4}", _rate_style(rate))


def _num(n: Any, *, zero_style: str = "muted", style: str = "normal") -> tuple[str, str]:
    val = int(n or 0)
    return (str(val), zero_style if val == 0 else style)


def _summary(report: Mapping[str, Any], width: int, since_label: str, group_by: str) -> list[DashLine]:
    s = report["summary"]
    fp = s["first_pass"]
    rep = s["repairs"]
    esc = s["escalations"]
    lead = s["lead_time_seconds"]
    v = report.get("verdicts") or {}
    by_v = v.get("by_verdict") or {}
    repo = (report.get("filters") or {}).get("repo")
    human = int(esc["human_escalations"])
    head = summary_segments(
        [
            (f"{s['total_lanes']} lanes", "normal"),
            (f"●{s['active_lanes']} active" if s["active_lanes"] else "", "header"),
            (f"✓{_pct(s['completion_rate'])} done", _rate_style(s["completion_rate"])),
        ]
    )
    chips = [("w", "window", since_label, since_label != "all"), ("b", "group", group_by, False)]
    lines: list[DashLine] = [page_header("PIPELINE STATS", width, head), toolbar(chips, width, f"repo {repo}" if repo else "")]
    lines.extend(
        kpi_tiles(
            [
                ("LANES", f"{s['total_lanes']} ({s['active_lanes']} act)", "normal"),
                ("COMPLETION", f"{s['completed_lanes']} · {_pct(s['completion_rate'])}", _rate_style(s["completion_rate"])),
                ("1ST-PASS", f"{fp['accepted']}/{fp['eligible']} · {_pct(fp['rate'])}", _rate_style(fp["rate"])),
                ("REPAIRS", f"{rep['total_rounds']} · avg {rep['avg_rounds']:.2f}" if rep["avg_rounds"] is not None else str(rep["total_rounds"]), "normal"),
                ("ESCALATIONS", f"{esc['ceo_wakes']}c/{human}h/{esc['jev_overrides']}j", "warn" if human else "normal"),
                ("VERDICTS", f"{by_v.get('PASS', 0)}✓ {by_v.get('FIX', 0)}↺" + (f" cap{v.get('cap_exceeded_count')}" if v.get("cap_exceeded_count") else ""), "normal"),
            ],
            width,
        )
    )
    lines.append(
        (
            (f" lead time n={lead['sample_count']} ", "muted"),
            ("min ", "muted"),
            (_fmt_dur(lead["min"]), "normal"),
            ("  p50 ", "muted"),
            (_fmt_dur(lead["median"]), "accent"),
            ("  mean ", "muted"),
            (_fmt_dur(lead["mean"]), "normal"),
            ("  p90 ", "muted"),
            (_fmt_dur(lead["p90"]), "warn"),
            ("  max ", "muted"),
            (_fmt_dur(lead["max"]), "normal"),
        )
    )
    return lines


def _stages(report: Mapping[str, Any], width: int) -> list[DashLine]:
    stages = report["stages"]
    lines: list[DashLine] = [section_title("STAGE TIMINGS", width, f"▲ p90 > {LONG_TAIL_RATIO:g}× median")]
    totals = {st: float((stages.get(st) or {}).get("total_seconds") or 0.0) for st in CANONICAL_STAGES}
    worst = max(totals, key=lambda k: totals[k]) if any(totals.values()) else None
    rows: list[list[Segment]] = []
    for st in CANONICAL_STAGES:
        d = stages.get(st) or {}
        if not d.get("lanes_sampled"):
            rows.append([(st, "muted"), ("0", "muted"), ("0", "muted"), ("n/a", "muted"), ("n/a", "muted"), ("n/a", "muted"), ("n/a", "muted"), ("n/a", "muted")])
            continue
        med = d.get("median_seconds")
        p90 = d.get("p90_seconds")
        tail = med is not None and p90 is not None and med > 0 and p90 / med > LONG_TAIL_RATIO
        rows.append(
            [
                (st, "header"),
                (str(d["lanes_sampled"]), "normal"),
                (str(d["visits"]), "warn" if d["visits"] > d["lanes_sampled"] * 1.5 else "normal"),
                (_fmt_dur(d["total_seconds"]), "warn" if st == worst else "normal"),
                (_fmt_dur(med), "accent"),
                (_fmt_dur(d.get("mean_seconds")), "normal"),
                (("▲" if tail else "") + _fmt_dur(p90), "warn" if tail else "normal"),
                (_fmt_dur(d.get("max_seconds")), "muted"),
            ]
        )
    cols = [("STAGE", 10, "<", 0), ("LANES", 5, ">", 6), ("VISITS", 6, ">", 3), ("TOTAL", 8, ">", 2), ("MEDIAN", 7, ">", 1), ("MEAN", 7, ">", 5), ("P90", 8, ">", 1), ("MAX", 7, ">", 4)]
    lines.extend(table(cols, rows, width))
    return lines


def _breakdown(report: Mapping[str, Any], width: int, group_by: str) -> list[DashLine]:
    rows_data = (report.get("breakdowns") or {}).get(group_by) or []
    lines: list[DashLine] = [section_title(f"BREAKDOWN · {group_by.upper()}", width, f"{len(rows_data)} groups")]
    if not rows_data:
        lines.append(((" (no matching lanes)", "muted"),))
        return lines
    rows: list[list[Segment]] = []
    for r in rows_data:
        human = int(r["human_escalations"])
        rows.append(
            [
                (str(r["key"]), "header"),
                (str(r["total_lanes"]), "normal"),
                _num(r["completed_lanes"], style="accent"),
                _num(r["active_lanes"], style="header"),
                _rate_cell(r["first_pass_rate"]),
                (f"{r['avg_repair_rounds']:.2f}" if r["avg_repair_rounds"] is not None else "n/a", "normal"),
                (f"{r['ceo_wakes']}c/{human}h", "warn" if human else "normal"),
                (_fmt_dur(r["median_lead_time_seconds"]), "normal"),
            ]
        )
    cols = [("KEY", 28, "<", 0), ("LANES", 5, ">", 1), ("DONE", 4, ">", 2), ("ACT", 3, ">", 3), ("1ST-PASS", 10, "<", 1), ("AVG-REP", 7, ">", 4), ("ESC", 7, ">", 5), ("LEAD-MED", 8, ">", 2)]
    lines.extend(table(cols, rows, width))
    return lines


def _agent_tasks(report: Mapping[str, Any], width: int) -> list[DashLine]:
    at = report.get("agent_tasks") or {}
    by_rm = at.get("by_role_model") or {}
    lines: list[DashLine] = [section_title("AGENT TASKS", width, f"{at.get('total', 0)} total")]
    if not by_rm:
        lines.append(((" (none)", "muted"),))
        return lines
    rows: list[list[Segment]] = []
    for key, item in by_rm.items():
        role, _, model = str(key).partition(":")
        rows.append(
            [
                (role, "header"),
                (model, "normal"),
                (str(item["total"]), "normal"),
                _num(item["completed"], style="accent"),
                _num(item["failed"], style="error"),
                _num(item["blocked"], style="warn"),
                _num(item["rotated"], style="warn"),
                (_fmt_dur(item.get("median_duration_seconds")), "normal"),
            ]
        )
    cols = [("ROLE", 7, "<", 0), ("MODEL", 26, "<", 1), ("TOT", 4, ">", 2), ("DONE", 4, ">", 2), ("FAIL", 4, ">", 3), ("BLK", 3, ">", 3), ("ROT", 3, ">", 5), ("MED", 7, ">", 4)]
    lines.extend(table(cols, rows, width))
    return lines


def _failures(report: Mapping[str, Any], width: int) -> list[DashLine]:
    f = report.get("failures") or {}
    terminal = int(f.get("terminal_failed_lanes") or 0)
    blocked = int(f.get("currently_blocked_lanes") or 0)
    lines: list[DashLine] = [section_title("FAILED & BLOCKED", width, f"rate {_pct(f.get('failure_rate'))}")]
    lines.append(
        (
            (" terminal ", "muted"),
            (str(terminal), "error" if terminal else "muted"),
            ("  blocked ", "muted"),
            (str(blocked), "warn" if blocked else "muted"),
            ("  blocker events ", "muted"),
            (str(int(f.get("blocker_events_total") or 0)), "normal"),
        )
    )
    by_cat = f.get("by_category") or {}
    if by_cat:
        segs: list[Segment] = [(" categories ", "muted")]
        for cat, n in sorted(by_cat.items(), key=lambda kv: (-kv[1], kv[0])):
            segs.append((f"{cat} {n}  ", "error"))
        lines.append(tuple(segs))
    for rf in (f.get("recent_failures") or [])[:5]:
        lines.append(
            clamp_segments(
                (
                    ("  ✗ ", "error"),
                    (f"{rf['lane_id']} ", "normal"),
                    (f"{rf['status']}/{rf['stage']} ", "warn"),
                    (f"{rf['failure_category']} ", "error"),
                    (str(rf.get("blocker_summary") or ""), "detail"),
                ),
                width,
            )
        )
    if not by_cat and not f.get("recent_failures"):
        lines.append(((" ✓ no failed or blocked lanes in window", "accent"),))
    return lines


def _findings(report: Mapping[str, Any], width: int) -> list[DashLine]:
    items = list(report["summary"]["repairs"].get("top_findings") or [])
    lines: list[DashLine] = [section_title("TOP FINDING KEYS", width, f"{len(items)} keys")]
    if not items:
        lines.append(((" (none)", "muted"),))
        return lines
    shown = items[:8]
    key_w = min(30, max(8, width - 10), max(len(str(i["key"])) for i in shown))
    for i in shown:
        lines.append(clamp_segments(((f"  {_clamp(str(i['key']), key_w):<{key_w}} ", "normal"), (f"{int(i['count']):>3}", "warn" if int(i["count"]) >= 3 else "detail")), width))
    if len(items) > len(shown):
        lines.append(((f"  +{len(items) - len(shown)} more (singletons)", "muted"),))
    return lines


def _tokens(report: Mapping[str, Any], width: int) -> list[DashLine]:
    tokens = report.get("tokens") or {}
    by_scope = tokens.get("by_scope") or {}
    unobs = int(tokens.get("unobserved_total", 0))
    lines: list[DashLine] = [section_title("TOKEN USAGE BY MODEL", width, f"unobserved sessions {unobs}")]
    rows: list[list[Segment]] = []
    token_scopes = (
        "lane_agent",
        "hq_singleton",
        "jev_gate",
        "advisor_llm",
        "cold_audit",
        "kube_watch_triage",
        "skill_eval",
    )
    scope_labels = {
        "lane_agent": "lane",
        "hq_singleton": "hq",
        "jev_gate": "jev",
        "advisor_llm": "advisor",
        "cold_audit": "audit",
        "kube_watch_triage": "kube",
        "skill_eval": "skills",
    }
    for sc in (*token_scopes, *sorted(k for k in by_scope if k not in token_scopes)):
        for m in (by_scope.get(sc) or {}).get("by_model") or []:
            cost = _fmt_cost(m.get("cost_usd"), str(m.get("cost_status", "unknown")))
            rows.append(
                [
                    (scope_labels.get(sc, sc), "header" if sc == "lane_agent" else "accent"),
                    (str(m.get("model", "?")), "normal"),
                    (str(m.get("runtime", "")), "muted"),
                    _num(m.get("observed_sessions")),
                    _num(m.get("unobserved_sessions"), style="warn"),
                    (_fmt_tokens(m.get("input_tokens", 0)), "normal"),
                    (_fmt_tokens(m.get("cache_read_tokens", 0)), "muted"),
                    (_fmt_tokens(m.get("output_tokens", 0)), "normal"),
                    (str(int(m.get("api_calls", 0))), "normal"),
                    (cost, "muted" if cost == "cost:?" else "accent"),
                ]
            )
    if not rows:
        lines.append(((" (none)", "muted"),))
        return lines
    cols = [
        ("SCOPE", 7, "<", 2),
        ("MODEL", 30, "<", 0),
        ("RUNTIME", 7, "<", 6),
        ("OBS", 4, ">", 3),
        ("UNOBS", 5, ">", 3),
        ("IN", 7, ">", 1),
        ("CACHE-R", 7, ">", 5),
        ("OUT", 7, ">", 1),
        ("CALLS", 5, ">", 4),
        ("COST", 8, ">", 1),
    ]
    lines.extend(table(cols, rows, width))
    return lines


def _permissions(report: Mapping[str, Any], width: int) -> list[DashLine]:
    perms = report.get("permissions")
    if not isinstance(perms, Mapping):
        return []
    total = int(perms.get("total_requests") or 0)
    open_n = int(perms.get("open_count") or 0)
    outcomes = perms.get("by_outcome") or {}
    waits = perms.get("wait_seconds") or {}
    right = (
        f"total {total} · open {open_n} · appr {int(outcomes.get('approved', 0))} "
        f"· deny {int(outcomes.get('denied', 0)) + int(outcomes.get('cancelled', 0))} "
        f"· wait {_fmt_dur(waits.get('total'))}"
    )
    lines: list[DashLine] = [section_title("PERMISSION PROMPTS", width, right)]
    top = list(perms.get("top_patterns") or [])
    if not top:
        lines.append(((" (none recorded)", "muted"),))
        return lines
    rows: list[list[Segment]] = []
    for item in top[:8]:
        rows.append(
            [
                (f"{int(item.get('count', 0))}x", "warn"),
                (str(item.get("pattern") or "?"), "normal"),
                (",".join(item.get("roles") or ()), "header"),
                (str(item.get("repo") or "(hq)"), "muted"),
                (f"{int(item.get('approved', 0))}/{int(item.get('denied', 0)) + int(item.get('cancelled', 0))}", "accent"),
                (_fmt_dur(item.get("total_wait_s")), "muted"),
            ]
        )
    cols = [
        ("CNT", 4, ">", 0),
        ("PATTERN", 34, "<", 0),
        ("ROLES", 12, "<", 2),
        ("REPO", 14, "<", 2),
        ("A/D", 5, ">", 1),
        ("WAIT", 8, ">", 1),
    ]
    lines.extend(table(cols, rows, width))
    cands = list(perms.get("candidate_rules") or [])
    if cands:
        lines.append(((" Candidate allowlist rules (propose-only):", "accent"),))
        for cand in cands[:5]:
            lines.append(
                clamp_segments(
                    (
                        (f"  [{cand.get('target_section', 'lane.allow')}] ", "header"),
                        (str(cand.get("rule") or ""), "normal"),
                        (f"  ({cand.get('rationale', '')})", "muted"),
                    ),
                    width,
                )
            )
    return lines


def _jev(report: Mapping[str, Any], width: int) -> list[DashLine]:
    jev = report.get("jev")
    if jev is None:
        return []
    right = f"asks {jev['total_ask_calls']} · shadows {jev['total_shadow_comparisons']} · ${jev['total_cost_usd']:.4f}"
    lines: list[DashLine] = [section_title("JEV GATES", width, right)]
    if not jev.get("available"):
        lines.append(((f" calibration log not available ({jev.get('log_path')})", "muted"),))
        return lines
    rows: list[list[Segment]] = []
    for gate, g in (jev.get("gates") or {}).items():
        asks = int(g["ask_calls"])
        low = int(g["low_margin_calls"])
        low_rate = (low / asks) if asks else None
        agree = g.get("shadow_agree_rate")
        rows.append(
            [
                (gate, "header" if asks else "muted"),
                ("active" if g["active"] else "shadow", "accent" if g["active"] else "muted"),
                _num(asks),
                _num(g["transport_unsure"], style="warn"),
                (f"{low} {_pct(low_rate)}" if asks else "0", "warn" if low_rate and low_rate > 0.5 else "muted" if not asks else "normal"),
                (f"{g['avg_latency_ms']:.0f}" if g["avg_latency_ms"] is not None else "n/a", "normal" if asks else "muted"),
                (f"{g['p90_latency_ms']:.0f}" if g["p90_latency_ms"] is not None else "n/a", "normal" if asks else "muted"),
                (_fmt_tokens(g["input_tokens_total"]), "normal" if asks else "muted"),
                (_fmt_cost(g["cost_usd_total"], "known") if asks else "-", "normal" if asks else "muted"),
                _num(g["shadow_comparisons"]),
                (_pct(agree), _rate_style(agree)),
            ]
        )
    cols = [
        ("GATE", 22, "<", 0),
        ("MODE", 6, "<", 1),
        ("ASKS", 5, ">", 1),
        ("UNSURE", 6, ">", 4),
        ("LOW-MARGIN", 10, ">", 2),
        ("AVG-MS", 6, ">", 5),
        ("P90-MS", 6, ">", 3),
        ("TOKENS", 7, ">", 6),
        ("COST", 8, ">", 4),
        ("SHADOW", 6, ">", 3),
        ("AGREE", 5, ">", 2),
    ]
    lines.extend(table(cols, rows, width))
    if jev.get("malformed_lines"):
        lines.append(((f" malformed log lines: {jev['malformed_lines']}", "warn"),))
    return lines


def _versions(report: Mapping[str, Any], width: int) -> list[DashLine]:
    pvs = list(report.get("pipeline_versions") or [])
    lines: list[DashLine] = [section_title("PIPELINE VERSIONS", width, f"last {min(5, len(pvs))} of {len(pvs)}")]
    if not pvs:
        lines.append(((" (none)", "muted"),))
        return lines
    rows: list[list[Segment]] = []
    for pv in pvs[-5:]:
        delta = pv.get("delta_vs_prev") or {}
        dfp = delta.get("first_pass_delta")
        rows.append(
            [
                (str(pv["version"])[:12], "header"),
                (str(pv.get("summary") or ""), "detail"),
                (str(pv["lanes"]), "normal"),
                (_pct(pv.get("completion_rate")), _rate_style(pv.get("completion_rate"))),
                (_pct(pv.get("failure_rate")), "error" if (pv.get("failure_rate") or 0) > 0 else "muted"),
                (f"{dfp:+.2f}" if isinstance(dfp, (int, float)) else "-", "accent" if isinstance(dfp, (int, float)) and dfp > 0 else "error" if isinstance(dfp, (int, float)) and dfp < 0 else "muted"),
            ]
        )
    cols = [("VERSION", 12, "<", 0), ("CHANGE", 22, "<", 2), ("LANES", 5, ">", 1), ("COMP", 4, ">", 1), ("FAIL", 4, ">", 3), ("ΔFP", 5, ">", 2)]
    lines.extend(table(cols, rows, width))
    return lines


def _experiments_and_advisor(report: Mapping[str, Any], width: int) -> list[DashLine]:
    lines: list[DashLine] = []
    exps = report.get("experiments") or []
    if exps:
        lines.append(section_title("A/B EXPERIMENTS", width, f"{len(exps)} running"))
        for exp in exps:
            lines.append(clamp_segments(((f" {exp['experiment_id']} ", "header"), (f"dim={exp.get('dimension')}", "muted")), width))
            for v in exp.get("variants") or []:
                lines.append(
                    clamp_segments(
                        (
                            (f"   {v['variant']:<14} ", "normal"),
                            (f"lanes {v['lanes']}  ", "muted"),
                            ("1st-pass ", "muted"),
                            (_pct(v.get("first_pass_rate")), _rate_style(v.get("first_pass_rate"))),
                            ("  fail ", "muted"),
                            (_pct(v.get("failure_rate")), "error" if (v.get("failure_rate") or 0) > 0 else "muted"),
                        ),
                        width,
                    )
                )
            for c in exp.get("comparisons") or []:
                ready = str(c.get("readiness"))
                lines.append(
                    clamp_segments(
                        (
                            (f"   {c['control']} → {c['treatment']} ", "detail"),
                            (f"[{ready}] ", "accent" if ready == "ready" else "warn"),
                            (f"Δfp={c.get('first_pass_delta')} Δfail={c.get('failure_rate_delta')}", "muted"),
                        ),
                        width,
                    )
                )
    adv = report.get("advisor")
    if adv is not None:
        if lines:
            lines.append(())
        lines.append(section_title("ADVISOR", width, f"#{adv.get('id')} {adv.get('status')}"))
        lines.append(clamp_segments(((f" {adv.get('digest')}", "detail"),), width))
    return lines


def render_stats_segments(
    report: Mapping[str, Any],
    width: int,
    *,
    group_by: str = "repo",
    since_label: str = "all",
) -> list[DashLine]:
    """Render the Stats tab body as segmented lines (tables with per-cell styles)."""
    w = max(20, int(width))
    out: list[DashLine] = []

    def block(lines: Sequence[DashLine]) -> None:
        if lines:
            if out:
                out.append(())
            out.extend(lines)

    block(_summary(report, w, since_label, group_by))
    block(_stages(report, w))
    block(_breakdown(report, w, group_by))
    if w >= TWO_COLUMN_MIN_WIDTH:
        left_w = (w - 3) // 2
        right_w = w - 3 - left_w
        block(merge_columns(_failures(report, left_w), _findings(report, right_w), left_w, right_w))
        block(merge_columns(_agent_tasks(report, left_w), _versions(report, right_w), left_w, right_w))
    else:
        block(_failures(report, w))
        block(_findings(report, w))
        block(_agent_tasks(report, w))
        block(_versions(report, w))
    block(_tokens(report, w))
    block(_permissions(report, w))
    block(_jev(report, w))
    block(_experiments_and_advisor(report, w))
    return [clamp_segments(line, w) if line else line for line in out]
