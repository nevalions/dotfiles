"""Persistent, reboot-proof Factory scheduled pipeline spawner (100% stdlib)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone, tzinfo
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = Exception  # type: ignore[assignment,misc]

from .fleet import load_fleet_config
from .ledger import FactoryLedger, LaneRecord

SCHEMA_VERSION = 1
SCHEDULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
_DIGITS_RE = re.compile(r"^[0-9]+$")
_LEGACY_FLASH_NOTE_RE = re.compile(r"\(\s*flash\s*/\s*flash_lite\s*\)", re.IGNORECASE)
_MIGRATED_FLASH_NOTE = "('Gemini Helium (Medium)' / 'Gemini Helium (Low)')"


def _migrate_legacy_schedule_note(note: str) -> str:
    if not note:
        return ""
    return _LEGACY_FLASH_NOTE_RE.sub(_MIGRATED_FLASH_NOTE, note)


def _raw_notes_need_migration(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(loaded, dict):
        return False
    raw_items = loaded.get("schedules")
    if not isinstance(raw_items, list):
        return False
    for item in raw_items:
        if isinstance(item, Mapping):
            raw_note = str(item.get("note") or "")
            if raw_note != _migrate_legacy_schedule_note(raw_note):
                return True
    return False


VALID_SCHEDULE_MODES: tuple[str, ...] = (
    "local-only",
    "squash",
    "branch",
    "pr",
    "auto",
    "commit-only",
    "deliver",
)
SPAWN_MODE_MAP: dict[str, str] = {
    "local-only": "local-only",
    "squash": "deliver",
    "branch": "pr",
    "pr": "pr",
    "auto": "auto",
    "commit-only": "commit-only",
    "deliver": "deliver",
}
VALID_LANE_COUNTS: tuple[int, ...] = (2, 3)
TERMINAL_LANE_STATUSES: frozenset[str] = frozenset({"DONE", "CLEANED", "CANCELLED"})
DEFAULT_MAX_LOOKBACK_HOURS = 48.0
MAX_HISTORY_ENTRIES = 50
_MAX_DAYS_IN_MONTH: dict[int, int] = {
    1: 31,
    2: 29,
    3: 31,
    4: 30,
    5: 31,
    6: 30,
    7: 31,
    8: 31,
    9: 30,
    10: 31,
    11: 30,
    12: 31,
}

SpawnFn = Callable[["ScheduledSpawn", list[str], dict[str, Any]], dict[str, Any]]


def default_schedules_config_path(env: Mapping[str, str] | None = None) -> Path:
    active_env = os.environ if env is None else env
    override = active_env.get("FACTORY_SCHEDULES_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = active_env.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "factory" / "schedules.json"


def default_schedules_state_path(env: Mapping[str, str] | None = None) -> Path:
    active_env = os.environ if env is None else env
    override = active_env.get("FACTORY_SCHEDULES_STATE", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = active_env.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "state")
    return base / "factory" / "schedules-state.json"


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp"
    try:
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def resolve_timezone(tz_name: str | None) -> tuple[tzinfo, str]:
    """Resolve an IANA timezone name with safe UTC fallback."""
    cleaned = str(tz_name or "").strip()
    if not cleaned or cleaned.upper() in ("UTC", "Z", "ETC/UTC"):
        return (timezone.utc, "UTC")
    if ZoneInfo is not None:
        try:
            return (ZoneInfo(cleaned), cleaned)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            return (timezone.utc, "UTC")
    return (timezone.utc, "UTC")


def format_slot_key(dt: datetime) -> str:
    """Format a canonical UTC slot identifier such as `2026-12-28T06:30Z`."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def format_iso_utc(ts: float | None) -> str:
    if ts is None:
        return ""
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_local_datetime(dt: datetime) -> str:
    return dt.astimezone().strftime("%Y-%m-%d %H:%M %Z")


def render_schedule_template(text: str, slot_dt: datetime) -> str:
    """Render `{date}` (YYYY-MM-DD) and `{iso_week}` (YYYY-Www) safely without str.format."""
    if not text:
        return ""
    date_str = slot_dt.strftime("%Y-%m-%d")
    iso_year, iso_week, _ = slot_dt.isocalendar()
    iso_week_str = f"{iso_year:04d}-W{iso_week:02d}"
    return text.replace("{date}", date_str).replace("{iso_week}", iso_week_str)


@dataclass(frozen=True)
class CronSpec:
    """Parsed standard 5-field cron expression (`min hour dom month dow`)."""

    raw: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_star: bool
    dow_star: bool

    def matches_day(self, dt: datetime) -> bool:
        if dt.month not in self.months:
            return False
        dom_ok = dt.day in self.days_of_month
        cron_dow = (dt.weekday() + 1) % 7
        dow_ok = cron_dow in self.days_of_week
        if self.dom_star and self.dow_star:
            return True
        if self.dom_star:
            return dow_ok
        if self.dow_star:
            return dom_ok
        return dom_ok or dow_ok

    def matches(self, dt: datetime) -> bool:
        return (
            dt.minute in self.minutes
            and dt.hour in self.hours
            and self.matches_day(dt)
        )


