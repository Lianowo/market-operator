"""Rule-derived trading-session calendars for non-crypto (RWA) perpetuals.

Design invariants:
- Zero hardcoded calendar dates and zero hardcoded ticker symbols in source or
  ``config/sessions.json``. Holidays and half-days are derived algorithmically
  from exchange rules (nth weekday, Meeus/Jones/Butcher Easter, observed shifts).
- Four-tier symbol-to-calendar resolution:
  1. Operational overrides (``data/calendars/overrides.json``)
  2. Structural naming-family regexes (``config/sessions.json`` patterns)
  3. Price-verified learned assignments (``data/calendars/assignments.json``)
  4. Safe ``weekday_only`` fallback
- Cached configuration/override/assignment documents are frozen recursively
  into read-only ``MappingProxyType`` / ``tuple`` views so callers cannot
  accidentally mutate module-level caches.
- Acts strictly as an entry gate for ``is_rwa=True`` contracts; native crypto
  remains 24x7 and existing exchange-native stop/TP orders are unaffected.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from datetime import time as _time
from functools import lru_cache
import json
from pathlib import Path
import re
import statistics
import time as _time_mod
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

from .timeframes import (
    MS_PER_HOUR,
    MS_PER_SECOND,
    SECONDS_PER_DAY,
    SECONDS_PER_HOUR,
    SECONDS_PER_MINUTE,
)

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "sessions.json"
OVERRIDES_PATH = ROOT / "data" / "calendars" / "overrides.json"
ASSIGNMENTS_PATH = ROOT / "data" / "calendars" / "assignments.json"

CLOSED = "RWA_MARKET_CLOSED"
INACTIVE = "RWA_INACTIVE_SESSION"
LEGACY = "legacy_weekend"
DEFAULT_RWA = "weekday_only"
US_EQUITY_RULES = "us_equity"

DAY_S = SECONDS_PER_DAY
_DEFAULT_EARLY_CLOSE = "13:00"
_DEFAULT_QUIET_MIN_SAMPLES = 5
_DEFAULT_QUIET_FLOOR_FRAC = 0.35
_WEEKEND_START_WEEKDAY = 5
_LEGACY_FRI_CLOSE_HOUR_UTC = 21
_LEGACY_SUN_OPEN_HOUR_UTC = 22
_EPOCH_WEEKDAY_OFFSET = 3  # 1970-01-01 was Thursday (weekday == 3)
_HOURS_PER_DAY = 24
_MIN_BAR_FIELDS = 6

_CONFIG_CACHE: tuple[Any, Mapping[str, Any] | None] = (None, None)
_OVER_CACHE: tuple[Any, Mapping[str, Any] | None] = (None, None)
_ASSIGN_CACHE: tuple[Any, Mapping[str, str] | None] = (None, None)

_LEGACY_FALLBACK: Mapping[str, Any] = MappingProxyType({
    "calendars": MappingProxyType({LEGACY: MappingProxyType({"legacy_weekend": True})}),
    "rwa_default_calendar": LEGACY,
    "patterns": (),
})


def _freeze_value(obj: Any) -> Any:
    """Recursively freeze parsed JSON structures into read-only mappings/tuples."""
    if isinstance(obj, Mapping):
        return MappingProxyType({str(k): _freeze_value(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return tuple(_freeze_value(v) for v in obj)
    return obj


@lru_cache(maxsize=64)
def _compile_pattern(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern)


@lru_cache(maxsize=64)
def _hms(text: str) -> int:
    """Parse ``'HH:MM'`` into seconds from midnight (``'24:00'`` -> ``DAY_S``)."""
    parts = str(text).split(":")
    if len(parts) != 2:
        raise ValueError(f"时间必须为 HH:MM,收到 {text!r}")
    total = int(parts[0]) * SECONDS_PER_HOUR + int(parts[1]) * SECONDS_PER_MINUTE
    if not 0 <= total <= DAY_S:
        raise ValueError(f"时间越界: {text!r}")
    return total


# ---------------------------------------------------------------------------
# Algorithmic Exchange Holiday Derivation (Zero Hardcoded Dates)
# ---------------------------------------------------------------------------


def _observed(d: date, *, saturday_skips: bool = False) -> date | None:
    """Observed holiday shift: Saturday -> Friday (or skipped), Sunday -> Monday."""
    if d.weekday() == _WEEKEND_START_WEEKDAY:
        return None if saturday_skips else d - timedelta(days=1)
    if d.weekday() == _WEEKEND_START_WEEKDAY + 1:
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return the ``n``-th ``weekday`` (0=Monday) of ``(year, month)``."""
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Return the last ``weekday`` (0=Monday) of ``(year, month)``."""
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (Meeus/Jones/Butcher); Good Friday = Easter - 2 days."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    lam = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * lam) // 451
    month = (h + lam - 7 * m + 114) // 31
    day = ((h + lam - 7 * m + 114) % 31) + 1
    return date(year, month, day)


@lru_cache(maxsize=8)
def us_equity_dates(year: int) -> tuple[frozenset[date], frozenset[date]]:
    """Derive NYSE/Nasdaq ``(full_closed_dates, early_close_dates)`` for ``year``."""
    closed: set[date] = set()
    for d in (
        _observed(date(year, 1, 1), saturday_skips=True),
        _nth_weekday(year, 1, 0, 3),
        _nth_weekday(year, 2, 0, 3),
        _easter(year) - timedelta(days=2),
        _last_weekday(year, 5, 0),
        _observed(date(year, 6, 19)),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),
        _nth_weekday(year, 11, 3, 4),
        _observed(date(year, 12, 25)),
    ):
        if d is not None and d.year == year:
            closed.add(d)
    early: set[date] = {_nth_weekday(year, 11, 3, 4) + timedelta(days=1)}
    if date(year, 12, 24).weekday() <= 3:
        early.add(date(year, 12, 24))
    if date(year, 7, 4).weekday() <= 4:
        early.add(date(year, 7, 3))
    return frozenset(closed), frozenset(early)


@lru_cache(maxsize=64)
def _rule_dates(rules: str, year: int) -> tuple[frozenset[date], frozenset[date]]:
    if rules == US_EQUITY_RULES:
        return us_equity_dates(year)
    return frozenset(), frozenset()


# ---------------------------------------------------------------------------
# Frozen mtime-Cached Runtime Data & Configuration Loaders
# ---------------------------------------------------------------------------


def _require_mapping(obj: Any, message: str) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        raise ValueError(message)  # noqa: TRY004 - JSON schema validation contract raises ValueError
    return obj


def _load_assignments(path: str | Path | None = None) -> Mapping[str, str]:
    """Load learned symbol-to-calendar map (mtime-cached, frozen)."""
    global _ASSIGN_CACHE
    p = Path(path) if path is not None else ASSIGNMENTS_PATH
    if not p.exists():
        return MappingProxyType({})
    stat = p.stat()
    key = (str(p), stat.st_mtime_ns, stat.st_size)
    if _ASSIGN_CACHE[0] == key and _ASSIGN_CACHE[1] is not None:
        return _ASSIGN_CACHE[1]
    data = json.loads(p.read_text(encoding="utf-8"))
    raw_items = data.get("assignments") if isinstance(data, Mapping) else None
    items = _require_mapping(raw_items, "assignments.json: assignments 必须是 {symbol: calendar}")
    frozen: Mapping[str, str] = MappingProxyType({str(k): str(v) for k, v in items.items()})
    _ASSIGN_CACHE = (key, frozen)
    return frozen


def load_overrides(path: str | Path | None = None) -> Mapping[str, Any]:
    """Load operational calendar overrides (mtime-cached, frozen)."""
    global _OVER_CACHE
    p = Path(path) if path is not None else OVERRIDES_PATH
    if not p.exists():
        return MappingProxyType({})
    stat = p.stat()
    key = (str(p), stat.st_mtime_ns, stat.st_size)
    if _OVER_CACHE[0] == key and _OVER_CACHE[1] is not None:
        return _OVER_CACHE[1]
    data = _require_mapping(json.loads(p.read_text(encoding="utf-8")), "overrides.json: 顶层必须是对象")
    _require_mapping(data.get("assignments") or {}, "overrides.json: assignments 必须是 {symbol: calendar}")
    for days in (data.get("closed") or {}).values():
        for day in days:
            date.fromisoformat(str(day))
    for cal_name, raw_table in (data.get("early_closes") or {}).items():
        table = _require_mapping(raw_table, f"overrides.json: early_closes[{cal_name}] 必须是 {{date: HH:MM}}")
        for day, hhmm in table.items():
            date.fromisoformat(str(day))
            _hms(str(hhmm))
    frozen: Mapping[str, Any] = _freeze_value(data)
    _OVER_CACHE = (key, frozen)
    return frozen


def _validate_calendar_entry(name: str, raw_cal: Any) -> None:
    cal = _require_mapping(raw_cal, f"sessions.json: 日历 {name!r} 不是对象")
    forms = (
        bool(cal.get("always_open")),
        bool(cal.get("legacy_weekend")),
        bool(cal.get("weekday_only")),
        cal.get("daily_session") is not None,
        cal.get("windows") is not None,
    )
    if sum(forms) != 1:
        raise ValueError(
            f"sessions.json: 日历 {name!r} 必须且只能选择一种时段形式"
            "(always_open / legacy_weekend / weekday_only / daily_session / windows)"
        )
    if cal.get("always_open") or cal.get("legacy_weekend"):
        return
    tz = str(cal.get("tz") or "")
    if not tz:
        raise ValueError(f"sessions.json: 日历 {name!r} 缺少 tz")
    try:
        ZoneInfo(tz)
    except Exception as exc:
        raise ValueError(f"sessions.json: 日历 {name!r} 的 tz={tz!r} 不可用: {exc}") from exc
    rules = str(cal.get("holiday_rules") or "none")
    if rules not in ("none", US_EQUITY_RULES):
        raise ValueError(f"sessions.json: 日历 {name!r} holiday_rules={rules!r} 不受支持")
    ds = cal.get("daily_session")
    if ds is not None:
        if not ds.get("start_weekdays"):
            raise ValueError(f"sessions.json: 日历 {name!r} daily_session 缺少 start_weekdays")
        _hms(str(ds["open"]))
        _hms(str(ds["close"]))
    for w in cal.get("windows") or ():
        if not w.get("weekdays"):
            raise ValueError(f"sessions.json: 日历 {name!r} window 缺少 weekdays")
        _hms(str(w["open"]))
        _hms(str(w["close"]))
    _hms(str(cal.get("early_close_time") or _DEFAULT_EARLY_CLOSE))


def _validate(cfg: Mapping[str, Any]) -> Mapping[str, Any]:
    cals = cfg.get("calendars")
    if not isinstance(cals, Mapping) or not cals:
        raise ValueError("sessions.json: calendars 缺失或为空")
    for name, cal in cals.items():
        _validate_calendar_entry(str(name), cal)
    default = cfg.get("rwa_default_calendar")
    if default is not None and default not in cals:
        raise ValueError(f"sessions.json: rwa_default_calendar={default!r} 未在 calendars 中定义")
    for rule in cfg.get("patterns") or ():
        cal_name = rule.get("calendar")
        if cal_name not in cals:
            raise ValueError(f"sessions.json: pattern 指向未定义日历 {cal_name!r}")
        _compile_pattern(str(rule.get("pattern") or ""))
    return cfg


def load_config(path: str | Path | None = None) -> Mapping[str, Any]:
    """Load and validate structural calendar config (mtime-cached, frozen)."""
    global _CONFIG_CACHE
    p = Path(path) if path is not None else CONFIG_PATH
    if not p.exists():
        return _LEGACY_FALLBACK
    stat = p.stat()
    key = (str(p), stat.st_mtime_ns, stat.st_size)
    if _CONFIG_CACHE[0] == key and _CONFIG_CACHE[1] is not None:
        return _CONFIG_CACHE[1]
    raw = _validate(json.loads(p.read_text(encoding="utf-8")))
    frozen: Mapping[str, Any] = _freeze_value(raw)
    _CONFIG_CACHE = (key, frozen)
    return frozen


# ---------------------------------------------------------------------------
# Calendar Resolution & Session Membership
# ---------------------------------------------------------------------------


def root_symbol(symbol: str | None) -> str | None:
    """Strip timeframe suffix (``'SYM@4h'`` -> ``'SYM'``)."""
    if not symbol:
        return None
    return str(symbol).split("@", 1)[0]


def resolve_calendar(
    symbol: str | None,
    cfg: Mapping[str, Any],
    overrides: Mapping[str, Any],
    assignments: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Resolve ``(calendar_name, source)`` where source in ``override | pattern | learned | default``."""
    cals = cfg.get("calendars") or {}
    root = root_symbol(symbol)
    if root:
        named = (overrides.get("assignments") or {}).get(root)
        if named in cals:
            return str(named), "override"
        for rule in cfg.get("patterns") or ():
            pattern, cal = rule.get("pattern"), rule.get("calendar")
            if pattern and cal in cals and _compile_pattern(str(pattern)).fullmatch(root):
                return str(cal), "pattern"
        learned = (
            (assignments if assignments is not None else _load_assignments())
            if bool(cfg.get("learned_assignments"))
            else {}
        )
        if learned.get(root) in cals:
            return str(learned[root]), "learned"
    fallback = cfg.get("rwa_default_calendar") or DEFAULT_RWA
    return (str(fallback), "default") if fallback in cals else (LEGACY, "default")


