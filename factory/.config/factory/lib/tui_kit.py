"""Shared segmented-line drawing primitives for the factory-hq Dash and Graphs tabs."""

from __future__ import annotations

import textwrap
from typing import Sequence

Segment = tuple[str, str]
DashLine = tuple[Segment, ...]


def line_text(line: DashLine) -> str:
    """Return the plain text of a segmented line."""
    return "".join(text for text, _style in line)


def clamp_segments(line: DashLine, width: int) -> DashLine:
    """Clamp a segmented line to `width` columns, marking truncation with an ellipsis."""
    max_w = max(1, width)
    total = sum(len(text) for text, _ in line)
    if total <= max_w:
        return line
    out: list[Segment] = []
    used = 0
    budget = max_w - 1
    for text, style in line:
        if used >= budget:
            break
        take = text[: budget - used]
        if take:
            out.append((take, style))
            used += len(take)
    out.append(("…", out[-1][1] if out else "muted"))
    return tuple(out)


def pad_segments(line: DashLine, width: int) -> DashLine:
    """Clamp then right-pad a segmented line to exactly `width` columns."""
    clamped = clamp_segments(line, width)
    used = sum(len(text) for text, _ in clamped)
    if used < width:
        return (*clamped, (" " * (width - used), "normal"))
    return clamped


def section_title(title: str, width: int, right: str = "") -> DashLine:
    """Render a `── TITLE ───── right ──` section strip."""
    head = f"── {title} "
    tail = f" {right} " if right else ""
    fill = max(0, width - len(head) - len(tail) - 2)
    line: DashLine = (("── ", "divider"), (f"{title} ", "header"), ("─" * fill, "divider"))
    if tail:
        line = (*line, (tail, "muted"), ("──", "divider"))
    return clamp_segments(line, width)


def page_header(title: str, width: int, summary: Sequence[Segment] = ()) -> DashLine:
    """Render a page header strip whose right-hand summary keeps per-segment semantic styles."""
    parts = [seg for seg in summary if seg[0]]
    head_w = len(title) + 4
    tail_w = sum(len(t) for t, _ in parts) + 2 if parts else 0
    if parts and head_w + tail_w + 4 > width:
        kept: list[Segment] = []
        used = 0
        budget = max(0, width - head_w - 6)
        for text, style in parts:
            if used + len(text) > budget:
                break
            kept.append((text, style))
            used += len(text)
        while kept and kept[-1][0].strip() in ("", "·"):
            kept.pop()
        parts = kept
        tail_w = sum(len(t) for t, _ in parts) + 2 if parts else 0
    fill = max(0, width - head_w - tail_w - (2 if parts else 0))
    line: list[Segment] = [("── ", "divider"), (f"{title} ", "header"), ("─" * fill, "divider")]
    if parts:
        line.extend([(" ", "normal"), *parts, (" ", "normal"), ("──", "divider")])
    return clamp_segments(tuple(line), width)


def summary_segments(items: Sequence[tuple[str, str]]) -> list[Segment]:
    """Join `(text, style)` summary items with muted ` · ` separators, skipping empty items."""
    out: list[Segment] = []
    for text, style in items:
        if not text:
            continue
        if out:
            out.append((" · ", "muted"))
        out.append((text, style))
    return out


Chip = tuple[str, str, str, bool]


def toolbar(chips: Sequence[Chip], width: int, right: str = "") -> DashLine:
    """Render `(key, label, value, active)` chips as `key label: value` plus a right-aligned muted note."""
    segs: list[Segment] = [(" ", "normal")]
    for idx, (key, label, value, active) in enumerate(chips):
        if idx:
            segs.append(("   ", "normal"))
        segs.append((key, "key"))
        if label:
            segs.append((f" {label}", "muted"))
        if value:
            segs.append(((": " if label else " ") + value, "accent" if active else "normal"))
    used = sum(len(t) for t, _ in segs)
    if right and used + len(right) + 3 <= width:
        segs.append((" " * (width - used - len(right) - 1), "normal"))
        segs.append((right, "muted"))
    return clamp_segments(tuple(segs), width)


def empty_state(message: str, width: int, style: str = "muted") -> DashLine:
    """Render the shared indented empty/loading/error sentence."""
    return clamp_segments(((f"  {message}", style),), width)


def fact_grid(facts: Sequence[tuple[str, str, str]], width: int, *, indent: int = 4, label_w: int = 0) -> list[DashLine]:
    """Render `(label, value, style)` facts as indented `label  value` rows, wrapping long values."""
    if not facts:
        return []
    lw = label_w or min(12, max(len(lbl) for lbl, _, _ in facts))
    val_w = max(8, width - indent - lw - 2)
    out: list[DashLine] = []
    for label, value, style in facts:
        text = str(value or "").replace("\r", " ").replace("\n", " ")
        chunks = textwrap.wrap(text, width=val_w, break_long_words=True, break_on_hyphens=False) or [""]
        if len(chunks) > 4:
            chunks = [*chunks[:3], chunks[3][: val_w - 1] + "…"]
        for n, chunk in enumerate(chunks):
            lead = f"{' ' * indent}{(label[:lw] if n == 0 else ''):<{lw}}  "
            out.append(clamp_segments(((lead, "muted"), (chunk, style or "detail")), width))
    return out