def _parse_cron_field(
    raw_field: str,
    min_val: int,
    max_val: int,
    *,
    field_name: str,
    star_max: int | None = None,
    is_dow: bool = False,
) -> frozenset[int]:
    if not raw_field:
        raise ValueError(f"Empty cron {field_name} field")
    items = raw_field.split(",")
    values: set[int] = set()
    for item in items:
        if not item:
            raise ValueError(f"Empty list item in cron {field_name} field: {raw_field!r}")
        if "/" in item:
            parts = item.split("/")
            if len(parts) != 2:
                raise ValueError(f"Invalid step syntax in cron {field_name} field: {item!r}")
            base, step_str = parts
            if not _DIGITS_RE.fullmatch(step_str):
                raise ValueError(f"Invalid step value in cron {field_name} field: {item!r}")
            step = int(step_str)
            if step < 1:
                raise ValueError(f"Cron step must be >= 1 in {field_name} field: {item!r}")
            has_step = True
        else:
            base = item
            step = 1
            has_step = False

        if base == "*":
            hi = star_max if star_max is not None else max_val
            expanded = range(min_val, hi + 1, step)
        elif "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2 or not _DIGITS_RE.fullmatch(bounds[0]) or not _DIGITS_RE.fullmatch(bounds[1]):
                raise ValueError(f"Invalid range in cron {field_name} field: {item!r}")
            start = int(bounds[0])
            end = int(bounds[1])
            if start < min_val or end > max_val or start > end:
                raise ValueError(
                    f"Range {start}-{end} out of bounds [{min_val}, {max_val}] in cron {field_name} field"
                )
            expanded = range(start, end + 1, step)
        else:
            if has_step:
                raise ValueError(f"Step requires '*' or range 'a-b' in cron {field_name} field: {item!r}")
            if not _DIGITS_RE.fullmatch(base):
                raise ValueError(f"Invalid token in cron {field_name} field: {item!r}")
            val = int(base)
            if val < min_val or val > max_val:
                raise ValueError(
                    f"Value {val} out of bounds [{min_val}, {max_val}] in cron {field_name} field"
                )
            expanded = (val,)

        for v in expanded:
            values.add(v % 7 if is_dow else v)

    if not values:
        raise ValueError(f"Cron {field_name} field produced no valid values: {raw_field!r}")
    return frozenset(values)


def parse_cron(expr: str) -> CronSpec:
    """Strictly parse a 5-field cron expression (`min hour dom month dow`)."""
    raw = str(expr or "").strip()
    parts = raw.split()
    if len(parts) != 5:
        raise ValueError(f"Cron expression must have exactly 5 fields (min hour dom month dow), got {len(parts)}: {expr!r}")

    min_s, hour_s, dom_s, month_s, dow_s = parts
    minutes = _parse_cron_field(min_s, 0, 59, field_name="minute")
    hours = _parse_cron_field(hour_s, 0, 23, field_name="hour")
    dom = _parse_cron_field(dom_s, 1, 31, field_name="dom")
    months = _parse_cron_field(month_s, 1, 12, field_name="month")
    dow = _parse_cron_field(dow_s, 0, 7, field_name="dow", star_max=6, is_dow=True)

    dom_star = dom_s == "*"
    dow_star = dow_s == "*"
    if not dom_star and dow_star:
        if not any(d <= _MAX_DAYS_IN_MONTH[m] for m in months for d in dom):
            raise ValueError(f"Cron expression specifies an impossible calendar date: {expr!r}")

    return CronSpec(
        raw=" ".join(parts),
        minutes=minutes,
        hours=hours,
        days_of_month=dom,
        months=months,
        days_of_week=dow,
        dom_star=dom_star,
        dow_star=dow_star,
    )


def validate_cron(expr: str) -> CronSpec:
    return parse_cron(expr)


