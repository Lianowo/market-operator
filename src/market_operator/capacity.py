"""Portfolio risk capacity: single source of truth for risk-budget accounting.

Unifies admission-time and fill-time exposure math across ``Broker`` and
``DualCoreRunner``:
- Open position worst-case = ``qty * |ref - stop| + qty * mark * (taker + slippage)``
- Candidate worst-case     = ``qty * |entry - stop| + qty * entry * 2 * (taker + slippage)``

Supports four explicit ``capacity_mode`` contracts:
- ``admission_full_cost`` (default): decision includes costs; fill clamps on stop risk.
- ``full_cost``: both decision and fill include costs.
- ``stop_risk``: both decision and fill measure stop risk only.
- ``cash_net_admission``: cash-principal stop basis + opposite-direction filled hedge offset.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
from types import MappingProxyType
from typing import Any

# Evaluation moments
DECISION = "decision"
FILL = "fill"
MOMENTS = (DECISION, FILL)

# Risk-budget modes
FULL_COST = "full_cost"
STOP_RISK = "stop_risk"
ADMISSION_FULL_COST = "admission_full_cost"
CASH_NET_ADMISSION = "cash_net_admission"
MODES = (FULL_COST, STOP_RISK, ADMISSION_FULL_COST)
VALID_MODES = (*MODES, CASH_NET_ADMISSION)

_DRAWDOWN_THROTTLE_FLOOR = 0.65


def timeframe_of(symbol: str | None) -> str | None:
    """Extract timeframe suffix (``'BTCUSDT@4h'`` -> ``'4h'``), or None if absent."""
    if symbol and "@" in symbol:
        return symbol.rsplit("@", 1)[1]
    return None


def symbol_root(symbol: str | None) -> str | None:
    """Strip timeframe suffix (``'BTCUSDT@4h'`` -> ``'BTCUSDT'``)."""
    if symbol and "@" in symbol:
        return symbol.rsplit("@", 1)[0]
    return symbol


def asset_class_of(
    symbol: str | None,
    contracts: Mapping[str, Any] | None = None,
) -> str:
    """Return contract asset class (``'rwa'`` | ``'crypto'``); defaults to ``'crypto'``."""
    if not symbol or not contracts:
        return "crypto"
    spec = contracts.get(symbol)
    if spec is None:
        root = symbol_root(symbol)
        spec = contracts.get(root) if root else None
    if spec is not None and bool(getattr(spec, "is_rwa", False)):
        return "rwa"
    return "crypto"


def resolve_dynamic_risk_tier(
    hwm: float,
    tiers: Sequence[tuple[float, float]] | Sequence[Sequence[float]] | None,
    default_frac: float,
    *,
    realized_capital: float | None = None,
    drawdown_throttle: bool = False,
) -> float:
    """Resolve active single-trade risk fraction from monotonic HWM tiers and optional drawdown throttle.

    Tiers are ordered ``(upper_equity_bound, risk_frac)`` pairs. When ``hwm``
    exceeds all upper bounds, the last (most conservative) tier applies.
    """
    hwm_val = float(hwm)
    base_frac = float(default_frac)
    if tiers:
        for pair in tiers:
            bound, frac = float(pair[0]), float(pair[1])
            base_frac = frac
            if hwm_val <= bound:
                break
    if drawdown_throttle and realized_capital is not None and hwm_val > 0.0:
        dd_real = max(0.0, 1.0 - max(0.0, float(realized_capital)) / hwm_val)
        base_frac *= max(_DRAWDOWN_THROTTLE_FLOOR, 1.0 - dd_real)
    return base_frac


@dataclass(frozen=True, slots=True)
class Exposure:
    """Worst-case exposure split into stop-loss distance and exit execution cost."""

    stop_loss: float = 0.0
    exit_cost: float = 0.0

    @property
    def total(self) -> float:
        return self.stop_loss + self.exit_cost

    def __add__(self, other: Exposure) -> Exposure:
        return Exposure(self.stop_loss + other.stop_loss, self.exit_cost + other.exit_cost)

    def measure(self, *, include_costs: bool) -> float:
        """Return total worst-case exposure (with costs) or pure stop-loss risk."""
        return self.total if include_costs else self.stop_loss

    def __str__(self) -> str:  # pragma: no cover - diagnostic formatting
        return f"止损 {self.stop_loss:.4f} + 平仓成本 {self.exit_cost:.4f} = {self.total:.4f}"


@dataclass(frozen=True)
class RiskBudget:
    """Immutable set of active risk-capacity pools and accounting mode."""

    portfolio_frac: float | None = None
    directional_cap_frac: float | None = None
    per_timeframe_frac: Mapping[str, float] = field(default_factory=dict)
    symbol_frac: Mapping[str, float] = field(default_factory=dict)
    mode: str = ADMISSION_FULL_COST

    def __post_init__(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"capacity mode 必须是 {VALID_MODES},收到 {self.mode!r}")
        checks: list[tuple[str, float | None]] = [
            ("portfolio_frac", self.portfolio_frac),
            ("directional_cap_frac", self.directional_cap_frac),
            *((f"per_timeframe_frac[{tf}]", frac) for tf, frac in self.per_timeframe_frac.items()),
            *((f"symbol_frac[{sym}]", frac) for sym, frac in self.symbol_frac.items()),
        ]
        for label, frac in checks:
            if frac is not None and not (0.0 < float(frac) <= 1.0):
                raise ValueError(f"{label} 必须在 (0,1],收到 {frac!r}")
        # Freeze internal mapping fields to enforce immutability across layers.
        object.__setattr__(
            self,
            "per_timeframe_frac",
            MappingProxyType({str(k): float(v) for k, v in self.per_timeframe_frac.items()}),
        )
        object.__setattr__(
            self,
            "symbol_frac",
            MappingProxyType({str(k): float(v) for k, v in self.symbol_frac.items()}),
        )

    @property
    def is_active(self) -> bool:
        return (
            self.portfolio_frac is not None
            or self.directional_cap_frac is not None
            or bool(self.per_timeframe_frac)
            or bool(self.symbol_frac)
        )

    def pools(
        self,
        timeframe: str | None,
        *,
        moment: str,
        symbol: str | None = None,
    ) -> tuple[tuple[str, float, str | None], ...]:
        """Return active ``(pool_name, cap_frac, scope)`` tuples for ``moment``."""
        if moment not in MOMENTS:
            raise ValueError(f"moment 必须是 {MOMENTS},收到 {moment!r}")
        tf_frac = self.per_timeframe_frac.get(timeframe) if timeframe else None
        sym_frac = self.symbol_frac.get(symbol) if symbol else None
        active_pools: list[tuple[str, float, str | None]] = []
        if tf_frac is not None:
            active_pools.append(("tf", float(tf_frac), timeframe))
        if self.portfolio_frac is not None:
            active_pools.append(("portfolio", float(self.portfolio_frac), None))
        if sym_frac is not None:
            active_pools.append(("symbol", float(sym_frac), f"sym:{symbol}"))
        return tuple(active_pools)

    def includes_costs(self, moment: str) -> bool:
        """Whether exit/round-trip costs count against the pool budget at ``moment``."""
        if self.mode == STOP_RISK:
            return False
        return not (self.mode in (ADMISSION_FULL_COST, CASH_NET_ADMISSION) and moment == FILL)

    @property
    def cash_principal_basis(self) -> bool:
        """Measure stop risk on cash principal (floating profit does not shrink principal headroom)."""
        return self.mode == CASH_NET_ADMISSION

    @property
    def net_directional_hedge(self) -> bool:
        """Offset same-direction exposure with opposite-direction filled positions."""
        return self.mode == CASH_NET_ADMISSION


def stop_distance(direction: int, price: float, stop: float | None) -> float:
    """Protective stop distance per unit; returns ``inf`` if stop is missing or non-finite."""
    if stop is None or not math.isfinite(stop):
        return math.inf
    return max(0.0, direction * (price - stop))


def position_exposure(
    qty: float,
    direction: int,
    mark: float,
    stop: float | None,
    *,
    taker_fee: float,
    slippage: float,
) -> Exposure:
    """Single-position worst-case exposure under mark-to-market stop distance."""
    distance = stop_distance(direction, mark, stop)
    if not math.isfinite(distance):
        return Exposure(stop_loss=math.inf, exit_cost=0.0)
    return Exposure(stop_loss=qty * distance, exit_cost=qty * mark * (taker_fee + slippage))


def single_position_exposure(
    qty: float,
    direction: int,
    entry: float,
    mark: float,
    stop: float | None,
    *,
    taker_fee: float,
    slippage: float,
    cash_basis: bool = False,
) -> Exposure:
    """Single-position worst-case exposure supporting both mark and cash-principal bases."""
    if not cash_basis:
        return position_exposure(qty, direction, mark, stop, taker_fee=taker_fee, slippage=slippage)
    ref_px = min(entry, mark) if direction > 0 else max(entry, mark)
    distance = stop_distance(direction, ref_px, stop)
    if not math.isfinite(distance):
        return Exposure(stop_loss=math.inf, exit_cost=0.0)
    return Exposure(stop_loss=qty * distance, exit_cost=qty * mark * (taker_fee + slippage))


def _scope_matches(symbol: str, scope: str | None, timeframe: str | None) -> bool:
    if scope:
        if scope.startswith("sym:"):
            return symbol_root(symbol) == scope[4:]
        return symbol.endswith(f"@{scope}")
    if timeframe:
        return symbol.endswith(f"@{timeframe}")
    return True


def outstanding_exposure(
    positions: Mapping[str, Any],
    marks: Mapping[str, float],
    *,
    timeframe: str | None = None,
    scope: str | None = None,
    direction: int | None = None,
    asset_class: str | None = None,
    contracts: Mapping[str, Any] | None = None,
    taker_fee: float = 0.0,
    slippage: float = 0.0,
    cash_basis: bool = False,
) -> Exposure:
    """Sum worst-case exposure across open positions matching the requested scope filters."""
    total = Exposure()
    for symbol, pos in positions.items():
        if direction is not None and getattr(pos, "direction", None) != direction:
            continue
        if asset_class is not None and asset_class_of(symbol, contracts) != asset_class:
            continue
        if not _scope_matches(symbol, scope, timeframe):
            continue
        mark = float(marks.get(symbol, pos.entry))
        entry_px = float(getattr(pos, "entry", mark))
        total = total + single_position_exposure(
            pos.qty,
            pos.direction,
            entry_px,
            mark,
            pos.invalid,
            taker_fee=taker_fee,
            slippage=slippage,
            cash_basis=cash_basis,
        )
    return total


def candidate_exposure(
    qty: float,
    entry: float,
    stop: float | None,
    *,
    taker_fee: float,
    slippage: float,
) -> Exposure:
    """Worst-case exposure for a candidate entry (includes round-trip open + close costs)."""
    distance = stop_distance(1, entry, stop)
    if not math.isfinite(distance):
        return Exposure(stop_loss=math.inf, exit_cost=0.0)
    return Exposure(stop_loss=qty * distance, exit_cost=qty * entry * 2.0 * (taker_fee + slippage))


def delta_exposure(
    qty: float,
    price: float,
    risk_per_unit: float,
    *,
    taker_fee: float,
    slippage: float,
    include_costs: bool,
) -> float:
    """Scalar budget consumed by a candidate entry."""
    if not math.isfinite(risk_per_unit):
        return math.inf
    cost = qty * price * 2.0 * (taker_fee + slippage) if include_costs else 0.0
    return qty * risk_per_unit + cost


def qty_for_budget(
    headroom: float,
    price: float,
    risk_per_unit: float,
    *,
    taker_fee: float,
    slippage: float,
    include_costs: bool,
) -> float:
    """Exact inverse of :func:`delta_exposure`: maximum quantity fitting inside ``headroom``."""
    if headroom <= 0.0 or not math.isfinite(risk_per_unit) or risk_per_unit <= 0.0:
        return 0.0
    if not math.isfinite(headroom):
        return math.inf
    per_unit = risk_per_unit + (price * 2.0 * (taker_fee + slippage) if include_costs else 0.0)
    return headroom / per_unit if per_unit > 0.0 else 0.0


def budget_headroom(
    pools: Sequence[tuple[str, float, str | None]],
    equity: float,
    positions: Mapping[str, Any],
    marks: Mapping[str, float],
    *,
    taker_fee: float,
    slippage: float,
    include_costs: bool,
    reserve_by_tf: Mapping[str, float] | None = None,
    candidate_timeframe: str | None = None,
    cash_basis: bool = False,
) -> tuple[float, str, float]:
    """Return ``(min_headroom, tightest_pool_name, tightest_cap_frac)`` across active pools."""
    if not pools:
        return math.inf, "", 0.0
    best_headroom = math.inf
    best_name = ""
    best_frac = 0.0
    for name, frac, scope in pools:
        used = outstanding_exposure(
            positions,
            marks,
            scope=scope,
            taker_fee=taker_fee,
            slippage=slippage,
            cash_basis=cash_basis,
        ).measure(include_costs=include_costs)
        headroom = frac * equity - used
        if headroom < best_headroom:
            best_headroom, best_name, best_frac = headroom, name, frac
    if reserve_by_tf and candidate_timeframe not in reserve_by_tf:
        reserved = 0.0
        for tf, frac in reserve_by_tf.items():
            used = outstanding_exposure(
                positions,
                marks,
                timeframe=tf,
                taker_fee=taker_fee,
                slippage=slippage,
                cash_basis=cash_basis,
            ).measure(include_costs=include_costs)
            reserved += max(0.0, float(frac) * equity - used)
        if reserved > 0.0 and math.isfinite(best_headroom):
            best_headroom = max(0.0, best_headroom - reserved)
            best_name = f"{best_name}+reserve" if best_name else "reserve"
    return best_headroom, best_name, best_frac


def cap_effective_size_multiplier(
    size_mult: float,
    corr_mult: float = 1.0,
    max_eff_size_mult: float | None = None,
) -> float:
    """Combine size and correlation multipliers with an optional hard ceiling."""
    eff = max(0.0, float(size_mult)) * max(0.0, float(corr_mult))
    if max_eff_size_mult is not None and float(max_eff_size_mult) > 0.0:
        eff = min(eff, float(max_eff_size_mult))
    return eff


__all__ = [
    "ADMISSION_FULL_COST",
    "CASH_NET_ADMISSION",
    "DECISION",
    "FILL",
    "FULL_COST",
    "MODES",
    "MOMENTS",
    "STOP_RISK",
    "VALID_MODES",
    "Exposure",
    "RiskBudget",
    "asset_class_of",
    "budget_headroom",
    "candidate_exposure",
    "cap_effective_size_multiplier",
    "delta_exposure",
    "outstanding_exposure",
    "position_exposure",
    "qty_for_budget",
    "resolve_dynamic_risk_tier",
    "single_position_exposure",
    "stop_distance",
    "symbol_root",
    "timeframe_of",
]
