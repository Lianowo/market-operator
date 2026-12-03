"""Two-Independent-Sub-Ledger Causal Replay Engine (`dual_ledger.py`).

Eliminates slot & margin contention completely by running two 100% orthogonal 50/50 sub-ledgers:
  - Sub-Ledger A (`kinetic`): 50% equity, own `Broker`, pure 3-Primitive breakout (+3R or Half-BE split).
  - Sub-Ledger B (`elastic`): 50% equity, own `Broker`, high-win-rate with-trend panic-dip harvest (+1R).

Zero imports from legacy strategy modules (`structure`, `level`, `events`, `hypothesis`,
`routing`, `position`, `trigger`, `scenario`, `campaign`, `replay`, `engine`).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
import math
import statistics
from typing import Any

import numpy as np

from . import sessions
from .broker import Broker, ContractSpec, OrderIntent, OrderKind, RestingLimitOrder
from .dual_config import DualCoreConfig, DualExecutionConfig, DualStrategyParams, SubLedgerConfig
from .dual_signals import (
    CoreSignal,
    compute_conviction_multiplier,
    evaluate_elastic_signal,
    prepare_ohlc_series,
    scan_cascade_signals,
    scan_cohesive_leader_lag_signals,
    scan_kinetic_signals,
)


def _quarter_str(ts_ms: int) -> str:
    d = datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=timezone.utc)
    return f"{d.year}Q{(d.month - 1) // 3 + 1}"


def reconstruct_ledger_trades(
    ledger: Sequence[Mapping[str, Any]],
    seg_bounds: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate raw `Broker` ledger fills (`OPEN` / `LIMIT_FILL` / `REDUCE` / `EXIT` / `LIQUIDATION`)."""
    by_tid: dict[str, dict[str, Any]] = {}
    order_tids: list[str] = []

    for r in ledger:
        kind = r.get("kind")
        if kind not in ("OPEN", "LIMIT_FILL", "ADD", "REDUCE", "EXIT", "LIQUIDATION"):
            continue
        tid = r.get("trade_id")
        if not tid:
            continue
        tid_s = str(tid)
        sym = str(r["symbol"])
        ts = int(r["ts"])
        dec_ts = int(r.get("decision_ts") or ts)
        fee = float(r.get("fee") or 0.0)
        fund = float(r.get("funding_delta") or 0.0)
        pnl = float(r.get("realized_pnl") or 0.0)
        meta = r.get("meta") or {}

        if tid_s not in by_tid:
            if kind not in ("OPEN", "LIMIT_FILL"):
                continue
            d = 1 if r.get("side") == "buy" else -1
            in_seg = True
            if seg_bounds and sym in seg_bounds:
                bnd = seg_bounds[sym]
                ts_lo, ts_hi = bnd.get("ts_lo"), bnd.get("ts_hi")
                if ts_lo is not None and dec_ts < int(ts_lo):
                    in_seg = False
                if ts_hi is not None and dec_ts > int(ts_hi):
                    in_seg = False
            by_tid[tid_s] = {
                "trade_id": tid_s,
                "symbol": sym,
                "sub_ledger": str(meta.get("sub_ledger") or meta.get("setup") or "core"),
                "direction": int(meta.get("direction", d)),
                "open_ts": ts,
                "decision_ts": dec_ts,
                "entry_price": float(r["price"]),
                "open_qty": float(r["qty"]),
                "risk_usdt": float(meta.get("risk_usdt") or 0.0),
                "gross_pnl": 0.0,
                "fees": fee,
                "funding": fund,
                "net_pnl": -fee + fund,
                "closed": False,
                "exit_ts": None,
                "exit_reason_code": None,
                "in_segment_open": in_seg,
            }
            order_tids.append(tid_s)
        else:
            rec = by_tid[tid_s]
            rec["gross_pnl"] += pnl
            rec["fees"] += fee
            rec["funding"] += fund
            rec["net_pnl"] += pnl - fee + fund
            if kind in ("EXIT", "LIQUIDATION") or bool(meta.get("full_close")):
                rec["closed"] = True
                rec["exit_ts"] = ts
                rec["exit_reason_code"] = str(r.get("reason_code") or kind)

    return [by_tid[k] for k in order_tids]


