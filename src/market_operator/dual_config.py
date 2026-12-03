"""Immutable configuration schema & loader for Market Operator v4.0 Orthogonal Penta-Core Engine.

Supports:
  - v4.0 `architecture="unified"` (default): 5 orthogonal pure-OHLC sleeves sharing 100% unified
    collateral with 100% independent per-sleeve slot budgets:
      1. `kinetic`: 3-Primitive First-Wave Skyline Breakout + Centered Lambda Conviction (Crypto 4H, Cont-RWA 4H, Eq-RWA 2H)
      2. `leader_lag`: Zero-Hardcoded Universe-Cohesive Cross-Asset Shock Propagation (Crypto 4H, RWA 2H)
      3. `elastic_fast`: With-Trend Intraday Panic-Dip Harvest (Crypto 1H, RWA 2H)
      4. `elastic_slow`: With-Trend Multi-Day Pullback Harvest (Crypto 4H, RWA 4H; corr=-0.09 vs Kinetic)
      5. `cascade`: Contiguous 5-Bar Institutional Execution Cascade Drift (Crypto 4H, RWA 4H; runs LAST so zero slot crowding)
  - v2.1 `architecture="partitioned"`: Legacy two-independent-sub-ledger mode (`kinetic` + `elastic`).

Zero imports from legacy strategy modules (`structure`, `level`, `events`, `hypothesis`,
`routing`, `position`, `trigger`, `scenario`, `campaign`, `replay`, `engine`).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path
from typing import Any

DEFAULT_DUAL_CONFIG = Path(__file__).resolve().parents[2] / "config" / "dual_core.json"


@dataclass(frozen=True)
class DualStrategyParams:
    """Core pure-OHLC physics parameters for all 4 orthogonal sleeves."""

    # Pillar 1: Kinetic 3-Primitive Ignition + First-Wave Harvest (or optional Half-BE split)
    win_imp: int = 40
    min_pool_age: int = 6
    lam_threshold: float = 0.25
    phi_threshold: float = 0.25
    kinetic_stop_atr_pad: float = 0.05
    kinetic_rr: float = 3.0
    kinetic_tp1_r: float = 1.0
    kinetic_tp1_frac: float = 1.0
    kinetic_stop_shift_r: float | None = None
    kinetic_max_hold: int = 120

    # Pillars 2 & 4: Orthogonal High-Win-Rate With-Trend Elastic Pullback (Fast 1H/2H & Slow 4H/4H)
    elastic_slow_horizons: tuple[int, ...] = (30, 72)
    elastic_tanh_scale: float = 0.65
    elastic_ema_span: int = 10
    elastic_slow_threshold: float = 0.35
    elastic_dip_atr: float = 1.2
    elastic_stop_atr: float = 2.0
    elastic_tp_r: float = 1.0
    elastic_max_hold: int = 60

    # Pillar 3: Zero-Hardcoded Universe-Cohesive Cross-Asset Shock Propagation
    ll_shock_th: float = 1.35
    ll_lag_max: float = 0.40
    ll_min_cohesion: float = 0.50
    ll_stop_atr: float = 2.0
    ll_tp_r: float = 1.2
    ll_max_hold: int = 20
    ll_corr_win: int = 60
    ll_leader_count: int = 3

    # Pillar 5: Pure-OHLC Contiguous Multi-Bar Institutional Execution Cascade Drift
    cascade_k_bars: int = 5
    cascade_cum_atr_th: float = 3.6
    cascade_stop_atr: float = 2.0
    cascade_tp_r: float = 3.0
    cascade_max_hold: int = 60
    cascade_contiguous_only: bool = True

    # Dimensionless Mean-1.0 Signal-Strength Kelly Conviction Sizing (`kinetic` Lambda in [0.75, 1.25])
    kinetic_conviction_sizing: bool = True

    # Shared Physical Friction Law
    min_stop_cost_mult: float = 8.0


@dataclass(frozen=True)
class SubLedgerConfig:
    """Independent capital allocation / slot bounds for a sub-ledger or unified-collateral sleeve."""

    name: str
    weight: float = 0.50
    risk_frac: float = 0.014
    max_positions: int = 6
    max_per_ac: int = 4
    max_same_dir_per_ac: int = 2
    portfolio_stop_risk_frac: float = 0.22
    directional_stop_risk_frac: float = 0.14
    dynamic_risk_tiers: tuple[tuple[float, float], ...] | None = None
    kind: str = ""  # "kinetic" | "leader_lag" | "elastic_fast" | "elastic_slow" | "elastic"
    tp_r: float | None = None
    max_hold: int | None = None
    enabled: bool = True


@dataclass(frozen=True)
class DualExecutionConfig:
    leverage_cap: float = 20.0
    taker_fee: float = 0.0006
    maker_fee: float = 0.0002
    slippage_per_side: float = 0.0002
    funding_per_8h: float = 0.0001
    position_mode: str = "hedge_mode"
    crypto_granularity: str = "4H"
    elastic_crypto_granularity: str = "1H"
    elastic_slow_crypto_granularity: str = "4H"
    rwa_granularity: str = "2H"
    rwa_continuous_granularity: str = "4H"
    elastic_slow_rwa_granularity: str = "4H"
    max_spread_bps_crypto: float = 15.0
    max_spread_bps_rwa: float = 25.0
    max_basis_bps_rwa: float = 100.0
    max_quote_age_seconds: float = 60.0


@dataclass(frozen=True)
class DualUniverseConfig:
    crypto_min_usdt_volume_24h: float = 1_500_000.0
    rwa_min_usdt_volume_24h: float = 0.0
    rwa_no_volume_filter: bool = True
    max_crypto_symbols: int = 80
    max_rwa_symbols: int = 100
    candle_history_bars: int = 220
    rwa_candle_history_bars: int = 600


@dataclass(frozen=True)
class DualRuntimeConfig:
    credentials_source: str = "config/secrets.env"
    paper_equity0: float = 500.0
    poll_seconds: float = 15.0
    universe_refresh_seconds: float = 3600.0
    reconcile_seconds: float = 120.0
    paper_dir: str = "runtime/dual_paper"
    live_dir: str = "runtime/dual"
    log_dir: str = "logs"
    notify_telegram: bool = True
    chart_on_fill: bool = True
    max_daily_loss_frac: float = 0.08
    stall_seconds: float = 180.0
    self_fence_seconds: float = 900.0
    supervisor_poll_seconds: float = 30.0
    supervisor_ok_seconds: float = 120.0
    supervisor_stale_seconds: float = 300.0
    max_restarts_per_hour: int = 6


@dataclass(frozen=True)
class DualCoreConfig:
    """Top-level configuration for the Orthogonal Multi-Pillar Market Operator (v2.1 & v3.0)."""

    profile: str
    strategy: DualStrategyParams
    kinetic: SubLedgerConfig
    elastic: SubLedgerConfig
    execution: DualExecutionConfig
    universe: DualUniverseConfig
    runtime: DualRuntimeConfig
    architecture: str = "unified"
    sleeves: tuple[SubLedgerConfig, ...] = ()
    unified_portfolio_stop_risk_frac: float = 0.40
    unified_directional_stop_risk_frac: float = 0.24
    unified_tiers_scale: tuple[tuple[float, float], ...] | None = None

    def active_sleeves(self) -> tuple[SubLedgerConfig, ...]:
        """Return ordered active sleeves (unified quad-core or legacy 2-sub-ledger)."""
        if self.architecture == "unified" and self.sleeves:
            return tuple(s for s in self.sleeves if s.enabled and s.risk_frac > 0.0)
        return (self.kinetic, self.elastic)

    def to_dict(self) -> dict[str, Any]:
        doc = asdict(self)
        doc["strategy"]["elastic_slow_horizons"] = list(self.strategy.elastic_slow_horizons)
        for key in ("kinetic", "elastic"):
            tiers = doc[key].get("dynamic_risk_tiers")
            if tiers is not None:
                doc[key]["dynamic_risk_tiers"] = [[float(b), float(f)] for b, f in tiers]
        if doc.get("unified_tiers_scale") is not None:
            doc["unified_tiers_scale"] = [[float(b), float(m)] for b, m in doc["unified_tiers_scale"]]
        doc["sleeves"] = [
            {
                **sl,
                "dynamic_risk_tiers": (
                    [[float(b), float(f)] for b, f in sl["dynamic_risk_tiers"]]
                    if sl.get("dynamic_risk_tiers") is not None
                    else None
                ),
            }
            for sl in doc.get("sleeves", ())
        ]
        return doc


def _parse_sub_ledger(name: str, raw: dict[str, Any], override: dict[str, Any]) -> SubLedgerConfig:
    merged = dict(raw)
    for k in (
        "weight", "risk_frac", "max_positions", "max_per_ac", "max_same_dir_per_ac",
        "portfolio_stop_risk_frac", "directional_stop_risk_frac", "dynamic_risk_tiers",
        "kind", "tp_r", "max_hold", "enabled",
    ):
        if k in override:
            merged[k] = override[k]
    raw_tiers = merged.get("dynamic_risk_tiers")
    tiers: tuple[tuple[float, float], ...] | None = None
    if raw_tiers:
        tiers = tuple((float(pair[0]), float(pair[1])) for pair in raw_tiers)
    return SubLedgerConfig(
        name=name,
        weight=float(merged.get("weight", 0.50)),
        risk_frac=float(merged.get("risk_frac", 0.014)),
        max_positions=int(merged.get("max_positions", 6)),
        max_per_ac=int(merged.get("max_per_ac", 4)),
        max_same_dir_per_ac=int(merged.get("max_same_dir_per_ac", 2)),
        portfolio_stop_risk_frac=float(merged.get("portfolio_stop_risk_frac", 0.22)),
        directional_stop_risk_frac=float(merged.get("directional_stop_risk_frac", 0.14)),
        dynamic_risk_tiers=tiers,
        kind=str(merged.get("kind") or name),
        tp_r=float(merged["tp_r"]) if merged.get("tp_r") is not None else None,
        max_hold=int(merged["max_hold"]) if merged.get("max_hold") is not None else None,
        enabled=bool(merged.get("enabled", True)),
    )


def parse_dual_config(doc: dict[str, Any], profile: str | None = None) -> DualCoreConfig:
    profiles = doc.get("profiles") or {}
    prof_name = str(profile or doc.get("default_profile") or "steady")
    if profiles and prof_name not in profiles:
        raise KeyError(f"Unknown dual-core profile {prof_name!r}; available: {sorted(profiles)}")
    prof_ovr = dict(profiles.get(prof_name, {}))

    s_raw = dict(doc.get("strategy") or {})
    if isinstance(prof_ovr.get("strategy"), dict):
        s_raw.update(prof_ovr["strategy"])
    horizons = tuple(int(x) for x in s_raw.pop("elastic_slow_horizons", (30, 72)))
    s_fields = set(DualStrategyParams.__dataclass_fields__.keys()) - {"elastic_slow_horizons"}
    strat = DualStrategyParams(
        elastic_slow_horizons=horizons,
        **{k: v for k, v in s_raw.items() if k in s_fields},
    )

    sl_raw = doc.get("sub_ledgers") or {}
    sl_prof_ovr = prof_ovr.get("sub_ledgers") if isinstance(prof_ovr.get("sub_ledgers"), dict) else {}
    kin_ovr = {**prof_ovr, **(sl_prof_ovr.get("kinetic") or {})}
    el_ovr = {**prof_ovr, **(sl_prof_ovr.get("elastic") or {})}
    kin_cfg = _parse_sub_ledger("kinetic", sl_raw.get("kinetic") or {}, kin_ovr)
    el_cfg = _parse_sub_ledger("elastic", sl_raw.get("elastic") or {}, el_ovr)
    w_sum = kin_cfg.weight + el_cfg.weight
    if w_sum <= 0.0:
        raise ValueError("Sub-ledger weights must sum to a positive value")
    kin_cfg = replace(kin_cfg, weight=kin_cfg.weight / w_sum)
    el_cfg = replace(el_cfg, weight=el_cfg.weight / w_sum)

    arch = str(prof_ovr.get("architecture") or doc.get("architecture") or "partitioned")
    uni_raw = dict(doc.get("unified") or {})
    if isinstance(prof_ovr.get("unified"), dict):
        uni_raw.update(prof_ovr["unified"])
    raw_uni_tiers = uni_raw.get("tiers_scale")
    uni_tiers: tuple[tuple[float, float], ...] | None = (
        tuple((float(p[0]), float(p[1])) for p in raw_uni_tiers) if raw_uni_tiers else None
    )

    sleeves_base = doc.get("sleeves") or {}
    sleeves_ovr = prof_ovr.get("sleeves") if isinstance(prof_ovr.get("sleeves"), dict) else {}
    sleeve_order = list(doc.get("sleeve_order") or list(sleeves_base.keys()))
    parsed_sleeves: list[SubLedgerConfig] = []
    for sname in sleeve_order:
        if sname not in sleeves_base:
            continue
        s_base = dict(sleeves_base[sname])
        s_ovr = dict(sleeves_ovr.get(sname) or {})
        parsed_sleeves.append(_parse_sub_ledger(sname, s_base, s_ovr))

    ex_raw = dict(doc.get("execution") or {})
    ex_fields = set(DualExecutionConfig.__dataclass_fields__.keys())
    exec_cfg = DualExecutionConfig(**{k: v for k, v in ex_raw.items() if k in ex_fields})

    u_raw = dict(doc.get("universe") or {})
    u_fields = set(DualUniverseConfig.__dataclass_fields__.keys())
    uni_cfg = DualUniverseConfig(**{k: v for k, v in u_raw.items() if k in u_fields})

    r_raw = dict(doc.get("runtime") or {})
    if isinstance(prof_ovr.get("runtime"), dict):
        r_raw.update(prof_ovr["runtime"])
    r_fields = set(DualRuntimeConfig.__dataclass_fields__.keys())
    rt_cfg = DualRuntimeConfig(**{k: v for k, v in r_raw.items() if k in r_fields})

    return DualCoreConfig(
        profile=prof_name,
        strategy=strat,
        kinetic=kin_cfg,
        elastic=el_cfg,
        execution=exec_cfg,
        universe=uni_cfg,
        runtime=rt_cfg,
        architecture=arch,
        sleeves=tuple(parsed_sleeves),
        unified_portfolio_stop_risk_frac=float(uni_raw.get("portfolio_stop_risk_frac", 0.40)),
        unified_directional_stop_risk_frac=float(uni_raw.get("directional_stop_risk_frac", 0.24)),
        unified_tiers_scale=uni_tiers,
    )


def load_dual_config(path: str | Path = DEFAULT_DUAL_CONFIG, profile: str | None = None) -> DualCoreConfig:
    p = Path(path)
    doc = json.loads(p.read_text(encoding="utf-8"))
    return parse_dual_config(doc, profile=profile)