def latest_due_slot(
    cron: str | CronSpec,
    tz: str = "UTC",
    *,
    now_ts: float,
    after_ts: float,
    max_lookback_hours: float = DEFAULT_MAX_LOOKBACK_HOURS,
) -> datetime | None:
    """Find the most recent cron match strictly in `(after_ts, now_ts]` within `max_lookback_hours`."""
    spec = cron if isinstance(cron, CronSpec) else parse_cron(cron)
    tz_obj, _ = resolve_timezone(tz)

    now_val = float(now_ts)
    after_val = float(after_ts)
    if now_val <= after_val:
        return None

    lookback_floor = (
        now_val - float(max_lookback_hours) * 3600.0
        if max_lookback_hours is not None and float(max_lookback_hours) > 0
        else float("-inf")
    )
    cand_ts = (int(now_val) // 60) * 60
    is_utc = tz_obj is timezone.utc

    while cand_ts > after_val and cand_ts >= lookback_floor:
        dt = datetime.fromtimestamp(cand_ts, tz=tz_obj)
        if spec.matches(dt):
            return dt
        if is_utc:
            if not spec.matches_day(dt):
                cand_ts -= dt.hour * 3600 + dt.minute * 60 + 60
            elif dt.hour not in spec.hours:
                cand_ts -= dt.minute * 60 + 60
            else:
                cand_ts -= 60
        else:
            cand_ts -= 60
    return None


def next_fire_time(
    cron: str | CronSpec,
    tz: str = "UTC",
    *,
    now_ts: float | None = None,
) -> datetime | None:
    """Compute the next scheduled fire datetime strictly after `now_ts`."""
    spec = cron if isinstance(cron, CronSpec) else parse_cron(cron)
    tz_obj, _ = resolve_timezone(tz)
    base_now = time.time() if now_ts is None else float(now_ts)

    start_ts = (int(base_now // 60) + 1) * 60
    dt = datetime.fromtimestamp(start_ts, tz=tz_obj).replace(second=0, microsecond=0)
    max_year = dt.year + 8
    sorted_hours = sorted(spec.hours)
    sorted_minutes = sorted(spec.minutes)

    while dt.year <= max_year:
        if dt.month not in spec.months:
            next_months = [m for m in sorted(spec.months) if m > dt.month]
            if next_months:
                dt = datetime(dt.year, next_months[0], 1, 0, 0, tzinfo=tz_obj)
            else:
                dt = datetime(dt.year + 1, min(spec.months), 1, 0, 0, tzinfo=tz_obj)
            continue

        if not spec.matches_day(dt):
            next_day = dt.date() + timedelta(days=1)
            dt = datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=tz_obj)
            continue

        if dt.hour not in spec.hours:
            next_hours = [h for h in sorted_hours if h > dt.hour]
            if next_hours:
                dt = datetime(dt.year, dt.month, dt.day, next_hours[0], sorted_minutes[0], tzinfo=tz_obj)
            else:
                next_day = dt.date() + timedelta(days=1)
                dt = datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=tz_obj)
            continue

        if dt.minute not in spec.minutes:
            next_mins = [m for m in sorted_minutes if m > dt.minute]
            if next_mins:
                dt = datetime(dt.year, dt.month, dt.day, dt.hour, next_mins[0], tzinfo=tz_obj)
            else:
                next_hours = [h for h in sorted_hours if h > dt.hour]
                if next_hours:
                    dt = datetime(dt.year, dt.month, dt.day, next_hours[0], sorted_minutes[0], tzinfo=tz_obj)
                else:
                    next_day = dt.date() + timedelta(days=1)
                    dt = datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=tz_obj)
            continue

        cand_ts = dt.timestamp()
        rt = datetime.fromtimestamp(cand_ts, tz=tz_obj)
        if cand_ts <= base_now:
            dt_fold1 = dt.replace(fold=1)
            ts1 = dt_fold1.timestamp()
            rt1 = datetime.fromtimestamp(ts1, tz=tz_obj)
            if ts1 > base_now and spec.matches(rt1):
                return rt1
            next_ts = (int(max(base_now, cand_ts) // 60) + 1) * 60
            dt = datetime.fromtimestamp(next_ts, tz=tz_obj).replace(second=0, microsecond=0)
            continue

        if spec.matches(rt):
            return rt

        dt = rt.replace(second=0, microsecond=0)
        if dt.timestamp() <= cand_ts:
            dt = datetime.fromtimestamp(cand_ts + 60, tz=tz_obj).replace(second=0, microsecond=0)

    return None


def _norm_labels(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("labels must be a list of strings")
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip()
        if s and s not in out:
            out.append(s)
    return out


@dataclass
class ScheduledSpawn:
    """Declarative scheduled pipeline entry (plus optional hydrated runtime fields)."""

    id: str
    cron: str
    repo: str
    title: str
    enabled: bool = True
    tz: str = "UTC"
    body: str = ""
    note: str = ""
    mode: str = "local-only"
    lanes: int = 2
    priority: int = 2
    labels: list[str] = field(default_factory=list)
    target_machine: str = ""
    skip_if_active: bool = True
    created_at: float = 0.0
    last_fired_slot: str = ""
    last_fired_at: float | None = None
    last_lane_id: str = ""
    last_issue_id: str = ""
    last_status: str = ""
    last_error: str = ""

    def validate(self) -> None:
        if not isinstance(self.id, str) or not SCHEDULE_ID_RE.fullmatch(self.id):
            raise ValueError(
                f"Invalid schedule id {self.id!r}; must match {SCHEDULE_ID_RE.pattern}"
            )
        parse_cron(self.cron)
        if not isinstance(self.repo, str) or not self.repo.strip():
            raise ValueError(f"Schedule {self.id!r}: repo must be a non-empty path")
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError(f"Schedule {self.id!r}: title must be non-empty")
        if self.mode not in VALID_SCHEDULE_MODES:
            raise ValueError(
                f"Schedule {self.id!r}: invalid mode {self.mode!r}; expected one of {', '.join(VALID_SCHEDULE_MODES)}"
            )
        if isinstance(self.lanes, bool) or int(self.lanes) not in VALID_LANE_COUNTS:
            raise ValueError(
                f"Schedule {self.id!r}: lanes must be one of {VALID_LANE_COUNTS}, got {self.lanes!r}"
            )
        if isinstance(self.priority, bool) or not (0 <= int(self.priority) <= 4):
            raise ValueError(
                f"Schedule {self.id!r}: priority must be in 0..4, got {self.priority!r}"
            )
        self.labels = _norm_labels(self.labels)
        self.tz = str(self.tz or "UTC").strip() or "UTC"
        self.repo = self.repo.strip()
        self.title = self.title.strip()
        self.body = str(self.body or "")
        self.note = str(self.note or "")
        self.target_machine = str(self.target_machine or "").strip()
        self.lanes = int(self.lanes)
        self.priority = int(self.priority)
        self.enabled = bool(self.enabled)
        self.skip_if_active = bool(self.skip_if_active)
        self.created_at = float(self.created_at or 0.0)

    def to_config_dict(self) -> dict[str, Any]:
        """Serialize only declarative config fields (never dirtying config with runtime ticks)."""
        return {
            "id": self.id,
            "enabled": self.enabled,
            "cron": self.cron,
            "tz": self.tz,
            "repo": self.repo,
            "title": self.title,
            "body": self.body,
            "note": self.note,
            "mode": self.mode,
            "lanes": self.lanes,
            "priority": self.priority,
            "labels": list(self.labels),
            "target_machine": self.target_machine,
            "skip_if_active": self.skip_if_active,
            "created_at": self.created_at,
        }

    def to_dict(self) -> dict[str, Any]:
        out = self.to_config_dict()
        out.update(
            {
                "last_fired_slot": self.last_fired_slot,
                "last_fired_at": self.last_fired_at,
                "last_lane_id": self.last_lane_id,
                "last_issue_id": self.last_issue_id,
                "last_status": self.last_status,
                "last_error": self.last_error,
            }
        )
        return out

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ScheduledSpawn:
        if not isinstance(raw, Mapping):
            raise ValueError("Schedule entry must be a JSON object")
        last_fired_raw = raw.get("last_fired_at")
        entry = cls(
            id=str(raw.get("id") or "").strip(),
            enabled=bool(raw.get("enabled", True)),
            cron=str(raw.get("cron") or "").strip(),
            tz=str(raw.get("tz") or "UTC").strip() or "UTC",
            repo=str(raw.get("repo") or "").strip(),
            title=str(raw.get("title") or "").strip(),
            body=str(raw.get("body") or ""),
            note=_migrate_legacy_schedule_note(str(raw.get("note") or "")),
            mode=str(raw.get("mode") or "local-only").strip(),
            lanes=int(raw.get("lanes", 2)) if not isinstance(raw.get("lanes", 2), bool) else -1,
            priority=int(raw.get("priority", 2)) if not isinstance(raw.get("priority", 2), bool) else -1,
            labels=_norm_labels(raw.get("labels")),
            target_machine=str(raw.get("target_machine") or "").strip(),
            skip_if_active=bool(raw.get("skip_if_active", True)),
            created_at=float(raw.get("created_at") or 0.0),
            last_fired_slot=str(raw.get("last_fired_slot") or ""),
            last_fired_at=float(last_fired_raw) if last_fired_raw is not None else None,
            last_lane_id=str(raw.get("last_lane_id") or ""),
            last_issue_id=str(raw.get("last_issue_id") or ""),
            last_status=str(raw.get("last_status") or ""),
            last_error=str(raw.get("last_error") or ""),
        )
        entry.validate()
        return entry


@dataclass
class SchedulesConfig:
    schema_version: int = SCHEMA_VERSION
    enabled: bool = True
    schedules: list[ScheduledSpawn] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "enabled": bool(self.enabled),
            "schedules": [s.to_config_dict() for s in self.schedules],
        }


@dataclass
class ScheduleRuntimeState:
    last_fired_slot: str = ""
    last_fired_at: float | None = None
    last_lane_id: str = ""
    last_issue_id: str = ""
    last_status: str = ""
    last_error: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)

    def append_history(
        self,
        *,
        ts: float,
        slot: str,
        status: str,
        lane_id: str = "",
        issue_id: str = "",
        error: str = "",
        dedupe_consecutive: bool = False,
    ) -> None:
        entry = {
            "ts": float(ts),
            "slot": slot,
            "status": status,
            "lane_id": lane_id,
            "issue_id": issue_id,
            "error": error,
        }
        if dedupe_consecutive and self.history:
            prev = self.history[-1]
            if (
                prev.get("slot") == slot
                and prev.get("status") == status
                and prev.get("lane_id") == lane_id
                and prev.get("error") == error
            ):
                return
        self.history.append(entry)
        if len(self.history) > MAX_HISTORY_ENTRIES:
            self.history = self.history[-MAX_HISTORY_ENTRIES:]

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_fired_slot": self.last_fired_slot,
            "last_fired_at": self.last_fired_at,
            "last_lane_id": self.last_lane_id,
            "last_issue_id": self.last_issue_id,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "history": list(self.history[-MAX_HISTORY_ENTRIES:]),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ScheduleRuntimeState:
        if not isinstance(raw, Mapping):
            return cls()
        last_fired_raw = raw.get("last_fired_at")
        try:
            last_fired_at = float(last_fired_raw) if last_fired_raw is not None else None
        except (TypeError, ValueError):
            last_fired_at = None
        raw_history = raw.get("history")
        history = (
            [dict(item) for item in raw_history if isinstance(item, Mapping)][-MAX_HISTORY_ENTRIES:]
            if isinstance(raw_history, list)
            else []
        )
        return cls(
            last_fired_slot=str(raw.get("last_fired_slot") or ""),
            last_fired_at=last_fired_at,
            last_lane_id=str(raw.get("last_lane_id") or ""),
            last_issue_id=str(raw.get("last_issue_id") or ""),
            last_status=str(raw.get("last_status") or ""),
            last_error=str(raw.get("last_error") or ""),
            history=history,
        )


@dataclass
class SchedulesState:
    schema_version: int = SCHEMA_VERSION
    updated_at: float = 0.0
    schedules: dict[str, ScheduleRuntimeState] = field(default_factory=dict)

    def get(self, schedule_id: str) -> ScheduleRuntimeState:
        st = self.schedules.get(schedule_id)
        if st is None:
            st = ScheduleRuntimeState()
            self.schedules[schedule_id] = st
        return st

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "updated_at": float(self.updated_at),
            "schedules": {k: v.to_dict() for k, v in sorted(self.schedules.items())},
        }