def calendar_for(
    symbol: str | None,
    cfg: Mapping[str, Any] | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
    assignments: Mapping[str, str] | None = None,
) -> str:
    c = cfg or load_config()
    ov = overrides if overrides is not None else load_overrides()
    return resolve_calendar(symbol, c, ov, assignments)[0]


def _calendar_dates(
    cal_name: str,
    cal: Mapping[str, Any],
    year: int,
    overrides: Mapping[str, Any],
) -> tuple[set[date], dict[str, str]]:
    """Combine rule-derived holidays/early closes with operational overrides for ``year``."""
    closed_base, early_base = _rule_dates(str(cal.get("holiday_rules") or "none"), year)
    early_time = str(cal.get("early_close_time") or _DEFAULT_EARLY_CLOSE)
    closed = set(closed_base)
    early_map = {d.isoformat(): early_time for d in early_base if d.year == year}
    for day in (overrides.get("closed") or {}).get(cal_name) or ():
        closed.add(date.fromisoformat(str(day)))
    for day, hhmm in ((overrides.get("early_closes") or {}).get(cal_name) or {}).items():
        early_map[str(day)] = str(hhmm)
    return closed, early_map


def _legacy_closed(dt_utc: datetime) -> bool:
    wd = dt_utc.weekday()
    return (
        wd == _WEEKEND_START_WEEKDAY
        or (wd == _WEEKEND_START_WEEKDAY - 1 and dt_utc.hour >= _LEGACY_FRI_CLOSE_HOUR_UTC)
        or (wd == _WEEKEND_START_WEEKDAY + 1 and dt_utc.hour < _LEGACY_SUN_OPEN_HOUR_UTC)
    )


