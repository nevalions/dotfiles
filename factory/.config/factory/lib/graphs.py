"""Pure-stdlib Unicode block and Braille terminal charts for factory-hq and factory-ctl."""

from __future__ import annotations

from datetime import tzinfo
import math
from typing import Any, Mapping, Sequence

CANONICAL_STAGES: tuple[str, ...] = ("plan", "implement", "review", "deliver", "closeout")
VALID_GRAPH_STYLES: frozenset[str] = frozenset(
    {"normal", "header", "muted", "detail", "accent", "error", "warn", "divider"}
)

_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"
_H_FRACTIONAL_BLOCKS = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")
_BRAILLE_LEFT_BITS = (0x01, 0x02, 0x04, 0x40)
_BRAILLE_RIGHT_BITS = (0x08, 0x10, 0x20, 0x80)


def _clamp(text: str, width: int) -> str:
    w = max(1, width)
    if len(text) <= w:
        return text
    if w <= 1:
        return text[:w]
    return text[: w - 1] + "…"


def _fmt_dur(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    val = max(0.0, float(seconds))
    if val < 60.0:
        return f"{val:.1f}s" if val < 10.0 else f"{int(round(val))}s"
    total = int(round(val))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h{mins:02d}m"
    return f"{mins}m{secs:02d}s"


def _fmt_tokens(count: int | float) -> str:
    n = max(0.0, float(count))
    if n < 1000:
        return str(int(round(n)))
    if n < 1_000_000:
        return f"{n / 1000.0:.1f}k"
    if n < 1_000_000_000:
        return f"{n / 1_000_000.0:.1f}M"
    return f"{n / 1_000_000_000.0:.1f}B"


def _fmt_cost(cost_usd: float | None, cost_status: str = "unknown") -> str:
    if cost_status != "known" or cost_usd is None:
        return "cost:?"
    val = float(cost_usd)
    if val == 0.0:
        return "$0.00"
    if val < 0.01:
        return f"${val:.4f}"
    if val < 10.0:
        return f"${val:.3f}"
    return f"${val:.2f}"


def _sparkline(values: Sequence[float], width: int) -> str:
    if not values or width <= 0:
        return ""
    sampled = _resample_max(values, width)
    peak = max(sampled) if sampled else 0.0
    if peak <= 0.0:
        return _SPARK_BLOCKS[0] * len(sampled)
    chars: list[str] = []
    for v in sampled:
        if v <= 0.0:
            chars.append(" ")
        else:
            idx = min(len(_SPARK_BLOCKS) - 1, max(0, int(round((v / peak) * (len(_SPARK_BLOCKS) - 1)))))
            chars.append(_SPARK_BLOCKS[idx])
    return "".join(chars)


def _resample_max(values: Sequence[float], target_len: int) -> list[float]:
    n = len(values)
    if n == 0 or target_len <= 0:
        return []
    if n <= target_len:
        return [float(v) for v in values]
    out: list[float] = []
    for i in range(target_len):
        lo = int((i * n) / target_len)
        hi = max(lo + 1, int(((i + 1) * n) / target_len))
        out.append(max(float(values[j]) for j in range(lo, min(n, hi))))
    return out


def _resample_buckets(buckets: Sequence[Mapping[str, Any]], target_len: int) -> list[dict[str, Any]]:
    n = len(buckets)
    if n == 0 or target_len <= 0:
        return []
    if n <= target_len:
        return [dict(b) for b in buckets]
    out: list[dict[str, Any]] = []
    for i in range(target_len):
        lo = int((i * n) / target_len)
        hi = max(lo + 1, int(((i + 1) * n) / target_len))
        chunk = buckets[lo:min(n, hi)]
        out.append(
            {
                "label": str(chunk[0].get("label", "")),
                "completed": sum(int(c.get("completed", 0)) for c in chunk),
                "failed_blocked": sum(int(c.get("failed_blocked", 0)) for c in chunk),
                "active": sum(int(c.get("active", 0)) for c in chunk),
                "total": sum(int(c.get("total", 0)) for c in chunk),
            }
        )
    return out


def _hbar(value: float, max_value: float, bar_width: int) -> str:
    if bar_width <= 0 or max_value <= 0.0 or value <= 0.0:
        return ""
    ratio = min(1.0, max(0.0, value / max_value))
    eighths = int(round(ratio * bar_width * 8))
    full = eighths // 8
    rem = eighths % 8
    bar = "█" * full
    if rem > 0 and full < bar_width:
        bar += _H_FRACTIONAL_BLOCKS[rem]
    return bar


def _braille_curve(values: Sequence[float], cols: int, rows: int) -> list[str]:
    if not values or cols <= 0 or rows <= 0:
        return [" " * max(1, cols) for _ in range(max(1, rows))]
    dot_w = cols * 2
    dot_h = rows * 4
    sampled = _resample_max(values, dot_w)
    peak = max(sampled) if sampled else 0.0

    grid = [[0 for _ in range(cols)] for _ in range(rows)]
    if peak <= 0.0:
        y_dot = dot_h - 1
        for x in range(len(sampled)):
            cell_x = x // 2
            cell_y = y_dot // 4
            bit = _BRAILLE_LEFT_BITS[y_dot % 4] if (x % 2 == 0) else _BRAILLE_RIGHT_BITS[y_dot % 4]
            grid[cell_y][cell_x] |= bit
    else:
        y_dots = [
            min(dot_h - 1, max(0, dot_h - 1 - int(round((max(0.0, v) / peak) * (dot_h - 1)))))
            for v in sampled
        ]
        for x, y_dot in enumerate(y_dots):
            cell_x = x // 2
            bit_table = _BRAILLE_LEFT_BITS if (x % 2 == 0) else _BRAILLE_RIGHT_BITS
            y_lo = y_dot
            y_hi = y_dot
            if x > 0:
                prev_y = y_dots[x - 1]
                y_lo = min(y_dot, (prev_y + y_dot) // 2)
                y_hi = max(y_dot, (prev_y + y_dot) // 2)
            for yy in range(y_lo, y_hi + 1):
                grid[yy // 4][cell_x] |= bit_table[yy % 4]

    return ["".join(chr(0x2800 | cell) for cell in row) for row in grid]


def _axis_label_row(prefix: str, left: str, mid: str, right: str, plot_w: int) -> str:
    if plot_w <= 0:
        return prefix
    buf = [" "] * plot_w
    if left:
        for i, ch in enumerate(left[:plot_w]):
            buf[i] = ch
    if right and len(right) <= plot_w:
        start_r = max(0, plot_w - len(right))
        if start_r > len(left):
            for i, ch in enumerate(right):
                buf[start_r + i] = ch
    if mid and plot_w >= len(left) + len(mid) + len(right) + 4:
        start_m = max(len(left) + 1, (plot_w - len(mid)) // 2)
        if start_m + len(mid) < plot_w - len(right):
            for i, ch in enumerate(mid):
                buf[start_m + i] = ch
    return prefix + "".join(buf)


def _render_throughput_section(
    report: Mapping[str, Any],
    width: int,
) -> list[tuple[str, str]]:
    ts = report.get("timeseries") or {}
    buckets = list(ts.get("throughput") or [])
    gran = str(ts.get("granularity") or "day")
    lines: list[tuple[str, str]] = [
        (f"1. Throughput & Outcomes Over Time ({gran})", "header"),
    ]
    if not buckets:
        lines.append(("No lane activity in selected window.", "muted"))
        return lines

    total_all = sum(int(b.get("total", 0)) for b in buckets)
    done_all = sum(int(b.get("completed", 0)) for b in buckets)
    fb_all = sum(int(b.get("failed_blocked", 0)) for b in buckets)
    act_all = sum(int(b.get("active", 0)) for b in buckets)

    if width < 36:
        totals = [float(b.get("total", 0)) for b in buckets]
        spark = _sparkline(totals, max(4, width - 6))
        lines.append((f"Total {spark}", "accent" if done_all >= fb_all else "error"))
        lines.append((f"Done:{done_all} Fail:{fb_all} Act:{act_all}", "error" if fb_all > 0 else "muted"))
        return lines

    lines.append(("Legend: █ completed  ▓ fail/blocked  ░ active", "muted"))
    max_total = max((int(b.get("total", 0)) for b in buckets), default=0)
    y_label_w = max(2, len(str(max_total)))
    y_prefix_w = y_label_w + 1
    avail_plot_w = max(4, width - y_prefix_w)

    sampled = _resample_buckets(buckets, avail_plot_w)
    col_w = 1
    gap = 0
    if len(sampled) * 3 <= avail_plot_w:
        col_w = 2
        gap = 1
    elif len(sampled) * 2 <= avail_plot_w:
        col_w = 1
        gap = 1

    chart_rows = 5
    step_w = col_w + gap
    plot_w = len(sampled) * step_w - gap

    if max_total <= 0:
        lines.append(("All buckets have 0 lanes.", "muted"))
    else:
        for row_idx in range(chart_rows - 1, -1, -1):
            y_tick = str(max_total).rjust(y_label_w) if row_idx == chart_rows - 1 else (" " * y_label_w)
            row_chars: list[str] = []
            for idx, b in enumerate(sampled):
                tot = int(b.get("total", 0))
                comp = int(b.get("completed", 0))
                fb = int(b.get("failed_blocked", 0))
                tot_h = (tot / max_total) * chart_rows
                comp_h = (comp / max_total) * chart_rows
                fb_h = ((comp + fb) / max_total) * chart_rows

                cell = " "
                if tot_h > row_idx:
                    mid_level = row_idx + 0.5
                    if comp_h >= mid_level or (comp > 0 and row_idx == 0 and comp_h > 0):
                        cell = "█"
                    elif fb_h >= mid_level or (fb > 0 and row_idx == 0 and fb_h > 0):
                        cell = "▓"
                    else:
                        cell = "░"
                row_chars.append(cell * col_w)
                if gap and idx < len(sampled) - 1:
                    row_chars.append(" " * gap)
            lines.append((f"{y_tick}│{''.join(row_chars)}", "normal"))

        axis_prefix = "0".rjust(y_label_w) + "└"
        lines.append((axis_prefix + ("─" * max(1, plot_w)), "divider"))
        first_lbl = str(sampled[0].get("label", ""))
        mid_lbl = str(sampled[len(sampled) // 2].get("label", "")) if len(sampled) >= 3 else ""
        last_lbl = str(sampled[-1].get("label", "")) if len(sampled) >= 2 else ""
        lines.append((_axis_label_row(" " * y_prefix_w, first_lbl, mid_lbl, last_lbl, plot_w), "muted"))

    summary_style = "error" if fb_all > 0 else ("accent" if done_all > 0 else "muted")
    lines.append((f"Total: {total_all} | Done: {done_all} | Fail/Blk: {fb_all} | Active: {act_all}", summary_style))
    if fb_all > 0 and width >= 44:
        fb_spark = _sparkline([float(b.get("failed_blocked", 0)) for b in sampled], min(24, max(4, len(sampled))))
        lines.append((f"Fail/Blocked trend: {fb_spark}", "error"))
    return lines


def _render_stages_section(
    report: Mapping[str, Any],
    width: int,
) -> list[tuple[str, str]]:
    lines: list[tuple[str, str]] = [
        ("2. Stage Durations & Lead Time", "header"),
    ]
    stages = report.get("stages") or {}
    summary = report.get("summary") or {}
    lead = summary.get("lead_time_seconds") or {}

    max_scale = 0.0
    has_stage_samples = False
    for st in CANONICAL_STAGES:
        st_data = stages.get(st) or {}
        p90 = st_data.get("p90_seconds", st_data.get("p90"))
        med = st_data.get("median_seconds", st_data.get("median"))
        if med is not None or p90 is not None:
            has_stage_samples = True
        val = p90 if p90 is not None else med
        if val is not None:
            max_scale = max(max_scale, float(val))

    if not has_stage_samples and int(lead.get("sample_count", 0)) == 0:
        lines.append(("No stage duration or lead-time samples recorded.", "muted"))
        return lines

    lines.append(("Legend: █ median  ▒ p90 tail", "muted"))
    label_w = 9 if width >= 40 else 5
    for st in CANONICAL_STAGES:
        st_data = stages.get(st) or {}
        med = st_data.get("median_seconds", st_data.get("median"))
        p90 = st_data.get("p90_seconds", st_data.get("p90"))
        visits = int(st_data.get("visits", 0))
        lbl = (st if width >= 40 else st[:5]).ljust(label_w)
        if med is None:
            lines.append((f"{lbl} (no samples)", "muted"))
            continue

        stat_str = (
            f"med {_fmt_dur(med)} p90 {_fmt_dur(p90)} (n={visits})"
            if width >= 54
            else f"{_fmt_dur(med)}/{_fmt_dur(p90)} n={visits}"
        )
        bar_w = max(4, width - label_w - len(stat_str) - 3)
        if max_scale > 0.0:
            med_bar = _hbar(float(med), max_scale, bar_w)
            p90_val = float(p90) if p90 is not None else float(med)
            tot_cells = min(bar_w, max(len(med_bar), int(round((p90_val / max_scale) * bar_w))))
            tail_cells = max(0, tot_cells - len(med_bar))
            bar = (med_bar + ("▒" * tail_cells)).ljust(bar_w)
        else:
            bar = " " * bar_w
        lines.append((f"{lbl} {bar} {stat_str}", "accent"))

    lead_n = int(lead.get("sample_count", 0))
    if lead_n <= 0:
        lines.append(("Lead time: no completed lanes yet", "muted"))
    else:
        lead_min_v = float(lead.get("min") or 0.0)
        lead_med_v = float(lead.get("median") or 0.0)
        lead_p90_v = float(lead.get("p90") or lead_med_v)
        lead_max_v = float(lead.get("max") or lead_p90_v)
        lead_min = _fmt_dur(lead.get("min"))
        lead_med = _fmt_dur(lead.get("median"))
        lead_p90 = _fmt_dur(lead.get("p90"))
        lead_max = _fmt_dur(lead.get("max"))
        if width >= 56:
            lines.append(
                (f"Lead (n={lead_n}): min {lead_min} | med {lead_med} | p90 {lead_p90} | max {lead_max}", "detail")
            )
            range_w = max(8, min(40, width - 14))
            if lead_max_v > 0.0:
                min_pos = min(range_w - 1, max(0, int(round((lead_min_v / lead_max_v) * (range_w - 1)))))
                med_pos = min(range_w - 1, max(min_pos, int(round((lead_med_v / lead_max_v) * (range_w - 1)))))
                p90_pos = min(range_w - 1, max(med_pos, int(round((lead_p90_v / lead_max_v) * (range_w - 1)))))
                cells = [" "] * range_w
                for i in range(min_pos, range_w):
                    cells[i] = "─"
                for i in range(min_pos, p90_pos + 1):
                    cells[i] = "▒"
                for i in range(min_pos, med_pos + 1):
                    cells[i] = "█"
                lines.append((f"Lead range │{''.join(cells)}│", "accent"))
        else:
            lines.append((f"Lead n={lead_n}: {lead_min}..{lead_med}..{lead_max}", "detail"))
    return lines


def _render_tokens_section(
    report: Mapping[str, Any],
    width: int,
) -> list[tuple[str, str]]:
    lines: list[tuple[str, str]] = [
        ("3. Token Usage & Cost Breakdown", "header"),
    ]
    tokens = report.get("tokens") or {}
    by_role = list(tokens.get("by_role") or [])
    by_scope = tokens.get("by_scope") or {}
    unobserved_total = int(tokens.get("unobserved_total", 0))
    ts_tokens = list((report.get("timeseries") or {}).get("tokens_over_time") or [])

    has_ts_tokens = any(b.get("total_tokens", 0) or b.get("unobserved_sessions", 0) for b in ts_tokens)
    has_scope_models = any((by_scope.get(sc) or {}).get("by_model") for sc in by_scope)
    if not by_role and not has_scope_models and not has_ts_tokens:
        lines.append(("No token usage recorded in selected window.", "muted"))
        return lines

    if by_role:
        lines.append(("By Scope / Role:", "detail"))
        max_role_tok = max((int(r.get("total_tokens", 0)) for r in by_role), default=0)
        sorted_roles = sorted(
            by_role,
            key=lambda r: (-int(r.get("total_tokens", 0)), str(r.get("scope", "")), str(r.get("role", ""))),
        )
        for item in sorted_roles[:8]:
            scope = str(item.get("scope", "unknown"))
            role = str(item.get("role", "unknown"))
            tot = int(item.get("total_tokens", 0))
            cost_str = _fmt_cost(item.get("cost_usd"), str(item.get("cost_status", "unknown")))
            lbl_raw = f"{scope}/{role}"
            max_lbl = 22 if width >= 60 else 14
            lbl = _clamp(lbl_raw, max_lbl).ljust(max_lbl)
            stat_str = f"{_fmt_tokens(tot)} {cost_str}"
            bar_w = max(4, width - max_lbl - len(stat_str) - 3)
            bar = _hbar(float(tot), float(max(1, max_role_tok)), bar_w).ljust(bar_w)
            style = "warn" if cost_str == "cost:?" and tot > 0 else "normal"
            lines.append((f"{lbl} {bar} {stat_str}", style))

    model_rows: list[tuple[str, str, int, float | None, str]] = []
    for scope_name in sorted(by_scope.keys()):
        scope_data = by_scope.get(scope_name) or {}
        for m in scope_data.get("by_model") or []:
            tot = int(
                m.get(
                    "total_tokens",
                    int(m.get("input_tokens", 0))
                    + int(m.get("cache_read_tokens", 0))
                    + int(m.get("cache_write_tokens", 0))
                    + int(m.get("output_tokens", 0)),
                )
            )
            model_rows.append(
                (
                    str(scope_name),
                    str(m.get("model", "unknown")),
                    tot,
                    m.get("cost_usd"),
                    str(m.get("cost_status", "unknown")),
                )
            )

    if model_rows:
        lines.append(("By Scope / Model:", "detail"))
        model_rows.sort(key=lambda r: (-r[2], r[0], r[1]))
        max_mod_tok = max((r[2] for r in model_rows), default=0)
        for scope_name, model_name, tot, cost_usd, cost_status in model_rows[:8]:
            cost_str = _fmt_cost(cost_usd, cost_status)
            lbl_raw = f"{scope_name}/{model_name}"
            max_lbl = 24 if width >= 64 else 14
            lbl = _clamp(lbl_raw, max_lbl).ljust(max_lbl)
            stat_str = f"{_fmt_tokens(tot)} {cost_str}"
            bar_w = max(4, width - max_lbl - len(stat_str) - 3)
            bar = _hbar(float(tot), float(max(1, max_mod_tok)), bar_w).ljust(bar_w)
            style = "warn" if cost_str == "cost:?" and tot > 0 else "normal"
            lines.append((f"{lbl} {bar} {stat_str}", style))

    if ts_tokens:
        lines.append(("Tokens Over Time:", "detail"))
        vals = [float(b.get("total_tokens", 0)) for b in ts_tokens]
        peak = max(vals, default=0.0)
        total_tok_sum = sum(int(b.get("total_tokens", 0)) for b in ts_tokens)
        known_costs = [float(b["cost_usd"]) for b in ts_tokens if b.get("cost_usd") is not None]
        cost_summary = _fmt_cost(sum(known_costs), "known") if known_costs else "cost:unknown"

        if width < 36:
            spark = _sparkline(vals, max(4, width - 6))
            lines.append((f"Tok {spark}", "accent"))
            lines.append((f"Tot:{_fmt_tokens(total_tok_sum)} {cost_summary}", "muted"))
        else:
            peak_lbl = _fmt_tokens(peak)
            y_w = max(3, len(peak_lbl))
            cols = max(4, min(40, width - y_w - 2))
            curve_rows = _braille_curve(vals, cols, 3)
            for idx, crow in enumerate(curve_rows):
                tick = peak_lbl.rjust(y_w) if idx == 0 else (" " * y_w)
                lines.append((f"{tick}│{crow}", "accent"))
            lines.append((("0".rjust(y_w) + "└" + ("─" * cols)), "divider"))
            first_lbl = str(ts_tokens[0].get("label", ""))
            last_lbl = str(ts_tokens[-1].get("label", "")) if len(ts_tokens) >= 2 else ""
            lines.append((_axis_label_row(" " * (y_w + 1), first_lbl, "", last_lbl, cols), "muted"))
            lines.append((f"Observed: {_fmt_tokens(total_tok_sum)} tokens | Known cost: {cost_summary}", "normal"))

    if unobserved_total > 0:
        lines.append((f"Unobserved token sessions: {unobserved_total} (cost/tokens incomplete)", "warn"))
    return lines


def render_graphs_lines(
    report: Mapping[str, Any],
    width: int,
    *,
    since_label: str = "all",
    repo_label: str | None = None,
    tz: tzinfo | None = None,
) -> list[tuple[str, str]]:
    """Render styled (text, style) lines for all factory pipeline charts."""
    _ = (since_label, repo_label, tz)
    w = max(1, int(width))
    sections = [
        _render_throughput_section(report, w),
        _render_stages_section(report, w),
        _render_tokens_section(report, w),
    ]
    out: list[tuple[str, str]] = []
    for idx, sec in enumerate(sections):
        if idx > 0:
            out.append(("─" * min(w, 60), "divider"))
        out.extend(sec)

    clamped: list[tuple[str, str]] = []
    for text, style in out:
        safe_style = style if style in VALID_GRAPH_STYLES else "normal"
        clamped.append((_clamp(text, w), safe_style))
    return clamped


def render_graphs(
    report: Mapping[str, Any],
    *,
    width: int = 80,
    since_label: str | None = None,
    repo_label: str | None = None,
    tz: tzinfo | None = None,
) -> str:
    """Render plain-text pipeline graphs suitable for non-interactive CLI stdout."""
    w = max(1, int(width))
    win = since_label or "all"
    header = f"Factory Pipeline Graphs | Window: {win}"
    if repo_label:
        header += f" | Repo: {repo_label}"
    lines = [_clamp(header, w), "=" * min(w, len(header))]
    for text, _style in render_graphs_lines(
        report,
        w,
        since_label=win,
        repo_label=repo_label,
        tz=tz,
    ):
        lines.append(text)
    return "\n".join(lines)
