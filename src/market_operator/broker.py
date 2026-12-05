"""Simulated multi-symbol perpetual broker: fills, fees, funding, margin, and liquidation.

Causal time contract (strictly enforced by assertions):
- Decisions occur on bar close (``decision_ts`` = decision bar open timestamp).
- Market fills execute on the next bar open (``fill_ts > decision_ts``).
- Resting limit orders execute only on strict price cross (``high > L`` / ``low < L``)
  after ``armed_at_ts``, at ``limit_price`` with maker fee and zero slippage.

Accounting identity (verified by ledger reconciliation):
``cash == initial_equity + sum(realized_pnl - fee + funding_delta)``.
"""

from __future__ import annotations

import bisect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
import hashlib
import json
import math
from pathlib import Path
from types import MappingProxyType
from typing import Any

import requests

from . import capacity
from .exceptions import DataIntegrityError, ExchangeError, StrategyExecutionError
from .timeframes import MS_4H, MS_8H, MS_PER_HOUR

MS_1H = MS_PER_HOUR

CONTRACTS_URL = "https://api.bitget.com/api/v2/mix/market/contracts"
PRODUCT_TYPE = "USDT-FUTURES"
ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_PATH = ROOT / "data" / "contracts.json"

_HTTP_OK = 200
_CODE_OK = "00000"
_EXEC_MIN_RR_RELAX = 0.75
_HARD_STOP_LONG_FLOOR_MULT = 0.05
_EPS = 1e-9
_STOP_LOOSEN_TOL = 1e-10