def _in_intraday(
    cal: Mapping[str, Any],
    local: datetime,
    closed: set[date],
    early: Mapping[str, str],
) -> bool:
    day = local.date()
    if day in closed:
        return False
    day_iso = day.isoformat()
    early_close_s = _hms(early[day_iso]) if day_iso in early else None
    sec = local.hour * SECONDS_PER_HOUR + local.minute * SECONDS_PER_MINUTE + local.second
    week = local.isoweekday()
    for w in cal.get("windows") or ():
        if week not in {int(x) for x in w["weekdays"]}:
            continue
        open_s = _hms(str(w["open"]))
        close_s = _hms(str(w["close"]))
        if early_close_s is not None:
            close_s = min(close_s, early_close_s)
        if open_s <= sec < close_s:
            return True
    return False


def _in_daily(
    cal: Mapping[str, Any],
    local: datetime,
    closed: set[date],
    early: Mapping[str, str],
) -> bool:
    """Overnight continuous futures/FX session check."""
    ds = cal["daily_session"]
    starts = {int(x) for x in ds["start_weekdays"]}
    open_s = _hms(str(ds["open"]))
    naive = local.replace(tzinfo=None)
    for back in (0, 1):
        start_day = local.date() - timedelta(days=back)
        if start_day.isoweekday() not in starts or start_day in closed:
            continue
        end_day = start_day + timedelta(days=1)
        if end_day in closed:
            continue
        close_s = _hms(str(early.get(end_day.isoformat(), ds["close"])))
        start_dt = datetime.combine(start_day, _time(open_s // SECONDS_PER_HOUR, (open_s % SECONDS_PER_HOUR) // 60))
        end_dt = (
            datetime.combine(end_day + timedelta(days=1), _time(0, 0))
            if close_s >= DAY_S
            else datetime.combine(end_day, _time(close_s // SECONDS_PER_HOUR, (close_s % SECONDS_PER_HOUR) // 60))
        )
        if start_dt <= naive < end_dt:
            return True
    return False


def in_session(
    calendar: str,
    ts_ms: int,
    cfg: Mapping[str, Any] | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> bool:
    """Return True if ``ts_ms`` falls inside an open trading window for ``calendar``."""
    c = cfg or load_config()
    ov = overrides if overrides is not None else load_overrides()
    cals = c.get("calendars") or {}
    cal = cals.get(calendar)
    known = cal is not None
    if cal is None:
        cal = cals.get(LEGACY) or {"legacy_weekend": True}
    if cal.get("always_open"):
        return True
    if cal.get("legacy_weekend"):
        dt_utc = datetime.fromtimestamp(int(ts_ms) / float(MS_PER_SECOND), tz=UTC)
        return not _legacy_closed(dt_utc)

    local = datetime.fromtimestamp(int(ts_ms) / float(MS_PER_SECOND), ZoneInfo(str(cal["tz"])))
    cal_key = calendar if known else LEGACY
    closed, early = _calendar_dates(cal_key, cal, local.year, ov)
    if cal.get("daily_session") is not None:
        if local.month == 12 and local.day == 31:
            c_adj, e_adj = _calendar_dates(cal_key, cal, local.year + 1, ov)
            closed |= c_adj
            early = {**early, **e_adj}
        elif local.month == 1 and local.day == 1:
            c_adj, e_adj = _calendar_dates(cal_key, cal, local.year - 1, ov)
            closed |= c_adj
            early = {**e_adj, **early}
        return _in_daily(cal, local, closed, early)
    if cal.get("weekday_only"):
        return local.isoweekday() <= _WEEKEND_START_WEEKDAY and local.date() not in closed
    return _in_intraday(cal, local, closed, early)


# ---------------------------------------------------------------------------
# Quiet-Window Activity Collapse Gate & Entry Guard
# ---------------------------------------------------------------------------


def _activity(bar: Sequence[float], metric: str) -> float:
    rng = max(0.0, float(bar[2]) - float(bar[3]))
    if metric == "volume":
        return max(0.0, float(bar[5]))
    return rng if rng > 0.0 else max(0.0, float(bar[5]))


def _bucket(ts_ms: int) -> tuple[int, int]:
    """Return ``(is_weekend, utc_hour)`` in O(1) integer arithmetic."""
    total_hours = int(ts_ms) // MS_PER_HOUR
    hour = total_hours % _HOURS_PER_DAY
    weekday = (total_hours // _HOURS_PER_DAY + _EPOCH_WEEKDAY_OFFSET) % 7
    return (1 if weekday >= _WEEKEND_START_WEEKDAY else 0, hour)


def _quiet_block(
    bar: Sequence[float],
    history: Sequence[Sequence[float]] | None,
    cfg: Mapping[str, Any],
) -> str | None:
    qw = cfg.get("quiet_window") or {}
    if not bool(qw.get("enabled", True)) or not history or len(bar) < _MIN_BAR_FIELDS:
        return None
    metric = str(qw.get("metric") or "range")
    cur_ts, cur = int(bar[0]), _activity(bar, metric)
    key = _bucket(cur_ts)
    samples = [
        _activity(b, metric)
        for b in history
        if len(b) >= _MIN_BAR_FIELDS and int(b[0]) < cur_ts and _bucket(int(b[0])) == key
    ]
    if len(samples) < int(qw.get("min_samples") or _DEFAULT_QUIET_MIN_SAMPLES):
        return None
    med = statistics.median(samples)
    if med <= 0.0:
        return None
    floor_frac = float(qw.get("floor_frac") or _DEFAULT_QUIET_FLOOR_FRAC)
    return INACTIVE if cur < floor_frac * med else None


def block_reason(
    is_rwa: bool,
    symbol: str | None,
    ts_ms: int,
    bar: Sequence[float] | None = None,
    *,
    history: Sequence[Sequence[float]] | None = None,
    cfg: Mapping[str, Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
    assignments: Mapping[str, str] | None = None,
) -> str | None:
    """Entry gate returning ``RWA_MARKET_CLOSED`` | ``RWA_INACTIVE_SESSION`` | ``None``."""
    if not is_rwa:
        return None
    c = cfg or load_config()
    ov = overrides if overrides is not None else load_overrides()
    if str(ov.get("mode") or "").lower() == "24x7":
        return None
    if bar is not None and len(bar) >= _MIN_BAR_FIELDS and (float(bar[5]) <= 0.0 or float(bar[2]) <= float(bar[3])):
        return INACTIVE
    cal, source = resolve_calendar(symbol, c, ov, assignments)
    if (
        (bool(ov.get("require_verified_rwa")) or bool(c.get("require_verified_rwa")))
        and cal == DEFAULT_RWA
        and source != "override"
    ):
        return CLOSED
    if not in_session(cal, int(ts_ms), c, overrides=ov):
        return CLOSED
    if bar is not None:
        return _quiet_block(bar, history, c)
    return None


def describe(
    symbol: str | None,
    ts_ms: int | None = None,
    *,
    is_rwa: bool | None = None,
    cfg: Mapping[str, Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
    assignments: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Diagnostic summary of a symbol's resolved calendar, source, and live session status."""
    ts = int(ts_ms if ts_ms is not None else _time_mod.time() * MS_PER_SECOND)
    if is_rwa is False:
        return {
            "symbol": root_symbol(symbol),
            "calendar": "crypto",
            "source": "crypto",
            "in_session": True,
            "ts": ts,
        }
    c = cfg or load_config()
    ov = overrides if overrides is not None else load_overrides()
    if str(ov.get("mode") or "").lower() == "24x7":
        return {
            "symbol": root_symbol(symbol),
            "calendar": "crypto",
            "source": "override-24x7",
            "in_session": True,
            "ts": ts,
        }
    cal, source = resolve_calendar(symbol, c, ov, assignments)
    return {
        "symbol": root_symbol(symbol),
        "calendar": cal,
        "source": source,
        "in_session": in_session(cal, ts, c, overrides=ov),
        "ts": ts,
    }


def cohesion_group(
    symbol: str,
    *,
    is_rwa: bool,
    cfg: Mapping[str, Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> str:
    """Return homogeneous cross-asset factor group (``crypto`` or ``rwa:<calendar>``)."""
    if not is_rwa:
        return "crypto"
    c = cfg or load_config()
    ov = overrides if overrides is not None else load_overrides()
    cal_name, _src = resolve_calendar(symbol, c, ov)
    return f"rwa:{cal_name}"


def is_discrete_session_rwa(
    symbol: str,
    *,
    cfg: Mapping[str, Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> bool:
    """True when an RWA market trades only in discrete spot windows (overnight closure gaps)."""
    c = cfg or load_config()
    ov = overrides if overrides is not None else load_overrides()
    cal_name, _src = resolve_calendar(symbol, c, ov)
    cal = (c.get("calendars") or {}).get(cal_name) or {}
    return bool(cal.get("windows"))


def macro_factor(
    symbol: str,
    *,
    is_rwa: bool,
    cfg: Mapping[str, Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> str:
    """Return calendar-driven economic risk factor: ``crypto``, ``rwa_equity``, or ``rwa_macro``."""
    if not is_rwa:
        return "crypto"
    if is_discrete_session_rwa(symbol, cfg=cfg, overrides=overrides):
        return "rwa_equity"
    return "rwa_macro"


__all__ = [
    "ASSIGNMENTS_PATH",
    "CLOSED",
    "CONFIG_PATH",
    "DAY_S",
    "DEFAULT_RWA",
    "INACTIVE",
    "LEGACY",
    "OVERRIDES_PATH",
    "ROOT",
    "US_EQUITY_RULES",
    "block_reason",
    "calendar_for",
    "cohesion_group",
    "describe",
    "in_session",
    "is_discrete_session_rwa",
    "load_config",
    "load_overrides",
    "macro_factor",
    "resolve_calendar",
    "root_symbol",
    "us_equity_dates",
]
