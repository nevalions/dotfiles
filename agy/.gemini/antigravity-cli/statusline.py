#!/usr/bin/env python3
"""Render a compact status line for Antigravity CLI (agy) from stdin JSON."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sys

SEP = " | "
ANSI = {
    "reset": "\033[0m",
    "dim": "\033[2m",
    "blue": "\033[34m",
    "cyan": "\033[36m",
    "magenta": "\033[35m",
    "warning": "\033[33m",
    "danger": "\033[31m",
    "ok": "\033[32m",
}

WINDOW_PATTERNS = (
    ("5h", re.compile(r"(?:^|[-_])(5h|five[-_]?hour)(?:$|[-_])", re.I)),
    ("7d", re.compile(r"(?:^|[-_])(7d|weekly|week|seven[-_]?day)(?:$|[-_])", re.I)),
)


def _paint(text: str, tone: str | None, *, color: bool) -> str:
    if not color or not tone or tone not in ANSI:
        return text
    return f"{ANSI[tone]}{text}{ANSI['reset']}"


def fmt_tokens(count: int) -> str:
    """Format token counts using k and M suffixes."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count // 1_000}k"
    return str(count)


def fmt_k(count: int) -> str:
    """Format context window figures in k, matching Claude's status line."""
    return f"{count // 1_000}k" if count >= 1_000 else str(count)


def fmt_duration(minutes: int) -> str:
    """Format a reset countdown in days/hours/minutes."""
    minutes = max(0, minutes)
    if minutes >= 24 * 60:
        return f"{minutes // 1440}d{(minutes % 1440) // 60}h"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h{mins}m" if hours > 0 else f"{mins}m"