def _summarize_equity_and_trades(
    *,
    name: str,
    equity0: float,
    equity_rows: Sequence[tuple[int, float, float]],
    trades: Sequence[Mapping[str, Any]],
    contracts: Mapping[str, ContractSpec],
    n_liquidations: int,
) -> dict[str, Any]:
    closed = [t for t in trades if t.get("in_segment_open", True) and t.get("closed")]
    wins = [t for t in closed if float(t["net_pnl"]) > 0.0]
    rs = [float(t["net_pnl"]) / float(t["risk_usdt"]) for t in closed if float(t.get("risk_usdt") or 0.0) > 1e-9]
    r_pf = sum(x for x in rs if x > 0) / max(sum(-x for x in rs if x < 0), 1e-9)
    rs_no10 = sorted(rs)[:-10] if len(rs) > 20 else rs
    no10_pf = sum(x for x in rs_no10 if x > 0) / max(sum(-x for x in rs_no10 if x < 0), 1e-9)

    ll = cur_l = 0
    q_r: dict[str, list[float]] = defaultdict(list)
    for t in sorted(closed, key=lambda x: (int(x["exit_ts"] or 0), str(x["trade_id"]))):
        pnl = float(t["net_pnl"])
        ru = float(t.get("risk_usdt") or 0.0)
        if ru > 1e-9:
            q_r[_quarter_str(int(t["open_ts"]))].append(pnl / ru)
        if pnl <= 0.0:
            cur_l += 1
            ll = max(ll, cur_l)
        else:
            cur_l = 0

    eq_end = float(equity_rows[-1][1]) if equity_rows else equity0
    cash_end = float(equity_rows[-1][2]) if equity_rows else equity0
    pk_m = pk_c = equity0
    dd_m = dd_c = 0.0
    by_day: dict[int, float] = {}
    for ts_m, mtm, csh in equity_rows:
        pk_m = max(pk_m, mtm)
        if pk_m > 0.0:
            dd_m = max(dd_m, (pk_m - mtm) / pk_m)
        pk_c = max(pk_c, csh)
        if pk_c > 0.0:
            dd_c = max(dd_c, (pk_c - csh) / pk_c)
        by_day[int(ts_m) // 86_400_000] = mtm

    days = sorted(by_day.keys())
    daily_rets: dict[int, float] = {}
    for k, dy in enumerate(days):
        prev_eq = by_day[days[k - 1]] if k > 0 else equity0
        daily_rets[dy] = (by_day[dy] - prev_eq) / max(prev_eq, 1e-9)
    dr_vals = list(daily_rets.values())
    sharpe = (
        (statistics.mean(dr_vals) / statistics.stdev(dr_vals) * math.sqrt(365.0))
        if len(dr_vals) > 8 and statistics.stdev(dr_vals) > 0.0
        else 0.0
    )

    q_sum = {q: round(sum(vs), 1) for q, vs in sorted(q_r.items())}
    rwa_closed = sum(1 for t in closed if t["symbol"] in contracts and contracts[t["symbol"]].is_rwa)

    return {
        "name": name,
        "equity0": round(equity0, 2),
        "eq": round(eq_end, 2),
        "cash": round(cash_end, 2),
        "mult": round(eq_end / max(equity0, 1e-9), 2),
        "cash_pct": round((cash_end / max(equity0, 1e-9) - 1.0) * 100.0, 2),
        "dd_cash": round(dd_c * 100.0, 2),
        "dd_mtm": round(dd_m * 100.0, 2),
        "sharpe": round(sharpe, 2),
        "n": len(closed),
        "n_all": len(trades),
        "n_rwa": rwa_closed,
        "wr": round((len(wins) / len(closed) * 100.0) if closed else 0.0, 1),
        "sum_r": round(sum(rs), 1),
        "mean_r": round(statistics.mean(rs), 3) if rs else 0.0,
        "r_pf": round(r_pf, 2),
        "no10_pf": round(no10_pf, 2),
        "ll": ll,
        "liq": int(n_liquidations),
        "q_pos": f"{sum(1 for v in q_sum.values() if v > 0)}/{len(q_sum)}",
        "quarters": q_sum,
        "_daily_rets": daily_rets,
    }


def _arm_take_profits(
    broker: Broker,
    sym: str,
    spec: ContractSpec,
    pos: Any,
    sub_name: str,
    strat: DualStrategyParams,
    ts_i: int,
    bms: int,
    is_rwa: bool,
) -> None:
    """Arm native resting TP limit order(s) immediately upon position open."""
    d_o = int(pos.direction)
    expiry_mult = 5 if is_rwa else 1

    if sub_name == "elastic":
        exp_ts = ts_i + int(strat.elastic_max_hold) * bms * expiry_mult
        tp_px = float(pos.entry) + d_o * float(strat.elastic_tp_r) * float(pos.init_risk)
        broker.resting.setdefault(sym, []).append(
            RestingLimitOrder(
                direction=-d_o,
                limit_price=tp_px,
                armed_at_ts=int(pos.decision_ts),
                expiry_ts=exp_ts,
                maker=True,
                symbol=sym,
                role="reduce",
                reason=f"ELASTIC_TP_{strat.elastic_tp_r:.1f}R",
                reduce_qty=float(pos.qty),
                qty_frac_snap=1.0,
                meta={"execution_step_ms": bms, "execution_not_before": ts_i, "leg": "tp1"},
            )
        )
        return

    # Sub-Ledger A (`kinetic`): single full TP (`tp1_frac >= 1.0`) OR 2-leg Half-BE split
    exp_ts = ts_i + int(strat.kinetic_max_hold) * bms * expiry_mult
    tp1_frac = float(strat.kinetic_tp1_frac)
    if tp1_frac >= 0.999:
        tp_px = float(pos.entry) + d_o * float(strat.kinetic_rr) * float(pos.init_risk)
        broker.resting.setdefault(sym, []).append(
            RestingLimitOrder(
                direction=-d_o,
                limit_price=tp_px,
                armed_at_ts=int(pos.decision_ts),
                expiry_ts=exp_ts,
                maker=True,
                symbol=sym,
                role="reduce",
                reason=f"KINETIC_TP_{strat.kinetic_rr:.1f}R",
                reduce_qty=float(pos.qty),
                qty_frac_snap=1.0,
                meta={"execution_step_ms": bms, "execution_not_before": ts_i, "leg": "tp_full"},
            )
        )
        return

    q1 = round(float(pos.qty) * tp1_frac, spec.size_place)
    q1 = max(spec.size_min, min(float(pos.qty), q1))
    q2 = max(0.0, float(pos.qty) - q1)
    tp1_px = float(pos.entry) + d_o * float(strat.kinetic_tp1_r) * float(pos.init_risk)
    broker.resting.setdefault(sym, []).append(
        RestingLimitOrder(
            direction=-d_o,
            limit_price=tp1_px,
            armed_at_ts=int(pos.decision_ts),
            expiry_ts=exp_ts,
            maker=True,
            symbol=sym,
            role="reduce",
            reason=f"KINETIC_TP1_{strat.kinetic_tp1_r:.1f}R",
            reduce_qty=q1,
            qty_frac_snap=tp1_frac,
            meta={"execution_step_ms": bms, "execution_not_before": ts_i, "leg": "tp1"},
        )
    )
    if q2 >= spec.size_min and float(strat.kinetic_rr) > float(strat.kinetic_tp1_r):
        tp2_px = float(pos.entry) + d_o * float(strat.kinetic_rr) * float(pos.init_risk)
        broker.resting.setdefault(sym, []).append(
            RestingLimitOrder(
                direction=-d_o,
                limit_price=tp2_px,
                armed_at_ts=int(pos.decision_ts),
                expiry_ts=exp_ts,
                maker=True,
                symbol=sym,
                role="reduce",
                reason=f"KINETIC_TP2_{strat.kinetic_rr:.1f}R",
                reduce_qty=q2,
                qty_frac_snap=1.0 - tp1_frac,
                meta={"execution_step_ms": bms, "execution_not_before": ts_i, "leg": "tp2"},
            )
        )


def run_single_subledger_replay(
    series_map: Mapping[str, Mapping[str, Any]],
    contracts: Mapping[str, ContractSpec],
    sub_cfg: SubLedgerConfig,
    strat: DualStrategyParams,
    exec_cfg: DualExecutionConfig,
    *,
    equity0: float,
    segment: str = "full",
    dev_frac: float = 0.70,
    eval_start_ms: int | None = None,
    eval_end_ms: int | None = None,
    cost_mult: float = 1.0,
    funding_rates: Mapping[str, Any] | None = None,
    slippage_by_symbol: Mapping[str, float] | None = None,
    session_block_fn: Callable[..., str | None] | None = None,
) -> dict[str, Any]:
    """Run ONE self-contained `Broker` sub-ledger (`kinetic` or `elastic`) strictly causally."""
    if sub_cfg.name not in ("kinetic", "elastic"):
        raise ValueError(f"Unsupported sub-ledger name: {sub_cfg.name!r}")

    block_fn = session_block_fn or sessions.block_reason
    seg_bounds: dict[str, dict[str, Any]] = {}
    bar_events: dict[int, list[tuple[str, int]]] = defaultdict(list)
    k_cache: dict[str, dict[int, list[CoreSignal]]] = {}

    min_warmup = max(
        strat.win_imp + 2,
        (max(strat.elastic_slow_horizons) + 2) if strat.elastic_slow_horizons else 45,
    )
    asset_classes = {contracts[s].asset_class for s in series_map if s in contracts}
    eff_max_per_ac = sub_cfg.max_positions if len(asset_classes) <= 1 else sub_cfg.max_per_ac

    for sym, s in series_map.items():
        ts = s["ts"]
        n = len(ts)
        bms = int(s["bar_ms"])
        if eval_start_ms is not None:
            lo_i = int(np.searchsorted(ts, eval_start_ms, side="left"))
            hi_i = int(np.searchsorted(ts, eval_end_ms, side="right")) if eval_end_ms is not None else n
        else:
            b = max(1, min(n - 1, int(n * dev_frac)))
            lo_i, hi_i = (0, b) if segment == "dev" else ((b, n) if segment == "test" else (0, n))
        lo_i = max(min_warmup, lo_i)
        if lo_i >= hi_i - 1:
            continue
        seg_bounds[sym] = {"lo": lo_i, "hi": hi_i, "ts_lo": int(ts[lo_i]), "ts_hi": int(ts[hi_i - 1])}
        for i in range(lo_i, hi_i):
            bar_events[int(ts[i]) + bms].append((sym, i))
        if sub_cfg.name == "kinetic":
            k_cache[sym] = scan_kinetic_signals(s, strat)

    broker = Broker(
        equity=equity0,
        risk_frac=sub_cfg.risk_frac,
        leverage_cap=exec_cfg.leverage_cap,
        taker_fee=exec_cfg.taker_fee,
        maker_fee=exec_cfg.maker_fee,
        slippage_per_side=exec_cfg.slippage_per_side,
        funding_per_8h=exec_cfg.funding_per_8h,
        cost_multiplier=cost_mult,
        contracts=dict(contracts),
        funding_rates=dict(funding_rates) if funding_rates else None,
        slippage_by_symbol=dict(slippage_by_symbol) if slippage_by_symbol else None,
        portfolio_stop_risk_frac=sub_cfg.portfolio_stop_risk_frac,
        directional_stop_risk_frac=sub_cfg.directional_stop_risk_frac,
        dynamic_risk_tiers=list(sub_cfg.dynamic_risk_tiers) if sub_cfg.dynamic_risk_tiers else None,
        capacity_mode="cash_net_admission",
        drawdown_throttle=False,
        hard_stop_r_mult=1.0,
    )

    latest_idx: dict[str, int] = {}
    pos_meta: dict[str, dict[str, Any]] = {}
    equity_rows: list[tuple[int, float, float]] = []
    timeline = sorted(bar_events.keys())
    max_hold = int(strat.kinetic_max_hold) if sub_cfg.name == "kinetic" else int(strat.elastic_max_hold)

    for moment in timeline:
        batch = bar_events[moment]
        marks: dict[str, float] = {}

        # Phase 1: Bar Open fills -> Protective Stop (ALWAYS FIRST!) -> Native TP Limit -> Timeout
        for sym, i in batch:
            s = series_map[sym]
            ts_i = int(s["ts"][i])
            bms = int(s["bar_ms"])
            o_i, h_i, l_i, c_i = float(s["o"][i]), float(s["h"][i]), float(s["l"][i]), float(s["c"][i])
            latest_idx[sym] = i
            is_rwa = bool(contracts[sym].is_rwa)
            if is_rwa and not bool(s["active_mask"][i]):
                marks[sym] = c_i
                continue

            for r in broker.on_bar_open(sym, ts_i, o_i, mic_only=False):
                k = r.get("kind")
                if k == "OPEN":
                    pos = broker.position_of(sym)
                    if pos is not None:
                        pos_meta[sym] = {"bars_held": 0, "tp1_hit": False}
                        _arm_take_profits(broker, sym, contracts[sym], pos, sub_cfg.name, strat, ts_i, bms, is_rwa)
                elif k in ("EXIT", "LIQUIDATION"):
                    pos_meta.pop(sym, None)
                    if sym in broker.resting:
                        broker.cancel_resting(sym, ts_i, reason_code="POSITION_CLOSED", detail="closed on open")

            # Conservative intrabar rule: Protective Stop ALWAYS executes BEFORE Take Profit
            if broker.execute_protective_stop(sym, ts_i, o_i, h_i, l_i) is not None:
                pos_meta.pop(sym, None)
                if sym in broker.resting:
                    broker.cancel_resting(sym, ts_i, reason_code="POSITION_CLOSED", detail="stopped intrabar")

            if broker.position_of(sym) is not None and sym in broker.resting:
                for lr in broker.on_15m_bar(sym, ts_i, o_i, h_i, l_i, c_i):
                    if lr.get("kind") == "LIMIT_FILL":
                        pos_now = broker.position_of(sym)
                        if pos_now is None:
                            pos_meta.pop(sym, None)
                        elif sub_cfg.name == "kinetic" and (lr.get("meta") or {}).get("leg") == "tp1" and sym in pos_meta:
                            pos_meta[sym]["tp1_hit"] = True
                            if strat.kinetic_stop_shift_r is not None:
                                d_l = int(pos_now.direction)
                                cand = float(pos_now.entry) + d_l * float(strat.kinetic_stop_shift_r) * float(pos_now.init_risk)
                                if (d_l > 0 and pos_now.invalid < cand) or (d_l < 0 and pos_now.invalid > cand):
                                    broker.update_protective_invalid(sym, cand)

            pos = broker.position_of(sym)
            if pos is not None and sym in pos_meta and i + 1 < len(s["ts"]):
                pm = pos_meta[sym]
                pm["bars_held"] += 1
                has_exit = any(po.intent.kind is OrderKind.EXIT for po in broker.pending.get(sym, ()))
                if not has_exit and pm["bars_held"] >= max_hold:
                    reason = "KINETIC_TIMEOUT" if sub_cfg.name == "kinetic" else "ELASTIC_TIMEOUT"
                    broker.submit(OrderIntent(OrderKind.EXIT, sym, 1.0, reason, c_i, ts_i), decision_ts=ts_i)

            marks[sym] = c_i

        if marks:
            broker.mark_batch(marks, moment)
        for s_c in list(pos_meta.keys()):
            if broker.position_of(s_c) is None:
                pos_meta.pop(s_c, None)

        eq_mtm = broker.equity_mtm()
        equity_rows.append((moment, eq_mtm, float(broker.cash)))
        if eq_mtm <= 1.0:
            break

        # Phase 2: Entry Admission strictly isolated to this Sub-Ledger
        n_open = len(broker.positions) + sum(
            1 for pend in broker.pending.values() if any(p.intent.kind is OrderKind.OPEN for p in pend)
        )
        if n_open >= sub_cfg.max_positions:
            continue

        xs_rank: dict[str, float] = {}
        if sub_cfg.name == "kinetic":
            by_ac_ret: dict[str, list[tuple[str, float]]] = defaultdict(list)
            for s_k, idx_k in latest_idx.items():
                by_ac_ret[contracts[s_k].asset_class].append((s_k, float(series_map[s_k]["ret30"][idx_k])))
            for _ac, pairs in by_ac_ret.items():
                m = len(pairs)
                if m >= 4:
                    pairs.sort(key=lambda x: x[1])
                    for r_i, (s_k, _v) in enumerate(pairs):
                        xs_rank[s_k] = r_i / (m - 1)
                else:
                    for s_k, _v in pairs:
                        xs_rank[s_k] = 0.5

        cands: list[tuple[float, str, CoreSignal, str]] = []
        for sym, i in batch:
            if sym in broker.positions or sym in broker.pending:
                continue
            s = series_map[sym]
            if contracts[sym].is_rwa and not bool(s["active_mask"][i]):
                continue
            if i + 1 >= len(s["ts"]):
                continue
            bnd = seg_bounds[sym]
            if not (bnd["lo"] <= i < bnd["hi"]):
                continue

            if sub_cfg.name == "kinetic":
                sigs = k_cache[sym].get(i, ())
            else:
                el_sig = evaluate_elastic_signal(s, i, strat)
                sigs = (el_sig,) if el_sig is not None else ()

            if not sigs:
                continue

            if contracts[sym].is_rwa:
                hist = s["bars"][max(0, i - 30) : i]
                if block_fn(True, sym, moment, s["bars"][i], history=hist) is not None:
                    continue

            sym_slip = (
                float(slippage_by_symbol[sym])
                if (slippage_by_symbol and sym in slippage_by_symbol)
                else exec_cfg.slippage_per_side
            )
            rt_cost = 2.0 * (exec_cfg.taker_fee + sym_slip) * cost_mult

            for sg in sigs:
                risk_px = sg.direction * (sg.ref_price - sg.stop_price)
                if sg.stop_price <= 0.0 or risk_px < strat.min_stop_cost_mult * rt_cost * sg.ref_price:
                    continue
                if sub_cfg.name == "kinetic":
                    xs_al = xs_rank.get(sym, 0.5) if sg.direction > 0 else (1.0 - xs_rank.get(sym, 0.5))
                    prio = sg.priority + 0.5 * xs_al
                else:
                    prio = sg.priority
                cands.append((prio, sym, sg, contracts[sym].asset_class))

        if not cands:
            continue
        cands.sort(key=lambda x: (-x[0], x[1]))

        ac_cnt: Counter = Counter()
        ac_dir_cnt: Counter = Counter()
        for sp, pp in broker.positions.items():
            ac_p = contracts[sp].asset_class
            ac_cnt[ac_p] += 1
            ac_dir_cnt[(ac_p, int(pp.direction))] += 1
        for sp, pend in broker.pending.items():
            for po in pend:
                if po.intent.kind is OrderKind.OPEN:
                    ac_p = contracts[sp].asset_class
                    ac_cnt[ac_p] += 1
                    ac_dir_cnt[(ac_p, int(po.direction))] += 1

        slots_left = sub_cfg.max_positions - n_open
        for _prio, sym, sg, ac in cands:
            if slots_left <= 0:
                break
            if ac_cnt[ac] >= eff_max_per_ac or ac_dir_cnt[(ac, sg.direction)] >= sub_cfg.max_same_dir_per_ac:
                continue
            if sym in broker.positions or sym in broker.pending:
                continue
            broker.submit(
                OrderIntent(OrderKind.OPEN, sym, None, f"DUAL|{sub_cfg.name}", sg.ref_price, sg.decision_ts),
                decision_ts=sg.decision_ts,
                direction=sg.direction,
                invalid=sg.stop_price,
                event_id=sub_cfg.name,
                meta={"direction": sg.direction, "sub_ledger": sub_cfg.name, "setup": sub_cfg.name},
            )
            ac_cnt[ac] += 1
            ac_dir_cnt[(ac, sg.direction)] += 1
            slots_left -= 1

    trades = reconstruct_ledger_trades(broker.ledger, seg_bounds)
    summary = _summarize_equity_and_trades(
        name=sub_cfg.name,
        equity0=equity0,
        equity_rows=equity_rows,
        trades=trades,
        contracts=contracts,
        n_liquidations=broker.n_liquidations,
    )
    summary["equity_rows"] = equity_rows
    summary["trades"] = trades
    summary["ledger"] = list(broker.ledger)
    return summary


def run_dual_subledger_replay(
    series_map: Mapping[str, Mapping[str, Any]],
    contracts: Mapping[str, ContractSpec],
    cfg: DualCoreConfig,
    *,
    elastic_series_map: Mapping[str, Mapping[str, Any]] | None = None,
    equity0: float = 500.0,
    segment: str = "full",
    dev_frac: float = 0.70,
    eval_start_ms: int | None = None,
    eval_end_ms: int | None = None,
    cost_mult: float = 1.0,
    funding_rates: Mapping[str, Any] | None = None,
    slippage_by_symbol: Mapping[str, float] | None = None,
    session_block_fn: Callable[..., str | None] | None = None,
) -> dict[str, Any]:
    """Run BOTH completely independent 50/50 Orthogonal Sub-Ledgers in parallel and merge their curve."""
    eq_kin0 = float(equity0) * float(cfg.kinetic.weight)
    eq_el0 = float(equity0) * float(cfg.elastic.weight)

    res_kin = run_single_subledger_replay(
        series_map, contracts, cfg.kinetic, cfg.strategy, cfg.execution,
        equity0=eq_kin0, segment=segment, dev_frac=dev_frac,
        eval_start_ms=eval_start_ms, eval_end_ms=eval_end_ms, cost_mult=cost_mult,
        funding_rates=funding_rates, slippage_by_symbol=slippage_by_symbol,
        session_block_fn=session_block_fn,
    )
    res_el = run_single_subledger_replay(
        elastic_series_map if elastic_series_map is not None else series_map,
        contracts, cfg.elastic, cfg.strategy, cfg.execution,
        equity0=eq_el0, segment=segment, dev_frac=dev_frac,
        eval_start_ms=eval_start_ms, eval_end_ms=eval_end_ms, cost_mult=cost_mult,
        funding_rates=funding_rates, slippage_by_symbol=slippage_by_symbol,
        session_block_fn=session_block_fn,
    )

    map_k = {int(t): (float(e), float(c)) for t, e, c in res_kin["equity_rows"]}
    map_e = {int(t): (float(e), float(c)) for t, e, c in res_el["equity_rows"]}
    all_ts = sorted(set(map_k.keys()) | set(map_e.keys()))
    cur_k = (eq_kin0, eq_kin0)
    cur_e = (eq_el0, eq_el0)
    combined_rows: list[tuple[int, float, float]] = []
    for ts_m in all_ts:
        if ts_m in map_k:
            cur_k = map_k[ts_m]
        if ts_m in map_e:
            cur_e = map_e[ts_m]
        combined_rows.append((ts_m, cur_k[0] + cur_e[0], cur_k[1] + cur_e[1]))

    combined_trades = list(res_kin["trades"]) + list(res_el["trades"])
    combined = _summarize_equity_and_trades(
        name=f"dual_core:{cfg.profile}",
        equity0=equity0,
        equity_rows=combined_rows,
        trades=combined_trades,
        contracts=contracts,
        n_liquidations=res_kin["liq"] + res_el["liq"],
    )

    dk = res_kin.pop("_daily_rets", {})
    de = res_el.pop("_daily_rets", {})
    combined.pop("_daily_rets", None)
    common_days = sorted(set(dk.keys()) & set(de.keys()))
    sub_corr = 0.0
    if len(common_days) >= 10:
        xk = np.array([dk[d] for d in common_days], dtype=np.float64)
        xe = np.array([de[d] for d in common_days], dtype=np.float64)
        sk, se = float(np.std(xk)), float(np.std(xe))
        if sk > 1e-12 and se > 1e-12:
            sub_corr = float(np.mean((xk - np.mean(xk)) * (xe - np.mean(xe))) / (sk * se))

    combined["subledger_daily_corr"] = round(sub_corr, 3)
    combined["sub_ledgers"] = {
        "kinetic": {k: v for k, v in res_kin.items() if k not in ("equity_rows", "trades", "ledger")},
        "elastic": {k: v for k, v in res_el.items() if k not in ("equity_rows", "trades", "ledger")},
    }
    combined["equity_rows"] = combined_rows
    combined["trades"] = combined_trades
    return combined


def run_unified_multipillar_replay(
    series_by_sleeve: Mapping[str, Mapping[str, Mapping[str, Any]]],
    contracts: Mapping[str, ContractSpec],
    cfg: DualCoreConfig,
    *,
    equity0: float = 500.0,
    segment: str = "full",
    dev_frac: float = 0.70,
    eval_start_ms: int | None = None,
    eval_end_ms: int | None = None,
    cost_mult: float = 1.0,
    funding_rates: Mapping[str, Any] | None = None,
    slippage_by_symbol: Mapping[str, float] | None = None,
    session_block_fn: Callable[..., str | None] | None = None,
    single_acct_dedup: bool = True,
) -> dict[str, Any]:
    """Run v3.0 Unified-Collateral Multi-Pillar Replay inside ONE real `Broker` (100% live Bitget parity).

    All active orthogonal sleeves (`kinetic`, `leader_lag`, `elastic_fast`, `elastic_slow`) size
    against 100% of total account equity (zero capital dilution!) while enforcing 100% independent
    per-sleeve slot budgets, monotonic HWM tier scaling, real combined margin/leverage/stop-risk
    caps, and strict intrabar Stop-Before-TP ordering.
    """
    block_fn = session_block_fn or sessions.block_reason
    strat = cfg.strategy
    exec_cfg = cfg.execution
    sleeves = [sl for sl in cfg.active_sleeves() if sl.name in series_by_sleeve and series_by_sleeve[sl.name]]
    if not sleeves:
        raise ValueError("No active sleeves with series data supplied to run_unified_multipillar_replay")

    v_contracts: dict[str, ContractSpec] = {}
    v_series: dict[str, Mapping[str, Any]] = {}
    v_real_sym: dict[str, str] = {}
    v_slv: dict[str, str] = {}
    slv_cfg: dict[str, SubLedgerConfig] = {sl.name: sl for sl in sleeves}
    seg_bounds: dict[str, dict[str, Any]] = {}
    bar_events: dict[int, list[tuple[str, int]]] = defaultdict(list)
    ac_by_slv: dict[str, set[str]] = defaultdict(set)

    k_cache: dict[str, dict[int, list[CoreSignal]]] = {}
    ll_cache: dict[str, dict[int, list[CoreSignal]]] = {}
    cas_cache: dict[str, dict[int, list[CoreSignal]]] = {}

    min_warmup = max(
        int(strat.ll_corr_win) + 2,
        int(strat.win_imp) + 2,
        (max(strat.elastic_slow_horizons) + 2) if strat.elastic_slow_horizons else 45,
    )

    for sl in sleeves:
        sname = sl.name
        skind = sl.kind or sname
        smap = series_by_sleeve[sname]
        if skind == "leader_lag":
            ac_map = {sym: contracts[sym].asset_class for sym in smap if sym in contracts}
            raw_ll = scan_cohesive_leader_lag_signals(smap, ac_map, strat, latest_only=False)
            for sym, mp in raw_ll.items():
                ll_cache[f"{sname}::{sym}"] = mp

        for sym, s in smap.items():
            if sym not in contracts:
                continue
            vsym = f"{sname}::{sym}"
            ts = s["ts"]
            n = len(ts)
            bms = int(s["bar_ms"])
            if eval_start_ms is not None:
                lo_i = int(np.searchsorted(ts, eval_start_ms, side="left"))
                hi_i = int(np.searchsorted(ts, eval_end_ms, side="right")) if eval_end_ms is not None else n
            else:
                b = max(1, min(n - 1, int(n * dev_frac)))
                lo_i, hi_i = (0, b) if segment == "dev" else ((b, n) if segment == "test" else (0, n))
            lo_i = max(min_warmup, lo_i)
            if lo_i >= hi_i - 1:
                continue
            spec = contracts[sym]
            v_contracts[vsym] = replace(spec, symbol=vsym)
            v_series[vsym] = s
            v_real_sym[vsym] = sym
            v_slv[vsym] = sname
            ac_by_slv[sname].add(spec.asset_class)
            seg_bounds[vsym] = {"lo": lo_i, "hi": hi_i, "ts_lo": int(ts[lo_i]), "ts_hi": int(ts[hi_i - 1])}
            for i in range(lo_i, hi_i):
                bar_events[int(ts[i]) + bms].append((vsym, i))
            if skind == "kinetic":
                k_cache[vsym] = scan_kinetic_signals(s, strat)
            elif skind == "cascade":
                cas_cache[vsym] = scan_cascade_signals(s, strat)

    base_ref_risk = max(float(sl.risk_frac) for sl in sleeves)
    v_slip = (
        {vsym: float(slippage_by_symbol[v_real_sym[vsym]]) for vsym in v_contracts if v_real_sym[vsym] in slippage_by_symbol}
        if slippage_by_symbol
        else None
    )
    v_fund = (
        {vsym: funding_rates[v_real_sym[vsym]] for vsym in v_contracts if v_real_sym[vsym] in funding_rates}
        if funding_rates
        else None
    )

    broker = Broker(
        equity=equity0,
        risk_frac=base_ref_risk,
        leverage_cap=exec_cfg.leverage_cap,
        taker_fee=exec_cfg.taker_fee,
        maker_fee=exec_cfg.maker_fee,
        slippage_per_side=exec_cfg.slippage_per_side,
        funding_per_8h=exec_cfg.funding_per_8h,
        cost_multiplier=cost_mult,
        contracts=v_contracts,
        funding_rates=v_fund,
        slippage_by_symbol=v_slip,
        portfolio_stop_risk_frac=cfg.unified_portfolio_stop_risk_frac,
        directional_stop_risk_frac=cfg.unified_directional_stop_risk_frac,
        capacity_mode="cash_net_admission",
        drawdown_throttle=False,
        hard_stop_r_mult=1.0,
    )

    latest_idx_by_slv: dict[str, dict[str, int]] = defaultdict(dict)
    pos_meta: dict[str, dict[str, Any]] = {}
    equity_rows: list[tuple[int, float, float]] = []
    peak_cash = float(equity0)
    timeline = sorted(bar_events.keys())

    def _sleeve_tp_and_hold(sl: SubLedgerConfig) -> tuple[float, int]:
        sk = sl.kind or sl.name
        if sk == "kinetic":
            return float(sl.tp_r if sl.tp_r is not None else strat.kinetic_rr), int(sl.max_hold if sl.max_hold is not None else strat.kinetic_max_hold)
        if sk == "leader_lag":
            return float(sl.tp_r if sl.tp_r is not None else strat.ll_tp_r), int(sl.max_hold if sl.max_hold is not None else strat.ll_max_hold)
        if sk == "cascade":
            return float(sl.tp_r if sl.tp_r is not None else strat.cascade_tp_r), int(sl.max_hold if sl.max_hold is not None else strat.cascade_max_hold)
        return float(sl.tp_r if sl.tp_r is not None else strat.elastic_tp_r), int(sl.max_hold if sl.max_hold is not None else strat.elastic_max_hold)

    for moment in timeline:
        batch = bar_events[moment]
        marks: dict[str, float] = {}

        for vsym, i in batch:
            s = v_series[vsym]
            sname = v_slv[vsym]
            sl = slv_cfg[sname]
            skind = sl.kind or sname
            ts_i = int(s["ts"][i])
            bms = int(s["bar_ms"])
            o_i, h_i, l_i, c_i = float(s["o"][i]), float(s["h"][i]), float(s["l"][i]), float(s["c"][i])
            if skind == "kinetic":
                latest_idx_by_slv[sname][vsym] = i
            is_rwa = bool(v_contracts[vsym].is_rwa)
            if is_rwa and not bool(s["active_mask"][i]):
                marks[vsym] = c_i
                continue

            tp_r_v, max_hold_v = _sleeve_tp_and_hold(sl)
            for r in broker.on_bar_open(vsym, ts_i, o_i, mic_only=False):
                k = r.get("kind")
                if k == "OPEN":
                    pos = broker.position_of(vsym)
                    if pos is not None:
                        pos_meta[vsym] = {"bars_held": 0}
                        d_o = int(pos.direction)
                        exp_ts = ts_i + max_hold_v * bms * (5 if is_rwa else 1)
                        tp_px = float(pos.entry) + d_o * tp_r_v * float(pos.init_risk)
                        broker.resting.setdefault(vsym, []).append(
                            RestingLimitOrder(
                                direction=-d_o, limit_price=tp_px, armed_at_ts=int(pos.decision_ts),
                                expiry_ts=exp_ts, maker=True, symbol=vsym, role="reduce",
                                reason=f"{sname.upper()}_TP_{tp_r_v:.1f}R", reduce_qty=float(pos.qty),
                                qty_frac_snap=1.0,
                                meta={"execution_step_ms": bms, "execution_not_before": ts_i, "leg": "tp_full"},
                            )
                        )
                elif k in ("EXIT", "LIQUIDATION"):
                    pos_meta.pop(vsym, None)
                    if vsym in broker.resting:
                        broker.cancel_resting(vsym, ts_i, reason_code="POSITION_CLOSED", detail="closed on open")

            # Conservative intrabar rule: Protective Stop ALWAYS executes BEFORE Take Profit
            if broker.execute_protective_stop(vsym, ts_i, o_i, h_i, l_i) is not None:
                pos_meta.pop(vsym, None)
                if vsym in broker.resting:
                    broker.cancel_resting(vsym, ts_i, reason_code="POSITION_CLOSED", detail="stopped intrabar")

            if broker.position_of(vsym) is not None and vsym in broker.resting:
                for lr in broker.on_15m_bar(vsym, ts_i, o_i, h_i, l_i, c_i):
                    if lr.get("kind") == "LIMIT_FILL" and broker.position_of(vsym) is None:
                        pos_meta.pop(vsym, None)

            pos = broker.position_of(vsym)
            if pos is not None and vsym in pos_meta and i + 1 < len(s["ts"]):
                pm = pos_meta[vsym]
                pm["bars_held"] += 1
                has_exit = any(po.intent.kind is OrderKind.EXIT for po in broker.pending.get(vsym, ()))
                if not has_exit and pm["bars_held"] >= max_hold_v:
                    broker.submit(OrderIntent(OrderKind.EXIT, vsym, 1.0, f"{sname.upper()}_TIMEOUT", c_i, ts_i), decision_ts=ts_i)

            marks[vsym] = c_i

        if marks:
            broker.mark_batch(marks, moment)
        peak_cash = max(peak_cash, float(broker.cash))

        tier_mult = 1.0
        if cfg.unified_tiers_scale:
            tier_mult = float(cfg.unified_tiers_scale[-1][1])
            for cap_eq, m_v in cfg.unified_tiers_scale:
                if peak_cash < float(cap_eq):
                    tier_mult = float(m_v)
                    break

        xs_rank: dict[str, float] = {}
        for _sname, idx_map in latest_idx_by_slv.items():
            by_ac_ret: dict[str, list[tuple[str, float]]] = defaultdict(list)
            for vs, idx in idx_map.items():
                by_ac_ret[v_contracts[vs].asset_class].append((vs, float(v_series[vs]["ret30"][idx])))
            for _ac, pairs in by_ac_ret.items():
                pairs.sort(key=lambda x: x[1])
                m = len(pairs)
                for ri, (vs, _) in enumerate(pairs):
                    xs_rank[vs] = ri / max(m - 1, 1)

        cands_by_slv: dict[str, list[tuple[float, str, CoreSignal, int]]] = defaultdict(list)
        for vsym, i in batch:
            if vsym in broker.positions or vsym in broker.pending:
                continue
            if i + 1 >= seg_bounds[vsym]["hi"]:
                continue
            s = v_series[vsym]
            sname = v_slv[vsym]
            skind = slv_cfg[sname].kind or sname
            spec = v_contracts[vsym]
            sym = v_real_sym[vsym]
            if spec.is_rwa and not bool(s["active_mask"][i]):
                continue

            if skind == "kinetic":
                sigs: Sequence[CoreSignal] = k_cache.get(vsym, {}).get(i, ())
            elif skind == "leader_lag":
                sigs = ll_cache.get(vsym, {}).get(i, ())
            elif skind == "cascade":
                sigs = cas_cache.get(vsym, {}).get(i, ())
            else:
                es = evaluate_elastic_signal(s, i, strat)
                sigs = (es,) if es is not None else ()
            if not sigs:
                continue

            if spec.is_rwa:
                hist = s["bars"][max(0, i - 30) : i]
                if block_fn(True, sym, moment, s["bars"][i], history=hist) is not None:
                    continue

            sym_slip = (
                float(slippage_by_symbol[sym])
                if (slippage_by_symbol and sym in slippage_by_symbol)
                else exec_cfg.slippage_per_side
            )
            rt_cost = 2.0 * (exec_cfg.taker_fee + sym_slip) * cost_mult
            for sg in sigs:
                risk_px = sg.direction * (sg.ref_price - sg.stop_price)
                if sg.stop_price <= 0.0 or risk_px < strat.min_stop_cost_mult * rt_cost * sg.ref_price:
                    continue
                if skind == "kinetic":
                    xs_al = xs_rank.get(vsym, 0.5) if sg.direction > 0 else (1.0 - xs_rank.get(vsym, 0.5))
                    prio = sg.priority + 0.5 * xs_al
                else:
                    prio = sg.priority
                cands_by_slv[sname].append((prio, vsym, sg, i))

        live_sym_dir: set[tuple[str, int]] = set()
        if single_acct_dedup:
            for ps, pp in broker.positions.items():
                live_sym_dir.add((v_real_sym[ps], int(pp.direction)))
            for ps, pl in broker.pending.items():
                for po in pl:
                    if po.intent.kind is OrderKind.OPEN and po.direction is not None:
                        live_sym_dir.add((v_real_sym[ps], int(po.direction)))

        for sl in sleeves:
            sname = sl.name
            cands = cands_by_slv.get(sname)
            if not cands:
                continue
            cands.sort(key=lambda x: (-x[0], x[1]))
            ac_cnt: Counter = Counter()
            ac_dir: Counter = Counter()
            eng_open = 0
            for ps, pp in broker.positions.items():
                if v_slv[ps] == sname:
                    eng_open += 1
                    ac_cnt[v_contracts[ps].asset_class] += 1
                    ac_dir[(v_contracts[ps].asset_class, int(pp.direction))] += 1
            for ps, pl in broker.pending.items():
                if v_slv[ps] == sname:
                    for po in pl:
                        if po.intent.kind is OrderKind.OPEN and po.direction is not None:
                            eng_open += 1
                            ac_cnt[v_contracts[ps].asset_class] += 1
                            ac_dir[(v_contracts[ps].asset_class, int(po.direction))] += 1

            eff_per_ac = sl.max_positions if len(ac_by_slv[sname]) <= 1 else sl.max_per_ac
            slots_left = sl.max_positions - eng_open
            size_mult = (float(sl.risk_frac) * tier_mult) / max(base_ref_risk, 1e-12)
            skind = sl.kind or sname

            for _prio, vsym, sg, _i in cands:
                if slots_left <= 0:
                    break
                ac = v_contracts[vsym].asset_class
                if ac_cnt[ac] >= eff_per_ac or ac_dir[(ac, sg.direction)] >= sl.max_same_dir_per_ac:
                    continue
                if vsym in broker.positions or vsym in broker.pending:
                    continue
                if single_acct_dedup and (v_real_sym[vsym], sg.direction) in live_sym_dir:
                    continue
                conv = compute_conviction_multiplier(skind, sg, strat)
                broker.submit(
                    OrderIntent(OrderKind.OPEN, vsym, None, f"UNI|{sname}", sg.ref_price, sg.decision_ts),
                    decision_ts=sg.decision_ts,
                    direction=sg.direction,
                    invalid=sg.stop_price,
                    event_id=sname,
                    meta={"direction": sg.direction, "sub_ledger": sname, "setup": sname, "size_mult": size_mult * conv},
                )
                ac_cnt[ac] += 1
                ac_dir[(ac, sg.direction)] += 1
                if single_acct_dedup:
                    live_sym_dir.add((v_real_sym[vsym], sg.direction))
                slots_left -= 1

        equity_rows.append((moment, broker.equity_mtm(), broker.cash))

    trades = reconstruct_ledger_trades(broker.ledger, seg_bounds=seg_bounds)
    summary = _summarize_equity_and_trades(
        name=f"unified_quad:{cfg.profile}",
        equity0=equity0,
        equity_rows=equity_rows,
        trades=trades,
        contracts=v_contracts,
        n_liquidations=broker.n_liquidations,
    )
    summary.pop("_daily_rets", None)
    by_slv: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        if t.get("in_segment_open", True) and t.get("closed"):
            by_slv[str(t["sub_ledger"])].append(t)
    summary["sleeves"] = {
        sl.name: {
            "n": len(by_slv.get(sl.name, ())),
            "wr": round(
                sum(1 for x in by_slv.get(sl.name, ()) if float(x["net_pnl"]) > 0.0)
                / max(len(by_slv.get(sl.name, ())), 1)
                * 100.0,
                1,
            ),
            "net_pnl": round(sum(float(x["net_pnl"]) for x in by_slv.get(sl.name, ())), 2),
        }
        for sl in sleeves
    }
    summary["equity_rows"] = equity_rows
    summary["trades"] = trades
    summary["ledger"] = list(broker.ledger)
    return summary