def kpi_tiles(tiles: Sequence[tuple[str, str, str]], width: int) -> list[DashLine]:
    """Pack `(label, value, style)` tiles into two-line rows separated by `│`."""
    rows: list[list[tuple[str, str, str, int]]] = []
    current: list[tuple[str, str, str, int]] = []
    used = 0
    for label, value, style in tiles:
        cell_w = max(len(label), len(value)) + 2
        need = cell_w + (1 if current else 0)
        if current and used + need > width:
            rows.append(current)
            current, used = [], 0
            need = cell_w
        current.append((label, value, style, cell_w))
        used += need
    if current:
        rows.append(current)

    out: list[DashLine] = []
    for row in rows:
        top: list[Segment] = []
        bottom: list[Segment] = []
        for idx, (label, value, style, cell_w) in enumerate(row):
            if idx:
                top.append(("│", "divider"))
                bottom.append(("│", "divider"))
            top.append((f" {label:<{cell_w - 1}}", "muted"))
            bottom.append((f" {value:<{cell_w - 1}}", style))
        out.append(clamp_segments(tuple(top), width))
        out.append(clamp_segments(tuple(bottom), width))
    return out


def merge_columns(left: list[DashLine], right: list[DashLine], left_w: int, right_w: int) -> list[DashLine]:
    """Merge two column streams side by side with a `│` gutter."""
    rows = max(len(left), len(right))
    out: list[DashLine] = []
    for idx in range(rows):
        l_line = left[idx] if idx < len(left) else ()
        r_line = right[idx] if idx < len(right) else ()
        if r_line:
            out.append((*pad_segments(l_line, left_w), (" │ ", "divider"), *clamp_segments(r_line, right_w)))
        else:
            out.append((*pad_segments(l_line, left_w), (" │", "divider")))
    return out


Column = tuple[str, int, str, int]


def _fit_cell(text: str, w: int, align: str) -> str:
    text = str(text or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = text if len(text) <= w else (text[: w - 1] + "…" if w > 1 else text[:w])
    return f"{text:>{w}}" if align == ">" else f"{text:<{w}}"


def grid(
    columns: Sequence[Column], rows: Sequence[Sequence[Segment]], width: int, *, flex_min: int = 20
) -> tuple[DashLine, list[DashLine]]:
    """Lay out `(header, width, align, priority)` columns, returning `(header_line, row_lines)`.

    The priority-0 column is the flex column and absorbs the remaining width (capped at its content);
    columns with the highest priority number are dropped first when the fixed columns do not fit.
    """
    if not columns:
        return ((), [])
    flex = min(range(len(columns)), key=lambda i: (columns[i][3], i))
    flex_min = min(columns[flex][1], flex_min)
    keep = list(range(len(columns)))

    def fixed(idxs: list[int]) -> int:
        return sum(columns[i][1] for i in idxs if i != flex) + (len(idxs) - 1)

    while fixed(keep) + flex_min > width:
        droppable = [i for i in keep if i != flex]
        if not droppable:
            break
        keep.remove(max(droppable, key=lambda i: (columns[i][3], i)))
    content = max([len(columns[flex][0])] + [len(r[flex][0]) for r in rows if flex < len(r)])
    is_last = keep[-1] == flex
    room = max(1, width - fixed(keep))
    flex_w = room if is_last else max(1, min(room, content))
    widths = {i: (flex_w if i == flex else columns[i][1]) for i in keep}

    header: list[Segment] = []
    for n, i in enumerate(keep):
        header.append(((" " if n else "") + _fit_cell(columns[i][0], widths[i], columns[i][2]), "muted"))
    out: list[DashLine] = []
    for row in rows:
        segs: list[Segment] = []
        for n, i in enumerate(keep):
            text, style = row[i] if i < len(row) else ("", "normal")
            if n:
                segs.append((" ", "normal"))
            segs.append((_fit_cell(text, widths[i], columns[i][2]), style))
        out.append(clamp_segments(tuple(segs), width))
    return (clamp_segments(tuple(header), width), out)


def table(columns: Sequence[Column], rows: Sequence[Sequence[Segment]], width: int) -> list[DashLine]:
    """Render a table of `(header, width, align '<'|'>', priority)` columns.

    The flex column (lowest priority number) is sized to its content up to its spec width.
    Columns with the highest priority number are dropped first until the table fits; the flex
    column only shrinks (down to 6) once nothing else can be dropped.
    """
    if not columns:
        return []
    flex = min(range(len(columns)), key=lambda i: (columns[i][3], i))
    content_w = max([len(columns[flex][0])] + [len(r[flex][0]) for r in rows if flex < len(r)])
    flex_w = max(1, min(columns[flex][1], content_w))
    keep = list(range(len(columns)))

    def total(idxs: list[int], fw: int) -> int:
        return 1 + sum((fw if i == flex else columns[i][1]) for i in idxs) + (len(idxs) - 1)

    while total(keep, flex_w) > width:
        droppable = [i for i in keep if i != flex]
        if droppable:
            keep.remove(max(droppable, key=lambda i: (columns[i][3], i)))
            continue
        flex_w = max(6, flex_w - (total(keep, flex_w) - width))
        break

    def cell(text: str, w: int, align: str) -> str:
        text = text if len(text) <= w else (text[: w - 1] + "…" if w > 1 else text[:w])
        return f"{text:>{w}}" if align == ">" else f"{text:<{w}}"

    widths = {i: (flex_w if i == flex else columns[i][1]) for i in keep}
    header: list[Segment] = [(" ", "normal")]
    for n, i in enumerate(keep):
        header.append((("" if n == 0 else " ") + cell(columns[i][0], widths[i], columns[i][2]), "muted"))
    out: list[DashLine] = [clamp_segments(tuple(header), width)]
    for row in rows:
        segs: list[Segment] = [(" ", "normal")]
        for n, i in enumerate(keep):
            text, style = row[i] if i < len(row) else ("", "normal")
            if n:
                segs.append((" ", "normal"))
            segs.append((cell(text, widths[i], columns[i][2]), style))
        out.append(clamp_segments(tuple(segs), width))
    return out