def load_schedules_config(
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> SchedulesConfig:
    path = Path(config_path).expanduser() if config_path is not None else default_schedules_config_path(env)
    if not path.is_file():
        return SchedulesConfig()
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Failed to read schedules config {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError(f"Schedules config {path} must be a JSON object")
    schema_version = loaded.get("schema_version", SCHEMA_VERSION)
    if schema_version != SCHEMA_VERSION:
        raise ValueError(f"Unsupported schedules schema_version {schema_version!r} in {path}")
    raw_items = loaded.get("schedules", [])
    if not isinstance(raw_items, list):
        raise ValueError(f"schedules field in {path} must be a list")

    seen_ids: set[str] = set()
    schedules: list[ScheduledSpawn] = []
    for item in raw_items:
        entry = ScheduledSpawn.from_dict(item)
        if entry.id in seen_ids:
            raise ValueError(f"Duplicate schedule id {entry.id!r} in {path}")
        seen_ids.add(entry.id)
        schedules.append(entry)

    return SchedulesConfig(
        schema_version=SCHEMA_VERSION,
        enabled=bool(loaded.get("enabled", True)),
        schedules=schedules,
    )


def save_schedules_config(
    cfg: SchedulesConfig,
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    seen_ids: set[str] = set()
    for entry in cfg.schedules:
        entry.validate()
        if entry.id in seen_ids:
            raise ValueError(f"Duplicate schedule id {entry.id!r}")
        seen_ids.add(entry.id)
    path = Path(config_path).expanduser() if config_path is not None else default_schedules_config_path(env)
    return _atomic_write_json(path, cfg.to_dict())


def init_schedules_config(
    config_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, bool, SchedulesConfig]:
    """Ensure schedules.json exists without overwriting an existing file."""
    path = Path(config_path).expanduser() if config_path is not None else default_schedules_config_path(env)
    if path.is_file():
        needs_migration = _raw_notes_need_migration(path)
        cfg = load_schedules_config(config_path=path, env=env)
        if needs_migration:
            try:
                save_schedules_config(cfg, config_path=path, env=env)
            except OSError:
                pass
        return (path, False, cfg)
    cfg = SchedulesConfig()
    save_schedules_config(cfg, config_path=path, env=env)
    return (path, True, cfg)


def load_schedules_state(
    state_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> SchedulesState:
    path = Path(state_path).expanduser() if state_path is not None else default_schedules_state_path(env)
    if not path.is_file():
        return SchedulesState()
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SchedulesState()
    if not isinstance(loaded, dict):
        return SchedulesState()
    raw_scheds = loaded.get("schedules")
    schedules: dict[str, ScheduleRuntimeState] = {}
    if isinstance(raw_scheds, dict):
        for sid, raw_st in raw_scheds.items():
            if isinstance(sid, str) and sid:
                schedules[sid] = ScheduleRuntimeState.from_dict(raw_st)
    try:
        updated_at = float(loaded.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        updated_at = 0.0
    return SchedulesState(
        schema_version=SCHEMA_VERSION,
        updated_at=updated_at,
        schedules=schedules,
    )


def save_schedules_state(
    state: SchedulesState,
    state_path: Path | None = None,
    *,
    now_ts: float | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    state.updated_at = time.time() if now_ts is None else float(now_ts)
    for st in state.schedules.values():
        if len(st.history) > MAX_HISTORY_ENTRIES:
            st.history = st.history[-MAX_HISTORY_ENTRIES:]
    path = Path(state_path).expanduser() if state_path is not None else default_schedules_state_path(env)
    return _atomic_write_json(path, state.to_dict())


def hydrate_schedule(sched: ScheduledSpawn, state: SchedulesState) -> ScheduledSpawn:
    st = state.schedules.get(sched.id)
    if st is None:
        return replace(sched, labels=list(sched.labels))
    return replace(
        sched,
        labels=list(sched.labels),
        last_fired_slot=st.last_fired_slot or sched.last_fired_slot,
        last_fired_at=st.last_fired_at if st.last_fired_at is not None else sched.last_fired_at,
        last_lane_id=st.last_lane_id or sched.last_lane_id,
        last_issue_id=st.last_issue_id or sched.last_issue_id,
        last_status=st.last_status or sched.last_status,
        last_error=st.last_error or sched.last_error,
    )


def add_schedule(
    entry: ScheduledSpawn,
    *,
    config_path: Path | None = None,
    replace_existing: bool = False,
    now_ts: float | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[ScheduledSpawn, Path]:
    if not entry.created_at:
        entry.created_at = time.time() if now_ts is None else float(now_ts)
    entry.validate()
    cfg = load_schedules_config(config_path=config_path, env=env)
    existing_idx = next((i for i, s in enumerate(cfg.schedules) if s.id == entry.id), None)
    if existing_idx is not None:
        if not replace_existing:
            raise ValueError(f"Schedule {entry.id!r} already exists (pass --replace to overwrite)")
        cfg.schedules[existing_idx] = entry
    else:
        cfg.schedules.append(entry)
    saved = save_schedules_config(cfg, config_path=config_path, env=env)
    return (entry, saved)


def remove_schedule(
    schedule_id: str,
    *,
    config_path: Path | None = None,
    state_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[ScheduledSpawn, Path]:
    cfg = load_schedules_config(config_path=config_path, env=env)
    existing_idx = next((i for i, s in enumerate(cfg.schedules) if s.id == schedule_id), None)
    if existing_idx is None:
        raise ValueError(f"Unknown schedule id: {schedule_id!r}")
    removed = cfg.schedules.pop(existing_idx)
    saved = save_schedules_config(cfg, config_path=config_path, env=env)

    resolved_state = Path(state_path).expanduser() if state_path is not None else default_schedules_state_path(env)
    if resolved_state.is_file():
        st = load_schedules_state(state_path=resolved_state, env=env)
        if schedule_id in st.schedules:
            del st.schedules[schedule_id]
            save_schedules_state(st, state_path=resolved_state, env=env)
    return (removed, saved)


def set_schedule_enabled(
    schedule_id: str,
    enabled: bool,
    *,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[ScheduledSpawn, Path]:
    cfg = load_schedules_config(config_path=config_path, env=env)
    target = next((s for s in cfg.schedules if s.id == schedule_id), None)
    if target is None:
        raise ValueError(f"Unknown schedule id: {schedule_id!r}")
    target.enabled = bool(enabled)
    saved = save_schedules_config(cfg, config_path=config_path, env=env)
    return (target, saved)


def resolve_factory_ctl_binary(factory_ctl_bin: str | None = None) -> str:
    candidate = str(factory_ctl_bin or "").strip()
    if candidate:
        return candidate
    home_bin = Path.home() / ".local" / "bin" / "factory-ctl"
    if home_bin.is_file() and os.access(home_bin, os.X_OK):
        return str(home_bin)
    found = shutil.which("factory-ctl")
    if found:
        return found
    return "factory-ctl"


def resolve_spawn_mode(schedule_mode: str) -> str:
    if schedule_mode not in SPAWN_MODE_MAP:
        raise ValueError(
            f"Unsupported schedule mode {schedule_mode!r}; expected one of {', '.join(VALID_SCHEDULE_MODES)}"
        )
    return SPAWN_MODE_MAP[schedule_mode]


def build_spawn_argv(
    sched: ScheduledSpawn,
    *,
    rendered_title: str,
    rendered_body: str = "",
    rendered_note: str = "",
    expanded_repo: str | None = None,
    factory_ctl_bin: str | None = None,
) -> list[str]:
    """Build exact `factory-ctl spawn` CLI argv matching `cmd_spawn` flags."""
    bin_path = resolve_factory_ctl_binary(factory_ctl_bin)
    repo_path = expanded_repo if expanded_repo is not None else str(Path(sched.repo).expanduser())
    spawn_mode = resolve_spawn_mode(sched.mode)

    argv: list[str] = [bin_path]
    if sched.target_machine:
        argv.extend(["--on", sched.target_machine])
    argv.extend(
        [
            "spawn",
            "--new",
            rendered_title,
            "--repo",
            repo_path,
            "--mode",
            spawn_mode,
            "--lanes",
            str(sched.lanes),
            "--priority",
            str(sched.priority),
            "--no-focus",
        ]
    )
    if rendered_body:
        argv.extend(["--body", rendered_body])
    if rendered_note:
        argv.extend(["--note", rendered_note])
    for lbl in sched.labels:
        argv.extend(["--label", lbl])
    return argv


def _parse_json_object_from_stdout(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for idx in range(len(text) - 1, -1, -1):
        if text[idx] != "{":
            continue
        try:
            obj, end = decoder.raw_decode(text, idx)
            if isinstance(obj, dict) and text[end:].strip() == "":
                return obj
        except ValueError:
            continue
    return {}


def default_spawn_fn(
    sched: ScheduledSpawn,
    argv: list[str],
    context: dict[str, Any],
) -> dict[str, Any]:
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=150.0,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        return {"ok": False, "error": detail, "returncode": proc.returncode}
    parsed = _parse_json_object_from_stdout(proc.stdout or "")
    lane_id = str(parsed.get("lane_id") or "")
    issue_id = str(parsed.get("issue_id") or "")
    return {
        "ok": True,
        "lane_id": lane_id,
        "issue_id": issue_id,
        "raw": parsed,
    }


def _lane_id_matches(lane_id: str, expected_id: str) -> bool:
    if not lane_id or not expected_id:
        return False
    if lane_id == expected_id:
        return True
    if ":" in lane_id and lane_id.split(":", 1)[1] == expected_id:
        return True
    if ":" in expected_id and expected_id.split(":", 1)[1] == lane_id:
        return True
    return False


def find_active_lane_for_schedule(
    sched: ScheduledSpawn,
    st: ScheduleRuntimeState,
    lanes: Sequence[LaneRecord],
) -> LaneRecord | None:
    """Return an active non-terminal lane belonging to `sched`, if any."""
    for ln in lanes:
        if ln.status in TERMINAL_LANE_STATUSES:
            continue
        meta = ln.pipeline_meta or {}
        if str(meta.get("schedule_id") or "") == sched.id:
            return ln
        if st.last_lane_id and _lane_id_matches(ln.lane_id, st.last_lane_id):
            return ln
        if st.last_issue_id and ln.issue_id and ln.issue_id == st.last_issue_id:
            return ln
    return None


def _tag_spawned_lane_metadata(
    ledger: FactoryLedger | None,
    *,
    lane_id: str,
    schedule_id: str,
    slot_key: str,
) -> None:
    if ledger is None or not lane_id:
        return
    try:
        lane = ledger.get_lane(lane_id)
        if lane is None:
            return
        meta = dict(lane.pipeline_meta or {})
        meta["schedule_id"] = schedule_id
        meta["schedule_slot"] = slot_key
        ledger.update_lane(lane_id, pipeline_meta=meta)
    except Exception:
        pass


def tick_schedules(
    *,
    config_path: Path | None = None,
    state_path: Path | None = None,
    fleet_config_path: Path | None = None,
    ledger: FactoryLedger | None = None,
    db_path: Path | None = None,
    if_master: bool = False,
    dry_run: bool = False,
    force_id: str | None = None,
    now_ts: float | None = None,
    max_lookback_hours: float = DEFAULT_MAX_LOOKBACK_HOURS,
    spawn_fn: SpawnFn | None = None,
    factory_ctl_bin: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Evaluate all configured schedules and spawn any due pipelines."""
    active_env = os.environ if env is None else env
    resolved_now = time.time() if now_ts is None else float(now_ts)

    if if_master:
        fleet_cfg = load_fleet_config(config_path=fleet_config_path, env=active_env)
        if not fleet_cfg.is_master():
            return {
                "ok": True,
                "skipped": "not_master",
                "role": fleet_cfg.role,
                "dry_run": bool(dry_run),
                "spawned": [],
                "skipped_active": [],
                "errors": [],
                "due": [],
            }

    cfg_path = Path(config_path).expanduser() if config_path is not None else default_schedules_config_path(active_env)
    st_path = Path(state_path).expanduser() if state_path is not None else default_schedules_state_path(active_env)
    cfg = load_schedules_config(config_path=cfg_path, env=active_env)
    if not dry_run and _raw_notes_need_migration(cfg_path):
        try:
            save_schedules_config(cfg, config_path=cfg_path, env=active_env)
        except OSError:
            pass
    state = load_schedules_state(state_path=st_path, env=active_env)

    if not cfg.enabled and not force_id:
        return {
            "ok": True,
            "skipped": "disabled",
            "config_path": str(cfg_path),
            "state_path": str(st_path),
            "dry_run": bool(dry_run),
            "spawned": [],
            "skipped_active": [],
            "errors": [],
            "due": [],
        }

    if force_id:
        targets = [s for s in cfg.schedules if s.id == force_id]
        if not targets:
            raise ValueError(f"Unknown schedule id: {force_id!r}")
    else:
        targets = [s for s in cfg.schedules if s.enabled]

    active_ledger = ledger
    if active_ledger is None:
        try:
            active_ledger = FactoryLedger(db_path=db_path)
        except Exception:
            active_ledger = None

    active_lanes: list[LaneRecord] = []
    if active_ledger is not None:
        try:
            active_lanes = list(active_ledger.list_lanes(active_only=True))
        except Exception:
            active_lanes = []

    invoker = spawn_fn if spawn_fn is not None else default_spawn_fn
    due_entries: list[dict[str, Any]] = []
    spawned: list[dict[str, Any]] = []
    skipped_active: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    state_dirty = False

    for sched in targets:
        st = state.get(sched.id)
        tz_obj, _ = resolve_timezone(sched.tz)

        if force_id:
            slot_dt = datetime.fromtimestamp((int(resolved_now) // 60) * 60, tz=tz_obj)
        else:
            last_fired = st.last_fired_at if st.last_fired_at is not None else (sched.last_fired_at or 0.0)
            after_ts = max(float(sched.created_at or 0.0), float(last_fired or 0.0))
            slot_dt = latest_due_slot(
                sched.cron,
                sched.tz,
                now_ts=resolved_now,
                after_ts=after_ts,
                max_lookback_hours=max_lookback_hours,
            )
            if slot_dt is None:
                continue

        slot_key = format_slot_key(slot_dt)
        if not force_id and st.last_fired_slot and slot_key == st.last_fired_slot:
            continue

        if sched.skip_if_active:
            active_lane = find_active_lane_for_schedule(sched, st, active_lanes)
            if active_lane is not None:
                skip_item = {
                    "id": sched.id,
                    "slot": slot_key,
                    "active_lane_id": active_lane.lane_id,
                    "active_issue_id": active_lane.issue_id,
                    "active_status": active_lane.status,
                }
                skipped_active.append(skip_item)
                if not dry_run:
                    st.last_status = "skipped_active"
                    st.last_error = ""
                    st.append_history(
                        ts=resolved_now,
                        slot=slot_key,
                        status="skipped_active",
                        lane_id=active_lane.lane_id,
                        issue_id=active_lane.issue_id,
                        dedupe_consecutive=True,
                    )
                    state_dirty = True
                    save_schedules_state(state, state_path=st_path, now_ts=resolved_now, env=active_env)
                continue

        rendered_title = render_schedule_template(sched.title, slot_dt)
        rendered_body = render_schedule_template(sched.body, slot_dt)
        rendered_note = render_schedule_template(sched.note, slot_dt)
        expanded_repo = str(Path(sched.repo).expanduser())
        argv = build_spawn_argv(
            sched,
            rendered_title=rendered_title,
            rendered_body=rendered_body,
            rendered_note=rendered_note,
            expanded_repo=expanded_repo,
            factory_ctl_bin=factory_ctl_bin,
        )
        context = {
            "slot": slot_key,
            "slot_ts": slot_dt.timestamp(),
            "rendered_title": rendered_title,
            "rendered_body": rendered_body,
            "rendered_note": rendered_note,
            "expanded_repo": expanded_repo,
            "spawn_mode": resolve_spawn_mode(sched.mode),
            "forced": bool(force_id),
        }
        due_entries.append(
            {
                "id": sched.id,
                "slot": slot_key,
                "title": rendered_title,
                "repo": expanded_repo,
                "mode": sched.mode,
                "spawn_mode": context["spawn_mode"],
                "target_machine": sched.target_machine,
                "argv": argv,
            }
        )

        if dry_run:
            continue

        try:
            res = invoker(sched, argv, context)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}

        if isinstance(res, dict) and res.get("ok", True) is not False and not res.get("error"):
            lane_id = str(res.get("lane_id") or "")
            issue_id = str(res.get("issue_id") or "")
            _tag_spawned_lane_metadata(
                active_ledger,
                lane_id=lane_id,
                schedule_id=sched.id,
                slot_key=slot_key,
            )
            st.last_fired_slot = slot_key
            st.last_fired_at = resolved_now
            st.last_lane_id = lane_id
            st.last_issue_id = issue_id
            st.last_status = "spawned"
            st.last_error = ""
            st.append_history(
                ts=resolved_now,
                slot=slot_key,
                status="spawned",
                lane_id=lane_id,
                issue_id=issue_id,
            )
            state_dirty = True
            save_schedules_state(state, state_path=st_path, now_ts=resolved_now, env=active_env)
            spawned.append(
                {
                    "id": sched.id,
                    "slot": slot_key,
                    "title": rendered_title,
                    "repo": expanded_repo,
                    "lane_id": lane_id,
                    "issue_id": issue_id,
                    "forced": bool(force_id),
                }
            )
        else:
            err_msg = str((res or {}).get("error") or "spawn failed") if isinstance(res, dict) else str(res)
            st.last_status = "error"
            st.last_error = err_msg
            st.append_history(
                ts=resolved_now,
                slot=slot_key,
                status="error",
                error=err_msg,
            )
            state_dirty = True
            save_schedules_state(state, state_path=st_path, now_ts=resolved_now, env=active_env)
            errors.append(
                {
                    "id": sched.id,
                    "slot": slot_key,
                    "error": err_msg,
                }
            )

    if state_dirty and not dry_run:
        save_schedules_state(state, state_path=st_path, now_ts=resolved_now, env=active_env)

    return {
        "ok": len(errors) == 0,
        "config_path": str(cfg_path),
        "state_path": str(st_path),
        "ts": resolved_now,
        "dry_run": bool(dry_run),
        "forced": force_id or "",
        "due": due_entries,
        "spawned": spawned,
        "skipped_active": skipped_active,
        "errors": errors,
    }


def _schedule_summary_item(
    sched: ScheduledSpawn,
    state: SchedulesState,
    *,
    now_ts: float,
    max_lookback_hours: float = DEFAULT_MAX_LOOKBACK_HOURS,
) -> dict[str, Any]:
    hydrated = hydrate_schedule(sched, state)
    nxt = next_fire_time(sched.cron, sched.tz, now_ts=now_ts)
    after_ts = max(float(sched.created_at or 0.0), float(hydrated.last_fired_at or 0.0))
    due_slot = (
        latest_due_slot(
            sched.cron,
            sched.tz,
            now_ts=now_ts,
            after_ts=after_ts,
            max_lookback_hours=max_lookback_hours,
        )
        if sched.enabled
        else None
    )
    due_slot_key = format_slot_key(due_slot) if due_slot is not None else ""
    is_due = bool(due_slot is not None and due_slot_key != hydrated.last_fired_slot)
    item = hydrated.to_dict()
    item.update(
        {
            "is_due": is_due,
            "due_slot": due_slot_key if is_due else "",
            "next_fire_ts": nxt.timestamp() if nxt is not None else None,
            "next_fire_utc": format_slot_key(nxt) if nxt is not None else "",
            "next_fire_local": format_local_datetime(nxt) if nxt is not None else "",
            "last_fired_at_utc": format_iso_utc(hydrated.last_fired_at),
        }
    )
    return item


def build_schedules_list_payload(
    *,
    config_path: Path | None = None,
    state_path: Path | None = None,
    now_ts: float | None = None,
    max_lookback_hours: float = DEFAULT_MAX_LOOKBACK_HOURS,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    active_env = os.environ if env is None else env
    resolved_now = time.time() if now_ts is None else float(now_ts)
    cfg_path = Path(config_path).expanduser() if config_path is not None else default_schedules_config_path(active_env)
    st_path = Path(state_path).expanduser() if state_path is not None else default_schedules_state_path(active_env)
    cfg = load_schedules_config(config_path=cfg_path, env=active_env)
    state = load_schedules_state(state_path=st_path, env=active_env)
    items = [
        _schedule_summary_item(s, state, now_ts=resolved_now, max_lookback_hours=max_lookback_hours)
        for s in cfg.schedules
    ]
    return {
        "config_path": str(cfg_path),
        "state_path": str(st_path),
        "config_exists": cfg_path.is_file(),
        "state_exists": st_path.is_file(),
        "enabled": cfg.enabled,
        "schedules": items,
    }


def build_schedules_status_payload(
    *,
    config_path: Path | None = None,
    state_path: Path | None = None,
    fleet_config_path: Path | None = None,
    now_ts: float | None = None,
    max_lookback_hours: float = DEFAULT_MAX_LOOKBACK_HOURS,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    active_env = os.environ if env is None else env
    resolved_now = time.time() if now_ts is None else float(now_ts)
    payload = build_schedules_list_payload(
        config_path=config_path,
        state_path=state_path,
        now_ts=resolved_now,
        max_lookback_hours=max_lookback_hours,
        env=active_env,
    )
    fleet_cfg = load_fleet_config(config_path=fleet_config_path, env=active_env)
    items = payload["schedules"]
    enabled_items = [i for i in items if i["enabled"]]
    due_items = [i for i in enabled_items if i["is_due"]]
    next_candidates = [i for i in enabled_items if i.get("next_fire_ts") is not None]
    next_candidates.sort(key=lambda i: float(i["next_fire_ts"]))
    next_item = next_candidates[0] if next_candidates else None
    return {
        **payload,
        "fleet_role": fleet_cfg.role,
        "total_count": len(items),
        "enabled_count": len(enabled_items),
        "due_count": len(due_items),
        "next_fire": (
            {
                "id": next_item["id"],
                "next_fire_utc": next_item["next_fire_utc"],
                "next_fire_local": next_item["next_fire_local"],
                "next_fire_ts": next_item["next_fire_ts"],
            }
            if next_item is not None
            else None
        ),
    }


def format_schedules_list_text(payload: Mapping[str, Any]) -> str:
    items = list(payload.get("schedules") or [])
    if not items:
        return f"No scheduled pipelines configured ({payload.get('config_path')})."
    lines = [
        f"Factory Schedules ({payload.get('config_path')}) — global={'enabled' if payload.get('enabled', True) else 'disabled'}",
        f"{'ID':<24} {'ON':<5} {'CRON':<17} {'NEXT (UTC)':<18} {'NEXT (LOCAL)':<22} {'LAST':<14} {'LANE':<20} REPO",
    ]
    for item in items:
        on_str = "yes" if item.get("enabled") else "no"
        last_str = str(item.get("last_status") or "-")
        if item.get("is_due"):
            last_str = f"{last_str} (due)" if last_str != "-" else "due"
        lane_str = str(item.get("last_lane_id") or "-")
        lines.append(
            f"{str(item.get('id') or ''):<24} "
            f"{on_str:<5} "
            f"{str(item.get('cron') or ''):<17} "
            f"{str(item.get('next_fire_utc') or '-'):<18} "
            f"{str(item.get('next_fire_local') or '-'):<22} "
            f"{last_str:<14} "
            f"{lane_str:<20} "
            f"{str(item.get('repo') or '')}"
        )
    return "\n".join(lines)


def format_schedules_status_text(payload: Mapping[str, Any]) -> str:
    nxt = payload.get("next_fire")
    if isinstance(nxt, Mapping):
        nxt_str = f"{nxt.get('id')} at {nxt.get('next_fire_utc')} ({nxt.get('next_fire_local')})"
    else:
        nxt_str = "none"
    lines = [
        f"Config:      {payload.get('config_path')} ({'exists' if payload.get('config_exists') else 'not initialized'})",
        f"State:       {payload.get('state_path')} ({'exists' if payload.get('state_exists') else 'none'})",
        f"Global:      {'enabled' if payload.get('enabled', True) else 'disabled'} (fleet role: {payload.get('fleet_role', 'standalone')})",
        f"Schedules:   {payload.get('enabled_count', 0)} enabled / {payload.get('total_count', 0)} total (due now: {payload.get('due_count', 0)})",
        f"Next fire:   {nxt_str}",
    ]
    return "\n".join(lines)
