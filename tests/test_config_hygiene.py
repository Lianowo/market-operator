"""Configuration Schema, Hygiene & Consistency Gates for `config/*.json`."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from market_operator import sessions
from market_operator.exceptions import ConfigurationError
from market_operator.zc_config import (
    DEFAULT_ZC_CONFIG,
    load_zc_config,
    parse_zc_config,
    resolve_stream_stage1_frac,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ZC_CONFIG_PATH = REPO_ROOT / "config" / "zc_core.json"
SESSIONS_CONFIG_PATH = REPO_ROOT / "config" / "sessions.json"

EXPECTED_ZC_PROFILES = frozenset({
    "snowball",
    "htf_snowball",
    "runner_snowball",
    "conservative",
    "balanced",
    "growth",
})
EXPECTED_STREAMS = ("breakout_4h", "fractal_4h", "intraday_1h", "spring_4h", "spring_1d")


def _load_raw_zc() -> dict[str, Any]:
    return json.loads(ZC_CONFIG_PATH.read_text(encoding="utf-8"))


def test_zc_core_profiles_and_streams_are_consistent() -> None:
    raw = _load_raw_zc()
    profiles = raw["profiles"]
    assert set(profiles.keys()) == EXPECTED_ZC_PROFILES
    assert raw["default_profile"] == "snowball"
    assert not (REPO_ROOT / "config" / "dual_core.json").exists()

    for prof in EXPECTED_ZC_PROFILES:
        cfg = load_zc_config(DEFAULT_ZC_CONFIG, profile=prof)
        streams = cfg.enabled_streams()
        assert tuple(s.name for s in streams) == EXPECTED_STREAMS
        assert {s.timeframe for s in streams} == {"1D", "4H", "1H"}
        for sc in streams:
            s1 = resolve_stream_stage1_frac(sc, cfg.strategy)
            assert 0.0 <= s1 <= 1.0


def test_zc_core_config_has_no_dead_or_redundant_default_keys() -> None:
    raw = _load_raw_zc()
    # Default profile `snowball` inherits base defaults without copy-paste duplication
    assert raw["profiles"]["snowball"] == {}
    # Retired Flip-Zone and 15m keys must not creep back
    assert "flip_min_prom" not in raw["strategy"]
    for key in ("min_history_bars_15m", "max_15m_symbols"):
        assert key not in raw["quality"]
    assert "candle_history_bars_15m" not in raw["runtime"]


@pytest.mark.parametrize(
    ("mutator", "section_hint"),
    [
        (lambda d: d.__setitem__("typo_root", 1), "root"),
        (lambda d: d["strategy"].__setitem__("flip_min_prom", 3.0), "strategy"),
        (lambda d: d["execution"].__setitem__("typo_exec", 1), "execution"),
        (lambda d: d["quality"].__setitem__("typo_qual", 1), "quality"),
        (lambda d: d["portfolio"].__setitem__("typo_pf", 1), "portfolio"),
        (lambda d: d["runtime"].__setitem__("typo_rt", 1), "runtime"),
        (lambda d: d["streams"]["breakout_4h"].__setitem__("typo_stream", 1), "streams.breakout_4h"),
        (lambda d: d["profiles"]["growth"].__setitem__("typo_prof", 1), "profiles.growth"),
        (lambda d: d["profiles"]["growth"].__setitem__("streams", {"ghost": {"enabled": True}}), "profile.streams"),
    ],
)
def test_parse_zc_config_is_fail_closed_on_unknown_keys(mutator: Any, section_hint: str) -> None:
    raw = copy.deepcopy(_load_raw_zc())
    mutator(raw)
    with pytest.raises(ConfigurationError, match=section_hint):
        parse_zc_config(raw, profile="growth")


def test_sessions_config_is_valid_and_referentially_consistent() -> None:
    cfg = sessions.load_config(SESSIONS_CONFIG_PATH)

    cals = cfg["calendars"]
    assert cfg["rwa_default_calendar"] in cals
    for entry in cfg.get("patterns", ()):
        assert entry["calendar"] in cals, f"Unknown pattern calendar {entry['calendar']!r}"
    with pytest.raises(TypeError):
        cfg["version"] = 999  # type: ignore[index]
