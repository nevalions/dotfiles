"""Pure-stdlib Unicode block terminal charts for the factory-hq Graphs tab and `factory-ctl graphs`."""

from __future__ import annotations

from datetime import tzinfo
from typing import Any, Mapping, Sequence

from .tui_kit import DashLine, Segment, clamp_segments, kpi_tiles, line_text, merge_columns, page_header, section_title, summary_segments, toolbar

CANONICAL_STAGES: tuple[str, ...] = ("plan", "implement", "review", "deliver", "closeout")
VALID_GRAPH_STYLES: frozenset[str] = frozenset(
    {"normal", "header", "muted", "detail", "accent", "error", "warn", "divider"}
)
TWO_COLUMN_MIN_WIDTH = 120
NARROW_WIDTH = 36
MAX_HBAR = 32

_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"
_V_EIGHTHS = ("", "▁", "▂", "▃", "▄", "▅", "▆", "▇", "█")
_H_FRACTIONAL_BLOCKS = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")
_STAGE_STYLES: dict[str, tuple[str, str]] = {
    "plan": ("█", "header"),
    "implement": ("▓", "accent"),
    "review": ("▒", "warn"),
    "deliver": ("░", "detail"),
    "closeout": ("▚", "muted"),
}
_STAGE_SHORT: dict[str, str] = {"plan": "plan", "implement": "impl", "review": "rev", "deliver": "deliv", "closeout": "close"}
_SCOPE_SHORT: dict[str, str] = {"lane_agent": "lane", "jev_gate": "jev"}
_SCOPE_STYLES: dict[str, tuple[str, str]] = {
    "lane_agent": ("█", "header"),
    "jev_gate": ("▓", "accent"),
}
_OTHER_SCOPE_STYLE: tuple[str, str] = ("▒", "warn")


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


def _pct(part: float, whole: float) -> str:
    return f"{(part / whole) * 100:.0f}%" if whole > 0 else "n/a"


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


def _groups(n: int, target: int) -> list[tuple[int, int]]:
    """Split `n` buckets into at most `target` contiguous `(lo, hi)` index ranges."""
    if n <= 0 or target <= 0:
        return []
    if n <= target:
        return [(i, i + 1) for i in range(n)]
    out: list[tuple[int, int]] = []
    for i in range(target):
        lo = int((i * n) / target)
        hi = max(lo + 1, int(((i + 1) * n) / target))
        out.append((lo, min(n, hi)))
    return out