def fmt_bar(pct: float, width: int) -> str:
    """Render a fixed-width progress bar from a 0..100 percentage."""
    clamped = round(max(0.0, min(100.0, pct)), 6)
    filled = int((clamped * width) // 100)
    return "▓" * filled + "░" * (width - filled)


def _tone_for(pct: float, warning: float, danger: float) -> str | None:
    if pct >= danger:
        return "danger"
    if pct >= warning:
        return "warning"
    return None


def _parse_iso(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _reset_minutes(bucket: dict, now: datetime) -> int | None:
    secs = bucket.get("reset_in_seconds")
    if isinstance(secs, (int, float)) and secs >= 0:
        return round(secs / 60)
    reset_time = bucket.get("reset_time")
    if isinstance(reset_time, str) and reset_time:
        dt = _parse_iso(reset_time)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0, round((dt - now).total_seconds() / 60))
    return None


def _split_bucket(bucket_id: str) -> tuple[str, str]:
    for window, pattern in WINDOW_PATTERNS:
        match = pattern.search(bucket_id)
        if match:
            family = pattern.sub("-", bucket_id).strip("-_").lower()
            return family, window
    return "", bucket_id


def _format_quota_segments(quota: dict, model_name: str, now: datetime) -> list[tuple[str, str | None]]:
    """Build formatted (text, tone) segments for active quota and credit buckets."""
    fraction_items: list[tuple[str, str, dict]] = []
    credit_items: list[tuple[str, float]] = []

    for bucket_id, raw in quota.items():
        if not isinstance(raw, dict) or raw.get("disabled") is True:
            continue
        if isinstance(raw.get("remaining_fraction"), (int, float)):
            family, window = _split_bucket(str(bucket_id))
            fraction_items.append((family, window, raw))
        elif isinstance(raw.get("remaining_amount"), (int, float)):
            amount = float(raw["remaining_amount"])
            if amount > 0:
                credit_items.append((str(bucket_id), amount))

    families = {fam for fam, _, _ in fraction_items if fam}
    if len(families) > 1 and model_name:
        lowered = model_name.lower()
        matching = [item for item in fraction_items if item[0] and item[0] in lowered]
        if matching:
            fraction_items = matching
            families = {fam for fam, _, _ in fraction_items if fam}

    order = {"5h": 0, "7d": 1}
    fraction_items.sort(key=lambda item: (order.get(item[1], 2), item[0], item[1]))

    show_family = len(families) > 1
    segments: list[tuple[str, str | None]] = []
    for family, window, raw in fraction_items:
        remaining = max(0.0, min(1.0, float(raw["remaining_fraction"])))
        used_pct = (1.0 - remaining) * 100.0
        mins = _reset_minutes(raw, now)
        reset = f" ↻{fmt_duration(mins)}" if mins is not None else ""
        label = f"{family} {window}".strip() if show_family else window
        text = f"{label} [{fmt_bar(used_pct, 5)}] {round(used_pct)}%{reset}"
        segments.append((text, _tone_for(used_pct, 70.0, 90.0)))

    for _, amount in credit_items:
        formatted = f"{int(amount)}" if amount.is_integer() else f"{amount:g}"
        segments.append((f"credits {formatted}", None))

    return segments


def _dir_label(payload: dict, home: Path | None = None) -> str:
    workspace = payload.get("workspace")
    cwd = ""
    if isinstance(workspace, dict):
        cwd = workspace.get("current_dir") or ""
    cwd = cwd or payload.get("cwd") or ""
    if not isinstance(cwd, str) or not cwd:
        return ""
    home_dir = home or Path.home()
    if cwd == str(home_dir):
        return "~"
    return Path(cwd).name or cwd


def _model_label(payload: dict) -> str:
    model = payload.get("model")
    if not isinstance(model, dict):
        return ""
    name = model.get("display_name") or model.get("id") or ""
    if not isinstance(name, str):
        return ""
    effort = model.get("effort")
    if isinstance(effort, str) and effort and f"({effort.lower()})" not in name.lower():
        return f"{name} ({effort})"
    return name


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _safe_nonneg_int(value: object) -> int:
    return max(0, int(value)) if _is_finite_number(value) else 0


def _current_usage_tokens(cw: dict) -> int | None:
    cur = cw.get("current_usage")
    if not isinstance(cur, dict):
        return None
    total = sum(
        _safe_nonneg_int(cur.get(k))
        for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
    )
    return total if total > 0 else None


def _context_segment(cw: dict) -> tuple[str, str | None]:
    size = _safe_nonneg_int(cw.get("context_window_size"))
    raw_pct = cw.get("used_percentage")
    pct_from_raw = max(0.0, min(100.0, float(raw_pct))) if _is_finite_number(raw_pct) else None
    used_cur = _current_usage_tokens(cw)

    if used_cur is not None and pct_from_raw is not None and pct_from_raw > 0.0:
        return (
            f"[{fmt_bar(pct_from_raw, 10)}] {fmt_k(used_cur)} ({round(pct_from_raw)}%)",
            _tone_for(pct_from_raw, 50.0, 75.0),
        )
    if used_cur is not None:
        if size > 0:
            pct_val = max(0.0, min(100.0, (used_cur / size) * 100.0))
            return (f"[{fmt_bar(pct_val, 10)}] {fmt_k(used_cur)}/{fmt_k(size)}", _tone_for(pct_val, 50.0, 75.0))
        return (f"[{fmt_bar(0.0, 10)}] {fmt_k(used_cur)}", None)

    pct_val = 0.0 if pct_from_raw is None else pct_from_raw
    return (f"[{fmt_bar(pct_val, 10)}] {round(pct_val)}%", _tone_for(pct_val, 50.0, 75.0))


def _join(segments: list[tuple[str, str | None]], *, color: bool) -> str:
    sep = _paint(SEP, "dim", color=color)
    return sep.join(_paint(text, tone, color=color) for text, tone in segments if text)


def _plain_join(segments: list[tuple[str, str | None]]) -> str:
    return SEP.join(text for text, _ in segments if text)


def format_statusline(
    payload: dict,
    *,
    now: datetime | None = None,
    color: bool = True,
    home: Path | None = None,
) -> str:
    """Format an Antigravity CLI statusLine payload into one or two lines."""
    if not isinstance(payload, dict) or not payload:
        return ""
    current_now = now or datetime.now(timezone.utc)

    identity: list[tuple[str, str | None]] = []
    dir_name = _dir_label(payload, home=home)
    vcs = payload.get("vcs") if isinstance(payload.get("vcs"), dict) else {}
    branch = vcs.get("branch") if isinstance(vcs.get("branch"), str) else ""
    if dir_name and branch:
        dirty = "*" if vcs.get("dirty") else ""
        branch_part = _paint(branch, "blue", color=color) + (
            _paint(dirty, "warning", color=color) if dirty else ""
        )
        identity.append((f"{dir_name} ({branch_part})", None))
    elif dir_name:
        identity.append((dir_name, None))
    elif branch:
        dirty = "*" if vcs.get("dirty") else ""
        identity.append((f"{branch}{dirty}", "warning" if dirty else "blue"))

    model_name = _model_label(payload)
    if model_name:
        identity.append((model_name, None))

    badges: list[str] = []
    cycle_mode = payload.get("cycle_mode")
    if isinstance(cycle_mode, str) and cycle_mode:
        badges.append(f"[{'edits' if cycle_mode == 'accept-edits' else cycle_mode}]")
    vim = payload.get("vim")
    if isinstance(vim, dict) and isinstance(vim.get("mode"), str) and vim["mode"]:
        badges.append(f"[{vim['mode']}]")
    subagents = payload.get("subagents")
    if isinstance(subagents, list):
        running = sum(1 for item in subagents if isinstance(item, dict) and item.get("status") == "running")
        if running > 0:
            badges.append(f"sub:{running}")
    task_count = payload.get("task_count")
    if isinstance(task_count, int) and task_count > 0:
        badges.append(f"tasks:{task_count}")
    if payload.get("agent_state") == "error":
        badges.append("ERR")
    if badges:
        identity.append((" ".join(badges), "cyan" if payload.get("agent_state") != "error" else "danger"))

    metrics: list[tuple[str, str | None]] = []
    cw = payload.get("context_window") if isinstance(payload.get("context_window"), dict) else {}
    if cw:
        metrics.append(_context_segment(cw))

    total_tokens = _safe_nonneg_int(cw.get("total_input_tokens")) + _safe_nonneg_int(cw.get("total_output_tokens"))
    cost = payload.get("cost") if isinstance(payload.get("cost"), dict) else {}
    total_usd = cost.get("total_usd")
    usage_parts: list[str] = []
    if total_tokens > 0:
        usage_parts.append(f"Σ {fmt_tokens(total_tokens)}")
    if _is_finite_number(total_usd) and float(total_usd) > 0:
        usage_parts.append(f"${total_usd:.2f}")
    if usage_parts:
        metrics.append((" ".join(usage_parts), "dim"))

    quota = payload.get("quota") if isinstance(payload.get("quota"), dict) else {}
    metrics.extend(_format_quota_segments(quota, model_name, current_now))

    all_segments = identity + metrics
    if not all_segments:
        return ""

    width = payload.get("terminal_width")
    max_width = int(width) if isinstance(width, (int, float)) and width > 0 else 120

    # Strip ANSI for accurate width check when branch_part was pre-colored.
    plain_identity = _plain_join(
        [(re.sub(r"\033\[[0-9;]*m", "", text), tone) for text, tone in identity]
    )
    plain_metrics = _plain_join(metrics)
    combined_len = len(plain_identity) + (len(SEP) if plain_identity and plain_metrics else 0) + len(plain_metrics)

    if identity and metrics and combined_len > max_width:
        return f"{_join(identity, color=color)}\n{_join(metrics, color=color)}"
    return _join(all_segments, color=color)


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return 0
    try:
        sibling_dir = str(Path(__file__).resolve().parent)
        if sibling_dir not in sys.path:
            sys.path.insert(0, sibling_dir)
        import osc7577

        osc7577.emit_for_agy(payload)
    except Exception:
        pass
    color = not bool(os.environ.get("NO_COLOR"))
    line = format_statusline(payload, color=color)
    if line:
        sys.stdout.write(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
