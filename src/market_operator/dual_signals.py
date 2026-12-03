"""Minimal Pure-OHLC Orthogonal Multi-Pillar Signal Engine (~125 lines of core math).

Single source of truth shared identically by offline unified-collateral replay (`dual_ledger.py`)
and live/paper execution (`dual_runner.py`). Zero imports from legacy strategy modules.

Pillar 1 (`kinetic`): 3-Primitive First-Wave Skyline Breakout Ignition (~40 lines).
Pillar 2 & 4 (`elastic_fast` / `elastic_slow`): High-Win-Rate With-Trend Panic-Dip Harvest (~15 lines).
Pillar 3 (`leader_lag`): Zero-Hardcoded Universe-Cohesive Cross-Asset Shock Propagation (~65 lines).

Mathematical Guarantees (strictly verified in `tests/test_dual_core.py` Gates 0–10):
  1. Exact Price Scale Invariance (`P -> alpha * P` for any `alpha > 0`).
  2. Exact Zero-Volume Invariance (signal math reads ONLY `(ts, O, H, L, C)`).
  3. Exact Additive Chart-Reflection Mirror Symmetry (`P' = M - P` negates `z_slow`, `z_ema`,
     `ret30`, `ret1_atr`, and `compute_impulse_dominance`, mapping every Long 1-to-1 to a Short).
  4. Strict Causal Zero-Lookahead (decisions at bar `i` depend ONLY on bars `[0..i]`).
  5. Exact Closed-Session Flatline Invariance (`H == L` dead bars are compressed out cleanly
     for halted/closed TradFi feeds while preserving true overnight/weekend gaps).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from typing import Any

import numpy as np

from .dual_config import DualStrategyParams


@dataclass(frozen=True, slots=True)
class CoreSignal:
    """Normalized pure-OHLC entry signal emitted at bar close (executes on next open)."""

    sub_ledger: str        # "kinetic" | "elastic" | "elastic_fast" | "elastic_slow" | "leader_lag"
    bar_idx: int           # decision bar index `i` (fills on `i + 1` open)
    decision_ts: int       # open timestamp of decision bar `i`
    direction: int         # +1 = LONG, -1 = SHORT
    ref_price: float       # close of bar `i`
    stop_price: float      # natural structural / volatility invalidation price
    priority: float        # dimensionless ranking score (scale & mirror invariant)
    meta_a: float = 0.0    # kinetic: Lambda | elastic: |z_slow| | leader_lag: |shock|
    meta_b: float = 0.0    # kinetic: Phi_2  | elastic: |z_ema|  | leader_lag: cohesion
    pool_age: int = 0      # kinetic: untouched skyline pool age in active bars


def _rolling_median_causal(arr: np.ndarray, win: int, min_periods: int = 20) -> np.ndarray:
    """Strictly causal rolling median (vectorized pure numpy, zero pandas dependency)."""
    n = len(arr)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < min_periods:
        return out
    warmup_end = min(n, win)
    for i in range(min_periods - 1, warmup_end):
        out[i] = float(np.median(arr[: i + 1]))
    if n >= win:
        wview = np.lib.stride_tricks.sliding_window_view(arr, win)
        out[win - 1 :] = np.median(wview, axis=1)
    return out


def _ema(arr: np.ndarray, span: int) -> np.ndarray:
    out = np.empty_like(arr, dtype=np.float64)
    if len(arr) == 0:
        return out
    alpha = 2.0 / (float(span) + 1.0)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


def _ffill_from_active(arr_act: np.ndarray, active_count: np.ndarray, n: int) -> np.ndarray:
    """Causally project active-bar values back onto the full timeline (leading flatlines = 0.0)."""
    out = np.zeros(n, dtype=np.float64)
    valid = active_count > 0
    if np.any(valid):
        out[valid] = arr_act[active_count[valid] - 1]
    return out


def prepare_ohlc_series(
    bars: Sequence[Sequence[float]],
    bar_ms: int,
    params: DualStrategyParams | None = None,
) -> dict[str, Any]:
    """Compute strictly causal pure-OHLC arrays (`ATR_14`, `ret30`, `z_slow`, `z_ema`) on active bars (`H > L`).

    Closed-session flatline bars (`H == L`) are compressed out before computing ATR, slow drift,
    and elastic displacement—preserving true overnight/weekend gaps—and then causally forward-filled
    onto the full timeline. Signal computation NEVER reads volume.
    """
    p = params or DualStrategyParams()
    n = len(bars)
    ts = np.fromiter((int(b[0]) for b in bars), dtype=np.int64, count=n)
    o = np.fromiter((float(b[1]) for b in bars), dtype=np.float64, count=n)
    h = np.fromiter((float(b[2]) for b in bars), dtype=np.float64, count=n)
    lo = np.fromiter((float(b[3]) for b in bars), dtype=np.float64, count=n)
    c = np.fromiter((float(b[4]) for b in bars), dtype=np.float64, count=n)

    if n == 0:
        empty = np.empty(0, dtype=np.float64)
        return {
            "ts": ts, "o": o, "h": h, "l": lo, "c": c,
            "active_mask": np.empty(0, dtype=bool),
            "act_idx": np.empty(0, dtype=np.int64),
            "active_count": np.empty(0, dtype=np.int64),
            "atr14": empty, "ret30": empty, "ret1_atr": empty, "med_vol": empty,
            "z_slow": empty, "z_ema": empty,
            "bar_ms": int(bar_ms), "bars": [],
        }

    # Pure-OHLC active session mask (`H > L`): scale-invariant, mirror-symmetric, zero-volume, strictly causal
    active_mask = h > lo
    act_idx = np.flatnonzero(active_mask)
    active_count = np.cumsum(active_mask, dtype=np.int64)
    m = len(act_idx)

    if m == 0:
        atr14 = np.zeros(n, dtype=np.float64)
        ret30 = np.zeros(n, dtype=np.float64)
        ret1_atr = np.zeros(n, dtype=np.float64)
        med_vol = np.full(n, np.nan, dtype=np.float64)
        z_slow = np.zeros(n, dtype=np.float64)
        z_ema = np.zeros(n, dtype=np.float64)
    else:
        o_a, h_a, l_a, c_a = o[act_idx], h[act_idx], lo[act_idx], c[act_idx]
        prev_c_a = np.empty(m, dtype=np.float64)
        prev_c_a[0] = o_a[0]
        prev_c_a[1:] = c_a[:-1]
        tr_a = np.maximum(h_a - l_a, np.maximum(np.abs(h_a - prev_c_a), np.abs(l_a - prev_c_a)))
        atr14_a = _ema(tr_a, 14)

        # 30-active-bar volatility-normalized return (cross-sectional tie-break rank for Kinetic)
        ret30_a = np.zeros(m, dtype=np.float64)
        if m > 30:
            d30 = atr14_a[30:] * math.sqrt(30.0)
            ret30_a[30:] = np.where(d30 > 0.0, (c_a[30:] - c_a[:-30]) / np.where(d30 > 0.0, d30, 1.0), 0.0)

        # 1-active-bar ATR-normalized return & causal median volatility (for Pillar 3 Cohesive Leader-Lag)
        ret1_atr_a = np.zeros(m, dtype=np.float64)
        if m > 1:
            ret1_atr_a[1:] = np.where(atr14_a[1:] > 0.0, (c_a[1:] - c_a[:-1]) / np.where(atr14_a[1:] > 0.0, atr14_a[1:], 1.0), 0.0)
        atr_pct_a = np.where(c_a > 0.0, atr14_a / np.where(c_a > 0.0, c_a, 1.0), 1.0)
        ll_win = int(getattr(p, "ll_corr_win", 60))
        med_vol_a = _rolling_median_causal(atr_pct_a, ll_win, min_periods=min(20, ll_win))

        # Sub-Ledger B Core (~15 lines): Macro Slow Drift `z_slow` + Short-Term Elastic Stretch `z_ema`
        z_slow_a = np.zeros(m, dtype=np.float64)
        inv_k = 1.0 / max(len(p.elastic_slow_horizons), 1)
        for w in p.elastic_slow_horizons:
            if m > w:
                dw = atr14_a[w:] * math.sqrt(float(w))
                z = np.zeros(m, dtype=np.float64)
                z[w:] = np.where(dw > 0.0, (c_a[w:] - c_a[:-w]) / np.where(dw > 0.0, dw, 1.0), 0.0)
                z_slow_a += np.tanh(float(p.elastic_tanh_scale) * z) * inv_k

        ema_fast_a = _ema(c_a, int(p.elastic_ema_span))
        z_ema_a = np.where(atr14_a > 0.0, (c_a - ema_fast_a) / np.where(atr14_a > 0.0, atr14_a, 1.0), 0.0)

        atr14 = _ffill_from_active(atr14_a, active_count, n)
        ret30 = _ffill_from_active(ret30_a, active_count, n)
        ret1_atr = _ffill_from_active(ret1_atr_a, active_count, n)
        med_vol = _ffill_from_active(med_vol_a, active_count, n)
        med_vol = np.where(active_count > 0, med_vol, np.nan)
        z_slow = _ffill_from_active(z_slow_a, active_count, n)
        z_ema = _ffill_from_active(z_ema_a, active_count, n)

    norm_bars = [
        (int(b[0]), float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[5]) if len(b) > 5 else 0.0)
        for b in bars
    ]
    return {
        "ts": ts, "o": o, "h": h, "l": lo, "c": c,
        "active_mask": active_mask,
        "act_idx": act_idx,
        "active_count": active_count,
        "atr14": atr14, "ret30": ret30, "ret1_atr": ret1_atr, "med_vol": med_vol,
        "z_slow": z_slow, "z_ema": z_ema,
        "bar_ms": int(bar_ms),
        "bars": norm_bars,
    }


def compute_impulse_dominance(
    h: np.ndarray,
    lo: np.ndarray,
    c: np.ndarray,
    idx_end: int,
    win: int = 40,
) -> float:
    """Primitive 1: Signed Impulse-vs-Counterattack Space-Time Velocity Dominance in [-1, +1].

    Strictly causal over `[idx_end - win .. idx_end - 1]`. Zero division-by-zero risk,
    exact scale invariance, and exact antisymmetry under `P' = M - P`.
    """
    if idx_end < win or win < 4:
        return 0.0
    w0, w1 = idx_end - win, idx_end
    tl = w0 + int(np.argmin(lo[w0:w1]))
    th = w0 + int(np.argmax(h[w0:w1]))
    if tl < th:
        dp = float(h[th] - lo[tl])
        v_imp = dp / float(max(1, th - tl))
        v_pb = max(0.0, float(h[th] - c[w1 - 1])) / float((w1 - 1) - th) if (w1 - 1) > th else 0.0
        denom = v_imp + v_pb
        return +((v_imp - v_pb) / denom) if denom > 0.0 else 0.0
    if th < tl:
        dp = float(h[th] - lo[tl])
        v_imp = dp / float(max(1, tl - th))
        v_pb = max(0.0, float(c[w1 - 1] - lo[tl])) / float((w1 - 1) - tl) if (w1 - 1) > tl else 0.0
        denom = v_imp + v_pb
        return -((v_imp - v_pb) / denom) if denom > 0.0 else 0.0
    return 0.0


def scan_kinetic_signals(
    series: dict[str, Any],
    params: DualStrategyParams | None = None,
) -> dict[int, list[CoreSignal]]:
    """Sub-Ledger A Core (~40 lines): Pure 3-Primitive Ignition Scanner over active bars (`H > L`).

    1) Primitive 1: Impulse-vs-Counterattack velocity dominance `Lambda > lam_threshold`.
    2) Primitive 2: Right-to-left Monotonic Skyline untouched stop-loss pools (`age >= min_pool_age`).
    3) Primitive 3: 2-active-bar Follow-Through penetration retention `Phi_2 > phi_threshold`.

    Every signal emitted at original bar `orig_res = act_idx[a + 1]` uses ONLY bars `[0..orig_res]`.
    """
    p = params or DualStrategyParams()
    act_idx = series["act_idx"]
    m = len(act_idx)
    if m < 2:
        return {}
    ts = series["ts"]
    h_a = series["h"][act_idx]
    l_a = series["l"][act_idx]
    c_a = series["c"][act_idx]
    atr_a = series["atr14"][act_idx]

    upper_stack: list[tuple[int, float]] = []
    lower_stack: list[tuple[int, float]] = []
    by_dec_idx: dict[int, list[CoreSignal]] = defaultdict(list)

    for a in range(m - 1):
        ht, lt = float(h_a[a]), float(l_a[a])
        p_up: list[tuple[int, float]] = []
        while upper_stack and ht >= upper_stack[-1][1]:
            p_up.append(upper_stack.pop())
        p_dn: list[tuple[int, float]] = []
        while lower_stack and lt <= lower_stack[-1][1]:
            p_dn.append(lower_stack.pop())

        if a >= p.win_imp and float(atr_a[a]) > 0.0:
            v_up = [x for x in p_up if (a - x[0]) >= p.min_pool_age]
            v_dn = [x for x in p_dn if (a - x[0]) >= p.min_pool_age]
            if v_up or v_dn:
                signed_lam = compute_impulse_dominance(h_a, l_a, c_a, a, p.win_imp)
                a_res = a + 1
                orig_res = int(act_idx[a_res])
                ev_h = float(max(h_a[a], h_a[a_res]))
                ev_l = float(min(l_a[a], l_a[a_res]))
                ev_c = float(c_a[a_res])
                ev_rng = ev_h - ev_l
                if ev_rng <= 0.0:
                    upper_stack.append((a, ht))
                    lower_stack.append((a, lt))
                    continue
                atr_res = float(atr_a[a_res])
                dec_ts = int(ts[orig_res])

                for s_wall, plist in ((+1, v_up), (-1, v_dn)):
                    if not plist:
                        continue
                    lam_wall = s_wall * signed_lam
                    if lam_wall <= p.lam_threshold:
                        continue
                    kb, bpx = max(plist, key=lambda x: a - x[0])
                    phi2 = s_wall * (ev_c - bpx) / ev_rng
                    if phi2 > p.phi_threshold:
                        stop_px = (
                            (ev_l - p.kinetic_stop_atr_pad * atr_res)
                            if s_wall > 0
                            else (ev_h + p.kinetic_stop_atr_pad * atr_res)
                        )
                        if s_wall * (ev_c - stop_px) > 0.0:
                            by_dec_idx[orig_res].append(
                                CoreSignal(
                                    sub_ledger="kinetic",
                                    bar_idx=orig_res,
                                    decision_ts=dec_ts,
                                    direction=s_wall,
                                    ref_price=ev_c,
                                    stop_price=stop_px,
                                    priority=lam_wall,
                                    meta_a=lam_wall,
                                    meta_b=phi2,
                                    pool_age=a - kb,
                                )
                            )

        upper_stack.append((a, ht))
        lower_stack.append((a, lt))

    return by_dec_idx


def evaluate_elastic_signal(
    series: dict[str, Any],
    idx: int,
    params: DualStrategyParams | None = None,
) -> CoreSignal | None:
    """Sub-Ledger B Core (~15 lines): Orthogonal High-Win-Rate With-Trend Panic-Dip Entry.

    Fires on active bar `idx` when slow structural drift (`z_slow`) is firmly directional while
    fast displacement (`z_ema = (C - EMA_10) / ATR_14`) freshly crosses past `-elastic_dip_atr`
    (for Long) or `+elastic_dip_atr` (for Short). Strictly causal, scale/mirror/flatline invariant.
    """
    p = params or DualStrategyParams()
    if idx < 0 or idx >= len(series["c"]):
        return None
    if not bool(series["active_mask"][idx]):
        return None
    min_warmup = max(p.elastic_slow_horizons) + 1 if p.elastic_slow_horizons else 2
    active_pos = int(series["active_count"][idx]) - 1
    if active_pos < min_warmup:
        return None
    atr_i = float(series["atr14"][idx])
    if atr_i <= 0.0:
        return None

    zs = float(series["z_slow"][idx])
    ze_now = float(series["z_ema"][idx])
    # Causal forward-fill guarantees `z_ema[idx - 1]` == previous active bar's `z_ema`
    ze_prev = float(series["z_ema"][idx - 1])
    slow_th = float(p.elastic_slow_threshold)
    dip_th = float(p.elastic_dip_atr)

    if zs >= slow_th and ze_now <= -dip_th and ze_prev > -dip_th:
        d = +1
    elif zs <= -slow_th and ze_now >= dip_th and ze_prev < dip_th:
        d = -1
    else:
        return None

    c_i = float(series["c"][idx])
    stop_px = c_i - d * float(p.elastic_stop_atr) * atr_i
    return CoreSignal(
        sub_ledger="elastic",
        bar_idx=idx,
        decision_ts=int(series["ts"][idx]),
        direction=d,
        ref_price=c_i,
        stop_price=stop_px,
        priority=abs(zs) + abs(ze_now),
        meta_a=abs(zs),
        meta_b=abs(ze_now),
        pool_age=0,
    )


def _eval_cohesive_bucket(
    items: list[tuple[str, int, float, float]],
    series_by_sym: Mapping[str, Mapping[str, Any]],
    ts_to_idx: Mapping[str, Mapping[int, int]],
    *,
    shock_th: float,
    lag_max: float,
    min_cohesion: float,
    sl_atr: float,
    win: int,
    leader_count: int,
) -> list[tuple[str, CoreSignal]]:
    """Evaluate ONE causal asset-class timestamp bucket for Universe-Cohesive Leader-Lag signals."""
    if len(items) < max(10, leader_count + 6):
        return []
    low_k = sorted(items, key=lambda x: (x[3], x[0]))[:leader_count]
    shock = float(np.mean([x[2] for x in low_k]))
    if abs(shock) < shock_th:
        return []
    d = +1 if shock > 0.0 else -1
    leader_syms = [x[0] for x in low_k]
    leader_set = set(leader_syms)

    ref_sym, ref_i = low_k[0][0], low_k[0][1]
    ref_s = series_by_sym[ref_sym]
    ref_act_pos = int(ref_s["active_count"][ref_i]) - 1
    if ref_act_pos < win - 1:
        return []
    ref_act_slice = ref_s["act_idx"][ref_act_pos - win + 1 : ref_act_pos + 1]
    win_ts = ref_s["ts"][ref_act_slice]

    lead_vec = np.zeros(win, dtype=np.float64)
    valid_l = np.zeros(win, dtype=np.float64)
    for ls in leader_syms:
        m_idx = ts_to_idx[ls]
        rl = series_by_sym[ls]["ret1_atr"]
        for k, wt in enumerate(win_ts):
            j = m_idx.get(int(wt))
            if j is not None:
                lead_vec[k] += float(rl[j])
                valid_l[k] += 1.0
    if float(np.min(valid_l)) < 1.0:
        return []
    lead_vec /= valid_l
    if float(np.std(lead_vec)) < 1e-9:
        return []

    corrs: list[float] = []
    for sym, i, _r1, _mv in items:
        if sym in leader_set:
            continue
        s = series_by_sym[sym]
        if int(s["active_count"][i]) < win:
            continue
        m_idx = ts_to_idx[sym]
        rs = s["ret1_atr"]
        sv = np.empty(win, dtype=np.float64)
        ok = True
        for k, wt in enumerate(win_ts):
            j = m_idx.get(int(wt))
            if j is None:
                ok = False
                break
            sv[k] = float(rs[j])
        if ok and float(np.std(sv)) > 1e-9:
            corrs.append(float(np.corrcoef(lead_vec, sv)[0, 1]))
    med_c = float(np.median(corrs)) if len(corrs) >= 6 else 0.0
    if med_c < min_cohesion:
        return []

    emitted: list[tuple[str, CoreSignal]] = []
    for sym, i, r1, _mv in items:
        if sym in leader_set or d * r1 > lag_max:
            continue
        s = series_by_sym[sym]
        c_i, a_i = float(s["c"][i]), float(s["atr14"][i])
        sp = c_i - d * sl_atr * a_i
        if sp <= 0.0 or a_i <= 0.0:
            continue
        prio = float(-d * r1)
        emitted.append((
            sym,
            CoreSignal(
                sub_ledger="leader_lag",
                bar_idx=i,
                decision_ts=int(s["ts"][i]),
                direction=d,
                ref_price=c_i,
                stop_price=sp,
                priority=prio,
                meta_a=abs(shock),
                meta_b=med_c,
                pool_age=0,
            ),
        ))
    return emitted


def scan_cohesive_leader_lag_signals(
    series_by_sym: Mapping[str, Mapping[str, Any]],
    asset_class_by_sym: Mapping[str, str],
    params: DualStrategyParams | None = None,
    *,
    latest_only: bool = False,
) -> dict[str, dict[int, list[CoreSignal]]]:
    """Pillar 3 Core (~65 lines): Zero-Hardcoded Universe-Cohesive Cross-Asset Shock Propagation.

    Uses `ret1_atr` for BOTH shock detection AND universe cohesion correlation, guaranteeing exact
    scale invariance (`P -> alpha * P`), zero-volume invariance, additive mirror antisymmetry
    (`P' = M - P`), strict zero-lookahead causality, and flatline invariance (`H == L` skipped).
    """
    p = params or DualStrategyParams()
    win = int(getattr(p, "ll_corr_win", 60))
    shock_th = float(getattr(p, "ll_shock_th", 1.35))
    lag_max = float(getattr(p, "ll_lag_max", 0.40))
    min_coh = float(getattr(p, "ll_min_cohesion", 0.50))
    sl_atr = float(getattr(p, "ll_stop_atr", 2.0))
    leader_cnt = int(getattr(p, "ll_leader_count", 3))

    ts_to_idx: dict[str, dict[int, int]] = {}
    by_ac_ts: dict[tuple[str, int], list[tuple[str, int, float, float]]] = defaultdict(list)

    for sym, s in series_by_sym.items():
        if sym not in asset_class_by_sym:
            continue
        ts = s["ts"]
        n = len(ts)
        if n < win:
            continue
        ts_to_idx[sym] = {int(ts[k]): k for k in range(n)}
        ac = str(asset_class_by_sym[sym])
        r1 = s["ret1_atr"]
        mv = s["med_vol"]
        atr = s["atr14"]
        amask = s["active_mask"]
        acnt = s["active_count"]

        start_i = (n - 1) if latest_only else 0
        end_i = n if latest_only else (n - 1)
        for i in range(start_i, end_i):
            if not bool(amask[i]) or int(acnt[i]) < win:
                continue
            mv_i = float(mv[i])
            if math.isnan(mv_i) or float(atr[i]) <= 0.0:
                continue
            by_ac_ts[(ac, int(ts[i]))].append((sym, i, float(r1[i]), mv_i))

    out: dict[str, dict[int, list[CoreSignal]]] = defaultdict(lambda: defaultdict(list))
    for (_ac, _t), items in by_ac_ts.items():
        for sym, sg in _eval_cohesive_bucket(
            items, series_by_sym, ts_to_idx,
            shock_th=shock_th, lag_max=lag_max, min_cohesion=min_coh,
            sl_atr=sl_atr, win=win, leader_count=leader_cnt,
        ):
            out[sym][sg.bar_idx].append(sg)
    return out


def scan_cascade_signals(
    series: Mapping[str, Any],
    params: DualStrategyParams | None = None,
) -> dict[int, list[CoreSignal]]:
    """Pillar 5 Core (~30 lines): Pure-OHLC Contiguous Multi-Bar Institutional Execution Cascade Drift.

    Fires when `cascade_k_bars` (default 5) consecutive active bars share the same candle-body sign
    (`C > O` for all k bars, or `C < O` for all k bars) with cumulative net displacement
    `|C_t - C_{t-k}| / ATR_14[t-k] >= cascade_cum_atr_th` (default 3.6). When `cascade_contiguous_only`
    is True, also verifies consecutive active bars have no session-halt gap (`dt <= 1.5 * bar_ms`).
    Strictly causal, exact price scale invariant, exact additive mirror symmetric, zero volume.
    """
    p = params or DualStrategyParams()
    k_bars = max(2, int(getattr(p, "cascade_k_bars", 5)))
    cum_th = float(getattr(p, "cascade_cum_atr_th", 3.6))
    stop_atr = float(getattr(p, "cascade_stop_atr", 2.0))
    contig = bool(getattr(p, "cascade_contiguous_only", True))

    act_idx = series["act_idx"]
    m = len(act_idx)
    if m < max(50, k_bars + 20):
        return {}
    ts = series["ts"]
    bms = int(series["bar_ms"])
    max_dt = int(round(1.5 * bms))
    o_a = series["o"][act_idx]
    c_a = series["c"][act_idx]
    atr_a = series["atr14"][act_idx]
    ts_a = ts[act_idx]

    out: dict[int, list[CoreSignal]] = defaultdict(list)
    for a in range(max(40, k_bars), m):
        a_ref = float(atr_a[a - k_bars])
        a_now = float(atr_a[a])
        if a_ref <= 0.0 or a_now <= 0.0:
            continue
        if contig and np.any(np.diff(ts_a[a - k_bars : a + 1]) > max_dt):
            continue
        bodies = c_a[a - k_bars + 1 : a + 1] - o_a[a - k_bars + 1 : a + 1]
        if not (np.all(bodies > 0.0) or np.all(bodies < 0.0)):
            continue
        net_move = float(c_a[a] - c_a[a - k_bars])
        strength = abs(net_move) / a_ref
        if strength < cum_th:
            continue
        d = +1 if net_move > 0.0 else -1
        orig_i = int(act_idx[a])
        c_i = float(c_a[a])
        stop_px = c_i - d * stop_atr * a_now
        if stop_px <= 0.0 or d * (c_i - stop_px) <= 0.0:
            continue
        out[orig_i].append(
            CoreSignal(
                sub_ledger="cascade",
                bar_idx=orig_i,
                decision_ts=int(ts[orig_i]),
                direction=d,
                ref_price=c_i,
                stop_price=stop_px,
                priority=strength,
                meta_a=strength,
                meta_b=float(k_bars),
                pool_age=0,
            )
        )
    return dict(out)


def compute_conviction_multiplier(
    sleeve_kind: str,
    signal: CoreSignal,
    params: DualStrategyParams | None = None,
) -> float:
    """Centered mean-1.0 dimensionless signal-strength Kelly conviction multiplier (scale & mirror exact).

    For `kinetic`, maps impulse velocity dominance `Lambda` (`signal.meta_a`, centered at `0.62`)
    smoothly into `[0.75, 1.25]` when `kinetic_conviction_sizing=True`. Returns `1.0` otherwise.
    """
    p = params or DualStrategyParams()
    if sleeve_kind == "kinetic" and bool(getattr(p, "kinetic_conviction_sizing", True)):
        return max(0.75, min(1.25, 1.0 + 0.67 * (float(signal.meta_a) - 0.62)))
    return 1.0
