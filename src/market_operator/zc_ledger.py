"""True Single-Ledger Unified Multi-Scale Replay & Backtest Engine for Clean-Map PURE5 Core.

Simulates all enabled zero-clock streams (``breakout_4h``, ``fractal_4h``, ``intraday_1h``,
``spring_4h``, ``spring_1d``) on ONE shared-margin Bitget USDT-perpetual ledger with:
  - Per-symbol mutual exclusion across all timeframes (no conflicting positions)
  - Global, per-stream, and per-asset-class (``crypto`` vs ``rwa``) same-direction caps
  - Universal physical quality gates (K-line continuity/gap check, adverse gap guard & ``Fee/R`` ceiling)
  - Exact Bitget ``floor_step`` sizing, minimum notional, taker fees, slippage & 8h funding
  - Role-matched Stage-1 partial delivery (``0.0``..``1.0``) + Net-of-Fee Break-Even (``BE_FEE``) + monotonic swing trail
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
import csv
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from .broker import ContractSpec, floor_step
from .timeframes import MS_4H, MS_PER_DAY, MS_PER_HOUR
from .zc_config import (
    DEFAULT_ZC_CONFIG,
    ZCConfig,
    ZCStrategyConfig,
    ZCStreamConfig,
    load_zc_config,
    resolve_equity_tier_mult,
    resolve_stream_stage1_frac,
)
from .zc_signals import (
    CleanMacroSnap,
    OhlcBar,
    compute_macro_trend_series,
    cost_to_stop_ok,
    evaluate_kline_quality,
    extract_clean_macro_snaps,
    precompute_zc_clean_plans,
    precompute_zc_fractal_hlbos,
    prepare_zc_series,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EPS = 1e-12


@dataclass(frozen=True)
class ZCStreamInput:
    """Prepared series & precomputed zero-clock event arrays for one active stream."""

    name: str
    timeframe: str
    series_map: Mapping[str, Mapping[str, Any]]
    events_map: Mapping[str, Mapping[str, np.ndarray]]
    risk_frac: float
    max_positions: int
    stage1_partial_frac: float = 0.50
    priority_mult: float = 1.0


@dataclass(frozen=True)
class _PendingEntry:
    score: float
    stream_idx: int
    symbol: str
    direction: int
    kind: int
    sig_close: float
    lvl_log: float
    stop_log: float
    target_log: float
    pool_birth: int
    touches: int


@dataclass
class _OpenPosition:
    stream_idx: int
    symbol: str
    asset_class: str
    direction: int
    kind: int
    touches: int
    qty: float
    entry_px: float
    entry_bar: int
    entry_ts: int
    pool_birth: int
    origin_px: float
    init_stop: float
    stop_px: float
    init_target: float
    target_px: float
    stage1_frac: float = 0.50
    eq_at_open: float = 0.0
    partial_done: bool = False
    partial_bar: int = -1
    partial_px: float = float("nan")
    realized: float = 0.0
    trails: int = 0
    stop_hist: list[tuple[int, float]] | None = None


def _extract_funding_arrays(
    rows: Sequence[Sequence[float]] | None,
) -> tuple[np.ndarray, np.ndarray] | None:
    if not rows:
        return None
    ordered = sorted((int(r[0]), float(r[1])) for r in rows)
    ts_arr = np.array([r[0] for r in ordered], dtype=np.int64)
    rate_arr = np.array([r[1] for r in ordered], dtype=np.float64)
    return ts_arr, rate_arr


def _build_bar_queue(
    streams: Sequence[ZCStreamInput],
    contracts: Mapping[str, ContractSpec],
    eval_start_ms: int | None,
    eval_end_ms: int | None,
) -> dict[int, list[tuple[int, str, int]]]:
    queue: dict[int, list[tuple[int, str, int]]] = defaultdict(list)
    for s_idx, stream in enumerate(streams):
        min_warmup = 30 if stream.timeframe.upper() == "1D" else 80
        syms = sorted(s for s in stream.series_map if s in contracts and s in stream.events_map)
        for sym in syms:
            ts = stream.series_map[sym]["ts"]
            bms = int(stream.series_map[sym]["bar_ms"])
            lo_i = max(min_warmup, int(np.searchsorted(ts, eval_start_ms, side="left")) if eval_start_ms is not None else 0)
            hi_i = int(np.searchsorted(ts, eval_end_ms, side="right")) if eval_end_ms is not None else len(ts)
            for i in range(lo_i, hi_i):
                queue[int(ts[i]) + bms].append((s_idx, sym, i))
    return queue


class _SingleLedgerReplay:
    """Stateful chronological single-ledger broker simulation (nesting depth <= 3)."""

    def __init__(
        self,
        *,
        cfg: ZCConfig,
        streams: Sequence[ZCStreamInput],
        contracts: Mapping[str, ContractSpec],
        funding: Mapping[str, Sequence[Sequence[float]]],
        equity0: float,
        cost_mult: float,
        enforce_cost_gate: bool,
        record_trades: bool,
    ) -> None:
        self.cfg = cfg
        self.streams = streams
        self.contracts = contracts
        self.equity0 = float(equity0)
        self.cash = float(equity0)
        self.fee_rate = float(cfg.execution.taker_fee_rate) * float(cost_mult)
        self.slip_rate = float(cfg.execution.slip_rate) * float(cost_mult)
        self.round_trip_cost = 2.0 * (self.fee_rate + self.slip_rate)
        self.enforce_cost_gate = bool(enforce_cost_gate)
        self.record_trades = bool(record_trades)

        self.positions: dict[str, _OpenPosition] = {}
        self.marks: dict[str, float] = {}
        self.pending: list[_PendingEntry] = []
        self.closed_trades: list[dict[str, Any]] = []
        self.equity_rows: list[tuple[int, float]] = []
        self.total_fees = 0.0
        self.total_funding = 0.0
        self.cost_gate_skips = 0
        self.gap_guard_skips = 0
        self.ac_cap_skips = 0
        self.liquidated = False

        self.fund_idx: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self.fund_ptr: dict[str, int] = {}
        all_syms = {s for st in streams for s in st.series_map if s in contracts}
        for sym in sorted(all_syms):
            arrs = _extract_funding_arrays(funding.get(sym))
            if arrs is not None:
                self.fund_idx[sym] = arrs
                self.fund_ptr[sym] = 0

    def equity(self) -> float:
        mtm = sum(
            p.direction * p.qty * (self.marks.get(sk, p.entry_px) - p.entry_px)
            for sk, p in self.positions.items()
        )
        return self.cash + mtm

    def _close_all(self, sym: str, raw_px: float, exit_bar: int, exit_ts: int, reason: str) -> None:
        p = self.positions.pop(sym)
        fpx = raw_px * (1.0 - self.slip_rate) if p.direction == +1 else raw_px * (1.0 + self.slip_rate)
        pnl = p.direction * p.qty * (fpx - p.entry_px)
        fee = p.qty * fpx * self.fee_rate
        self.cash += pnl - fee
        self.total_fees += fee
        tot_pnl = p.realized + pnl - fee
        self.closed_trades.append({
            "stream": self.streams[p.stream_idx].name,
            "tf": self.streams[p.stream_idx].timeframe,
            "sym": sym,
            "asset_class": p.asset_class,
            "dir": p.direction,
            "kind": p.kind,
            "touches": p.touches,
            "entry_bar": p.entry_bar,
            "exit_bar": exit_bar,
            "entry_ts": p.entry_ts,
            "exit_ts": exit_ts,
            "entry_px": p.entry_px,
            "exit_px": fpx,
            "origin_px": p.origin_px,
            "pool_birth": p.pool_birth,
            "init_stop": p.init_stop,
            "init_target": p.init_target,
            "final_stop": p.stop_px,
            "partial_bar": p.partial_bar,
            "partial_px": p.partial_px,
            "pnl": tot_pnl,
            "ret_frac": tot_pnl / max(p.eq_at_open, 1e-6),
            "reason": reason,
            "trails": p.trails,
            "stop_hist": p.stop_hist if self.record_trades else None,
        })

    def _can_open_caps(self, stream_idx: int, sym: str, direction: int, asset_class: str) -> bool:
        pf = self.cfg.portfolio
        if sym in self.positions or len(self.positions) >= pf.max_total_positions:
            return False
        if sum(1 for p in self.positions.values() if p.direction == direction) >= pf.max_total_same_dir:
            return False
        same_ac = sum(
            1 for p in self.positions.values() if p.direction == direction and p.asset_class == asset_class
        )
        ac_cap = pf.max_same_dir_rwa if asset_class == "rwa" else pf.max_same_dir_crypto
        if same_ac >= ac_cap:
            self.ac_cap_skips += 1
            return False
        stream_cap = self.streams[stream_idx].max_positions
        return sum(1 for p in self.positions.values() if p.stream_idx == stream_idx) < stream_cap

    def _try_open_entry(self, item: _PendingEntry, bar_idx: int) -> None:
        stream = self.streams[item.stream_idx]
        spec = self.contracts[item.symbol]
        if not self._can_open_caps(item.stream_idx, item.symbol, item.direction, spec.asset_class):
            return
        ser = stream.series_map[item.symbol]
        o_i = float(ser["o"][bar_idx])
        ts_i = int(ser["ts"][bar_idx])
        self.marks[item.symbol] = o_i
        stop_px = math.exp(item.stop_log)
        if (item.direction == +1 and o_i <= stop_px) or (item.direction == -1 and o_i >= stop_px):
            return
        max_gap = float(self.cfg.execution.max_adverse_gap_r)
        if max_gap > 0.0:
            r_sig = abs(item.sig_close - stop_px)
            adv = (item.sig_close - o_i) if item.direction == +1 else (o_i - item.sig_close)
            if adv > max_gap * r_sig:
                self.gap_guard_skips += 1
                return
        fill_px = o_i * (1.0 + self.slip_rate) if item.direction == +1 else o_i * (1.0 - self.slip_rate)
        if self.enforce_cost_gate and not cost_to_stop_ok(
            fill_px, stop_px, self.round_trip_cost, self.cfg.quality.max_cost_to_stop_ratio
        ):
            self.cost_gate_skips += 1
            return
        rpu = abs(fill_px - stop_px)
        if rpu <= _EPS:
            return
        eq_now = max(self.equity(), 1e-6)
        pf = self.cfg.portfolio
        eff_rf = stream.risk_frac * resolve_equity_tier_mult(eq_now, pf)
        gross = sum(p.qty * self.marks.get(sk, p.entry_px) for sk, p in self.positions.items())
        rem = max(0.0, pf.max_gross_lev * eq_now - gross)
        tnot = min((eff_rf * eq_now / rpu) * fill_px, pf.max_sym_lev * eq_now, rem)
        qty = floor_step(tnot / fill_px, spec.size_step, spec.size_place)
        min_notional = max(spec.min_trade_usdt, self.cfg.execution.min_notional_usdt)
        if qty < spec.size_min or qty * fill_px < min_notional:
            return
        fee = qty * fill_px * self.fee_rate
        self.cash -= fee
        self.total_fees += fee
        tgt_px = math.exp(item.target_log) if not math.isnan(item.target_log) else float("nan")
        self.positions[item.symbol] = _OpenPosition(
            stream_idx=item.stream_idx,
            symbol=item.symbol,
            asset_class=spec.asset_class,
            direction=item.direction,
            kind=item.kind,
            touches=item.touches,
            qty=qty,
            entry_px=fill_px,
            entry_bar=bar_idx,
            entry_ts=ts_i,
            pool_birth=item.pool_birth,
            origin_px=math.exp(item.lvl_log),
            init_stop=stop_px,
            stop_px=stop_px,
            init_target=tgt_px,
            target_px=tgt_px,
            stage1_frac=float(stream.stage1_partial_frac),
            eq_at_open=eq_now,
            realized=-fee,
            stop_hist=[(bar_idx, stop_px)] if self.record_trades else None,
        )

    def process_pending(self, batch_key: Mapping[tuple[int, str], int]) -> None:
        if not self.pending:
            return
        self.pending.sort(key=lambda x: x.score, reverse=True)
        keep: list[_PendingEntry] = []
        for item in self.pending:
            bar_idx = batch_key.get((item.stream_idx, item.symbol))
            if bar_idx is None:
                keep.append(item)
                continue
            self._try_open_entry(item, bar_idx)
        self.pending = keep

    def _apply_funding(self, sym: str, ts_i: int, bar_end: int, c_i: float) -> None:
        if sym not in self.fund_idx:
            return
        ft, fr = self.fund_idx[sym]
        ptr = self.fund_ptr[sym]
        while ptr < len(ft) and ft[ptr] < ts_i:
            ptr += 1
        while ptr < len(ft) and ft[ptr] <= bar_end:
            pos = self.positions.get(sym)
            if pos is not None:
                fc = -pos.direction * pos.qty * c_i * float(fr[ptr])
                self.cash += fc
                self.total_funding += fc
                pos.realized += fc
            ptr += 1
        self.fund_ptr[sym] = ptr

    def _be_stop_price(self, pos: _OpenPosition) -> float:
        if not self.cfg.strategy.be_include_fees:
            return pos.entry_px
        return pos.entry_px * (1.0 + self.round_trip_cost) if pos.direction == +1 else pos.entry_px * (1.0 - self.round_trip_cost)

    def _try_stage1_partial(
        self,
        pos: _OpenPosition,
        ev: Mapping[str, np.ndarray],
        bar_idx: int,
        o_i: float,
        h_i: float,
        l_i: float,
        bar_end: int,
    ) -> bool:
        """Process Stage-1 partial TP + BE_FEE promotion; return False if position fully closed."""
        if pos.partial_done or math.isnan(pos.target_px):
            return True
        hit = (pos.direction == +1 and h_i >= pos.target_px) or (pos.direction == -1 and l_i <= pos.target_px)
        if not hit:
            return True
        raw_t = max(o_i, pos.target_px) if pos.direction == +1 else min(o_i, pos.target_px)
        if pos.stage1_frac >= 0.999:
            self._close_all(pos.symbol, raw_t, bar_idx, bar_end, "FULL_TP")
            return False
        if pos.stage1_frac > 0.0:
            spec = self.contracts[pos.symbol]
            qh = floor_step(pos.qty * pos.stage1_frac, spec.size_step, spec.size_place)
            if qh >= spec.size_min and (pos.qty - qh) >= spec.size_min:
                fpx = raw_t * (1.0 - self.slip_rate) if pos.direction == +1 else raw_t * (1.0 + self.slip_rate)
                pnl = pos.direction * qh * (fpx - pos.entry_px)
                fee = qh * fpx * self.fee_rate
                self.cash += pnl - fee
                self.total_fees += fee
                pos.qty -= qh
                pos.realized += pnl - fee
                pos.partial_px = fpx
        pos.partial_done = True
        pos.partial_bar = bar_idx
        be_px = self._be_stop_price(pos)
        if (pos.direction == +1 and be_px > pos.stop_px) or (pos.direction == -1 and be_px < pos.stop_px):
            pos.stop_px = be_px
            pos.trails += 1
            if pos.stop_hist is not None:
                pos.stop_hist.append((bar_idx, be_px))
        nxt = float(ev["next_hi"][bar_idx]) if pos.direction == +1 else float(ev["next_lo"][bar_idx])
        pos.target_px = math.exp(nxt) if not math.isnan(nxt) else float("nan")
        return True

    def _try_swing_trail(
        self,
        pos: _OpenPosition,
        ev: Mapping[str, np.ndarray],
        bar_idx: int,
        c_i: float,
    ) -> None:
        pad_m = math.exp(self.cfg.strategy.trail_pad_sig * float(ev["sig"][bar_idx]))
        if pos.direction == +1:
            sw = float(ev["new_swing_lo"][bar_idx])
            if math.isnan(sw):
                return
            spx = math.exp(sw) / pad_m
            if spx > pos.stop_px and spx < c_i:
                pos.stop_px = spx
                pos.trails += 1
                if pos.stop_hist is not None:
                    pos.stop_hist.append((bar_idx, spx))
            return
        sw = float(ev["new_swing_hi"][bar_idx])
        if math.isnan(sw):
            return
        spx = math.exp(sw) * pad_m
        if spx < pos.stop_px and spx > c_i:
            pos.stop_px = spx
            pos.trails += 1
            if pos.stop_hist is not None:
                pos.stop_hist.append((bar_idx, spx))

    def _manage_position(
        self,
        pos: _OpenPosition,
        ev: Mapping[str, np.ndarray],
        bar_idx: int,
        o_i: float,
        h_i: float,
        l_i: float,
        c_i: float,
        bar_end: int,
    ) -> None:
        stopped = (pos.direction == +1 and l_i <= pos.stop_px) or (pos.direction == -1 and h_i >= pos.stop_px)
        if stopped:
            raw_px = min(o_i, pos.stop_px) if pos.direction == +1 else max(o_i, pos.stop_px)
            reason = "STRUCT_STOP" if pos.trails == 0 and not pos.partial_done else "TRAIL_STOP"
            self._close_all(pos.symbol, raw_px, bar_idx, bar_end, reason)
            return
        if not self._try_stage1_partial(pos, ev, bar_idx, o_i, h_i, l_i, bar_end):
            return
        self._try_swing_trail(pos, ev, bar_idx, c_i)

    def step_bar(self, stream_idx: int, sym: str, bar_idx: int, funded_syms: set[str]) -> None:
        stream = self.streams[stream_idx]
        s = stream.series_map[sym]
        ev = stream.events_map[sym]
        o_i, h_i, l_i, c_i = float(s["o"][bar_idx]), float(s["h"][bar_idx]), float(s["l"][bar_idx]), float(s["c"][bar_idx])
        ts_i = int(s["ts"][bar_idx])
        bar_end = ts_i + int(s["bar_ms"])
        self.marks[sym] = c_i

        if sym not in funded_syms:
            funded_syms.add(sym)
            self._apply_funding(sym, ts_i, bar_end, c_i)

        pos = self.positions.get(sym)
        if pos is not None and pos.stream_idx == stream_idx:
            self._manage_position(pos, ev, bar_idx, o_i, h_i, l_i, c_i, bar_end)

        ed = int(ev["entry_dir"][bar_idx])
        if ed != 0 and sym not in self.positions:
            self.pending.append(
                _PendingEntry(
                    score=float(ev["entry_score"][bar_idx]) * float(stream.priority_mult),
                    stream_idx=stream_idx,
                    symbol=sym,
                    direction=ed,
                    kind=int(ev["entry_kind"][bar_idx]),
                    sig_close=c_i,
                    lvl_log=float(ev["entry_lvl"][bar_idx]),
                    stop_log=float(ev["entry_stop"][bar_idx]),
                    target_log=float(ev["entry_target"][bar_idx]),
                    pool_birth=int(ev["entry_pool_birth"][bar_idx]),
                    touches=int(ev["entry_touches"][bar_idx]),
                )
            )


def _compute_metrics(sim: _SingleLedgerReplay) -> dict[str, Any]:
    eq_end = float(sim.equity_rows[-1][1]) if sim.equity_rows else sim.equity0
    ret_pct = (eq_end / max(sim.equity0, _EPS) - 1.0) * 100.0
    eqs = np.array([e for _, e in sim.equity_rows], dtype=np.float64)
    peaks = np.maximum.accumulate(eqs) if len(eqs) else np.array([], dtype=np.float64)
    dd_pct = float(np.max((peaks - eqs) / np.maximum(peaks, _EPS))) * 100.0 if len(eqs) else 0.0

    by_day = {int(t) // MS_PER_DAY: float(e) for t, e in sim.equity_rows}
    days = sorted(by_day)
    drets = np.array(
        [(by_day[days[j]] - by_day[days[j - 1]]) / max(by_day[days[j - 1]], _EPS) for j in range(1, len(days))],
        dtype=np.float64,
    )
    sh = float(np.mean(drets) / np.std(drets) * math.sqrt(365.0)) if len(drets) > 10 and np.std(drets) > _EPS else 0.0

    trades = sim.closed_trades
    wins = [t for t in trades if float(t["pnl"]) > 0.0]
    losses = [t for t in trades if float(t["pnl"]) <= 0.0]
    wr = (len(wins) / len(trades) * 100.0) if trades else 0.0
    pf = (
        sum(float(t["ret_frac"]) for t in wins) / max(abs(sum(float(t["ret_frac"]) for t in losses)), 1e-9)
        if losses
        else 9.9
    )

    max_ls, cur_ls = 0, 0
    for t in trades:
        if float(t["pnl"]) <= 0.0:
            cur_ls += 1
            max_ls = max(max_ls, cur_ls)
        else:
            cur_ls = 0

    rets_sorted = sorted((float(t["ret_frac"]) for t in trades), reverse=True)
    k5 = max(1, math.ceil(0.05 * len(rets_sorted))) if rets_sorted else 0
    drop_top5_ret = (math.prod(max(1.0 + r, 0.01) for r in rets_sorted[k5:]) - 1.0) * 100.0 if rets_sorted else 0.0

    by_q: dict[str, float] = defaultdict(float)
    for t in trades:
        dt = datetime.fromtimestamp(int(t["exit_ts"]) / 1000.0, tz=UTC)
        by_q[f"{dt.year}Q{(dt.month - 1) // 3 + 1}"] += float(t["ret_frac"])

    by_stream: dict[str, dict[str, Any]] = {}
    for st in sim.streams:
        sub = [t for t in trades if t["stream"] == st.name]
        w_s = sum(1 for t in sub if float(t["pnl"]) > 0.0)
        by_stream[st.name] = {
            "tf": st.timeframe,
            "n": len(sub),
            "wr": round(w_s / len(sub) * 100.0, 1) if sub else 0.0,
            "pnl": round(sum(float(t["pnl"]) for t in sub), 2),
        }

    by_side: dict[str, dict[str, Any]] = {}
    for label, d_val in (("LONG", +1), ("SHORT", -1)):
        sub = [t for t in trades if int(t["dir"]) == d_val]
        w_d = [t for t in sub if float(t["pnl"]) > 0.0]
        l_d = [t for t in sub if float(t["pnl"]) <= 0.0]
        by_side[label] = {
            "n": len(sub),
            "wr": round(len(w_d) / len(sub) * 100.0, 1) if sub else 0.0,
            "pf": round(sum(float(t["ret_frac"]) for t in w_d) / max(abs(sum(float(t["ret_frac"]) for t in l_d)), 1e-9), 2) if l_d else 9.9,
            "pnl": round(sum(float(t["pnl"]) for t in sub), 2),
        }

    open_list = [
        {
            "stream": sim.streams[p.stream_idx].name,
            "tf": sim.streams[p.stream_idx].timeframe,
            "sym": sk,
            "dir": p.direction,
            "kind": p.kind,
            "entry_ts": p.entry_ts,
            "entry_px": p.entry_px,
            "mark_px": sim.marks.get(sk, p.entry_px),
            "stop_px": p.stop_px,
            "partial_done": p.partial_done,
            "mtm_pnl": p.realized + p.direction * p.qty * (sim.marks.get(sk, p.entry_px) - p.entry_px),
        }
        for sk, p in sim.positions.items()
    ]
    return {
        "eq": eq_end,
        "ret": ret_pct,
        "dd": dd_pct,
        "sh": sh,
        "n": len(trades),
        "wr": wr,
        "pf": pf,
        "max_ls": max_ls,
        "drop_top5_ret": drop_top5_ret,
        "total_fees": sim.total_fees,
        "total_funding": sim.total_funding,
        "cost_gate_skips": sim.cost_gate_skips,
        "gap_guard_skips": sim.gap_guard_skips,
        "ac_cap_skips": sim.ac_cap_skips,
        "by_stream": by_stream,
        "by_side": by_side,
        "quarterly_pnl": {k: round(v, 2) for k, v in sorted(by_q.items())},
        "positive_quarters": sum(1 for v in by_q.values() if v > 0.0),
        "total_quarters": len(by_q),
        "liquidated": sim.liquidated,
        "trades": trades,
        "open_positions": open_list,
    }


def run_zc_unified_replay(
    *,
    cfg: ZCConfig,
    streams: Sequence[ZCStreamInput],
    contracts: Mapping[str, ContractSpec],
    funding: Mapping[str, Sequence[Sequence[float]]] | None = None,
    equity0: float | None = None,
    eval_start_ms: int | None = None,
    eval_end_ms: int | None = None,
    cost_mult: float = 1.0,
    enforce_cost_gate: bool = True,
    record_trades: bool = False,
    maint_margin_rate: float = 0.005,
) -> dict[str, Any]:
    """Run true single-ledger chronological replay across all provided zero-clock streams."""
    eq0 = float(cfg.runtime.paper_initial_equity if equity0 is None else equity0)
    queue = _build_bar_queue(streams, contracts, eval_start_ms, eval_end_ms)
    sim = _SingleLedgerReplay(
        cfg=cfg,
        streams=streams,
        contracts=contracts,
        funding=funding or {},
        equity0=eq0,
        cost_mult=cost_mult,
        enforce_cost_gate=enforce_cost_gate,
        record_trades=record_trades,
    )
    last_bucket = -1
    sorted_moments = sorted(queue)
    for moment in sorted_moments:
        batch = queue[moment]
        batch_key = {(s_idx, sym): bar_idx for s_idx, sym, bar_idx in batch}
        sim.process_pending(batch_key)
        funded_syms: set[str] = set()
        for s_idx, sym, bar_idx in batch:
            sim.step_bar(s_idx, sym, bar_idx, funded_syms)
        eq_now = sim.equity()
        gross_now = sum(p.qty * sim.marks.get(sk, p.entry_px) for sk, p in sim.positions.items())
        if gross_now > 0.0 and eq_now <= gross_now * maint_margin_rate:
            sim.liquidated = True
            sim.cash = 0.0
            sim.positions.clear()
            sim.equity_rows.append((moment, 0.0))
            break
        bucket = moment // MS_4H
        if bucket != last_bucket:
            sim.equity_rows.append((moment, eq_now))
            last_bucket = bucket
    if not sim.liquidated:
        sim.equity_rows.append((sorted_moments[-1] if sorted_moments else 0, sim.equity()))
    return _compute_metrics(sim)


# ---------------------------------------------------------------------------
# Historical CSV Dataset Loader & Production Backtest Entrypoint
# ---------------------------------------------------------------------------


def load_csv_bars(path: Path) -> list[OhlcBar]:
    """Load ascending ``(ts, open, high, low, close, volume)`` tuples from a raw CSV."""
    with path.open("r", encoding="utf-8", newline="") as fh:
        return [
            (
                int(row["ts"]),
                float(row["open"]),
                float(row["high"]),
                float(row["low"]),
                float(row["close"]),
                float(row["volume"]),
            )
            for row in csv.DictReader(fh)
        ]


def load_repo_contracts_and_funding(
    data_dir: Path,
    symbols: Sequence[str],
) -> tuple[dict[str, ContractSpec], dict[str, list[tuple[int, float]]]]:
    """Load Bitget ``contracts.json`` specs and historical ``funding/<SYM>.csv`` rows."""
    contracts_path = data_dir / "contracts.json"
    entries: dict[str, Any] = {}
    if contracts_path.exists():
        raw_doc = json.loads(contracts_path.read_text(encoding="utf-8"))
        entries = raw_doc.get("entries") or {}
    contracts: dict[str, ContractSpec] = {}
    for sym in symbols:
        ent = entries.get(sym)
        if isinstance(ent, Mapping) and isinstance(ent.get("raw"), Mapping):
            contracts[sym] = ContractSpec.from_entry(ent["raw"])
        else:
            contracts[sym] = ContractSpec(sym, 0.001, 0.001, 3, 4, 5.0, False)

    funding: dict[str, list[tuple[int, float]]] = {}
    fdir = data_dir / "raw" / "funding"
    if fdir.exists():
        for sym in symbols:
            fp = fdir / f"{sym}.csv"
            if not fp.exists():
                continue
            with fp.open("r", encoding="utf-8", newline="") as fh:
                funding[sym] = [(int(r["funding_time"]), float(r["funding_rate"])) for r in csv.DictReader(fh)]
    return contracts, funding


def _load_tf_series(
    raw_dir: Path,
    suffix: str,
    bar_ms: int,
    cfg: ZCConfig,
    *,
    min_bars: int,
    enforce_quality: bool,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    series_map: dict[str, dict[str, Any]] = {}
    rejected: dict[str, str] = {}
    for path in sorted(raw_dir.glob(f"*_{suffix}.csv")):
        sym = path.name[: -(len(suffix) + 5)]
        ser = prepare_zc_series(load_csv_bars(path), bar_ms)
        if enforce_quality:
            ok, why, _ = evaluate_kline_quality(
                ser["o"], ser["h"], ser["l"], ser["c"], cfg.quality, min_bars=min_bars
            )
            if not ok:
                rejected[sym] = why
                continue
        series_map[sym] = ser
    return series_map, rejected


def _build_single_stream(
    sc: ZCStreamConfig,
    st: ZCStrategyConfig,
    *,
    s4h: Mapping[str, dict[str, Any]],
    s1h: Mapping[str, dict[str, Any]],
    s1d: Mapping[str, dict[str, Any]],
    plans_4h: Mapping[str, Mapping[str, dict[str, np.ndarray]]],
    snaps_1d: Mapping[str, list[CleanMacroSnap]],
    snaps_4h: Mapping[str, list[CleanMacroSnap]],
) -> ZCStreamInput | None:
    s1_frac = resolve_stream_stage1_frac(sc, st)
    if sc.name == "breakout_4h":
        ev = {sym: plans_4h[sym]["breakout"] for sym in plans_4h}
        return ZCStreamInput(sc.name, sc.timeframe, s4h, ev, sc.risk_frac, sc.max_positions, s1_frac, sc.priority_mult)
    if sc.name == "spring_4h":
        ev = {sym: plans_4h[sym]["spring"] for sym in plans_4h}
        return ZCStreamInput(sc.name, sc.timeframe, s4h, ev, sc.risk_frac, sc.max_positions, s1_frac, sc.priority_mult)
    if sc.name == "fractal_4h":
        ev = {
            sym: precompute_zc_fractal_hlbos(
                s["o"], s["h"], s["l"], s["c"], s["ts"], snaps_1d[sym],
                require_open_air=True, min_rd_sig=0.8, min_space_ratio=1.3,
                stop_cushion_sig=st.fractal_stop_cushion_sig, sub_swing_sig=st.fractal_sub_swing_sig,
            )
            for sym, s in s4h.items()
            if sym in snaps_1d
        }
        return ZCStreamInput(sc.name, sc.timeframe, s4h, ev, sc.risk_frac, sc.max_positions, s1_frac, sc.priority_mult)
    if sc.name == "intraday_1h":
        ev = {
            sym: precompute_zc_fractal_hlbos(
                s["o"], s["h"], s["l"], s["c"], s["ts"], snaps_4h[sym],
                require_open_air=False, min_rd_sig=0.6, min_space_ratio=1.2,
                stop_cushion_sig=st.fractal_stop_cushion_sig, sub_swing_sig=st.fractal_sub_swing_sig,
            )
            for sym, s in s1h.items()
            if sym in snaps_4h
        }
        return ZCStreamInput(sc.name, sc.timeframe, s1h, ev, sc.risk_frac, sc.max_positions, s1_frac, sc.priority_mult)
    if sc.name == "spring_1d":
        ev = {
            sym: precompute_zc_clean_plans(s["o"], s["h"], s["l"], s["c"], s["v"], s["ts"], st)["spring"]
            for sym, s in s1d.items()
        }
        return ZCStreamInput(sc.name, sc.timeframe, s1d, ev, sc.risk_frac, sc.max_positions, s1_frac, sc.priority_mult)
    return None


def _build_enabled_streams(
    cfg: ZCConfig,
    s4h: Mapping[str, dict[str, Any]],
    s1h: Mapping[str, dict[str, Any]],
    s1d: Mapping[str, dict[str, Any]],
) -> list[ZCStreamInput]:
    st = cfg.strategy
    active = cfg.enabled_streams()
    names = {sc.name for sc in active}

    tr_1d = {
        sym: compute_macro_trend_series(s["o"], s["h"], s["l"], s["c"], s["ts"], MS_PER_DAY, birth_swing_sig=st.birth_swing_sig)
        for sym, s in s1d.items()
    }
    plans_4h: dict[str, dict[str, dict[str, np.ndarray]]] = {}
    if "breakout_4h" in names or "spring_4h" in names:
        plans_4h = {
            sym: precompute_zc_clean_plans(
                s["o"], s["h"], s["l"], s["c"], s["v"], s["ts"], st,
                macro_tr_pair=tr_1d.get(sym),
                spring_require_htf=st.spring_4h_require_htf,
            )
            for sym, s in s4h.items()
        }

    snaps_1d = {
        sym: extract_clean_macro_snaps(
            s["o"], s["h"], s["l"], s["c"], s["v"], s["ts"], MS_PER_DAY,
            cfg=st, min_prom=st.fractal_1d_min_prom, require_cluster=False, open_air_sig=st.open_air_sig,
        )
        for sym, s in s1d.items()
    } if "fractal_4h" in names else {}

    snaps_4h = {
        sym: extract_clean_macro_snaps(
            s["o"], s["h"], s["l"], s["c"], s["v"], s["ts"], MS_4H,
            cfg=st, min_prom=st.fractal_1h_min_prom, require_cluster=st.fractal_1h_only_clusters, open_air_sig=0.0,
        )
        for sym, s in s4h.items()
    } if "intraday_1h" in names else {}

    out: list[ZCStreamInput] = []
    for sc in active:
        built = _build_single_stream(
            sc, st, s4h=s4h, s1h=s1h, s1d=s1d, plans_4h=plans_4h, snaps_1d=snaps_1d, snaps_4h=snaps_4h
        )
        if built is not None:
            out.append(built)
    return out


def run_zc_historical_backtest(
    cfg: ZCConfig | None = None,
    *,
    config_path: str | Path = DEFAULT_ZC_CONFIG,
    profile: str | None = None,
    data_dir: Path | None = None,
    equity0: float | None = None,
    cost_mult: float = 1.0,
    eval_start_ms: int | None = None,
    eval_end_ms: int | None = None,
    enforce_kline_quality: bool = True,
    enforce_cost_gate: bool = True,
) -> dict[str, Any]:
    """Run an end-to-end zero-clock historical backtest from ``data/raw/*.csv``."""
    resolved_cfg = cfg if cfg is not None else load_zc_config(config_path, profile=profile)
    ddir = Path(data_dir) if data_dir is not None else (_REPO_ROOT / "data")
    raw_dir = ddir / "raw"
    q = resolved_cfg.quality
    s4h, rej_4h = _load_tf_series(raw_dir, "4h", MS_4H, resolved_cfg, min_bars=q.min_history_bars_4h, enforce_quality=enforce_kline_quality)
    s1h, _ = _load_tf_series(raw_dir, "1h", MS_PER_HOUR, resolved_cfg, min_bars=q.min_history_bars_1h, enforce_quality=enforce_kline_quality)
    s1d, _ = _load_tf_series(raw_dir, "1d", MS_PER_DAY, resolved_cfg, min_bars=q.min_history_bars_1d, enforce_quality=enforce_kline_quality)

    all_syms = sorted(set(s4h) | set(s1h) | set(s1d))
    contracts, funding = load_repo_contracts_and_funding(ddir, all_syms)
    streams = _build_enabled_streams(resolved_cfg, s4h, s1h, s1d)
    res = run_zc_unified_replay(
        cfg=resolved_cfg,
        streams=streams,
        contracts=contracts,
        funding=funding,
        equity0=equity0,
        eval_start_ms=eval_start_ms,
        eval_end_ms=eval_end_ms,
        cost_mult=cost_mult,
        enforce_cost_gate=enforce_cost_gate,
    )
    res["profile"] = resolved_cfg.profile
    res["symbols_4h"] = len(s4h)
    res["symbols_1h"] = len(s1h)
    res["symbols_1d"] = len(s1d)
    res["rejected_4h"] = rej_4h
    return res


def format_zc_backtest_summary(res: Mapping[str, Any], *, equity0: float, cost_mult: float) -> str:
    """Format a concise human-readable report for ``mo zc-backtest``."""
    by_side = res.get("by_side") or {}
    long_d = by_side.get("LONG") or {}
    short_d = by_side.get("SHORT") or {}
    lines = [
        f"=== Market Operator v8.0 Clean-Map PURE5 Backtest ({res.get('profile')}) ===",
        f"Capital  : {equity0:.2f}U -> {float(res['eq']):.2f}U ({float(res['ret']):+.1f}%) | Cost={cost_mult:.2f}x | Liq={'YES' if res.get('liquidated') else 'NO'}",
        (
            f"Risk     : MaxDD={float(res['dd']):.1f}% | Sharpe={float(res['sh']):+.2f} "
            f"| PF_r={float(res['pf']):.2f} | MaxLossStreak={int(res['max_ls'])}"
        ),
        (
            f"Trades   : n={int(res['n'])} | WR={float(res['wr']):.1f}% "
            f"| GeoDrop5%={float(res['drop_top5_ret']):+.1f}% "
            f"| Quarters={int(res['positive_quarters'])}/{int(res['total_quarters'])}"
        ),
        (
            f"Symmetry : LONG n={int(long_d.get('n') or 0)} WR={float(long_d.get('wr') or 0.0):.1f}% PF={float(long_d.get('pf') or 0.0):.2f} "
            f"| SHORT n={int(short_d.get('n') or 0)} WR={float(short_d.get('wr') or 0.0):.1f}% PF={float(short_d.get('pf') or 0.0):.2f}"
        ),
        (
            f"Gates    : 1D={int(res.get('symbols_1d') or 0)} 4H={int(res.get('symbols_4h') or 0)} 1H={int(res.get('symbols_1h') or 0)} "
            f"| CostSkips={int(res.get('cost_gate_skips') or 0)} | GapSkips={int(res.get('gap_guard_skips') or 0)} "
            f"| AcCapSkips={int(res.get('ac_cap_skips') or 0)}"
        ),
        "",
        "Streams:",
    ]
    for sname, sdoc in (res.get("by_stream") or {}).items():
        lines.append(
            f"  - {sname:15s} ({sdoc['tf']!s:3s}) | n={int(sdoc['n']):3d} "
            f"| WR={float(sdoc['wr']):4.1f}% | PnL={float(sdoc['pnl']):+8.2f}U"
        )
    return "\n".join(lines)


__all__ = [
    "ZCStreamInput",
    "format_zc_backtest_summary",
    "load_csv_bars",
    "load_repo_contracts_and_funding",
    "run_zc_historical_backtest",
    "run_zc_unified_replay",
]
