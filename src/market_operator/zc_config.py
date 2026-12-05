"""Immutable fail-closed configuration schema & loader for Zero-Clock Clean-Map Core.

Defines the verified 3-timeframe (``1D / 4H / 1H``) 5-stream Unified Clean-Map Core
(``breakout_4h``, ``fractal_4h``, ``intraday_1h``, ``spring_4h``, ``spring_1d``),
5 universal physical contract quality gates (zero hardcoded asset blacklists),
per-role Stage-1 partial / net-of-fee Break-Even settings, and automatic capital-tier
compounding governance.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, replace
import json
from pathlib import Path
from typing import Any, TypeVar

from .exceptions import ConfigurationError

DEFAULT_ZC_CONFIG = Path(__file__).resolve().parents[2] / "config" / "zc_core.json"

_T = TypeVar("_T")

_TOP_ALLOWED: frozenset[str] = frozenset({
    "version",
    "description",
    "default_profile",
    "strategy",
    "streams",
    "portfolio",
    "quality",
    "execution",
    "runtime",
    "profiles",
})
_STREAM_NAMES: tuple[str, ...] = (
    "breakout_4h",
    "fractal_4h",
    "intraday_1h",
    "spring_4h",
    "spring_1d",
)
_ALLOWED_TIMEFRAMES: frozenset[str] = frozenset({"1D", "4H", "1H"})
_PROFILE_ALLOWED: frozenset[str] = frozenset({
    "strategy",
    "streams",
    "portfolio",
    "quality",
    "execution",
    "runtime",
})


@dataclass(frozen=True)
class ZCStrategyConfig:
    """Zero-clock 3-layer liquidity map and unified PURE5/HTF5 signal parameters."""

    # Layer-1 Morse external pools & band-merge geometry
    birth_swing_sig: float = 1.8
    min_sym_prom: float = 2.6
    cluster_tol_sig: float = 0.55
    band_merge_sig: float = 0.65
    band_max_width_sig: float = 1.15
    sweep_tol_sig: float = 0.55
    # Structural swing trailing stop
    trail_swing_prom: float = 2.6
    trail_pad_sig: float = 0.25
    # Tier-M Open-Air coiled breakout + POC migration (Plan 1)
    open_air_sig: float = 5.5
    breakout_min_prom: float = 4.0
    breakout_max_coh: float = 0.34
    breakout_poc_mig_sig: float = 0.50
    breakout_stop_cushion_sig: float = 0.70
    # 4:1 Fractal Macro L1 -> Detail HL-BOS (Plan 2B: 1D->4H & 4H->1H)
    fractal_1d_min_prom: float = 3.5
    fractal_1h_min_prom: float = 3.0
    fractal_1h_only_clusters: bool = True
    fractal_stop_cushion_sig: float = 0.70
    fractal_sub_swing_sig: float = 1.6
    # Tier-L Trend-aligned false-breakout Spring/Upthrust (Plan 3: 4H & 1D)
    spring_min_prom: float = 2.8
    spring_stop_cushion_sig: float = 0.65
    spring_4h_require_htf: bool = False
    # Role-matched Stage-1 partial & net-of-fee Break-Even
    stage1_partial_frac: float = 0.50
    spring_stage1_partial_frac: float = 0.35
    be_include_fees: bool = True


@dataclass(frozen=True)
class ZCStreamConfig:
    """Configuration for one enabled zero-clock signal stream."""

    name: str
    enabled: bool = True
    timeframe: str = "4H"
    risk_frac: float = 0.025
    max_positions: int = 3
    stage1_partial_frac: float | None = None
    priority_mult: float = 1.0


def resolve_stream_stage1_frac(stream: ZCStreamConfig, strategy: ZCStrategyConfig) -> float:
    """Resolve effective Stage-1 partial take-profit fraction for ``stream``."""
    if stream.stage1_partial_frac is not None:
        return float(stream.stage1_partial_frac)
    if stream.name.startswith("spring_"):
        return float(strategy.spring_stage1_partial_frac)
    return float(strategy.stage1_partial_frac)


@dataclass(frozen=True)
class ZCPortfolioConfig:
    max_total_positions: int = 10
    max_total_same_dir: int = 4
    max_same_dir_crypto: int = 4
    max_same_dir_rwa: int = 2
    max_gross_lev: float = 12.0
    max_sym_lev: float = 4.0
    default_leverage: int = 10
    risk_multiplier: float = 3.0
    equity_tiers: tuple[tuple[float, float], ...] = ()


def resolve_equity_tier_mult(equity: float, portfolio: ZCPortfolioConfig) -> float:
    """Resolve effective risk multiplier = ``risk_multiplier * tier_mult(equity)``."""
    base = float(portfolio.risk_multiplier)
    if not portfolio.equity_tiers:
        return base
    for ceil_eq, mult in portfolio.equity_tiers:
        if equity < ceil_eq:
            return base * mult
    return base * portfolio.equity_tiers[-1][1]


@dataclass(frozen=True)
class ZCQualityConfig:
    """Five universal physical contract health & execution gates (asset-agnostic)."""

    min_usdt_volume_24h_crypto: float = 5_000_000.0
    min_usdt_volume_24h_rwa: float = 1_000_000.0
    max_spread_bps: float = 15.0
    require_continuous_rwa: bool = True
    max_flat_bar_frac: float = 0.05
    max_single_gap_pct: float = 0.08
    large_gap_threshold_pct: float = 0.015
    max_large_gap_frac: float = 0.01
    max_cost_to_stop_ratio: float = 0.08
    min_history_bars_4h: int = 300
    min_history_bars_1h: int = 300
    min_history_bars_1d: int = 80
    max_crypto_symbols: int = 40
    max_rwa_symbols: int = 20


@dataclass(frozen=True)
class ZCExecutionConfig:
    taker_fee_rate: float = 0.0006
    slip_rate: float = 0.0002
    min_notional_usdt: float = 5.0
    max_quote_age_seconds: float = 120.0
    max_signal_age_seconds: float = 900.0
    max_adverse_gap_r: float = 0.35


@dataclass(frozen=True)
class ZCRuntimeConfig:
    credentials_source: str = "config/secrets.env"
    state_dir: str = "runtime/zc"
    notify_telegram: bool = True
    poll_interval_seconds: float = 30.0
    universe_refresh_seconds: float = 1800.0
    max_daily_loss_frac: float = 0.20
    paper_initial_equity: float = 150.0
    candle_history_bars_4h: int = 600
    candle_history_bars_1h: int = 600
    candle_history_bars_1d: int = 200
    supervisor_poll_seconds: float = 30.0
    supervisor_ok_seconds: float = 180.0
    supervisor_stale_seconds: float = 600.0
    max_restarts_per_hour: int = 6


@dataclass(frozen=True)
class ZCConfig:
    version: str
    description: str
    profile: str
    strategy: ZCStrategyConfig
    streams: Mapping[str, ZCStreamConfig]
    portfolio: ZCPortfolioConfig
    quality: ZCQualityConfig
    execution: ZCExecutionConfig
    runtime: ZCRuntimeConfig

    def enabled_streams(self) -> tuple[ZCStreamConfig, ...]:
        """Return active streams in deterministic execution priority order."""
        return tuple(self.streams[k] for k in _STREAM_NAMES if k in self.streams and self.streams[k].enabled)


def _check_keys(section: str, data: Mapping[str, Any], allowed: Iterable[str]) -> None:
    extra = sorted(set(data.keys()) - set(allowed))
    if extra:
        raise ConfigurationError(f"Unknown keys in zc_core {section}: {extra}")


def _merge_dataclass(base: _T, overrides: Mapping[str, Any] | None, section: str) -> _T:
    if not overrides:
        return base
    valid = {f.name for f in fields(base)}  # type: ignore[arg-type]
    _check_keys(section, overrides, valid)
    return replace(base, **dict(overrides))  # type: ignore[type-var]


def _parse_one_stream(
    name: str,
    raw_row: Any,
    prof_row: Any,
    allowed: frozenset[str],
) -> ZCStreamConfig:
    if not isinstance(raw_row, Mapping):
        raise ConfigurationError(f"streams.{name} must be a mapping")
    _check_keys(f"streams.{name}", raw_row, allowed)
    merged: dict[str, Any] = dict(raw_row)
    if prof_row is not None:
        if not isinstance(prof_row, Mapping):
            raise ConfigurationError(f"profile.streams.{name} must be a mapping")
        _check_keys(f"profile.streams.{name}", prof_row, allowed)
        merged.update(prof_row)
    raw_s1 = merged.get("stage1_partial_frac")
    s1_opt = None if raw_s1 is None else float(raw_s1)
    sc = ZCStreamConfig(
        name=name,
        enabled=bool(merged.get("enabled", False)),
        timeframe=str(merged.get("timeframe", "4H")),
        risk_frac=float(merged.get("risk_frac", 0.025)),
        max_positions=int(merged.get("max_positions", 3)),
        stage1_partial_frac=s1_opt,
        priority_mult=float(merged.get("priority_mult", 1.0)),
    )
    if sc.timeframe not in _ALLOWED_TIMEFRAMES:
        raise ConfigurationError(f"streams.{name}.timeframe must be one of {sorted(_ALLOWED_TIMEFRAMES)}, got {sc.timeframe!r}")
    if sc.risk_frac <= 0.0 or sc.risk_frac > 0.15:
        raise ConfigurationError(f"streams.{name}.risk_frac out of bounds: {sc.risk_frac}")
    if sc.max_positions < 1:
        raise ConfigurationError(f"streams.{name}.max_positions must be >= 1")
    if sc.stage1_partial_frac is not None and not (0.0 <= sc.stage1_partial_frac <= 1.0):
        raise ConfigurationError(f"streams.{name}.stage1_partial_frac out of bounds: {sc.stage1_partial_frac}")
    if sc.priority_mult <= 0.0:
        raise ConfigurationError(f"streams.{name}.priority_mult must be positive")
    return sc


def _parse_streams(
    raw_streams: Mapping[str, Any],
    prof_streams: Mapping[str, Any] | None,
) -> dict[str, ZCStreamConfig]:
    _check_keys("streams", raw_streams, _STREAM_NAMES)
    if prof_streams:
        _check_keys("profile.streams", prof_streams, _STREAM_NAMES)
    allowed = frozenset({"enabled", "timeframe", "risk_frac", "max_positions", "stage1_partial_frac", "priority_mult"})
    return {
        name: _parse_one_stream(name, raw_streams.get(name) or {}, (prof_streams or {}).get(name), allowed)
        for name in _STREAM_NAMES
    }


def _parse_equity_tiers(raw_tiers: Any) -> tuple[tuple[float, float], ...]:
    if not raw_tiers:
        return ()
    if not isinstance(raw_tiers, list):
        raise ConfigurationError("portfolio.equity_tiers must be a list of [equity_ceil, mult] pairs")
    out: list[tuple[float, float]] = []
    prev_ceil = 0.0
    for row in raw_tiers:
        if not isinstance(row, (list, tuple)) or len(row) != 2:
            raise ConfigurationError(f"Invalid equity tier entry: {row!r}")
        ceil_eq, mult = float(row[0]), float(row[1])
        if ceil_eq <= prev_ceil or not (0.0 < mult <= 2.0):
            raise ConfigurationError(f"equity_tiers must be strictly ascending with mult in (0, 2]: {row!r}")
        out.append((ceil_eq, mult))
        prev_ceil = ceil_eq
    return tuple(out)


def _merge_portfolio(base: ZCPortfolioConfig, overrides: Mapping[str, Any] | None, section: str) -> ZCPortfolioConfig:
    if not overrides:
        return base
    clean = dict(overrides)
    if "equity_tiers" in clean:
        clean["equity_tiers"] = _parse_equity_tiers(clean["equity_tiers"])
    return _merge_dataclass(base, clean, section)


def _validate_bounds(cfg: ZCConfig) -> None:
    st = cfg.strategy
    if st.birth_swing_sig <= 0.0 or st.min_sym_prom <= 0.0 or st.band_max_width_sig <= 0.0:
        raise ConfigurationError("strategy swing/prominence/band parameters must be positive")
    if not (0.0 <= st.stage1_partial_frac <= 1.0) or not (0.0 <= st.spring_stage1_partial_frac <= 1.0):
        raise ConfigurationError("stage1_partial_frac and spring_stage1_partial_frac must be in [0, 1]")
    if st.open_air_sig <= 0.0 or st.trail_swing_prom <= 0.0:
        raise ConfigurationError("strategy open_air_sig and trail_swing_prom must be positive")
    pf = cfg.portfolio
    if pf.max_total_positions < 1 or pf.max_total_same_dir < 1 or pf.max_same_dir_crypto < 1 or pf.max_same_dir_rwa < 1:
        raise ConfigurationError("portfolio position caps must be >= 1")
    if pf.max_gross_lev <= 0.0 or pf.max_sym_lev <= 0.0 or pf.default_leverage < 1:
        raise ConfigurationError("portfolio leverage caps must be positive")
    if not (0.1 <= pf.risk_multiplier <= 5.0):
        raise ConfigurationError(f"portfolio.risk_multiplier out of bounds [0.1, 5.0]: {pf.risk_multiplier}")
    q = cfg.quality
    if q.max_spread_bps <= 0.0 or not (0.0 < q.max_cost_to_stop_ratio < 0.5):
        raise ConfigurationError("quality spread/cost bounds invalid")
    if not (0.0 < q.max_single_gap_pct < 1.0) or not (0.0 <= q.max_flat_bar_frac < 1.0):
        raise ConfigurationError("quality gap/flatness bounds invalid")
    if cfg.execution.max_adverse_gap_r < 0.0 or cfg.execution.max_signal_age_seconds < 0.0:
        raise ConfigurationError("execution.max_adverse_gap_r and max_signal_age_seconds must be >= 0")
    if cfg.runtime.supervisor_poll_seconds <= 0.0 or cfg.runtime.max_restarts_per_hour < 1:
        raise ConfigurationError("runtime supervisor bounds invalid")
    if not cfg.enabled_streams():
        raise ConfigurationError("at least one zero-clock stream must be enabled")


def parse_zc_config(raw: Mapping[str, Any], *, profile: str | None = None) -> ZCConfig:
    """Parse and strictly validate a zero-clock config mapping."""
    _check_keys("root", raw, _TOP_ALLOWED)
    profiles = raw.get("profiles") or {}
    if not isinstance(profiles, Mapping):
        raise ConfigurationError("profiles must be a mapping")
    prof_name = str(profile or raw.get("default_profile") or "snowball")
    if prof_name not in profiles:
        raise ConfigurationError(f"Unknown zc_core profile {prof_name!r}; available={sorted(profiles)}")
    p_doc = profiles[prof_name] or {}
    if not isinstance(p_doc, Mapping):
        raise ConfigurationError(f"profiles.{prof_name} must be a mapping")
    _check_keys(f"profiles.{prof_name}", p_doc, _PROFILE_ALLOWED)

    strat = _merge_dataclass(ZCStrategyConfig(), raw.get("strategy"), "strategy")
    strat = _merge_dataclass(strat, p_doc.get("strategy"), f"profiles.{prof_name}.strategy")

    port = _merge_portfolio(ZCPortfolioConfig(), raw.get("portfolio"), "portfolio")
    port = _merge_portfolio(port, p_doc.get("portfolio"), f"profiles.{prof_name}.portfolio")

    qual = _merge_dataclass(ZCQualityConfig(), raw.get("quality"), "quality")
    qual = _merge_dataclass(qual, p_doc.get("quality"), f"profiles.{prof_name}.quality")

    exe = _merge_dataclass(ZCExecutionConfig(), raw.get("execution"), "execution")
    exe = _merge_dataclass(exe, p_doc.get("execution"), f"profiles.{prof_name}.execution")

    run = _merge_dataclass(ZCRuntimeConfig(), raw.get("runtime"), "runtime")
    run = _merge_dataclass(run, p_doc.get("runtime"), f"profiles.{prof_name}.runtime")

    streams = _parse_streams(raw.get("streams") or {}, p_doc.get("streams"))

    cfg = ZCConfig(
        version=str(raw.get("version") or "market-operator-v8.0-clean-liquidity-pure5"),
        description=str(raw.get("description") or ""),
        profile=prof_name,
        strategy=strat,
        streams=streams,
        portfolio=port,
        quality=qual,
        execution=exe,
        runtime=run,
    )
    _validate_bounds(cfg)
    return cfg


def load_zc_config(path: str | Path = DEFAULT_ZC_CONFIG, *, profile: str | None = None) -> ZCConfig:
    """Load and validate ``config/zc_core.json`` from disk."""
    cfg_path = Path(path)
    if not cfg_path.exists():
        raise ConfigurationError(f"Zero-clock config not found: {cfg_path}")
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ConfigurationError(f"Zero-clock config root must be a JSON object: {cfg_path}")
    return parse_zc_config(raw, profile=profile)
