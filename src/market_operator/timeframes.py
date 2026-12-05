"""Single source of truth for timeframe constants, conversions, and UTC helpers.

Zero external dependencies (stdlib only). Shared across broker, exchange
client, session calendar, replay ledger, live runner, and operational scripts
to eliminate duplicated duration lookup tables.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType

SECONDS_PER_MINUTE: int = 60
SECONDS_PER_HOUR: int = 3_600
SECONDS_PER_DAY: int = 86_400

MS_PER_SECOND: int = 1_000
MS_PER_MINUTE: int = 60_000
MS_15M: int = 15 * MS_PER_MINUTE
MS_30M: int = 30 * MS_PER_MINUTE
MS_PER_HOUR: int = 3_600_000
MS_4H: int = 4 * MS_PER_HOUR
MS_8H: int = 8 * MS_PER_HOUR
MS_12H: int = 12 * MS_PER_HOUR
MS_PER_DAY: int = 24 * MS_PER_HOUR

# Canonical duration maps (read-only)
TF_SECONDS: Mapping[str, int] = MappingProxyType({
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1_800,
    "1h": 3_600,
    "2h": 7_200,
    "4h": 14_400,
    "6h": 21_600,
    "12h": 43_200,
    "1d": 86_400,
    "1w": 604_800,
})

# Bitget REST v2 granularity strings
BITGET_GRANULARITY: Mapping[str, str] = MappingProxyType({
    "1m": "1m",
    "3m": "3m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1H",
    "2h": "2H",
    "4h": "4H",
    "6h": "6H",
    "12h": "12H",
    "1d": "1Dutc",
    "1w": "1Wutc",
})


def normalize_tf_label(tf: str) -> str:
    """Normalise a timeframe string such as ``'1H'`` or ``'1Dutc'`` to canonical lowercase."""
    return str(tf).strip().lower().removesuffix("utc")


def tf_to_seconds(tf: str, *, default: int | None = None) -> int:
    """Convert a timeframe string (e.g. ``'15m'``, ``'4h'``, ``'1Dutc'``) into seconds."""
    key = normalize_tf_label(tf)
    if key in TF_SECONDS:
        return TF_SECONDS[key]
    if key.endswith("m") and key[:-1].isdigit():
        return int(key[:-1]) * SECONDS_PER_MINUTE
    if key.endswith("h") and key[:-1].isdigit():
        return int(key[:-1]) * SECONDS_PER_HOUR
    if key.endswith("d") and key[:-1].isdigit():
        return int(key[:-1]) * SECONDS_PER_DAY
    if default is not None:
        return int(default)
    raise ValueError(f"Unsupported timeframe label: {tf!r}")


def tf_to_ms(tf: str, *, default: int | None = None) -> int:
    """Convert a timeframe string into milliseconds."""
    if default is not None:
        return tf_to_seconds(tf, default=default // MS_PER_SECOND) * MS_PER_SECOND
    return tf_to_seconds(tf) * MS_PER_SECOND


def tf_to_hours(tf: str) -> float:
    """Convert a timeframe string into fractional hours."""
    return tf_to_seconds(tf) / float(SECONDS_PER_HOUR)


def seconds_to_label(sec: int) -> str:
    """Format a bar duration in seconds into a compact timeframe label (e.g. ``'4h'``, ``'1d'``)."""
    val = int(sec)
    if val >= SECONDS_PER_DAY and val % SECONDS_PER_DAY == 0:
        return f"{val // SECONDS_PER_DAY}d"
    if val >= SECONDS_PER_HOUR and val % SECONDS_PER_HOUR == 0:
        return f"{val // SECONDS_PER_HOUR}h"
    if val >= SECONDS_PER_MINUTE and val % SECONDS_PER_MINUTE == 0:
        return f"{val // SECONDS_PER_MINUTE}m"
    return f"{val}s"


def bitget_granularity(tf: str) -> str:
    """Map a canonical timeframe string to Bitget REST v2 granularity parameter."""
    key = normalize_tf_label(tf)
    if key in BITGET_GRANULARITY:
        return BITGET_GRANULARITY[key]
    raise ValueError(f"Unsupported Bitget granularity: {tf!r}")


def utc_now_iso() -> str:
    """Return current UTC time as an ISO-8601 string with ``Z`` suffix."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_ms_from_ts(ts: str | float | None) -> int:
    """Parse an ISO-8601 string or numeric timestamp into UTC milliseconds (0 if invalid)."""
    if ts is None:
        return 0
    if isinstance(ts, (int, float)):
        return max(0, int(ts))
    text = str(ts).strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.timestamp() * MS_PER_SECOND)
    except ValueError:
        return 0


__all__ = [
    "BITGET_GRANULARITY",
    "MS_4H",
    "MS_8H",
    "MS_12H",
    "MS_15M",
    "MS_30M",
    "MS_PER_DAY",
    "MS_PER_HOUR",
    "MS_PER_MINUTE",
    "MS_PER_SECOND",
    "SECONDS_PER_DAY",
    "SECONDS_PER_HOUR",
    "SECONDS_PER_MINUTE",
    "TF_SECONDS",
    "bitget_granularity",
    "normalize_tf_label",
    "seconds_to_label",
    "tf_to_hours",
    "tf_to_ms",
    "tf_to_seconds",
    "utc_ms_from_ts",
    "utc_now_iso",
]