def _entry_cost_error(
    direction: int,
    entry: float,
    invalid: float,
    meta: Mapping[str, Any],
) -> str | None:
    """Check whether round-trip execution cost exceeds the allowed fraction of 1R."""
    limit = meta.get("max_cost_frac")
    if limit is None:
        return None
    try:
        limit_f = float(limit)
        if limit_f <= 0.0:
            return None
        entry_f, invalid_f = float(entry), float(invalid)
        per_side = float(meta["cost_per_side"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return "INVALID_COST_CONSTRAINT"
    if (
        direction not in (-1, 1)
        or not all(math.isfinite(x) for x in (entry_f, invalid_f, limit_f, per_side))
        or entry_f <= 0.0
        or per_side < 0.0
    ):
        return "INVALID_COST_CONSTRAINT"
    risk = direction * (entry_f - invalid_f)
    if risk <= 0.0 or (2.0 * per_side * entry_f) / risk > limit_f:
        return "ENTRY_COST"
    return None


def entry_contract_error(
    direction: int,
    entry: float,
    invalid: float,
    target: float | None,
    meta: Mapping[str, Any],
    *,
    at_execution: bool = False,
) -> str | None:
    """Self-consistency check at entry/fill time (pure price & friction geometry)."""
    if not meta.get("bounded_entry"):
        return _entry_cost_error(direction, entry, invalid, meta)
    try:
        entry_f, invalid_f = float(entry), float(invalid)
    except (TypeError, ValueError):
        return "BAD_INVALID"
    if direction not in (-1, 1) or not (math.isfinite(entry_f) and math.isfinite(invalid_f)):
        return "BAD_INVALID"
    risk = direction * (entry_f - invalid_f)
    if risk <= 0.0:
        return "BAD_INVALID"
    if meta.get("target_source") == "open_air":
        return _entry_cost_error(direction, entry_f, invalid_f, meta)
    wall = meta.get("structural_target", target)
    if wall is None or not math.isfinite(float(wall)):
        return "MISSING_STRUCTURE_TARGET"
    room = direction * (float(wall) - entry_f)
    if room <= 0.0:
        return "TARGET_ALREADY_PASSED"
    min_rr = float(meta.get("entry_min_rr", 0.0))
    eff_min_rr = (_EXEC_MIN_RR_RELAX * min_rr) if at_execution else min_rr
    if room + _EPS * risk < eff_min_rr * risk:
        return "INSUFFICIENT_REMAINING_RR"
    return _entry_cost_error(direction, entry_f, invalid_f, meta)


class OrderKind(StrEnum):
    OPEN = "OPEN"
    REDUCE = "REDUCE"
    ADD = "ADD"
    EXIT = "EXIT"


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """Immutable order intent emitted at bar close (fills on next bar open)."""

    kind: OrderKind
    symbol: str
    qty_frac: float | None
    reason: str
    ref_price: float
    ts: object


@dataclass(frozen=True, slots=True)
class ContractSpec:
    """Per-symbol Bitget USDT-perpetual contract constraints."""

    symbol: str
    size_min: float        # minTradeNum
    size_step: float       # sizeMultiplier
    size_place: int        # volumePlace
    price_place: int       # pricePlace
    min_trade_usdt: float  # minTradeUSDT
    is_rwa: bool = False   # Bitget isRwa == 'YES'

    @property
    def asset_class(self) -> str:
        return "rwa" if self.is_rwa else "crypto"

    @classmethod
    def from_entry(cls, entry: Mapping[str, Any]) -> ContractSpec:
        return cls(
            symbol=str(entry["symbol"]),
            size_min=float(entry["minTradeNum"]),
            size_step=float(entry["sizeMultiplier"]),
            size_place=int(entry["volumePlace"]),
            price_place=int(entry["pricePlace"]),
            min_trade_usdt=float(entry["minTradeUSDT"]),
            is_rwa=(str(entry.get("isRwa") or "").strip().upper() == "YES"),
        )


def _entry_sha(entry: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True).encode("utf-8")).hexdigest()


def fetch_contract_specs(
    symbols: Sequence[str],
    cache_path: Path = CONTRACTS_PATH,
    timeout: int = 20,
) -> tuple[dict[str, ContractSpec], str]:
    """Fetch Bitget contract specs and cache locally; fall back to verified cache on failure."""
    try:
        resp = requests.get(CONTRACTS_URL, params={"productType": PRODUCT_TYPE}, timeout=timeout)
        body = resp.json()
        if resp.status_code != _HTTP_OK or body.get("code") != _CODE_OK:
            raise ExchangeError(f"bitget {resp.status_code} {body.get('code')}")
        data = body.get("data") or []
        by_sym = {d["symbol"]: d for d in data}
        missing = [s for s in symbols if s not in by_sym]
        if missing:
            raise DataIntegrityError(f"contracts missing symbols: {missing}")
        entries: dict[str, Any] = {}
        specs: dict[str, ContractSpec] = {}
        for s in symbols:
            raw = by_sym[s]
            entries[s] = {"sha256": _entry_sha(raw), "raw": raw}
            specs[s] = ContractSpec.from_entry(raw)
        payload = {
            "fetched_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "source_url": CONTRACTS_URL,
            "product_type": PRODUCT_TYPE,
            "entries": entries,
        }
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return specs, "live"
    except (requests.RequestException, ExchangeError, DataIntegrityError, ValueError, KeyError, OSError) as exc:
        if not cache_path.exists():
            raise DataIntegrityError(f"contracts fetch failed ({exc}) and no cache at {cache_path}") from exc
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        specs = {}
        for s in symbols:
            ent = payload["entries"][s]
            if _entry_sha(ent["raw"]) != ent["sha256"]:
                raise DataIntegrityError(f"contracts cache sha256 mismatch for {s}") from exc
            specs[s] = ContractSpec.from_entry(ent["raw"])
        return specs, f"cache(fetch failed: {exc}; cached_at={payload['fetched_at_utc']})"


@dataclass
class _Pending:
    """Queued order awaiting execution on the next bar open."""

    intent: OrderIntent
    decision_ts: int
    direction: int | None = None
    invalid: float | None = None
    target_1: float | None = None
    event_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class RestingLimitOrder:
    """Resting limit order armed at bar close and filled on strict intrabar cross."""

    direction: int
    limit_price: float
    armed_at_ts: int
    expiry_ts: int
    maker: bool = True
    fill_after_ts: int | None = None
    symbol: str = ""
    role: str = "entry"            # "entry" | "reduce"
    invalid: float | None = None
    target_1: float | None = None
    event_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    reduce_qty: float | None = None
    qty_frac_snap: float | None = None
    wait_bars: int = 0


def protective_stop_level(
    direction: int,
    entry: float,
    invalid: float,
    init_risk: float,
    hard_stop_r_mult: float = 1.0,
) -> float:
    """Compute intrabar/exchange hard stop level (exact ``invalid`` when ``hard_stop_r_mult == 1.0``)."""
    d = int(direction)
    inv_f = float(invalid)
    entry_f = float(entry)
    mult = max(1.0, float(hard_stop_r_mult))
    risk_0 = max(0.0, float(init_risk))
    if mult <= 1.0 + _EPS or risk_0 <= 0.0 or float(d) * (inv_f - entry_f) >= 0.0:
        return inv_f
    raw = inv_f - float(d) * (mult - 1.0) * risk_0
    return max(entry_f * _HARD_STOP_LONG_FLOOR_MULT, raw) if d > 0 else raw


@dataclass
class _AcctPosition:
    """Broker-side open position tracking quantity, average entry, and accrued funding."""

    symbol: str
    direction: int
    qty: float
    open_qty: float
    entry: float
    trade_id: str
    opened_ts: int
    funding_acc: float = 0.0
    last_funding_ts: int = 0
    invalid: float | None = None
    decision_ts: int = 0
    adds_done: int = 0
    init_risk: float = 0.0


def _normalize_funding_table(
    table: Mapping[str, Sequence[Sequence[float]]] | None,
) -> Mapping[str, tuple[tuple[int, ...], tuple[float, ...]]] | None:
    """Normalize ``{sym: [(ts, rate), ...]}`` into sorted immutable bisect tuples."""
    if not table:
        return None
    out: dict[str, tuple[tuple[int, ...], tuple[float, ...]]] = {}
    for sym, rows in table.items():
        items = sorted((int(ts), float(rate)) for ts, rate in rows)
        out[str(sym)] = (tuple(ts for ts, _ in items), tuple(rate for _, rate in items))
    return MappingProxyType(out)


class Broker:
    """Multi-symbol shared-equity simulated perpetual broker."""

    def __init__(
        self,
        equity: float = 300.0,
        *,
        risk_frac: float,
        leverage_cap: float,
        taker_fee: float,
        slippage_per_side: float,
        funding_per_8h: float,
        contracts: Mapping[str, ContractSpec],
        maker_fee: float | None = None,
        cost_multiplier: float = 1.0,
        liq_frac: float = 0.9,
        portfolio_stop_risk_frac: float | None = None,
        tf_stop_risk_frac_by_tf: Mapping[str, float] | None = None,
        dynamic_risk_tiers: Sequence[Sequence[float]] | None = None,
        drawdown_throttle: bool = False,
        capacity_mode: str = capacity.ADMISSION_FULL_COST,
        funding_rates: Mapping[str, Sequence[Sequence[float]]] | None = None,
        slippage_by_symbol: Mapping[str, float] | None = None,
        symbol_stop_risk_frac: Mapping[str, float] | None = None,
        reserve_by_tf: Mapping[str, float] | None = None,
        directional_stop_risk_frac: float | None = None,
        factor_burst_cap_1h: int = 0,
        factor_burst_cap_4h: int = 0,
        corr_size_fn: Callable[[Broker, str, int], float] | None = None,
        max_eff_size_mult: float | None = None,
        hard_stop_r_mult: float = 1.0,
    ) -> None:
        if cost_multiplier <= 0.0:
            raise ValueError("cost_multiplier must be positive")
        if portfolio_stop_risk_frac is not None and not (0.0 < portfolio_stop_risk_frac <= 1.0):
            raise ValueError("portfolio_stop_risk_frac must be in (0,1]")
        if max_eff_size_mult is not None and float(max_eff_size_mult) <= 0.0:
            raise ValueError("max_eff_size_mult must be positive")

        self.initial_equity = float(equity)
        self.cash = float(equity)
        self.peak_cash = float(equity)
        self.risk_frac = float(risk_frac)
        self.leverage_cap = float(leverage_cap)
        self.taker_fee = float(taker_fee) * cost_multiplier
        self.maker_fee = self.taker_fee if maker_fee is None else float(maker_fee) * cost_multiplier
        self.slippage = float(slippage_per_side) * cost_multiplier
        self.funding_8h = float(funding_per_8h) * cost_multiplier
        self.cost_multiplier = float(cost_multiplier)
        self.contracts: Mapping[str, ContractSpec] = MappingProxyType(dict(contracts))
        self.liq_frac = float(liq_frac)
        self.portfolio_stop_risk_frac = portfolio_stop_risk_frac
        self.directional_stop_risk_frac = directional_stop_risk_frac
        self.tf_stop_risk_frac_by_tf: Mapping[str, float] | None = (
            MappingProxyType({str(k): float(v) for k, v in tf_stop_risk_frac_by_tf.items()})
            if tf_stop_risk_frac_by_tf
            else None
        )
        self.dynamic_risk_tiers: tuple[tuple[float, float], ...] | None = (
            tuple((float(t[0]), float(t[1])) for t in dynamic_risk_tiers)
            if dynamic_risk_tiers
            else None
        )
        self.drawdown_throttle = bool(drawdown_throttle)
        self.corr_size_fn = corr_size_fn
        self.max_eff_size_mult = float(max_eff_size_mult) if max_eff_size_mult is not None else None
        self.reserve_by_tf: Mapping[str, float] | None = (
            MappingProxyType({str(k): float(v) for k, v in reserve_by_tf.items()})
            if reserve_by_tf
            else None
        )
        self.risk_budget = capacity.RiskBudget(
            portfolio_frac=portfolio_stop_risk_frac,
            directional_cap_frac=directional_stop_risk_frac,
            per_timeframe_frac=self.tf_stop_risk_frac_by_tf or {},
            symbol_frac={str(k): float(v) for k, v in symbol_stop_risk_frac.items()}
            if symbol_stop_risk_frac
            else {},
            mode=capacity_mode,
        )
        self.funding_rates = _normalize_funding_table(funding_rates)
        self.slippage_by_symbol: Mapping[str, float] = MappingProxyType(
            {str(k): float(v) * cost_multiplier for k, v in slippage_by_symbol.items()}
            if slippage_by_symbol
            else {}
        )

        self.positions: dict[str, _AcctPosition] = {}
        self.pending: dict[str, list[_Pending]] = {}
        self.resting: dict[str, list[RestingLimitOrder]] = {}
        self.ledger: list[dict[str, Any]] = []
        self.last_mark: dict[str, float] = {}
        self.n_liquidations = 0
        self.n_skips: dict[str, int] = {}
        self._seq = 0
        self.factor_burst_cap_1h = max(0, int(factor_burst_cap_1h or 0))
        self.factor_burst_cap_4h = max(0, int(factor_burst_cap_4h or 0))
        self.hard_stop_r_mult = max(1.0, float(hard_stop_r_mult))
        self._burst_fills_1h: dict[tuple[str, int, int], int] = {}
        self._burst_fills_4h: dict[tuple[str, int, int], int] = {}

    # -- Order Submission (Decision Bar Close) --------------------------------

    def submit(
        self,
        intent: OrderIntent,
        decision_ts: int,
        *,
        direction: int | None = None,
        invalid: float | None = None,
        target_1: float | None = None,
        event_id: str | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        if intent.kind is OrderKind.OPEN and (direction not in (+1, -1) or invalid is None):
            raise ValueError("OPEN requires direction and invalid")
        po = _Pending(
            intent=intent,
            decision_ts=int(decision_ts),
            direction=direction,
            invalid=invalid,
            target_1=target_1,
            event_id=event_id,
            meta=dict(meta or {}),
        )
        if (
            intent.kind is OrderKind.OPEN
            and direction is not None
            and invalid is not None
            and self.directional_blocked(
                direction, intent.ref_price, invalid, intent.symbol, meta=po.meta, moment=capacity.DECISION
            )
        ):
            self.ledger.append(
                self._skip_row(
                    po,
                    int(decision_ts),
                    "DIRECTIONAL_CAP",
                    "same-direction positions and entry intents exceed budget",
                    price=intent.ref_price,
                )
            )
            return
        self.pending.setdefault(intent.symbol, []).append(po)

    def submit_limit(self, order: RestingLimitOrder) -> None:
        """Arm a resting limit order at bar close."""
        if order.direction not in (+1, -1):
            raise ValueError("RestingLimitOrder.direction must be +-1")
        if order.expiry_ts <= order.armed_at_ts:
            raise ValueError("expiry_ts must be > armed_at_ts")
        if order.role == "entry" and order.invalid is None:
            raise ValueError("entry limit requires invalid")
        if order.role == "reduce" and order.reduce_qty is None:
            raise ValueError("reduce limit requires reduce_qty snapshot")
        if (
            order.role == "entry"
            and order.invalid is not None
            and self.directional_blocked(
                order.direction, order.limit_price, order.invalid, order.symbol,
                meta=order.meta, moment=capacity.DECISION,
            )
        ):
            self._limit_skip(
                order,
                int(order.armed_at_ts),
                "DIRECTIONAL_CAP",
                "same-direction positions and entry intents exceed budget",
                {},
            )
            return
        self.resting.setdefault(order.symbol, []).append(order)

    def has_entry_limit(self, symbol: str) -> bool:
        return any(o.role == "entry" for o in self.resting.get(symbol, ()))

    def _handle_watch_entry_bar(
        self,
        symbol: str,
        od: RestingLimitOrder,
        ts: int,
        o: float,
        h: float,
        lo: float,
        c: float,
        exact_window: Any,
    ) -> dict[str, Any] | None:
        """Evaluate watch-entry timeout, played-out cancellation, and near-touch bounce."""
        max_wait_h = od.meta.get("max_wait_hours")
        if not exact_window and max_wait_h is not None and (od.wait_bars + 1) > int(max_wait_h):
            self.resting[symbol].remove(od)
            return self._timeout(od, ts)

        prog_px = od.meta.get("prog_price")
        max_prog = od.meta.get("max_prog_frac")
        c0 = od.meta.get("confirm_close")
        if prog_px is None and max_prog is not None and od.target_1 is not None and c0 is not None:
            span_rem = abs(float(od.target_1) - float(c0))
            if span_rem > 0.0:
                prog_px = float(c0) + od.direction * float(max_prog) * span_rem

        if prog_px is not None:
            prog_f = float(prog_px)
            already_ran = (h >= prog_f) if od.direction > 0 else (lo <= prog_f)
            touched_watch = (lo <= od.limit_price) if od.direction > 0 else (h >= od.limit_price)
            if already_ran and not touched_watch:
                self.resting[symbol].remove(od)
                detail = (
                    f"reached {prog_f:.8g} ({float(max_prog):.0%} to target) before pullback"
                    if max_prog is not None and od.target_1 is not None
                    else f"reached {prog_f:.8g} before pullback"
                )
                return self._admin_row(od, ts, kind="CANCEL", reason_code="MOVE_ALREADY_PLAYED_OUT", detail=detail)

        near_px = od.meta.get("near_price")
        if near_px is None:
            return None
        exact_cross = (h > od.limit_price) if od.direction < 0 else (lo < od.limit_price)
        near_f = float(near_px)
        near_hit = (lo <= near_f) if od.direction > 0 else (h >= near_f)
        bounce_ok = (c > o and c >= near_f) if od.direction > 0 else (c < o and c <= near_f)
        if (not exact_cross) and near_hit and bounce_ok:
            od.wait_bars += 1
            if ts <= od.armed_at_ts:
                raise AssertionError(f"trigger ts {ts} <= armed_at_ts {od.armed_at_ts}")
            od.limit_price = float(c)
            self.resting[symbol].remove(od)
            return self._trigger_to_pending(od, ts)
        return None

    def on_15m_bar(
        self,
        symbol: str,
        ts: int,
        o: float,
        h: float,
        lo: float,
        c: float,
        *,
        mic_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Process resting limit orders on an execution bar (expiry first, then strict cross)."""
        ts_int = int(ts)
        hour_label = ts_int - (ts_int % MS_1H)
        rows: list[dict[str, Any]] = []
        kept: list[RestingLimitOrder] = []
        orders = list(self.resting.get(symbol, ()))
        for od in orders:
            if bool(od.meta.get("mic")) != bool(mic_only):
                kept.append(od)
                continue
            exact_window = od.meta.get("execution_step_ms")
            window_label = ts_int if exact_window else hour_label
            if window_label > od.expiry_ts:
                self.resting[symbol].remove(od)
                rows.append(self._timeout(od, ts_int))
                continue
            barred = od.fill_after_ts if od.fill_after_ts is not None else od.armed_at_ts
            if ts_int < int(od.meta.get("execution_not_before", ts_int)) or window_label <= barred:
                kept.append(od)
                continue
            if od.role == "entry" and od.meta.get("watch_entry"):
                watch_row = self._handle_watch_entry_bar(symbol, od, ts_int, o, h, lo, c, exact_window)
                if watch_row is not None:
                    rows.append(watch_row)
                    continue
            od.wait_bars += 1
            cross = (h > od.limit_price) if od.direction < 0 else (lo < od.limit_price)
            if not cross:
                kept.append(od)
                continue
            if ts_int <= od.armed_at_ts:
                raise AssertionError(f"limit fill ts {ts_int} <= armed_at_ts {od.armed_at_ts}")
            self.resting[symbol].remove(od)
            row = self._fill_open_limit(od, ts_int) if od.role == "entry" else self._fill_reduce_limit(od, ts_int)
            rows.append(row)
        if kept:
            self.resting[symbol] = kept
        else:
            self.resting.pop(symbol, None)
        return rows

    def _timeout(self, od: RestingLimitOrder, ts: int) -> dict[str, Any]:
        if od.role == "reduce":
            row = self._admin_row(
                od,
                ts,
                kind="CANCEL",
                reason_code="TIMEOUT_TO_TAKER",
                detail=(
                    f"reduce limit {od.limit_price:.8g} not filled within window; "
                    f"convert to taker market REDUCE ({od.wait_bars} 15m bars)"
                ),
            )
            intent = OrderIntent(
                kind=OrderKind.REDUCE,
                symbol=od.symbol,
                qty_frac=od.qty_frac_snap,
                reason=(
                    f"TIMEOUT_TO_TAKER|reduce limit {od.limit_price:.8g} expired after {od.wait_bars} 15m bars "
                    f"(armed {od.armed_at_ts}, expiry {od.expiry_ts}); taker market at next open"
                ),
                ref_price=od.limit_price,
                ts=ts,
            )
            self.pending.setdefault(od.symbol, []).append(
                _Pending(intent=intent, decision_ts=ts, direction=-od.direction, meta={**od.meta, "role": "deferred_reduce"})
            )
            return row
        return self._admin_row(
            od,
            ts,
            kind="EXPIRED",
            reason_code="EXPIRED",
            detail=f"entry limit {od.limit_price:.8g} not filled within N_fill 1h bars ({od.wait_bars} 15m bars waited); no trade",
        )

    def _trigger_to_pending(self, od: RestingLimitOrder, ts: int) -> dict[str, Any]:
        mode = "virtual_limit"
        intent = OrderIntent(
            kind=OrderKind.OPEN,
            symbol=od.symbol,
            qty_frac=None,
            reason=(
                f"VIRTUAL_TRIGGER|{mode} {od.limit_price:.8g} triggered at fine bar "
                f"(armed {od.armed_at_ts}, waited {od.wait_bars}); taker market at next fine open"
            ),
            ref_price=od.limit_price,
            ts=ts,
        )
        meta: dict[str, Any] = {
            **od.meta,
            "entry_mode": mode,
            "limit_price": od.limit_price,
            "fill_wait_bars": od.wait_bars,
            "trigger_ts": int(ts),
            "armed_at_ts": int(od.armed_at_ts),
        }
        if od.meta.get("execution_step_ms"):
            meta["execution_not_before"] = int(ts) + int(od.meta["execution_step_ms"])
        self.pending.setdefault(od.symbol, []).append(
            _Pending(
                intent=intent,
                decision_ts=int(ts),
                direction=od.direction,
                invalid=od.invalid,
                target_1=od.target_1,
                event_id=od.event_id,
                meta=meta,
            )
        )
        return self._admin_row(
            od,
            ts,
            kind="TRIGGER",
            reason_code="VIRTUAL_TRIGGER",
            detail=f"{mode} {od.limit_price:.8g} triggered ({od.wait_bars} fine bars waited); fill at next fine open",
        )

    def _admin_row(
        self,
        od: RestingLimitOrder,
        ts: int,
        *,
        kind: str,
        reason_code: str,
        detail: str,
    ) -> dict[str, Any]:
        if ts <= od.armed_at_ts:
            raise AssertionError(f"{kind} ts {ts} <= armed_at_ts {od.armed_at_ts}")
        row: dict[str, Any] = {
            "seq": self._next_seq_row(),
            "ts": int(ts),
            "symbol": od.symbol,
            "side": None,
            "kind": kind,
            "qty": 0.0,
            "price": od.limit_price,
            "open_price": None,
            "fee": 0.0,
            "funding_delta": 0.0,
            "realized_pnl": 0.0,
            "decision_ts": int(od.armed_at_ts),
            "reason_code": reason_code,
            "reason": f"{reason_code}|{detail}",
            "trade_id": None,
            "used_leverage": None,
            "slippage_cost": 0.0,
            "cash_after": self.cash,
            "meta": {
                **od.meta,
                "limit_price": od.limit_price,
                "role": od.role,
                "fill_wait_bars": od.wait_bars,
                "expiry_ts": od.expiry_ts,
            },
        }
        self.ledger.append(row)
        return row

    def cancel_resting(self, symbol: str, ts: int, *, reason_code: str, detail: str) -> list[dict[str, Any]]:
        """Cancel all resting orders for ``symbol`` (typically after position exit)."""
        return [
            self._admin_row(od, int(ts), kind="CANCEL", reason_code=reason_code, detail=detail)
            for od in self.resting.pop(symbol, [])
        ]

    # -- Capital, Exposure, & Risk Budget -------------------------------------

    def _gross_notional(self) -> float:
        return sum(abs(pos.qty * self.last_mark.get(sym, pos.entry)) for sym, pos in self.positions.items())

    def _available_entry_notional(self, equity: float) -> float:
        return max(0.0, self.leverage_cap * equity - self._gross_notional())

    def update_protective_invalid(self, symbol: str, invalid: float) -> None:
        """Tighten confirmed protective stop; loosening is rejected."""
        pos = self.positions[symbol]
        if not math.isfinite(invalid) or invalid <= 0.0:
            raise ValueError("invalid protective price")
        prev = pos.invalid
        if prev is not None and pos.direction * (invalid - prev) < -_STOP_LOOSEN_TOL:
            raise ValueError("stop may not be loosened")
        pos.invalid = float(invalid)

    def _update_peak_cash(self) -> float:
        self.peak_cash = max(self.peak_cash, float(self.cash))
        return self.peak_cash

    def current_risk_frac(self) -> float:
        """Resolve active single-trade risk fraction from HWM tiers and optional drawdown governor."""
        if not self.dynamic_risk_tiers and not self.drawdown_throttle:
            return self.risk_frac
        hwm = self._update_peak_cash()
        return capacity.resolve_dynamic_risk_tier(
            hwm,
            self.dynamic_risk_tiers,
            self.risk_frac,
            realized_capital=self.risk_capital() if self.drawdown_throttle else None,
            drawdown_throttle=self.drawdown_throttle,
        )

    def risk_capital(self) -> float:
        """Banked risk capital = realized cash minus accrued unsettled funding."""
        return max(0.0, float(self.cash) - self.funding_accrued())

    def _budget_headroom(self, equity: float, symbol: str | None, *, moment: str) -> tuple[float, str, float]:
        headroom, name, frac = capacity.budget_headroom(
            self.risk_budget.pools(
                capacity.timeframe_of(symbol),
                moment=moment,
                symbol=capacity.symbol_root(symbol),
            ),
            equity,
            self.positions,
            self.last_mark,
            taker_fee=self.taker_fee,
            slippage=self.slippage,
            include_costs=self.risk_budget.includes_costs(moment),
            reserve_by_tf=self.reserve_by_tf,
            candidate_timeframe=capacity.timeframe_of(symbol),
            cash_basis=self.risk_budget.cash_principal_basis,
        )
        if math.isfinite(headroom):
            headroom = max(0.0, headroom)
        return headroom, name, frac

    def available_risk_budget(self, equity: float, symbol: str | None = None) -> float:
        """Remaining worst-case risk budget at fill time (``inf`` if unbounded)."""
        return self._budget_headroom(equity, symbol, moment=capacity.FILL)[0]

    def capacity_usage(
        self,
        equity: float,
        symbol: str | None = None,
        *,
        moment: str = capacity.DECISION,
    ) -> tuple[float, float, float, str]:
        """Return ``(cap_frac, used, headroom, tightest_pool_name)``."""
        if not self.risk_budget.is_active:
            return 0.0, 0.0, math.inf, ""
        headroom, name, frac = self._budget_headroom(equity, symbol, moment=moment)
        return frac, frac * equity - headroom, headroom, name

    def claim_headroom(
        self,
        symbol: str | None,
        direction: int,
        capital: float,
        *,
        moment: str = capacity.FILL,
    ) -> tuple[float, str, float]:
        tf = capacity.timeframe_of(symbol)
        frac = self.risk_budget.per_timeframe_frac.get(tf) if tf else None
        if frac is None:
            return math.inf, "", 0.0
        root = capacity.symbol_root(symbol)
        used = 0.0
        include_costs = self.risk_budget.includes_costs(moment)
        cb = self.risk_budget.cash_principal_basis
        for key, pos in self.positions.items():
            if capacity.symbol_root(key) != root or pos.direction != direction:
                continue
            mk = float(self.last_mark.get(key, pos.entry))
            exp = capacity.single_position_exposure(
                pos.qty,
                pos.direction,
                float(pos.entry),
                mk,
                pos.invalid,
                taker_fee=self.taker_fee,
                slippage=self.slippage,
                cash_basis=cb,
            )
            used += exp.measure(include_costs=include_costs)
        return float(frac) * float(capital) - used, f"claim:{root}:{direction:+d}", float(frac)

    def opposite_claim_open(self, symbol: str, direction: int) -> str | None:
        root = capacity.symbol_root(symbol)
        for key, pos in self.positions.items():
            if capacity.symbol_root(key) == root and pos.direction != direction:
                if any(po.intent.kind is OrderKind.EXIT for po in self.pending.get(key, ())):
                    continue
                return key
        return None

    def symbol_has_position(self, symbol: str) -> bool:
        root = capacity.symbol_root(symbol)
        return any(capacity.symbol_root(k) == root for k in self.positions)

    def symbol_has_entry_order(self, symbol: str) -> bool:
        root = capacity.symbol_root(symbol)
        for k, pend_orders in self.pending.items():
            if capacity.symbol_root(k) == root and any(po.intent.kind is OrderKind.OPEN for po in pend_orders):
                return True
        for k, rest_orders in self.resting.items():
            if capacity.symbol_root(k) == root and any(od.role == "entry" for od in rest_orders):
                return True
        return False

    def qty_within_risk_budget(
        self,
        equity: float,
        price: float,
        risk_per_unit: float,
        symbol: str | None = None,
        direction: int | None = None,
    ) -> float:
        headroom = self.available_risk_budget(equity, symbol)
        if direction is not None:
            claim, _name, _frac = self.claim_headroom(symbol, direction, equity, moment=capacity.FILL)
            headroom = min(headroom, claim)
        return capacity.qty_for_budget(
            headroom,
            price,
            risk_per_unit,
            taker_fee=self.taker_fee,
            slippage=self.slippage,
            include_costs=self.risk_budget.includes_costs(capacity.FILL),
        )

    def qty_for_entry(
        self,
        capital: float,
        price: float,
        stop: float | None,
        symbol: str | None = None,
        *,
        size_mult: float = 1.0,
        use_budget: bool = True,
        notional_equity: float | None = None,
        direction: int | None = None,
    ) -> float:
        """Compute unrounded entry quantity bounded by risk capital, solvency leverage, and risk budget."""
        risk_per_unit = abs(price - stop) if stop is not None else 0.0
        if risk_per_unit <= 0.0 or capital <= 0.0:
            return 0.0
        corr_mult = (
            float(self.corr_size_fn(self, symbol, int(direction)))
            if (self.corr_size_fn is not None and symbol is not None and direction is not None)
            else 1.0
        )
        eff_size_mult = capacity.cap_effective_size_multiplier(size_mult, corr_mult, self.max_eff_size_mult)
        solvency = float(capital) if notional_equity is None else float(notional_equity)
        qty = min(
            self.current_risk_frac() * eff_size_mult * capital / risk_per_unit,
            self._available_entry_notional(solvency) / price,
        )
        if use_budget:
            qty = min(qty, self.qty_within_risk_budget(capital, price, risk_per_unit, symbol, direction))
        return max(0.0, qty)

    def directional_usage(
        self,
        direction: int,
        *,
        moment: str,
        capital: float | None = None,
        notional_equity: float | None = None,
        symbol: str | None = None,
    ) -> float:
        """Compute same-direction risk across open positions and active entry intents."""
        include_costs = self.risk_budget.includes_costs(moment)
        cb = self.risk_budget.cash_principal_basis
        ac = capacity.asset_class_of(symbol, self.contracts) if symbol is not None else None
        active_positions = {
            k: p
            for k, p in self.positions.items()
            if not any(po.intent.kind is OrderKind.EXIT for po in self.pending.get(k, ()))
        }
        used = capacity.outstanding_exposure(
            active_positions,
            self.last_mark,
            direction=direction,
            asset_class=ac,
            contracts=self.contracts,
            taker_fee=self.taker_fee,
            slippage=self.slippage,
            cash_basis=cb,
        ).measure(include_costs=include_costs)
        if self.risk_budget.net_directional_hedge:
            opp_filled = capacity.outstanding_exposure(
                active_positions,
                self.last_mark,
                direction=-direction,
                asset_class=ac,
                contracts=self.contracts,
                taker_fee=self.taker_fee,
                slippage=self.slippage,
                cash_basis=cb,
            ).measure(include_costs=include_costs)
            used = max(0.0, used - opp_filled)

        cap_val = self.risk_capital() if capital is None else capital
        eq_val = self.equity_mtm() if notional_equity is None else notional_equity
        entries: list[tuple[str, int | None, float, float | None, Mapping[str, Any]]] = [
            (po.intent.symbol, po.direction, po.intent.ref_price, po.invalid, po.meta)
            for orders in self.pending.values()
            for po in orders
            if po.intent.kind is OrderKind.OPEN
        ]
        entries.extend(
            (od.symbol, od.direction, od.limit_price, od.invalid, od.meta)
            for orders in self.resting.values()
            for od in orders
            if od.role == "entry"
        )
        for entry_sym, d, price, stop, meta in entries:
            if d != direction or stop is None:
                continue
            if ac is not None and capacity.asset_class_of(entry_sym, self.contracts) != ac:
                continue
            qty = self.qty_for_entry(
                cap_val,
                price,
                stop,
                entry_sym,
                use_budget=False,
                size_mult=float(meta.get("size_mult", 1.0) or 1.0),
                notional_equity=eq_val,
                direction=d,
            )
            used += capacity.delta_exposure(
                qty,
                price,
                abs(price - stop),
                taker_fee=self.taker_fee,
                slippage=self.slippage,
                include_costs=include_costs,
            )
        return used

    def directional_blocked(
        self,
        direction: int,
        price: float,
        stop: float,
        symbol: str,
        *,
        moment: str,
        meta: Mapping[str, Any] | None = None,
        qty: float | None = None,
    ) -> bool:
        """Whole-order directional risk cap gate."""
        frac = self.risk_budget.directional_cap_frac
        if frac is None:
            return False
        capital, equity = self.risk_capital(), self.equity_mtm()
        if qty is None:
            qty = self.qty_for_entry(
                capital,
                price,
                stop,
                symbol,
                use_budget=False,
                size_mult=float((meta or {}).get("size_mult", 1.0) or 1.0),
                notional_equity=equity,
                direction=direction,
            )
        delta = capacity.delta_exposure(
            qty,
            price,
            abs(price - stop),
            taker_fee=self.taker_fee,
            slippage=self.slippage,
            include_costs=self.risk_budget.includes_costs(moment),
        )
        used = self.directional_usage(direction, moment=moment, capital=capital, notional_equity=equity, symbol=symbol)
        return used + delta > frac * capital + _EPS

    def _factor_burst_rejection(self, sym: str, ts: int, direction: int) -> tuple[str, str] | None:
        if self.factor_burst_cap_1h <= 0 and self.factor_burst_cap_4h <= 0:
            return None
        ac = capacity.asset_class_of(sym, self.contracts)
        b1 = (ac, int(ts) // MS_PER_HOUR, int(direction))
        if self.factor_burst_cap_1h > 0 and self._burst_fills_1h.get(b1, 0) >= self.factor_burst_cap_1h:
            return (
                "FACTOR_BURST_CAP_1H",
                f"1h factor leader cap ({self.factor_burst_cap_1h}) reached for {ac}:{direction:+d}",
            )
        b4 = (ac, int(ts) // MS_4H, int(direction))
        if self.factor_burst_cap_4h > 0 and self._burst_fills_4h.get(b4, 0) >= self.factor_burst_cap_4h:
            return (
                "FACTOR_BURST_CAP_4H",
                f"4h factor leader cap ({self.factor_burst_cap_4h}) reached for {ac}:{direction:+d}",
            )
        return None

    def _record_factor_burst_fill(self, sym: str, ts: int, direction: int) -> None:
        if self.factor_burst_cap_1h <= 0 and self.factor_burst_cap_4h <= 0:
            return
        ac = capacity.asset_class_of(sym, self.contracts)
        if self.factor_burst_cap_1h > 0:
            b1 = (ac, int(ts) // MS_PER_HOUR, int(direction))
            self._burst_fills_1h[b1] = self._burst_fills_1h.get(b1, 0) + 1
        if self.factor_burst_cap_4h > 0:
            b4 = (ac, int(ts) // MS_4H, int(direction))
            self._burst_fills_4h[b4] = self._burst_fills_4h.get(b4, 0) + 1

    # -- Shared Entry Fill Validation & Booking -------------------------------

    def _validate_and_size_entry(
        self,
        *,
        sym: str,
        direction: int,
        price: float,
        invalid: float,
        target_1: float | None,
        meta: Mapping[str, Any],
        ts: int,
        at_execution: bool,
        label: str,
    ) -> tuple[float, float, float, float] | tuple[str, str]:
        """Validate entry constraints and return ``(qty, notional, equity, risk_per_unit)`` or ``(code, detail)``."""
        spec = self.contracts[sym]
        error = entry_contract_error(direction, price, invalid, target_1, meta, at_execution=at_execution)
        if error:
            return (error, "structure entry contract failed")
        if sym in self.positions:
            return ("DUP_POSITION", f"position already open for {sym}")
        if direction * (price - invalid) <= 0.0:
            return ("BAD_INVALID", f"{label} {price} not protective vs invalid={invalid}")
        opposite = self.opposite_claim_open(sym, direction)
        if opposite is not None:
            return ("OPPOSITE_CLAIM", f"opposite claim already open: {opposite}")

        equity = self.equity_mtm()
        capital = self.risk_capital()
        risk_per_unit = abs(price - invalid)
        size_mult = float(meta.get("size_mult", 1.0) or 1.0)
        qty = floor_step(
            self.qty_for_entry(
                capital, price, invalid, sym, size_mult=size_mult, notional_equity=equity, direction=direction
            ),
            spec.size_step,
            spec.size_place,
        )
        if self.directional_blocked(direction, price, invalid, sym, moment=capacity.FILL, qty=qty):
            return ("DIRECTIONAL_CAP", "actual fill exceeds same-direction budget")
        burst_err = self._factor_burst_rejection(sym, ts, direction)
        if burst_err is not None:
            return burst_err
        notional = qty * price
        if qty < spec.size_min or notional < spec.min_trade_usdt:
            suffix = " (limit fill)" if label == "limit" else ""
            return (
                "MIN_SIZE",
                f"qty={qty} < size_min={spec.size_min} or notional={notional:.4f} < min_trade_usdt={spec.min_trade_usdt}{suffix}",
            )
        return (qty, notional, equity, risk_per_unit)

    def _book_opened_position(
        self,
        *,
        sym: str,
        direction: int,
        qty: float,
        price: float,
        invalid: float,
        risk_per_unit: float,
        fee: float,
        ts: int,
        decision_ts: int,
    ) -> str:
        self.cash -= fee
        self._seq += 1
        trade_id = f"{sym}#{self._seq}"
        self.positions[sym] = _AcctPosition(
            symbol=sym,
            direction=direction,
            qty=qty,
            open_qty=qty,
            entry=price,
            trade_id=trade_id,
            opened_ts=ts,
            last_funding_ts=ts,
            invalid=float(invalid),
            decision_ts=int(decision_ts),
            init_risk=risk_per_unit,
        )
        self.last_mark[sym] = price
        self._record_factor_burst_fill(sym, ts, direction)
        return trade_id

    def _fill_open_limit(self, od: RestingLimitOrder, ts: int) -> dict[str, Any]:
        """Fill an entry limit order at ``limit_price`` with maker fee and zero slippage."""
        ref = {"armed_at_ts": od.armed_at_ts, "intent_reason": od.reason}
        if od.invalid is None:
            return self._limit_skip(od, ts, "BAD_INVALID", "entry limit missing invalid", ref)
        outcome = self._validate_and_size_entry(
            sym=od.symbol,
            direction=od.direction,
            price=od.limit_price,
            invalid=od.invalid,
            target_1=od.target_1,
            meta=od.meta,
            ts=ts,
            at_execution=False,
            label="limit",
        )
        if len(outcome) == 2:
            return self._limit_skip(od, ts, outcome[0], outcome[1], ref)

        qty, notional, equity, risk_per_unit = outcome
        fee = notional * self.maker_fee
        trade_id = self._book_opened_position(
            sym=od.symbol,
            direction=od.direction,
            qty=qty,
            price=od.limit_price,
            invalid=od.invalid,
            risk_per_unit=risk_per_unit,
            fee=fee,
            ts=ts,
            decision_ts=od.armed_at_ts,
        )
        meta = {
            **od.meta,
            "invalid": od.invalid,
            "target_1": od.target_1,
            "event_id": od.event_id,
            "risk_usdt": qty * risk_per_unit,
            "entry_mode": "limit",
            "limit_price": od.limit_price,
            "fill_wait_bars": od.wait_bars,
        }
        row: dict[str, Any] = {
            "seq": self._next_seq_row(),
            "ts": int(ts),
            "symbol": od.symbol,
            "side": "buy" if od.direction > 0 else "sell",
            "kind": "LIMIT_FILL",
            "qty": qty,
            "price": od.limit_price,
            "open_price": None,
            "fee": fee,
            "funding_delta": 0.0,
            "realized_pnl": 0.0,
            "decision_ts": int(od.armed_at_ts),
            "reason_code": od.reason.split("|", 1)[0] if od.reason else "G3",
            "reason": od.reason,
            "trade_id": trade_id,
            "used_leverage": notional / equity,
            "slippage_cost": 0.0,
            "cash_after": self.cash,
            "meta": meta,
        }
        self.ledger.append(row)
        return row

    def _fill_reduce_limit(self, od: RestingLimitOrder, ts: int) -> dict[str, Any]:
        """Fill a reduce/TP limit order at ``limit_price`` with maker fee."""
        sym = od.symbol
        pos = self.positions.get(sym)
        ref = {"armed_at_ts": od.armed_at_ts, "intent_reason": od.reason}
        if pos is None:
            return self._limit_skip(od, ts, "NO_POSITION", f"no open position for {sym}", ref)
        if od.reduce_qty is None:
            return self._limit_skip(od, ts, "MIN_SIZE", "reduce limit missing reduce_qty", ref)
        qty = min(float(od.reduce_qty), pos.qty)
        if qty <= 0.0:
            return self._limit_skip(od, ts, "MIN_SIZE", "reduce limit qty rounds to 0", ref)

        side = "sell" if pos.direction > 0 else "buy"
        price = od.limit_price
        self._accrue_funding(pos, price, ts)
        pnl = pos.direction * (price - pos.entry) * qty
        fee = qty * price * self.maker_fee
        full = qty >= pos.qty
        funding_delta = 0.0
        if full:
            funding_delta = -pos.funding_acc
            self.cash -= pos.funding_acc
            pos.funding_acc = 0.0
        self.cash += pnl - fee
        self._update_peak_cash()
        pos.qty -= qty
        if full:
            self.positions.pop(sym, None)
        self.last_mark[sym] = price
        meta = {**od.meta, "role": "reduce", "limit_price": od.limit_price, "fill_wait_bars": od.wait_bars, "full_close": bool(full)}
        row: dict[str, Any] = {
            "seq": self._next_seq_row(),
            "ts": int(ts),
            "symbol": sym,
            "side": side,
            "kind": "LIMIT_FILL",
            "qty": qty,
            "price": price,
            "open_price": None,
            "fee": fee,
            "funding_delta": funding_delta,
            "realized_pnl": pnl,
            "decision_ts": int(od.armed_at_ts),
            "reason_code": od.reason.split("|", 1)[0] if od.reason else "TP",
            "reason": od.reason,
            "trade_id": pos.trade_id,
            "used_leverage": None,
            "slippage_cost": 0.0,
            "cash_after": self.cash,
            "meta": meta,
        }
        self.ledger.append(row)
        return row

    def _limit_skip(
        self,
        od: RestingLimitOrder,
        ts: int,
        code: str,
        detail: str,
        ref: Mapping[str, Any],
    ) -> dict[str, Any]:
        self.n_skips[code] = self.n_skips.get(code, 0) + 1
        row: dict[str, Any] = {
            "seq": self._next_seq_row(),
            "ts": int(ts),
            "symbol": od.symbol,
            "side": None,
            "kind": "SKIP",
            "qty": 0.0,
            "price": od.limit_price,
            "open_price": None,
            "fee": 0.0,
            "funding_delta": 0.0,
            "realized_pnl": 0.0,
            "decision_ts": int(od.armed_at_ts),
            "reason_code": code,
            "reason": f"{code}|{detail} (order: {od.reason})",
            "trade_id": None,
            "used_leverage": None,
            "slippage_cost": 0.0,
            "cash_after": self.cash,
            "meta": {**od.meta, "limit_price": od.limit_price, "role": od.role, **ref},
        }
        self.ledger.append(row)
        return row

    # -- Market Fills (Next Bar Open) -----------------------------------------

    def on_bar_open(
        self,
        symbol: str,
        ts: int,
        open_price: float,
        *,
        mic_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Execute queued orders for ``symbol`` in FIFO order on bar open."""
        all_orders = self.pending.pop(symbol, [])
        rows: list[dict[str, Any]] = []
        kept = [po for po in all_orders if bool(po.meta.get("mic")) != bool(mic_only)]
        due = [po for po in all_orders if bool(po.meta.get("mic")) == bool(mic_only)]
        if kept or due:
            self.pending[symbol] = kept + due
        for po in due:
            self.pending[symbol].remove(po)
            if ts < po.meta.get("execution_not_before", ts):
                self.pending.setdefault(symbol, []).append(po)
                continue
            if ts <= po.decision_ts:
                raise AssertionError(f"fill ts {ts} <= decision ts {po.decision_ts} ({symbol} {po.intent.kind})")
            if po.intent.kind is OrderKind.OPEN:
                row = self._fill_open(po, ts, open_price)
            elif po.intent.kind is OrderKind.ADD:
                row = self._fill_add(po, ts, open_price)
            else:
                row = self._fill_close(po, ts, open_price)
            rows.append(row)
            self.ledger.append(row)
        if not self.pending.get(symbol):
            self.pending.pop(symbol, None)
        return rows

    def _slip_for(self, symbol: str | None) -> float:
        if symbol and self.slippage_by_symbol:
            root = capacity.symbol_root(symbol)
            if root is not None and root in self.slippage_by_symbol:
                return self.slippage_by_symbol[root]
        return self.slippage

    def _slipped(self, price: float, side: str, symbol: str | None = None) -> float:
        slip = self._slip_for(symbol)
        return price * (1.0 + slip) if side == "buy" else price * (1.0 - slip)

    def _fill_open(self, po: _Pending, ts: int, o: float) -> dict[str, Any]:
        if po.direction not in (+1, -1) or po.invalid is None:
            raise StrategyExecutionError(f"OPEN pending order missing direction/invalid for {po.intent.symbol}")
        sym = po.intent.symbol
        d = po.direction
        side = "buy" if d > 0 else "sell"
        price = self._slipped(o, side, sym)

        outcome = self._validate_and_size_entry(
            sym=sym,
            direction=d,
            price=price,
            invalid=po.invalid,
            target_1=po.target_1,
            meta=po.meta,
            ts=ts,
            at_execution=True,
            label="fill",
        )
        if len(outcome) == 2:
            return self._skip_row(po, ts, outcome[0], outcome[1], price=price)

        qty, notional, equity, risk_per_unit = outcome
        fee = notional * self.taker_fee
        trade_id = self._book_opened_position(
            sym=sym,
            direction=d,
            qty=qty,
            price=price,
            invalid=po.invalid,
            risk_per_unit=risk_per_unit,
            fee=fee,
            ts=ts,
            decision_ts=po.decision_ts,
        )
        meta = {
            **po.meta,
            "invalid": po.invalid,
            "target_1": po.target_1,
            "event_id": po.event_id,
            "risk_usdt": qty * risk_per_unit,
        }
        return self._row(po, ts, sym, side, "OPEN", qty, price, o, fee, 0.0, 0.0, trade_id, used_leverage=notional / equity, meta=meta)

    def _fill_close(self, po: _Pending, ts: int, o: float) -> dict[str, Any]:
        sym = po.intent.symbol
        pos = self.positions.get(sym)
        if po.intent.kind not in (OrderKind.REDUCE, OrderKind.EXIT):
            raise StrategyExecutionError(f"Unexpected close order kind: {po.intent.kind}")
        if pos is None:
            return self._skip_row(po, ts, "NO_POSITION", f"no open position for {sym}")
        if po.intent.kind is OrderKind.EXIT or po.intent.qty_frac is None:
            qty = pos.qty
        else:
            spec = self.contracts[sym]
            qty = min(floor_step(po.intent.qty_frac * pos.open_qty, spec.size_step, spec.size_place), pos.qty)
        if qty <= 0.0:
            return self._skip_row(po, ts, "MIN_SIZE", "close qty rounds to 0")
        return self._close_qty(po, pos, qty, ts, o, full=(qty >= pos.qty or po.intent.kind is OrderKind.EXIT))

    def _fill_pyramid_add(
        self,
        po: _Pending,
        pos: _AcctPosition,
        ts: int,
        o: float,
        price: float,
        side: str,
        requested: float,
        equity: float,
    ) -> dict[str, Any]:
        sym = po.intent.symbol
        spec = self.contracts[sym]
        d = pos.direction
        if d * (price - pos.entry) <= 0.0:
            return self._skip_row(po, ts, "ADD_NO_PROFIT", "pyramid fill not in profit", price=price)
        if pos.invalid is None or d * (price - pos.invalid) <= 0.0:
            return self._skip_row(po, ts, "BAD_INVALID", "pyramid fill beyond protective stop", price=price)
        capital = self.risk_capital()
        risk_u = d * (price - pos.invalid)
        cap_qty = min(
            self._available_entry_notional(equity) / price,
            self.qty_within_risk_budget(capital, price, risk_u, sym, d),
        )
        qty = floor_step(min(requested, cap_qty), spec.size_step, spec.size_place)
        if qty < spec.size_min or qty * price < spec.min_trade_usdt:
            return self._skip_row(po, ts, "MIN_SIZE", "pyramid add below min size or budget", price=price)
        if self.directional_blocked(d, price, pos.invalid, sym, moment=capacity.FILL, qty=qty):
            return self._skip_row(po, ts, "DIRECTIONAL_CAP", "pyramid add exceeds directional cap", price=price)
        fee = qty * price * self.taker_fee
        self.cash -= fee
        pos.entry = (pos.qty * pos.entry + qty * price) / (pos.qty + qty)
        pos.qty += qty
        pos.adds_done += 1
        self.last_mark[sym] = price
        return self._row(po, ts, sym, side, "ADD", qty, price, o, fee, 0.0, 0.0, pos.trade_id, meta=dict(po.meta))

    def _validate_deferred_add(
        self,
        po: _Pending,
        pos: _AcctPosition,
        price: float,
        qty: float,
    ) -> float | tuple[str, str]:
        """Validate risk-neutrality for deferred adds and return tightened stop or ``(code, detail)``."""
        candidate_raw = po.meta.get("add_invalid")
        if candidate_raw is None or pos.invalid is None:
            return ("BAD_INVALID", "deferred add missing structural stop")
        candidate = float(candidate_raw)
        new_invalid = min(pos.invalid, candidate) if pos.direction < 0 else max(pos.invalid, candidate)
        if pos.direction * (price - new_invalid) <= 0.0:
            return ("BAD_INVALID", "actual add fill beyond protective stop")
        before = pos.direction * (pos.entry - pos.invalid) * pos.qty
        after = pos.direction * (pos.entry - new_invalid) * pos.qty + pos.direction * (price - new_invalid) * qty
        if after > before + _EPS:
            return ("ADD_RISK", "actual fill violates risk-neutral add")
        return new_invalid

    def _fill_add(self, po: _Pending, ts: int, o: float) -> dict[str, Any]:
        sym = po.intent.symbol
        pos = self.positions.get(sym)
        if pos is None:
            return self._skip_row(po, ts, "NO_POSITION", f"no open position for {sym}")
        side = "buy" if pos.direction > 0 else "sell"
        price = self._slipped(o, side, sym)
        spec = self.contracts[sym]
        requested = (po.intent.qty_frac or 0.0) * pos.open_qty
        equity = self.equity_mtm()
        if po.meta.get("role") == "pyramid_add":
            return self._fill_pyramid_add(po, pos, ts, o, price, side, requested, equity)

        cap_qty = self._available_entry_notional(equity) / price
        if self.risk_budget.mode == capacity.ADMISSION_FULL_COST:
            constrained, scope = (self.portfolio_stop_risk_frac is not None), None
        else:
            constrained, scope = self.risk_budget.is_active, sym
        if constrained:
            if pos.invalid is None or pos.direction * (price - pos.invalid) <= 0.0:
                return self._skip_row(po, ts, "BAD_INVALID", "add without protective stop")
            risk_per_unit = pos.direction * (price - pos.invalid)
            cap_qty = min(cap_qty, self.qty_within_risk_budget(equity, price, risk_per_unit, scope))

        qty = floor_step(min(requested, cap_qty), spec.size_step, spec.size_place)
        if qty < spec.size_min or qty * price < spec.min_trade_usdt:
            return self._skip_row(
                po, ts, "MIN_SIZE", "add exceeds portfolio gross-leverage budget or exchange minimum"
            )
        new_invalid = pos.invalid
        if po.meta.get("role") == "deferred_add":
            checked = self._validate_deferred_add(po, pos, price, qty)
            if isinstance(checked, tuple):
                return self._skip_row(po, ts, checked[0], checked[1])
            new_invalid = checked

        fee = qty * price * self.taker_fee
        self.cash -= fee
        pos.entry = (pos.qty * pos.entry + qty * price) / (pos.qty + qty)
        pos.qty += qty
        if new_invalid is not None:
            pos.invalid = new_invalid
        self.last_mark[sym] = price
        return self._row(po, ts, sym, side, "ADD", qty, price, o, fee, 0.0, 0.0, pos.trade_id, meta=dict(po.meta))

    def _close_qty(
        self,
        po: _Pending,
        pos: _AcctPosition,
        qty: float,
        ts: int,
        o: float,
        full: bool,
    ) -> dict[str, Any]:
        sym = pos.symbol
        side = "sell" if pos.direction > 0 else "buy"
        price = self._slipped(o, side, sym)
        self._accrue_funding(pos, price, ts)
        pnl = pos.direction * (price - pos.entry) * qty
        fee = qty * price * self.taker_fee
        funding_delta = 0.0
        if full:
            funding_delta = -pos.funding_acc
            self.cash -= pos.funding_acc
            pos.funding_acc = 0.0
        self.cash += pnl - fee
        self._update_peak_cash()
        pos.qty -= qty
        if full:
            self.positions.pop(sym, None)
        self.last_mark[sym] = price
        kind = "LIQUIDATION" if po.meta.get("liquidation") else po.intent.kind.value
        return self._row(po, ts, sym, side, kind, qty, price, o, fee, funding_delta, pnl, pos.trade_id, meta=dict(po.meta))

    def execute_protective_stop(
        self,
        symbol: str,
        ts: int,
        open_price: float,
        high: float,
        low: float,
    ) -> dict[str, Any] | None:
        """Execute intrabar protective stop-market if breached (using adverse open on gaps)."""
        pos = self.positions.get(symbol)
        if pos is None:
            return None
        inv_raw = pos.invalid
        if inv_raw is None or not (math.isfinite(inv_raw) and inv_raw > 0.0):
            raise StrategyExecutionError("active position has no executable protective stop")
        init_r = pos.init_risk if pos.init_risk > 0.0 else abs(pos.entry - inv_raw)
        stop = protective_stop_level(pos.direction, pos.entry, inv_raw, init_r, self.hard_stop_r_mult)
        breached = low <= stop if pos.direction > 0 else high >= stop
        if not breached:
            return None
        reference = min(open_price, stop) if pos.direction > 0 else max(open_price, stop)
        order = OrderIntent(
            kind=OrderKind.EXIT,
            symbol=symbol,
            qty_frac=None,
            reason=f"PROTECTIVE_STOP|15m trigger stop={stop:.8g} ref={reference:.8g} gap={'yes' if reference != stop else 'no'}",
            ref_price=reference,
            ts=ts,
        )
        pending = _Pending(
            intent=order,
            decision_ts=int(pos.decision_ts),
            meta={
                "role": "protective_stop",
                "stop_level": stop,
                "stop_install_ts": int(pos.opened_ts),
                "gap_at_open": reference != stop,
            },
        )
        row = self._close_qty(pending, pos, pos.qty, int(ts), reference, full=True)
        self.ledger.append(row)
        return row

    # -- Mark-to-Market, Funding Accrual, & Liquidation -----------------------

    def mark(self, symbol: str, ts: int, close: float) -> None:
        self.mark_batch({symbol: close}, ts)

    def mark_batch(self, prices: Mapping[str, float], ts: int) -> None:
        """Update marks, accrue funding, and queue forced liquidations if floating loss breaches ``liq_frac``."""
        for symbol, close in prices.items():
            pos = self.positions.get(symbol)
            if pos is not None:
                self._accrue_funding(pos, close, ts)
            self.last_mark[symbol] = close
        equity = self.equity_mtm()
        for sym, pos in list(self.positions.items()):
            price = self.last_mark[sym]
            upnl = pos.direction * (price - pos.entry) * pos.qty
            already_pending = any(po.meta.get("liquidation") for po in self.pending.get(sym, ()))
            if -upnl >= self.liq_frac * equity and not already_pending:
                self.n_liquidations += 1
                self._seq += 1
                fake = OrderIntent(
                    kind=OrderKind.EXIT,
                    symbol=sym,
                    qty_frac=None,
                    reason=f"LIQUIDATION|floating loss {-upnl:.8g} >= {self.liq_frac}*equity {equity:.8g} force market close",
                    ref_price=price,
                    ts=ts,
                )
                self.pending.setdefault(sym, []).append(
                    _Pending(intent=fake, decision_ts=ts, meta={"liquidation": True})
                )

    def _accrue_funding(self, pos: _AcctPosition, price: float, ts: int) -> None:
        dt = ts - pos.last_funding_ts
        if dt <= 0:
            return
        if self.funding_rates:
            root = capacity.symbol_root(pos.symbol)
            entry = self.funding_rates.get(root) if root is not None else None
            if entry is not None:
                times, rates = entry
                lo = bisect.bisect_right(times, pos.last_funding_ts)
                hi = bisect.bisect_right(times, ts)
                if hi > lo:
                    pos.funding_acc += pos.qty * price * sum(rates[lo:hi]) * pos.direction
                pos.last_funding_ts = ts
                return
        pos.funding_acc += pos.qty * price * self.funding_8h * (dt / MS_8H)
        pos.last_funding_ts = ts

    def unrealized(self) -> float:
        return sum(
            pos.direction * (self.last_mark.get(sym, pos.entry) - pos.entry) * pos.qty
            for sym, pos in self.positions.items()
        )

    def funding_accrued(self) -> float:
        return sum(pos.funding_acc for pos in self.positions.values())

    def equity_mtm(self) -> float:
        return self.cash + self.unrealized() - self.funding_accrued()

    def position_of(self, symbol: str) -> _AcctPosition | None:
        return self.positions.get(symbol)

    # -- Ledger Rows ----------------------------------------------------------

    def _next_seq_row(self) -> int:
        self._seq += 1
        return self._seq

    def _row(
        self,
        po: _Pending,
        ts: int,
        sym: str,
        side: str,
        kind: str,
        qty: float,
        price: float,
        open_price: float,
        fee: float,
        funding_delta: float,
        realized_pnl: float,
        trade_id: str,
        used_leverage: float | None = None,
        meta: dict[str, Any] | None = None,
        reason_code: str | None = None,
    ) -> dict[str, Any]:
        return {
            "seq": self._next_seq_row(),
            "ts": int(ts),
            "symbol": sym,
            "side": side,
            "kind": kind,
            "qty": qty,
            "price": price,
            "open_price": open_price,
            "fee": fee,
            "funding_delta": funding_delta,
            "realized_pnl": realized_pnl,
            "decision_ts": int(po.decision_ts),
            "reason_code": reason_code or po.intent.reason.split("|", 1)[0],
            "reason": po.intent.reason,
            "trade_id": trade_id,
            "used_leverage": used_leverage,
            "slippage_cost": qty * abs(price - open_price),
            "cash_after": self.cash,
            "meta": meta or {},
        }

    def _skip_row(
        self,
        po: _Pending,
        ts: int,
        code: str,
        detail: str,
        price: float | None = None,
        qty: float = 0.0,
    ) -> dict[str, Any]:
        self.n_skips[code] = self.n_skips.get(code, 0) + 1
        return {
            "seq": self._next_seq_row(),
            "ts": int(ts),
            "symbol": po.intent.symbol,
            "side": None,
            "kind": "SKIP",
            "qty": qty,
            "price": price,
            "open_price": None,
            "fee": 0.0,
            "funding_delta": 0.0,
            "realized_pnl": 0.0,
            "decision_ts": int(po.decision_ts),
            "reason_code": code,
            "reason": f"{code}|{detail} (intent: {po.intent.reason})",
            "trade_id": None,
            "used_leverage": None,
            "slippage_cost": 0.0,
            "cash_after": self.cash,
            "meta": dict(po.meta),
        }


def floor_step(qty: float, step: float, place: int) -> float:
    """Round quantity down to the contract size step (immune to binary float epsilon drift)."""
    if qty <= 0.0 or step <= 0.0:
        return 0.0
    return round(math.floor(qty / step + _EPS) * step, max(0, int(place)))


__all__ = [
    "CONTRACTS_PATH",
    "CONTRACTS_URL",
    "MS_1H",
    "PRODUCT_TYPE",
    "ROOT",
    "Broker",
    "ContractSpec",
    "OrderIntent",
    "OrderKind",
    "RestingLimitOrder",
    "entry_contract_error",
    "fetch_contract_specs",
    "floor_step",
    "protective_stop_level",
]