class _TimeAxis:
    """Shared horizontal layout so every time chart lines up column for column."""

    def __init__(self, labels: Sequence[str], width: int, y_w: int) -> None:
        self.y_w = y_w
        avail = max(4, width - y_w - 1)
        self.groups = _groups(len(labels), avail)
        count = len(self.groups)
        if count * 3 <= avail:
            self.col_w, self.gap = 2, 1
        elif count * 2 <= avail:
            self.col_w, self.gap = 1, 1
        else:
            self.col_w, self.gap = 1, 0
        self.plot_w = max(1, count * (self.col_w + self.gap) - self.gap)
        self.labels = [str(labels[lo]) for lo, _hi in self.groups]

    def axis_lines(self) -> list[DashLine]:
        axis = (("0".rjust(self.y_w) + "└", "divider"), ("─" * self.plot_w, "divider"))
        first = self.labels[0] if self.labels else ""
        mid = self.labels[len(self.labels) // 2] if len(self.labels) >= 3 else ""
        last = self.labels[-1] if len(self.labels) >= 2 else ""
        label_w = max(self.plot_w, len(first))
        return [axis, ((_axis_label_row(" " * (self.y_w + 1), first, mid, last, label_w), "muted"),)]


def _stacked_columns(
    axis: _TimeAxis,
    columns: Sequence[Sequence[tuple[float, str, str]]],
    *,
    rows: int,
    y_max: float,
    y_top_label: str,
    y_mid_label: str = "",
) -> list[DashLine]:
    """Draw stacked `(value, glyph, style)` columns; the topmost partial cell uses eighth blocks."""
    total_units = rows * 8
    heights: list[list[tuple[int, int, str, str]]] = []
    for col in columns:
        acc = 0.0
        spans: list[tuple[int, int, str, str]] = []
        for value, glyph, style in col:
            if value <= 0:
                continue
            lo = int(round((acc / y_max) * total_units)) if y_max > 0 else 0
            acc += value
            hi = int(round((acc / y_max) * total_units)) if y_max > 0 else 0
            hi = max(hi, lo + 1)
            spans.append((lo, min(hi, total_units), glyph, style))
        heights.append(spans)

    out: list[DashLine] = []
    for r in range(rows - 1, -1, -1):
        if r == rows - 1:
            tick = y_top_label.rjust(axis.y_w)
        elif y_mid_label and r == (rows - 1) // 2:
            tick = y_mid_label.rjust(axis.y_w)
        else:
            tick = " " * axis.y_w
        segs: list[Segment] = [(tick, "muted"), ("│", "divider")]
        cell_lo, cell_hi = r * 8, (r + 1) * 8
        for idx, spans in enumerate(heights):
            cell, style = " ", "normal"
            top = spans[-1][1] if spans else 0
            if top >= cell_hi:
                mid = cell_lo + 4
                for lo, hi, glyph, st in spans:
                    if lo <= mid < hi:
                        cell, style = glyph, st
                        break
                else:
                    cell, style = spans[-1][2], spans[-1][3]
            elif top > cell_lo:
                cell, style = _V_EIGHTHS[top - cell_lo], spans[-1][3]
            segs.append((cell * axis.col_w, style))
            if axis.gap and idx < len(heights) - 1:
                segs.append((" " * axis.gap, "normal"))
        out.append(tuple(segs))
    return out


def _legend(items: Sequence[tuple[str, str, str]]) -> DashLine:
    segs: list[Segment] = [(" ", "normal")]
    for glyph, style, label in items:
        segs.append((f"{glyph} ", style))
        segs.append((f"{label}   ", "muted"))
    return tuple(segs)


def _throughput_section(report: Mapping[str, Any], width: int, y_w: int) -> list[DashLine]:
    ts = report.get("timeseries") or {}
    buckets = list(ts.get("throughput") or [])
    gran = str(ts.get("granularity") or "day")
    done_all = sum(int(b.get("completed", 0)) for b in buckets)
    fb_all = sum(int(b.get("failed_blocked", 0)) for b in buckets)
    act_all = sum(int(b.get("active", 0)) for b in buckets)
    total_all = done_all + fb_all + act_all
    lines: list[DashLine] = [section_title("THROUGHPUT", width, f"lanes started per {gran}")]
    if not buckets:
        lines.append(((" No lane activity in selected window.", "muted"),))
        return lines

    if width < NARROW_WIDTH:
        spark = _sparkline([float(b.get("total", 0)) for b in buckets], max(4, width - 7))
        lines.append(((" lanes ", "muted"), (spark, "accent")))
        lines.append(((f" ✓{done_all} ✗{fb_all} ◌{act_all}", "error" if fb_all else "muted"),))
        return lines

    lines.append(_legend((("█", "accent", f"done {done_all}"), ("▓", "error", f"fail/blocked {fb_all}"), ("▒", "header", f"active {act_all}"))))
    axis = _TimeAxis([str(b.get("label", "")) for b in buckets], width, y_w)
    cols: list[list[tuple[float, str, str]]] = []
    for lo, hi in axis.groups:
        chunk = buckets[lo:hi]
        cols.append(
            [
                (float(sum(int(c.get("completed", 0)) for c in chunk)), "█", "accent"),
                (float(sum(int(c.get("failed_blocked", 0)) for c in chunk)), "▓", "error"),
                (float(sum(int(c.get("active", 0)) for c in chunk)), "▒", "header"),
            ]
        )
    y_max = max((sum(v for v, _g, _s in col) for col in cols), default=0.0)
    if y_max <= 0:
        lines.append(((" All buckets have 0 lanes.", "muted"),))
    else:
        rows = min(6 if width >= 60 else 4, max(3, int(y_max) * 2))
        mid = f"{y_max / 2:g}" if y_max >= 4 else ""
        lines.extend(_stacked_columns(axis, cols, rows=rows, y_max=y_max, y_top_label=f"{y_max:g}", y_mid_label=mid))
        lines.extend(axis.axis_lines())
    peak_idx = max(range(len(cols)), key=lambda i: sum(v for v, _g, _s in cols[i])) if cols else 0
    peak_lbl = axis.labels[peak_idx] if axis.labels else ""
    lines.append(
        (
            (" total ", "muted"),
            (str(total_all), "normal"),
            ("  done ", "muted"),
            (f"{done_all} ({_pct(done_all, total_all)})", "accent"),
            ("  fail/blk ", "muted"),
            (str(fb_all), "error" if fb_all else "normal"),
            ("  busiest ", "muted"),
            (peak_lbl, "normal"),
        )
    )
    return lines


def _scope_style(scope: str) -> tuple[str, str]:
    return _SCOPE_STYLES.get(scope, _OTHER_SCOPE_STYLE)


def _tokens_time_section(report: Mapping[str, Any], width: int, y_w: int) -> list[DashLine]:
    ts = report.get("timeseries") or {}
    buckets = list(ts.get("tokens_over_time") or [])
    gran = str(ts.get("granularity") or "day")
    lines: list[DashLine] = [section_title("TOKENS OVER TIME", width, f"per {gran}, stacked by scope")]
    total = sum(int(b.get("total_tokens", 0)) for b in buckets)
    known_costs = [float(b["cost_usd"]) for b in buckets if b.get("cost_usd") is not None]
    cost_summary = _fmt_cost(sum(known_costs), "known") if known_costs else "cost:unknown"
    if not buckets or total <= 0:
        lines.append(((" No token usage recorded in selected window.", "muted"),))
        return lines

    if width < NARROW_WIDTH:
        spark = _sparkline([float(b.get("total_tokens", 0)) for b in buckets], max(4, width - 7))
        lines.append(((" tok ", "muted"), (spark, "header")))
        lines.append(((f" {_fmt_tokens(total)} {cost_summary}", "muted"),))
        return lines

    scope_totals: dict[str, int] = {}
    for b in buckets:
        for sc, val in (b.get("by_scope") or {}).items():
            scope_totals[sc] = scope_totals.get(sc, 0) + int(val)
    scopes = sorted(scope_totals, key=lambda sc: (sc not in _SCOPE_STYLES, -scope_totals[sc], sc))
    lines.append(_legend([(*_scope_style(sc), f"{sc} {_fmt_tokens(scope_totals[sc])}") for sc in scopes]))

    axis = _TimeAxis([str(b.get("label", "")) for b in buckets], width, y_w)
    cols: list[list[tuple[float, str, str]]] = []
    for lo, hi in axis.groups:
        chunk = buckets[lo:hi]
        col: list[tuple[float, str, str]] = []
        for sc in scopes:
            glyph, style = _scope_style(sc)
            col.append((float(sum(int((c.get("by_scope") or {}).get(sc, 0)) for c in chunk)), glyph, style))
        cols.append(col)
    y_max = max((sum(v for v, _g, _s in col) for col in cols), default=0.0)
    lines.extend(_stacked_columns(axis, cols, rows=4, y_max=y_max, y_top_label=_fmt_tokens(y_max), y_mid_label=_fmt_tokens(y_max / 2)))
    lines.extend(axis.axis_lines())
    lines.append(
        (
            (" observed ", "muted"),
            (f"{_fmt_tokens(total)} tokens", "normal"),
            ("  known cost ", "muted"),
            (cost_summary, "accent" if known_costs else "muted"),
        )
    )
    return lines


def _stage_section(report: Mapping[str, Any], width: int) -> list[DashLine]:
    stages = report.get("stages") or {}
    summary = report.get("summary") or {}
    lead = summary.get("lead_time_seconds") or {}
    lines: list[DashLine] = [section_title("STAGE TIME", width, "median █ p90 ▒")]

    rows: list[tuple[str, float | None, float | None, int, float]] = []
    for st in CANONICAL_STAGES:
        d = stages.get(st) or {}
        med = d.get("median_seconds", d.get("median"))
        p90 = d.get("p90_seconds", d.get("p90"))
        rows.append((st, med, p90, int(d.get("visits", 0)), float(d.get("total_seconds") or 0.0)))
    has_samples = any(med is not None for _st, med, _p, _v, _t in rows)
    lead_n = int(lead.get("sample_count", 0))
    if not has_samples and lead_n == 0:
        lines.append(((" No stage duration or lead-time samples recorded.", "muted"),))
        return lines

    narrow = width < 54
    label_w = 5 if narrow else 9
    stat_w = 22 if narrow else 30
    bar_w = max(4, min(MAX_HBAR, width - label_w - stat_w - 3))
    scale = max((float(p if p is not None else (m or 0.0)) for _s, m, p, _v, _t in rows), default=0.0)
    total_time = sum(t for *_x, t in rows)
    if not narrow:
        lines.append(((f" {'':<{label_w}} {'':<{bar_w}} {'MED':>7} {'P90':>7} {'N':>4} {'SHARE':>6}", "muted"),))
    for st, med, p90, visits, tot in rows:
        lbl = (st[:5] if narrow else st).ljust(label_w)
        if med is None:
            lines.append(((f" {lbl} ", "normal"), ("(no samples)", "muted")))
            continue
        med_bar = _hbar(float(med), scale, bar_w) if scale > 0 else ""
        p90_v = float(p90) if p90 is not None else float(med)
        tot_cells = min(bar_w, max(len(med_bar), int(round((p90_v / scale) * bar_w)) if scale > 0 else 0))
        tail = "▒" * max(0, tot_cells - len(med_bar))
        pad = " " * max(0, bar_w - len(med_bar) - len(tail))
        glyph_style = "accent"
        if narrow:
            stats = f" {_fmt_dur(med)}/{_fmt_dur(p90)} n={visits}"
        else:
            stats = f" {_fmt_dur(med):>7} {_fmt_dur(p90):>7} {visits:>4} {_pct(tot, total_time):>6}"
        lines.append(((f" {lbl} ", "normal"), (med_bar, glyph_style), (tail, "warn"), (pad, "normal"), (stats, "detail")))

    if total_time > 0:
        share_w = max(8, min(width - 2, label_w + bar_w + 1))
        segs: list[Segment] = [(" ", "normal")]
        used = 0
        for idx, (st, _m, _p, _v, tot) in enumerate(rows):
            cells = share_w - used if idx == len(rows) - 1 else int(round(share_w * tot / total_time))
            cells = max(0, min(cells, share_w - used))
            if cells:
                glyph, style = _STAGE_STYLES[st]
                segs.append((glyph * cells, style))
                used += cells
        lines.append(((" where wall-clock time goes:", "muted"),))
        lines.append(tuple(segs))
        legend: list[Segment] = [(" ", "normal")]
        for st, _m, _p, _v, tot in rows:
            if tot > 0:
                glyph, style = _STAGE_STYLES[st]
                legend.append((f"{glyph} ", style))
                legend.append((f"{_STAGE_SHORT.get(st, st[:5])} {_pct(tot, total_time)}  ", "muted"))
        lines.append(tuple(legend))

    if lead_n <= 0:
        lines.append(((" Lead time: no completed lanes yet", "muted"),))
        return lines
    lo_v = float(lead.get("min") or 0.0)
    med_v = float(lead.get("median") or 0.0)
    p90_v = float(lead.get("p90") or med_v)
    max_v = float(lead.get("max") or p90_v)
    stats_line: DashLine = (
        (f" lead n={lead_n} ", "muted"),
        ("min ", "muted"),
        (_fmt_dur(lead.get("min")), "normal"),
        ("  p50 ", "muted"),
        (_fmt_dur(lead.get("median")), "accent"),
        ("  p90 ", "muted"),
        (_fmt_dur(lead.get("p90")), "warn"),
        ("  max ", "muted"),
        (_fmt_dur(lead.get("max")), "normal"),
    )
    if narrow:
        lines.append(stats_line)
        return lines
    range_w = max(8, min(48, width - 14))
    cells = [(" ", "normal")] * range_w
    if max_v > 0:
        pos = lambda v: min(range_w - 1, max(0, int(round((v / max_v) * (range_w - 1)))))  # noqa: E731
        p_lo, p_med, p_90 = pos(lo_v), pos(med_v), pos(p90_v)
        for i in range(p_lo, range_w):
            cells[i] = ("─", "divider")
        for i in range(p_lo, p_90 + 1):
            cells[i] = ("▒", "warn")
        for i in range(p_lo, p_med + 1):
            cells[i] = ("█", "accent")
    merged: list[Segment] = [(" Lead range ├", "muted")]
    for ch, st in cells:
        if merged and merged[-1][1] == st:
            merged[-1] = (merged[-1][0] + ch, st)
        else:
            merged.append((ch, st))
    merged.append(("┤", "muted"))
    lines.append(tuple(merged))
    lines.append(stats_line)
    return lines


def _quality_section(report: Mapping[str, Any], width: int) -> list[DashLine]:
    summary = report.get("summary") or {}
    verdicts = report.get("verdicts") or {}
    failures = report.get("failures") or {}
    lines: list[DashLine] = [section_title("QUALITY", width, "review loop")]
    by_verdict: dict[str, int] = dict(verdicts.get("by_verdict") or {})
    total_v = sum(by_verdict.values())
    if total_v:
        bar_w = max(8, min(MAX_HBAR, width - 30))
        order = sorted(by_verdict, key=lambda k: (k != "PASS", k != "FIX", k))
        segs: list[Segment] = [(" verdicts ", "muted")]
        used = 0
        for idx, key in enumerate(order):
            cells = bar_w - used if idx == len(order) - 1 else int(round(bar_w * by_verdict[key] / total_v))
            cells = max(0, min(cells, bar_w - used))
            style = "accent" if key == "PASS" else "warn" if key == "FIX" else "error"
            if cells:
                segs.append(("█" * cells if key == "PASS" else "▓" * cells if key == "FIX" else "░" * cells, style))
                used += cells
        segs.append((f" {_pct(by_verdict.get('PASS', 0), total_v)} pass", "normal"))
        lines.append(tuple(segs))
        legend: list[Segment] = [("          ", "normal")]
        for key in order:
            style = "accent" if key == "PASS" else "warn" if key == "FIX" else "error"
            legend.append((f"{key} {by_verdict[key]}  ", style))
        lines.append(tuple(legend))
    else:
        lines.append(((" verdicts (none recorded)", "muted"),))

    fp = summary.get("first_pass") or {}
    rep = summary.get("repairs") or {}
    esc = summary.get("escalations") or {}
    fp_rate = fp.get("rate")
    fp_style = "muted" if fp_rate is None else ("accent" if fp_rate >= 0.7 else "warn" if fp_rate >= 0.4 else "error")
    avg = rep.get("avg_rounds")
    lines.append(
        (
            (" first-pass ", "muted"),
            (f"{fp.get('accepted', 0)}/{fp.get('eligible', 0)}", fp_style),
            (f" ({'n/a' if fp_rate is None else f'{fp_rate * 100:.0f}%'})", fp_style),
            ("  repairs ", "muted"),
            (f"{rep.get('total_rounds', 0)} rounds", "normal"),
            (f" avg {avg:.1f}" if avg is not None else "", "muted"),
        )
    )
    human = int(esc.get("human_escalations") or 0)
    lines.append(
        (
            (" escalations ", "muted"),
            (f"ceo {int(esc.get('ceo_wakes') or 0)}", "normal"),
            ("  human ", "muted"),
            (str(human), "warn" if human else "normal"),
            ("  jev overrides ", "muted"),
            (str(int(esc.get("jev_overrides") or 0)), "normal"),
            ("  blocker events ", "muted"),
            (str(int(failures.get("blocker_events_total") or 0)), "normal"),
        )
    )

    findings = list(rep.get("top_findings") or [])[:5]
    if findings:
        lines.append(((" top review findings:", "muted"),))
        peak = max(int(f.get("count", 0)) for f in findings) or 1
        key_w = min(24, max(len(str(f.get("key", ""))) for f in findings))
        bw = max(4, min(16, width - key_w - 10))
        for f in findings:
            cnt = int(f.get("count", 0))
            lines.append(
                (
                    (f"  {_clamp(str(f.get('key', '')), key_w):<{key_w}} ", "normal"),
                    (_hbar(float(cnt), float(peak), bw).ljust(bw), "warn"),
                    (f" {cnt}", "detail"),
                )
            )
    by_cat: dict[str, int] = dict(failures.get("by_category") or {})
    if by_cat:
        parts: list[Segment] = [(" failures ", "muted")]
        for cat, n in sorted(by_cat.items(), key=lambda kv: (-kv[1], kv[0])):
            parts.append((f"{cat} {n}  ", "error"))
        lines.append(tuple(parts))
    return lines


def _token_rows_section(
    title: str,
    rows: Sequence[tuple[str, str, int, float | None, str]],
    width: int,
) -> list[DashLine]:
    lines: list[DashLine] = [section_title(title, width, "share · cost")]
    if not rows:
        lines.append(((" (none)", "muted"),))
        return lines
    total = sum(r[2] for r in rows) or 1
    peak = max(r[2] for r in rows) or 1
    lbl_w = 30 if width >= 64 else 16
    stat_w = 22
    bar_w = max(4, min(MAX_HBAR, width - lbl_w - stat_w - 2))
    for scope, name, tot, cost, cost_status in rows[:8]:
        glyph, style = _scope_style(scope)
        cost_str = _fmt_cost(cost, cost_status)
        short_name = name[4:] if scope == "jev_gate" and name.startswith("jev:") else name
        label = f"{_SCOPE_SHORT.get(scope, scope)}/{short_name}"
        lines.append(
            (
                (f" {_clamp(label, lbl_w):<{lbl_w}} ", "normal"),
                (_hbar(float(tot), float(peak), bar_w).ljust(bar_w), style),
                (f" {_fmt_tokens(tot):>6} {_pct(tot, total):>4} ", "detail"),
                (cost_str, "muted" if cost_str == "cost:?" else "accent"),
            )
        )
    if len(rows) > 8:
        lines.append(((f"  +{len(rows) - 8} more", "muted"),))
    return lines


def _tokens_breakdown(report: Mapping[str, Any], width: int) -> list[DashLine]:
    tokens = report.get("tokens") or {}
    by_role = list(tokens.get("by_role") or [])
    by_scope = tokens.get("by_scope") or {}
    unobserved = int(tokens.get("unobserved_total", 0))
    role_rows = sorted(
        (
            (str(r.get("scope", "unknown")), str(r.get("role", "unknown")), int(r.get("total_tokens", 0)), r.get("cost_usd"), str(r.get("cost_status", "unknown")))
            for r in by_role
        ),
        key=lambda r: (-r[2], r[0], r[1]),
    )
    model_rows: list[tuple[str, str, int, float | None, str]] = []
    for scope_name in sorted(by_scope):
        for m in (by_scope.get(scope_name) or {}).get("by_model") or []:
            tot = int(
                m.get(
                    "total_tokens",
                    int(m.get("input_tokens", 0)) + int(m.get("cache_read_tokens", 0)) + int(m.get("cache_write_tokens", 0)) + int(m.get("output_tokens", 0)),
                )
            )
            model_rows.append((str(scope_name), str(m.get("model", "unknown")), tot, m.get("cost_usd"), str(m.get("cost_status", "unknown"))))
    model_rows.sort(key=lambda r: (-r[2], r[0], r[1]))
    if not role_rows and not model_rows:
        return [section_title("TOKENS", width), ((" No token usage recorded in selected window.", "muted"),)]
    lines = _token_rows_section("TOKENS BY ROLE", role_rows, width)
    lines.append(())
    lines.extend(_token_rows_section("TOKENS BY MODEL", model_rows, width))
    if unobserved > 0:
        lines.append(((f" Unobserved token sessions: {unobserved} (cost/tokens incomplete)", "warn"),))
    return lines


def _summary_tiles(report: Mapping[str, Any], width: int, since_label: str, repo_label: str | None, interactive: bool = True) -> list[DashLine]:
    summary = report.get("summary") or {}
    lead = summary.get("lead_time_seconds") or {}
    failures = report.get("failures") or {}
    ts = report.get("timeseries") or {}
    tok_buckets = ts.get("tokens_over_time") or []
    tok_total = sum(int(b.get("total_tokens") or 0) for b in tok_buckets)
    known = [float(b["cost_usd"]) for b in tok_buckets if b.get("cost_usd") is not None]
    unobs = int((report.get("tokens") or {}).get("unobserved_total", 0))
    fb = int(failures.get("terminal_failed_lanes") or 0) + int(failures.get("currently_blocked_lanes") or 0)
    if interactive:
        done_n = int(summary.get("completed_lanes") or 0)
        head = summary_segments(
            [
                (f"{int(summary.get('total_lanes') or 0)} lanes", "normal"),
                (f"✓{done_n} done" if done_n else "", "accent"),
                (f"✗{fb} failed/blocked" if fb else "", "error"),
            ]
        )
        chips = [("w", "window", since_label, since_label != "all")]
        lines: list[DashLine] = [page_header("PIPELINE GRAPHS", width, head), toolbar(chips, width, f"repo {repo_label}" if repo_label else "")]
    else:
        right = f"window {since_label}" + (f" · repo {repo_label}" if repo_label else "")
        lines = [section_title("PIPELINE GRAPHS", width, right)]
    lines.extend(
        kpi_tiles(
            [
                ("LANES", str(int(summary.get("total_lanes") or 0)), "normal"),
                ("DONE", str(int(summary.get("completed_lanes") or 0)), "accent"),
                ("ACTIVE", str(int(summary.get("active_lanes") or 0)), "header"),
                ("FAIL", str(fb), "error" if fb else "normal"),
                ("LEAD p50", _fmt_dur(lead.get("median")), "normal"),
                ("LEAD p90", _fmt_dur(lead.get("p90")), "warn" if lead.get("p90") else "normal"),
                ("TOKENS", _fmt_tokens(tok_total), "normal"),
                ("COST", _fmt_cost(sum(known), "known") if known else "n/a", "accent" if known else "muted"),
                ("UNOBS", str(unobs), "warn" if unobs else "normal"),
            ],
            width,
        )
    )
    return lines


def _y_label_width(report: Mapping[str, Any]) -> int:
    ts = report.get("timeseries") or {}
    max_lanes = max((int(b.get("total", 0)) for b in ts.get("throughput") or []), default=0)
    max_tok = max((int(b.get("total_tokens", 0)) for b in ts.get("tokens_over_time") or []), default=0)
    return max(2, len(f"{max_lanes:g}"), len(_fmt_tokens(max_tok)) if max_tok else 0)


def render_graphs_segments(
    report: Mapping[str, Any],
    width: int,
    *,
    since_label: str = "all",
    repo_label: str | None = None,
    tz: tzinfo | None = None,
    interactive: bool = True,
) -> list[DashLine]:
    """Render segmented (multi-style) lines for all factory pipeline charts."""
    _ = tz
    w = max(1, int(width))
    y_w = _y_label_width(report)
    out: list[DashLine] = []
    out.extend(_summary_tiles(report, w, since_label, repo_label, interactive))
    out.append(())
    out.extend(_throughput_section(report, w, y_w))
    out.append(())
    out.extend(_tokens_time_section(report, w, y_w))
    out.append(())
    if w >= TWO_COLUMN_MIN_WIDTH:
        left_w = (w - 3) // 2
        right_w = w - 3 - left_w
        left = _stage_section(report, left_w)
        left.append(())
        left.extend(_quality_section(report, left_w))
        right = _tokens_breakdown(report, right_w)
        out.extend(merge_columns(left, right, left_w, right_w))
    else:
        out.extend(_stage_section(report, w))
        out.append(())
        out.extend(_quality_section(report, w))
        out.append(())
        out.extend(_tokens_breakdown(report, w))
    return [
        tuple((t, s if s in VALID_GRAPH_STYLES else "normal") for t, s in clamp_segments(line, w)) if line else line
        for line in out
    ]


def _dominant_style(line: DashLine) -> str:
    for _text, style in line:
        if style not in ("normal", "muted", "divider") and _text.strip():
            return style
    return line[0][1] if line else "normal"


def render_graphs_lines(
    report: Mapping[str, Any],
    width: int,
    *,
    since_label: str = "all",
    repo_label: str | None = None,
    tz: tzinfo | None = None,
    interactive: bool = True,
) -> list[tuple[str, str]]:
    """Render single-style `(text, style)` lines for all factory pipeline charts."""
    w = max(1, int(width))
    return [
        (_clamp(line_text(line), w), _dominant_style(line) if line else "normal")
        for line in render_graphs_segments(report, w, since_label=since_label, repo_label=repo_label, tz=tz, interactive=interactive)
    ]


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
    for text, _style in render_graphs_lines(report, w, since_label=win, repo_label=repo_label, tz=tz, interactive=False):
        lines.append(text)
    return "\n".join(lines)
