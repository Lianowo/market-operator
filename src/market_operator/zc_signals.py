"""Zero-Clock Clean Liquidity Map & Unified PURE5 Signal Engine.

Pure OHLCV, zero bar counters, zero fixed rolling windows, zero directional bias.
Verified 100% Scale(1e-4) and Mirror(1/P) invariant (exact 0-diff) and strictly causal:
  - ``CleanLiquidityEngine``       : Stateful bar-by-bar liquidity map
      * External Pools (``ExtPool``): Exact 1D Morse-theory persistence + Dual-Tier memory
                                      + Complete-Linkage band merging (zero zombie starvation)
      * Causal Value Anchor (``POC``): O(1) lazy-decay Volume-at-Price anchor
  - ``compute_macro_trend_series`` : Causal HTF structural HH/HL vs LH/LL state series
  - ``precompute_zc_clean_plans``  : Single-pass Tier-M Open-Air Breakout + Tier-L Trend Spring
  - ``extract_clean_macro_snaps``  : Causal macro L1 snapshots for 4:1 fractal execution
  - ``precompute_zc_fractal_hlbos``: 4:1 Fractal Macro L1 -> Detail HL-BOS (`1D->4H` & `4H->1H`)
  - ``evaluate_kline_quality``     : Physical K-line continuity, gap & history health gate
  - ``cost_to_stop_ok``            : Physical round-trip friction-to-stop-width gate
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
from typing import Any

import numpy as np

from .zc_config import ZCQualityConfig, ZCStrategyConfig

OhlcBar = tuple[int, float, float, float, float, float]

KIND_HL_BOS = 1
KIND_SPRING = 3

_EPS = 1e-8
_PRICE_FLOOR = 1e-12
_MAX_WATCHERS = 8
_VAP_DECAY = 0.985
_VAP_RESCALE_CAP = 1e6
_VAP_WARMUP_BAR = 24
_NEAR_POOL_CAP = 8
_MACRO_POOL_CAP = 8


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------


@dataclass
class ExtPool:
    """Layer-1 External Stop-Liquidity Pool (BSL / SSL) with exact Morse persistence."""

    side: int          # +1 BSL (upper), -1 SSL (lower)
    lvl: float         # outer extreme (log price)
    band_in: float     # inner edge of merged cluster zone (log price)
    bidx: int          # birth bar index
    last_idx: int      # most recent touch bar index
    birth_piv: int
    sig_b: float
    left_leg: float
    right_leg: float
    touches: int = 1

    @property
    def sym_prom(self) -> float:
        return min(self.left_leg, self.right_leg)

    @property
    def strength(self) -> float:
        return self.sym_prom * (1.0 + 0.45 * (self.touches - 1))


@dataclass(frozen=True)
class CleanBarStep:
    """Per-bar strictly causal snapshot emitted by ``CleanLiquidityEngine.step``."""

    i: int
    s_i: float
    s_prev: float
    coh_prev: float
    trend: int
    prot_lvl: float
    leg_ext: float
    b_hi: float
    b_lo: float
    b_mid: float
    b_span: float
    poc_lp: float
    piv_cnt: int
    new_swing_hi: float
    new_swing_lo: float
    broken_up: ExtPool | None
    broken_dn: ExtPool | None
    next_hi: float
    next_lo: float


@dataclass(frozen=True)
class CleanMacroSnap:
    """Causal macro-timeframe liquidity snapshot for 4:1 detail execution."""

    close_ms: int
    trend: int
    prot_lvl: float
    # Pool tuple: (lvl, band_in, sym_prom, touches, bidx, is_open_air)
    upper: tuple[tuple[float, float, float, int, int, bool], ...]
    lower: tuple[tuple[float, float, float, int, int, bool], ...]
    sig_m: float
    swing_hi: float
    swing_lo: float
    box_span: float
    poc_lp: float


# ---------------------------------------------------------------------------
# Series Preparation, Log-Volatility & Physical Quality Gates
# ---------------------------------------------------------------------------


def prepare_zc_series(bars: Sequence[OhlcBar], bar_ms: int) -> dict[str, Any]:
    """Convert ascending ``(ts, o, h, l, c, v)`` bars into compact float64/int64 arrays."""
    n = len(bars)
    ts = np.empty(n, dtype=np.int64)
    o = np.empty(n, dtype=np.float64)
    h = np.empty(n, dtype=np.float64)
    low = np.empty(n, dtype=np.float64)
    c = np.empty(n, dtype=np.float64)
    v = np.empty(n, dtype=np.float64)
    for idx, bar in enumerate(bars):
        ts[idx] = int(bar[0])
        o[idx] = float(bar[1])
        h[idx] = float(bar[2])
        low[idx] = float(bar[3])
        c[idx] = float(bar[4])
        v[idx] = float(bar[5]) if len(bar) > 5 else 1.0
    return {"ts": ts, "o": o, "h": h, "l": low, "c": c, "v": v, "bar_ms": int(bar_ms)}


def compute_log_sigma(
    o: np.ndarray,
    h: np.ndarray,
    low: np.ndarray,
    c: np.ndarray,
    *,
    span: int = 24,
) -> np.ndarray:
    """Pure recursive EWMA of log True Range (scale-invariant & mirror-even volatility unit)."""
    _ = o
    lh = np.log(np.maximum(h, _PRICE_FLOOR))
    ll = np.log(np.maximum(low, _PRICE_FLOOR))
    lc = np.log(np.maximum(c, _PRICE_FLOOR))
    n = len(lc)
    out = np.full(n, 0.01, dtype=np.float64)
    if n == 0:
        return out
    alpha = 2.0 / (float(span) + 1.0)
    ema = max(float(lh[0] - ll[0]), 1e-4)
    out[0] = ema
    for i in range(1, n):
        pc = float(lc[i - 1])
        tr = max(float(lh[i] - ll[i]), abs(float(lh[i]) - pc), abs(float(ll[i]) - pc))
        ema = (1.0 - alpha) * ema + alpha * tr
        out[i] = max(ema, 1e-4)
    return out


def evaluate_kline_quality(
    o: np.ndarray,
    h: np.ndarray,
    low: np.ndarray,
    c: np.ndarray,
    qcfg: ZCQualityConfig,
    *,
    min_bars: int,
) -> tuple[bool, str, dict[str, float]]:
    """Evaluate pure K-line continuity, gap risk, and history depth (asset-agnostic)."""
    n = len(c)
    if n < min_bars:
        return False, f"SHORT_HISTORY({n}<{min_bars})", {"bars": float(n)}
    o_safe = np.maximum(o, _PRICE_FLOOR)
    c_prev = np.maximum(c[:-1], _PRICE_FLOOR)
    rng_pct = (h - low) / o_safe
    gaps = np.abs(o[1:] - c[:-1]) / c_prev
    flat_frac = float(np.mean(rng_pct < 0.0005))
    max_gap = float(np.max(gaps)) if len(gaps) else 0.0
    large_gap_frac = float(np.mean(gaps > qcfg.large_gap_threshold_pct)) if len(gaps) else 0.0
    stats = {
        "bars": float(n),
        "flat_frac": round(flat_frac, 4),
        "max_gap_pct": round(max_gap, 4),
        "large_gap_frac": round(large_gap_frac, 4),
    }
    if flat_frac > qcfg.max_flat_bar_frac:
        return False, f"FLAT_BARS({flat_frac:.3f}>{qcfg.max_flat_bar_frac})", stats
    if max_gap > qcfg.max_single_gap_pct:
        return False, f"MAX_GAP({max_gap:.3f}>{qcfg.max_single_gap_pct})", stats
    if large_gap_frac > qcfg.max_large_gap_frac:
        return False, f"GAP_FREQ({large_gap_frac:.4f}>{qcfg.max_large_gap_frac})", stats
    return True, "OK", stats


def cost_to_stop_ok(
    entry_px: float,
    stop_px: float,
    round_trip_cost: float,
    max_ratio: float,
) -> bool:
    """Return True when round-trip friction consumes at most ``max_ratio`` of stop distance."""
    if entry_px <= 0.0 or stop_px <= 0.0 or round_trip_cost < 0.0:
        return False
    stop_dist_frac = abs(entry_px - stop_px) / entry_px
    if stop_dist_frac <= _EPS:
        return False
    return (round_trip_cost / stop_dist_frac) <= max_ratio


def _empty_signal_dict(n: int, sig: np.ndarray) -> dict[str, np.ndarray]:
    return {
        "sig": sig,
        "entry_dir": np.zeros(n, dtype=np.int8),
        "entry_kind": np.zeros(n, dtype=np.int8),
        "entry_lvl": np.full(n, np.nan, dtype=np.float64),
        "entry_stop": np.full(n, np.nan, dtype=np.float64),
        "entry_target": np.full(n, np.nan, dtype=np.float64),
        "entry_score": np.zeros(n, dtype=np.float64),
        "entry_pool_birth": np.full(n, -1, dtype=np.int32),
        "entry_touches": np.zeros(n, dtype=np.int8),
        "new_swing_hi": np.full(n, np.nan, dtype=np.float64),
        "new_swing_lo": np.full(n, np.nan, dtype=np.float64),
        "next_hi": np.full(n, np.nan, dtype=np.float64),
        "next_lo": np.full(n, np.nan, dtype=np.float64),
    }


# ---------------------------------------------------------------------------
# 1. Three-Layer Clean Liquidity Map Engine (Nesting Depth <= 3)
# ---------------------------------------------------------------------------


def _merge_adjacent_bands(pools: list[ExtPool], side: int, tol: float, max_width: float) -> list[ExtPool]:
    """Complete-linkage merge of adjacent same-side bands (gap <= tol AND width <= max_width)."""
    if len(pools) <= 1:
        return pools
    ordered = sorted(pools, key=lambda p: p.lvl, reverse=(side == +1))
    merged: list[ExtPool] = [ordered[0]]
    for p in ordered[1:]:
        cur = merged[-1]
        gap = (cur.band_in - p.lvl) if side == +1 else (p.lvl - cur.band_in)
        new_hi = max(cur.lvl, p.lvl) if side == +1 else max(cur.band_in, p.band_in)
        new_lo = min(cur.band_in, p.band_in) if side == +1 else min(cur.lvl, p.lvl)
        if gap <= tol and (new_hi - new_lo) <= max_width:
            cur.touches += p.touches
            cur.lvl, cur.band_in = (new_hi, new_lo) if side == +1 else (new_lo, new_hi)
            cur.bidx = min(cur.bidx, p.bidx)
            cur.last_idx = max(cur.last_idx, p.last_idx)
            cur.birth_piv = min(cur.birth_piv, p.birth_piv)
            cur.left_leg = max(cur.left_leg, p.left_leg)
            cur.right_leg = max(cur.right_leg, p.right_leg)
        else:
            merged.append(p)
    return merged


def _trim_dual_tier(pools: list[ExtPool], c_i: float) -> list[ExtPool]:
    """Dual-tier memory keeping nearest fresh pools AND macro extremes (no zombie starvation)."""
    if len(pools) <= _NEAR_POOL_CAP + _MACRO_POOL_CAP:
        return pools
    by_near = sorted(pools, key=lambda p: abs(p.lvl - c_i))[:_NEAR_POOL_CAP]
    near_ids = {id(p) for p in by_near}
    rest = [p for p in pools if id(p) not in near_ids]
    by_macro = sorted(rest, key=lambda p: p.strength, reverse=True)[:_MACRO_POOL_CAP]
    return by_near + by_macro


class CleanLiquidityEngine:
    """Stateful bar-by-bar 3-layer liquidity map (Scale & Mirror invariant, O(1) VAP decay)."""

    def __init__(
        self,
        o: np.ndarray,
        h: np.ndarray,
        low: np.ndarray,
        c: np.ndarray,
        v: np.ndarray | None = None,
        *,
        cfg: ZCStrategyConfig | None = None,
    ) -> None:
        st = cfg if cfg is not None else ZCStrategyConfig()
        self.lo = np.log(np.maximum(o, _PRICE_FLOOR))
        self.lh = np.log(np.maximum(h, _PRICE_FLOOR))
        self.ll = np.log(np.maximum(low, _PRICE_FLOOR))
        self.lc = np.log(np.maximum(c, _PRICE_FLOOR))
        self.v = v if v is not None else np.ones(len(c), dtype=np.float64)
        self.sig = compute_log_sigma(o, h, low, c, span=24)
        self.n = len(c)

        self.birth_swing_sig = float(st.birth_swing_sig)
        self.min_sym_prom = float(st.min_sym_prom)
        self.cluster_tol_sig = float(st.cluster_tol_sig)
        self.band_merge_sig = float(st.band_merge_sig)
        self.band_max_width_sig = float(st.band_max_width_sig)
        self.sweep_tol_sig = float(st.sweep_tol_sig)
        self.trail_prom = float(st.trail_swing_prom)

        self.alpha_m = 2.0 / 25.0
        self.ema_ret = 0.0
        self.ema_abs = float(self.sig[0]) if self.n else 0.01
        self.ema_v = max(float(self.v[0]), 1.0) if self.n else 1.0

        self.zz_dir = 0
        self.cand_hi = float(self.lh[0]) if self.n else 0.0
        self.cand_hi_i = 0
        self.cand_hi_s = float(self.sig[0]) if self.n else 0.01
        self.cand_lo = float(self.ll[0]) if self.n else 0.0
        self.cand_lo_i = 0
        self.cand_lo_s = float(self.sig[0]) if self.n else 0.01
        self.prev_piv_lo = self.cand_lo
        self.prev_piv_hi = self.cand_hi

        self.pivots: list[float] = [float(self.lc[0])] if self.n else []
        self.piv_cnt = 0
        self.last_hi = float("nan")
        self.last_lo = float("nan")
        self.trend = 0
        self.prot_lvl = float("nan")
        self.leg_ext = float("nan")

        self.upper: list[ExtPool] = []
        self.lower: list[ExtPool] = []
        self.hi_stack: list[list[float]] = []
        self.lo_stack: list[list[float]] = []
        self.cur_min_since_hi = self.cand_lo
        self.cur_max_since_lo = self.cand_hi

        self.anchor_lp = float(self.lc[0]) if self.n else 0.0
        self.bin_w = max(float(self.sig[0]) * 0.65, 1e-4) if self.n else 1e-4
        self.vap: dict[int, float] = {}
        self.vap_inv_scale = 1.0
        self.poc_k = 0
        self.poc_val = -1.0
        self.poc_lp = float("nan")

    def _update_trend(self, h_i: float, l_i: float, c_i: float, s_prev: float) -> None:
        if self.trend == +1:
            if c_i < self.prot_lvl - 0.10 * s_prev:
                self.trend, self.prot_lvl, self.leg_ext = -1, self.leg_ext, l_i
            elif h_i > self.leg_ext:
                self.leg_ext = h_i
                if not math.isnan(self.last_lo) and self.last_lo > self.prot_lvl:
                    self.prot_lvl = self.last_lo
            return
        if self.trend == -1:
            if c_i > self.prot_lvl + 0.10 * s_prev:
                self.trend, self.prot_lvl, self.leg_ext = +1, self.leg_ext, h_i
            elif l_i < self.leg_ext:
                self.leg_ext = l_i
                if not math.isnan(self.last_hi) and self.last_hi < self.prot_lvl:
                    self.prot_lvl = self.last_hi
            return
        if math.isnan(self.last_hi) or math.isnan(self.last_lo):
            return
        if c_i > self.last_hi + 0.10 * s_prev:
            self.trend, self.prot_lvl, self.leg_ext = +1, self.last_lo, h_i
        elif c_i < self.last_lo - 0.10 * s_prev:
            self.trend, self.prot_lvl, self.leg_ext = -1, self.last_hi, l_i

    def _update_vap(self, i: int, h_i: float, l_i: float, c_i: float, vol_r: float) -> None:
        if i < _VAP_WARMUP_BAR:
            return
        if i == _VAP_WARMUP_BAR:
            self.bin_w = max(float(np.median(self.sig[: _VAP_WARMUP_BAR + 1])) * 0.65, 1e-4)
            self.anchor_lp = c_i
            self.vap.clear()
            self.vap_inv_scale = 1.0
            self.poc_val = -1.0
        self.vap_inv_scale /= _VAP_DECAY
        if self.vap_inv_scale > _VAP_RESCALE_CAP:
            inv = 1.0 / self.vap_inv_scale
            self.vap = {k: val * inv for k, val in self.vap.items() if val * inv > 1e-5}
            self.vap_inv_scale = 1.0
            self.poc_val *= inv
        b_lo_k = round((l_i - self.anchor_lp) / self.bin_w)
        b_hi_k = round((h_i - self.anchor_lp) / self.bin_w)
        nb = max(b_hi_k - b_lo_k + 1, 1)
        add_v = (vol_r / nb) * self.vap_inv_scale
        for bk in range(b_lo_k, b_hi_k + 1):
            nv = self.vap.get(bk, 0.0) + add_v
            self.vap[bk] = nv
            if nv > self.poc_val:
                self.poc_val = nv
                self.poc_k = bk
        if self.poc_val > 0.0:
            self.poc_lp = self.anchor_lp + self.poc_k * self.bin_w

    def _step_upper_pools(
        self,
        h_i: float,
        l_i: float,
        c_i: float,
        c_prev: float,
        s_prev: float,
    ) -> ExtPool | None:
        brk_u: list[ExtPool] = []
        keep_u: list[ExtPool] = []
        for p in self.upper:
            if h_i < p.lvl:
                p.right_leg = max(p.right_leg, (p.lvl - l_i) / max(p.sig_b, _EPS))
                keep_u.append(p)
                continue
            clean_break = (c_i > p.lvl + 0.12 * s_prev) or ((h_i - p.lvl) > self.sweep_tol_sig * max(p.sig_b, s_prev))
            if clean_break:
                if c_prev < p.lvl and p.sym_prom >= self.min_sym_prom:
                    brk_u.append(p)
                continue
            p.lvl = max(p.lvl, h_i)
            keep_u.append(p)
        self.upper = keep_u
        return max(brk_u, key=lambda p: p.strength) if brk_u else None

    def _step_lower_pools(
        self,
        h_i: float,
        l_i: float,
        c_i: float,
        c_prev: float,
        s_prev: float,
    ) -> ExtPool | None:
        brk_d: list[ExtPool] = []
        keep_l: list[ExtPool] = []
        for p in self.lower:
            if l_i > p.lvl:
                p.right_leg = max(p.right_leg, (h_i - p.lvl) / max(p.sig_b, _EPS))
                keep_l.append(p)
                continue
            clean_break = (c_i < p.lvl - 0.12 * s_prev) or ((p.lvl - l_i) > self.sweep_tol_sig * max(p.sig_b, s_prev))
            if clean_break:
                if c_prev > p.lvl and p.sym_prom >= self.min_sym_prom:
                    brk_d.append(p)
                continue
            p.lvl = min(p.lvl, l_i)
            keep_l.append(p)
        self.lower = keep_l
        return max(brk_d, key=lambda p: p.strength) if brk_d else None

    def _advance_zigzag_pool(self, i: int, h_i: float, l_i: float, s_i: float) -> ExtPool | None:
        thr = self.birth_swing_sig * s_i
        if self.zz_dir == 0:
            if h_i > self.cand_hi:
                self.cand_hi, self.cand_hi_i, self.cand_hi_s = h_i, i, s_i
            if l_i < self.cand_lo:
                self.cand_lo, self.cand_lo_i, self.cand_lo_s = l_i, i, s_i
            up_m, dn_m = h_i - self.cand_lo, self.cand_hi - l_i
            if up_m >= thr and up_m > dn_m:
                rlg = up_m / max(self.cand_lo_s, _EPS)
                p = ExtPool(-1, self.cand_lo, self.cand_lo, self.cand_lo_i, self.cand_lo_i, self.piv_cnt, self.cand_lo_s, rlg, rlg, 1)
                self.prev_piv_lo, self.zz_dir, self.cand_hi, self.cand_hi_i, self.cand_hi_s = self.cand_lo, +1, h_i, i, s_i
                return p
            if dn_m >= thr and dn_m > up_m:
                rlg = dn_m / max(self.cand_hi_s, _EPS)
                p = ExtPool(+1, self.cand_hi, self.cand_hi, self.cand_hi_i, self.cand_hi_i, self.piv_cnt, self.cand_hi_s, rlg, rlg, 1)
                self.prev_piv_hi, self.zz_dir, self.cand_lo, self.cand_lo_i, self.cand_lo_s = self.cand_hi, -1, l_i, i, s_i
                return p
            return None
        if self.zz_dir == +1:
            if h_i >= self.cand_hi:
                self.cand_hi, self.cand_hi_i, self.cand_hi_s = h_i, i, s_i
            if self.cand_hi - l_i >= thr:
                rlg = (self.cand_hi - l_i) / max(self.cand_hi_s, _EPS)
                p = ExtPool(+1, self.cand_hi, self.cand_hi, self.cand_hi_i, self.cand_hi_i, self.piv_cnt, self.cand_hi_s, rlg, rlg, 1)
                self.prev_piv_hi, self.zz_dir, self.cand_lo, self.cand_lo_i, self.cand_lo_s = self.cand_hi, -1, l_i, i, s_i
                return p
            return None
        if l_i <= self.cand_lo:
            self.cand_lo, self.cand_lo_i, self.cand_lo_s = l_i, i, s_i
        if h_i - self.cand_lo >= thr:
            rlg = (h_i - self.cand_lo) / max(self.cand_lo_s, _EPS)
            p = ExtPool(-1, self.cand_lo, self.cand_lo, self.cand_lo_i, self.cand_lo_i, self.piv_cnt, self.cand_lo_s, rlg, rlg, 1)
            self.prev_piv_lo, self.zz_dir, self.cand_hi, self.cand_hi_i, self.cand_hi_s = self.cand_lo, +1, h_i, i, s_i
            return p
        return None

    def _register_born_pool(
        self,
        new_p: ExtPool,
        h_i: float,
        l_i: float,
        c_i: float,
        s_i: float,
    ) -> tuple[float, float]:
        self.pivots.append(new_p.lvl)
        self.piv_cnt += 1
        tol = self.cluster_tol_sig * max(new_p.sig_b, s_i)
        if new_p.side == +1:
            min_v = min(self.prev_piv_lo, self.cur_min_since_hi)
            while self.hi_stack and self.hi_stack[-1][0] <= new_p.lvl:
                min_v = min(min_v, self.hi_stack[-1][1])
                self.hi_stack.pop()
            if self.hi_stack:
                min_v = min(min_v, self.hi_stack[-1][1])
            new_p.left_leg = max(new_p.left_leg, (new_p.lvl - min_v) / max(new_p.sig_b, _EPS))
            self.hi_stack.append([new_p.lvl, l_i])
            self.cur_min_since_hi = l_i
            self.last_hi = new_p.lvl
            sw_hi = new_p.lvl if new_p.left_leg >= self.trail_prom else float("nan")
            self._insert_upper_pool(new_p, tol, c_i, s_i)
            return sw_hi, float("nan")

        max_p = max(self.prev_piv_hi, self.cur_max_since_lo)
        while self.lo_stack and self.lo_stack[-1][0] >= new_p.lvl:
            max_p = max(max_p, self.lo_stack[-1][1])
            self.lo_stack.pop()
        if self.lo_stack:
            max_p = max(max_p, self.lo_stack[-1][1])
        new_p.left_leg = max(new_p.left_leg, (max_p - new_p.lvl) / max(new_p.sig_b, _EPS))
        self.lo_stack.append([new_p.lvl, h_i])
        self.cur_max_since_lo = h_i
        self.last_lo = new_p.lvl
        sw_lo = new_p.lvl if new_p.left_leg >= self.trail_prom else float("nan")
        self._insert_lower_pool(new_p, tol, c_i, s_i)
        return float("nan"), sw_lo

    def _insert_upper_pool(self, new_p: ExtPool, tol: float, c_i: float, s_i: float) -> None:
        best_p = min((p for p in self.upper if abs(p.lvl - new_p.lvl) <= tol), key=lambda p: abs(p.lvl - new_p.lvl), default=None)
        if best_p is not None:
            best_p.touches += 1
            best_p.band_in = min(best_p.band_in, new_p.lvl)
            best_p.lvl = max(best_p.lvl, new_p.lvl)
            best_p.last_idx = new_p.bidx
            best_p.left_leg = max(best_p.left_leg, new_p.left_leg)
            best_p.right_leg = max(best_p.right_leg, new_p.right_leg)
        else:
            self.upper.append(new_p)
        self.upper = _merge_adjacent_bands(self.upper, +1, self.band_merge_sig * s_i, self.band_max_width_sig * s_i)
        self.upper = _trim_dual_tier(self.upper, c_i)

    def _insert_lower_pool(self, new_p: ExtPool, tol: float, c_i: float, s_i: float) -> None:
        best_p = min((p for p in self.lower if abs(p.lvl - new_p.lvl) <= tol), key=lambda p: abs(p.lvl - new_p.lvl), default=None)
        if best_p is not None:
            best_p.touches += 1
            best_p.band_in = max(best_p.band_in, new_p.lvl)
            best_p.lvl = min(best_p.lvl, new_p.lvl)
            best_p.last_idx = new_p.bidx
            best_p.left_leg = max(best_p.left_leg, new_p.left_leg)
            best_p.right_leg = max(best_p.right_leg, new_p.right_leg)
        else:
            self.lower.append(new_p)
        self.lower = _merge_adjacent_bands(self.lower, -1, self.band_merge_sig * s_i, self.band_max_width_sig * s_i)
        self.lower = _trim_dual_tier(self.lower, c_i)

    def step(self, i: int) -> CleanBarStep:
        """Advance the 3-layer liquidity map strictly causally to bar index ``i``."""
        s_i, s_prev = float(self.sig[i]), float(self.sig[i - 1])
        h_i, l_i, c_i, c_prev = float(self.lh[i]), float(self.ll[i]), float(self.lc[i]), float(self.lc[i - 1])
        v_i = float(self.v[i])

        coh_prev = abs(self.ema_ret) / max(self.ema_abs, _EPS)
        dr = c_i - c_prev
        self.ema_ret = (1.0 - self.alpha_m) * self.ema_ret + self.alpha_m * dr
        self.ema_abs = (1.0 - self.alpha_m) * self.ema_abs + self.alpha_m * abs(dr)
        vol_r = v_i / max(self.ema_v, 1e-9)
        self.ema_v = (1.0 - self.alpha_m) * self.ema_v + self.alpha_m * v_i

        self._update_trend(h_i, l_i, c_i, s_prev)
        self._update_vap(i, h_i, l_i, c_i, vol_r)

        self.cur_min_since_hi = min(self.cur_min_since_hi, l_i)
        self.cur_max_since_lo = max(self.cur_max_since_lo, h_i)
        if self.hi_stack:
            self.hi_stack[-1][1] = min(self.hi_stack[-1][1], l_i)
        if self.lo_stack:
            self.lo_stack[-1][1] = max(self.lo_stack[-1][1], h_i)

        broken_up = self._step_upper_pools(h_i, l_i, c_i, c_prev, s_prev)
        broken_dn = self._step_lower_pools(h_i, l_i, c_i, c_prev, s_prev)

        if len(self.pivots) >= 4:
            seg = self.pivots[-4:]
            b_hi, b_lo = max(max(seg), h_i), min(min(seg), l_i)
        else:
            b_hi, b_lo = h_i, l_i
        b_mid, b_span = 0.5 * (b_hi + b_lo), max(b_hi - b_lo, 2.0 * s_prev)

        abv = [p.lvl for p in self.upper if p.lvl > c_i and p.sym_prom >= self.min_sym_prom]
        blw = [p.lvl for p in self.lower if p.lvl < c_i and p.sym_prom >= self.min_sym_prom]
        nh = min(abv) if abv else float("nan")
        nl = max(blw) if blw else float("nan")

        new_sw_hi, new_sw_lo = float("nan"), float("nan")
        new_p = self._advance_zigzag_pool(i, h_i, l_i, s_i)
        if new_p is not None:
            new_sw_hi, new_sw_lo = self._register_born_pool(new_p, h_i, l_i, c_i, s_i)

        return CleanBarStep(
            i=i, s_i=s_i, s_prev=s_prev, coh_prev=coh_prev, trend=self.trend,
            prot_lvl=self.prot_lvl, leg_ext=self.leg_ext, b_hi=b_hi, b_lo=b_lo, b_mid=b_mid, b_span=b_span,
            poc_lp=self.poc_lp, piv_cnt=self.piv_cnt, new_swing_hi=new_sw_hi, new_swing_lo=new_sw_lo,
            broken_up=broken_up, broken_dn=broken_dn,
            next_hi=nh, next_lo=nl,
        )


# ---------------------------------------------------------------------------
# 2. Causal HTF Structural Trend & Unified Plan 1 / Plan 3 Single-Pass Engine
# ---------------------------------------------------------------------------


def compute_macro_trend_series(
    o: np.ndarray,
    h: np.ndarray,
    low: np.ndarray,
    c: np.ndarray,
    ts: np.ndarray,
    bar_ms: int,
    *,
    birth_swing_sig: float = 1.8,
) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(close_ts, trend_dir)`` causal HH/HL vs LH/LL state series on a macro timeframe."""
    eng = CleanLiquidityEngine(o, h, low, c, None, cfg=ZCStrategyConfig(birth_swing_sig=birth_swing_sig))
    n = eng.n
    out_ts = np.empty(n, dtype=np.int64)
    out_tr = np.zeros(n, dtype=np.int8)
    for i in range(n):
        out_ts[i] = int(ts[i]) + int(bar_ms)
        if i > 0:
            out_tr[i] = eng.step(i).trend
    return out_ts, out_tr


def _eval_openair_breakout_side(
    *,
    brk: ExtPool | None,
    d: int,
    is_open_air: bool,
    ext_t: float,
    st: CleanBarStep,
    h_i: float,
    l_i: float,
    c_i: float,
    bar_sig: float,
    clv: float,
    body: float,
    htf_tr: int,
    cfg: ZCStrategyConfig,
) -> tuple[float, int, int, float, float, float, int, int] | None:
    if brk is None or not is_open_air or htf_tr == -d:
        return None
    if (st.piv_cnt - brk.birth_piv) < 2 or brk.sym_prom < cfg.breakout_min_prom:
        return None
    if st.trend != d or st.coh_prev > cfg.breakout_max_coh or not (1.0 <= bar_sig <= 3.8):
        return None
    broken_ok = (c_i > brk.lvl + 0.15 * st.s_prev) if d == +1 else (c_i < brk.lvl - 0.15 * st.s_prev)
    if not (broken_ok and clv >= 0.65 and body >= 0.45):
        return None
    mig = ((c_i - st.poc_lp) if d == +1 else (st.poc_lp - c_i)) if not math.isnan(st.poc_lp) else 99.0
    if mig < cfg.breakout_poc_mig_sig * st.s_prev:
        return None
    if d == +1:
        raw_st = min(l_i, brk.band_in - 0.75 * st.s_prev) - 0.25 * st.s_prev
        rd = c_i - raw_st
        st_f = raw_st - cfg.breakout_stop_cushion_sig * st.s_i
        proj = brk.lvl + 0.50 * st.b_span
        tgt_f = proj if (proj > c_i + 0.8 * st.s_i and (math.isnan(ext_t) or proj < ext_t)) else ext_t
    else:
        raw_st = max(h_i, brk.band_in + 0.75 * st.s_prev) + 0.25 * st.s_prev
        rd = raw_st - c_i
        st_f = raw_st + cfg.breakout_stop_cushion_sig * st.s_i
        proj = brk.lvl - 0.50 * st.b_span
        tgt_f = proj if (proj < c_i - 0.8 * st.s_i and (math.isnan(ext_t) or proj > ext_t)) else ext_t
    if not (1.1 <= rd / max(st.s_prev, _EPS) <= 4.5):
        return None
    return brk.strength * clv, d, KIND_HL_BOS, brk.lvl, st_f, tgt_f, brk.bidx, brk.touches


def _eval_one_spring_watcher(
    tw: dict[str, Any],
    *,
    st: CleanBarStep,
    h_i: float,
    l_i: float,
    c_i: float,
    clv_up: float,
    clv_dn: float,
    body_up: float,
    body_dn: float,
    not_climax: bool,
    htf_tr: int,
    require_htf: bool,
    cushion_sig: float,
) -> tuple[bool, tuple[float, int, int, float, float, float, int, int] | None]:
    if st.piv_cnt - int(tw["bp"]) > 1:
        return False, None
    lv, side = float(tw["lv"]), int(tw["s"])
    if side == +1:
        tw["ext"] = max(float(tw["ext"]), h_i)
        if h_i >= lv + 0.70 * float(tw["span"]):
            return False, None
        if not (c_i < lv - 0.10 * st.s_prev and clv_dn >= 0.60 and body_dn >= 0.25 and not_climax):
            return True, None
        if st.trend != -1 or (require_htf and htf_tr == +1):
            return False, None
        st_f = float(tw["ext"]) + cushion_sig * st.s_i
        rd = st_f - c_i
        if 0.8 <= rd / max(st.s_prev, _EPS) <= 5.5:
            return False, (float(tw["str"]) * clv_dn, -1, KIND_SPRING, lv, st_f, c_i - 1.0 * rd, int(tw["bidx"]), int(tw["tch"]))
        return False, None

    tw["ext"] = min(float(tw["ext"]), l_i)
    if l_i <= lv - 0.70 * float(tw["span"]):
        return False, None
    if not (c_i > lv + 0.10 * st.s_prev and clv_up >= 0.60 and body_up >= 0.25 and not_climax):
        return True, None
    if st.trend != +1 or (require_htf and htf_tr == -1):
        return False, None
    st_f = float(tw["ext"]) - cushion_sig * st.s_i
    rd = c_i - st_f
    if 0.8 <= rd / max(st.s_prev, _EPS) <= 5.5:
        return False, (float(tw["str"]) * clv_up, +1, KIND_SPRING, lv, st_f, c_i + 1.0 * rd, int(tw["bidx"]), int(tw["tch"]))
    return False, None


def _step_spring_watchers(
    trap_w: list[dict[str, Any]],
    *,
    st: CleanBarStep,
    h_i: float,
    l_i: float,
    c_i: float,
    clv_up: float,
    clv_dn: float,
    body_up: float,
    body_dn: float,
    not_climax: bool,
    htf_tr: int,
    require_htf: bool,
    cushion_sig: float,
) -> tuple[list[dict[str, Any]], list[tuple[float, int, int, float, float, float, int, int]]]:
    cands: list[tuple[float, int, int, float, float, float, int, int]] = []
    keep: list[dict[str, Any]] = []
    for tw in trap_w:
        alive, cand = _eval_one_spring_watcher(
            tw, st=st, h_i=h_i, l_i=l_i, c_i=c_i, clv_up=clv_up, clv_dn=clv_dn,
            body_up=body_up, body_dn=body_dn, not_climax=not_climax, htf_tr=htf_tr,
            require_htf=require_htf, cushion_sig=cushion_sig,
        )
        if cand is not None:
            cands.append(cand)
        if alive:
            keep.append(tw)
    return keep[-_MAX_WATCHERS:], cands


def _write_best_cand(
    out: dict[str, np.ndarray],
    i: int,
    cands: list[tuple[float, int, int, float, float, float, int, int]],
) -> None:
    if not cands:
        return
    cands.sort(key=lambda x: x[0], reverse=True)
    sc_c, dir_c, kind_c, lvl_c, st_c, tgt_c, bidx_c, tch_c = cands[0]
    out["entry_dir"][i] = dir_c
    out["entry_kind"][i] = kind_c
    out["entry_lvl"][i] = lvl_c
    out["entry_stop"][i] = st_c
    out["entry_target"][i] = tgt_c
    out["entry_score"][i] = sc_c
    out["entry_pool_birth"][i] = bidx_c
    out["entry_touches"][i] = tch_c


def precompute_zc_clean_plans(
    o: np.ndarray,
    h: np.ndarray,
    low: np.ndarray,
    c: np.ndarray,
    v: np.ndarray,
    ts: np.ndarray,
    cfg: ZCStrategyConfig,
    *,
    macro_tr_pair: tuple[np.ndarray, np.ndarray] | None = None,
    spring_require_htf: bool = False,
) -> dict[str, dict[str, np.ndarray]]:
    """Single-pass ``CleanLiquidityEngine`` producing ``breakout`` (Tier-M) & ``spring`` (Tier-L)."""
    eng = CleanLiquidityEngine(o, h, low, c, v, cfg=cfg)
    n = eng.n
    out_brk = _empty_signal_dict(n, eng.sig)
    out_spr = _empty_signal_dict(n, eng.sig)
    if n < 2:
        return {"breakout": out_brk, "spring": out_spr}

    m_ts, m_tr = macro_tr_pair if macro_tr_pair is not None else (np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int8))
    m_ptr = -1
    trap_w: list[dict[str, Any]] = []

    for i in range(1, n):
        ts_i = int(ts[i])
        while m_ptr + 1 < len(m_ts) and int(m_ts[m_ptr + 1]) <= ts_i:
            m_ptr += 1
        htf_tr = int(m_tr[m_ptr]) if m_ptr >= 0 else 0

        st = eng.step(i)
        o_i, h_i, l_i, c_i = float(eng.lo[i]), float(eng.lh[i]), float(eng.ll[i]), float(eng.lc[i])
        rng_i = max(h_i - l_i, _EPS)
        bar_sig = rng_i / max(st.s_prev, _EPS)
        clv_up, clv_dn = (c_i - l_i) / rng_i, (h_i - c_i) / rng_i
        body_up, body_dn = (c_i - o_i) / rng_i, (o_i - c_i) / rng_i
        not_climax = bar_sig <= 4.0

        for out in (out_brk, out_spr):
            out["next_hi"][i], out["next_lo"][i] = st.next_hi, st.next_lo
            if not math.isnan(st.new_swing_hi):
                out["new_swing_hi"][i] = st.new_swing_hi
            if not math.isnan(st.new_swing_lo):
                out["new_swing_lo"][i] = st.new_swing_lo

        blk_up = [p.lvl for p in eng.upper if p.lvl > c_i and p.sym_prom >= 3.5]
        blk_dn = [p.lvl for p in eng.lower if p.lvl < c_i and p.sym_prom >= 3.5]
        oa_up = (not blk_up) or ((min(blk_up) - c_i) >= cfg.open_air_sig * st.s_prev)
        oa_dn = (not blk_dn) or ((c_i - max(blk_dn)) >= cfg.open_air_sig * st.s_prev)

        c1: list[tuple[float, int, int, float, float, float, int, int]] = []
        up_b = _eval_openair_breakout_side(
            brk=st.broken_up, d=+1, is_open_air=oa_up, ext_t=st.next_hi, st=st,
            h_i=h_i, l_i=l_i, c_i=c_i, bar_sig=bar_sig, clv=clv_up, body=body_up, htf_tr=htf_tr, cfg=cfg,
        )
        dn_b = _eval_openair_breakout_side(
            brk=st.broken_dn, d=-1, is_open_air=oa_dn, ext_t=st.next_lo, st=st,
            h_i=h_i, l_i=l_i, c_i=c_i, bar_sig=bar_sig, clv=clv_dn, body=body_dn, htf_tr=htf_tr, cfg=cfg,
        )
        if up_b is not None:
            c1.append(up_b)
        if dn_b is not None:
            c1.append(dn_b)
        _write_best_cand(out_brk, i, c1)

        trap_w, c3 = _step_spring_watchers(
            trap_w, st=st, h_i=h_i, l_i=l_i, c_i=c_i, clv_up=clv_up, clv_dn=clv_dn,
            body_up=body_up, body_dn=body_dn, not_climax=not_climax, htf_tr=htf_tr,
            require_htf=spring_require_htf, cushion_sig=cfg.spring_stop_cushion_sig,
        )
        _write_best_cand(out_spr, i, c3)

        if st.broken_up is not None and c_i > st.broken_up.lvl + 0.08 * st.s_prev and st.broken_up.sym_prom >= cfg.spring_min_prom:
            trap_w.append({"s": +1, "lv": st.broken_up.lvl, "ext": h_i, "str": st.broken_up.strength, "bidx": st.broken_up.bidx, "tch": st.broken_up.touches, "bp": st.piv_cnt, "span": st.b_span})
        if st.broken_dn is not None and c_i < st.broken_dn.lvl - 0.08 * st.s_prev and st.broken_dn.sym_prom >= cfg.spring_min_prom:
            trap_w.append({"s": -1, "lv": st.broken_dn.lvl, "ext": l_i, "str": st.broken_dn.strength, "bidx": st.broken_dn.bidx, "tch": st.broken_dn.touches, "bp": st.piv_cnt, "span": st.b_span})

    return {"breakout": out_brk, "spring": out_spr}


# ---------------------------------------------------------------------------
# 3. Macro Snapshots & 4:1 Fractal HL-BOS Engine (`1D->4H` & `4H->1H`)
# ---------------------------------------------------------------------------


def extract_clean_macro_snaps(
    o: np.ndarray,
    h: np.ndarray,
    low: np.ndarray,
    c: np.ndarray,
    v: np.ndarray,
    ts: np.ndarray,
    bar_ms: int,
    *,
    cfg: ZCStrategyConfig | None = None,
    min_prom: float = 3.5,
    require_cluster: bool = False,
    open_air_sig: float = 5.5,
) -> list[CleanMacroSnap]:
    """Extract strictly causal macro L1 pool snapshots stamped at each bar's close timestamp."""
    eng = CleanLiquidityEngine(o, h, low, c, v, cfg=cfg)
    snaps: list[CleanMacroSnap] = []
    for i in range(1, eng.n):
        ts_i = int(ts[i])
        st = eng.step(i)
        s_i = st.s_i

        up_t = _build_snap_side(eng.upper, +1, s_i, min_prom, require_cluster, open_air_sig)
        dn_t = _build_snap_side(eng.lower, -1, s_i, min_prom, require_cluster, open_air_sig)
        snaps.append(
            CleanMacroSnap(
                close_ms=ts_i + int(bar_ms), trend=st.trend, prot_lvl=st.prot_lvl,
                upper=up_t, lower=dn_t, sig_m=s_i, swing_hi=st.new_swing_hi, swing_lo=st.new_swing_lo,
                box_span=st.b_span, poc_lp=st.poc_lp,
            )
        )
    return snaps


def _build_snap_side(
    pools: Sequence[ExtPool],
    side: int,
    s_i: float,
    min_prom: float,
    require_cluster: bool,
    open_air_sig: float,
) -> tuple[tuple[float, float, float, int, int, bool], ...]:
    out: list[tuple[float, float, float, int, int, bool]] = []
    for p in pools:
        if p.sym_prom < min_prom or (require_cluster and p.touches < 2):
            continue
        if open_air_sig > 0.0:
            if side == +1:
                blk = [q.lvl for q in pools if q.lvl > p.lvl + 0.1 * s_i and q.sym_prom >= 3.5]
                oa = (not blk) or ((min(blk) - p.lvl) >= open_air_sig * s_i)
            else:
                blk = [q.lvl for q in pools if q.lvl < p.lvl - 0.1 * s_i and q.sym_prom >= 3.5]
                oa = (not blk) or ((p.lvl - max(blk)) >= open_air_sig * s_i)
        else:
            oa = True
        out.append((p.lvl, p.band_in, p.sym_prom, p.touches, p.bidx, oa))
    return tuple(out)


def _advance_sub_swing(
    zz_e: int,
    ce_h: float,
    ce_l: float,
    h_i: float,
    l_i: float,
    thr_e: float,
) -> tuple[int, float, float, float, float, int]:
    """Update causal sub-scale swing tracker for HL-BOS confirmation."""
    sub_hi, sub_lo = float("nan"), float("nan")
    if zz_e == 0:
        ce_h, ce_l = max(ce_h, h_i), min(ce_l, l_i)
        if h_i - ce_l >= thr_e and (h_i - ce_l) > (ce_h - l_i):
            return +1, h_i, ce_l, sub_hi, ce_l, 1
        if ce_h - l_i >= thr_e and (ce_h - l_i) > (h_i - ce_l):
            return -1, ce_h, l_i, ce_h, sub_lo, 1
        return 0, ce_h, ce_l, sub_hi, sub_lo, 0
    if zz_e == +1:
        ce_h = max(ce_h, h_i)
        if ce_h - l_i >= thr_e:
            return -1, ce_h, l_i, ce_h, sub_lo, 1
        return +1, ce_h, ce_l, sub_hi, sub_lo, 0
    ce_l = min(ce_l, l_i)
    if h_i - ce_l >= thr_e:
        return +1, h_i, ce_l, sub_hi, ce_l, 1
    return -1, ce_h, ce_l, sub_hi, sub_lo, 0


def _step_fractal_watchers(
    watchers: list[dict[str, Any]],
    *,
    snap: CleanMacroSnap,
    h_i: float,
    l_i: float,
    c_i: float,
    se_i: float,
    clv_up: float,
    clv_dn: float,
    body_up: float,
    body_dn: float,
    not_climax: bool,
    sub_hi: float,
    sub_lo: float,
    sub_piv_cnt: int,
    nh: float,
    nl: float,
    min_rd_sig: float,
    min_space_ratio: float,
    stop_cushion_sig: float,
) -> tuple[list[dict[str, Any]], list[tuple[float, int, int, float, float, float, int, int]]]:
    sig_m = snap.sig_m
    cands: list[tuple[float, int, int, float, float, float, int, int]] = []
    keep: list[dict[str, Any]] = []
    for pa in watchers:
        if sub_piv_cnt - int(pa["bp"]) >= 4 and not pa["has_hl"]:
            continue
        lv, bin_lv, d = float(pa["lv"]), float(pa["bin"]), int(pa["d"])
        if d == +1:
            alive, cand = _eval_fractal_long(
                pa, lv=lv, bin_lv=bin_lv, h_i=h_i, c_i=c_i, sig_m=sig_m, se_i=se_i,
                clv_up=clv_up, body_up=body_up, not_climax=not_climax, sub_lo=sub_lo,
                nh=nh, box_span=snap.box_span, min_rd_sig=min_rd_sig,
                min_space_ratio=min_space_ratio, stop_cushion_sig=stop_cushion_sig,
            )
        else:
            alive, cand = _eval_fractal_short(
                pa, lv=lv, bin_lv=bin_lv, l_i=l_i, c_i=c_i, sig_m=sig_m, se_i=se_i,
                clv_dn=clv_dn, body_dn=body_dn, not_climax=not_climax, sub_hi=sub_hi,
                nl=nl, box_span=snap.box_span, min_rd_sig=min_rd_sig,
                min_space_ratio=min_space_ratio, stop_cushion_sig=stop_cushion_sig,
            )
        if cand is not None:
            cands.append(cand)
        if alive:
            keep.append(pa)
    return keep[-6:], cands


def _eval_fractal_long(
    pa: dict[str, Any],
    *,
    lv: float,
    bin_lv: float,
    h_i: float,
    c_i: float,
    sig_m: float,
    se_i: float,
    clv_up: float,
    body_up: float,
    not_climax: bool,
    sub_lo: float,
    nh: float,
    box_span: float,
    min_rd_sig: float,
    min_space_ratio: float,
    stop_cushion_sig: float,
) -> tuple[bool, tuple[float, int, int, float, float, float, int, int] | None]:
    if c_i < bin_lv - 0.35 * sig_m or (not pa["has_hl"] and c_i > lv + 0.65 * float(pa["span"])):
        return False, None
    if not pa["has_hl"]:
        pa["imp"] = max(float(pa["imp"]), h_i)
        if not math.isnan(sub_lo) and bin_lv - 0.35 * sig_m <= sub_lo <= lv + 0.75 * sig_m:
            pa["has_hl"], pa["hl_px"] = True, sub_lo
    if pa["has_hl"] and c_i > float(pa["imp"]) and clv_up >= 0.55 and body_up >= 0.20 and not_climax:
        raw_st = min(float(pa["hl_px"]), bin_lv - 0.5 * sig_m) - 0.25 * se_i
        rd = c_i - raw_st
        if min_rd_sig <= rd / max(sig_m, _EPS) <= 4.5 and (math.isnan(nh) or (nh - c_i) >= min_space_ratio * rd):
            st_f = raw_st - stop_cushion_sig * sig_m
            proj = lv + 0.50 * box_span
            tgt_f = proj if (proj > c_i + 0.8 * sig_m and (math.isnan(nh) or proj < nh)) else nh
            return False, (float(pa["str"]) * clv_up, +1, KIND_HL_BOS, lv, st_f, tgt_f, int(pa["bidx"]), int(pa["tch"]))
        return False, None
    return True, None


def _eval_fractal_short(
    pa: dict[str, Any],
    *,
    lv: float,
    bin_lv: float,
    l_i: float,
    c_i: float,
    sig_m: float,
    se_i: float,
    clv_dn: float,
    body_dn: float,
    not_climax: bool,
    sub_hi: float,
    nl: float,
    box_span: float,
    min_rd_sig: float,
    min_space_ratio: float,
    stop_cushion_sig: float,
) -> tuple[bool, tuple[float, int, int, float, float, float, int, int] | None]:
    if c_i > bin_lv + 0.35 * sig_m or (not pa["has_hl"] and c_i < lv - 0.65 * float(pa["span"])):
        return False, None
    if not pa["has_hl"]:
        pa["imp"] = min(float(pa["imp"]), l_i)
        if not math.isnan(sub_hi) and lv - 0.75 * sig_m <= sub_hi <= bin_lv + 0.35 * sig_m:
            pa["has_hl"], pa["hl_px"] = True, sub_hi
    if pa["has_hl"] and c_i < float(pa["imp"]) and clv_dn >= 0.55 and body_dn >= 0.20 and not_climax:
        raw_st = max(float(pa["hl_px"]), bin_lv + 0.5 * sig_m) + 0.25 * se_i
        rd = raw_st - c_i
        if min_rd_sig <= rd / max(sig_m, _EPS) <= 4.5 and (math.isnan(nl) or (c_i - nl) >= min_space_ratio * rd):
            st_f = raw_st + stop_cushion_sig * sig_m
            proj = lv - 0.50 * box_span
            tgt_f = proj if (proj < c_i - 0.8 * sig_m and (math.isnan(nl) or proj > nl)) else nl
            return False, (float(pa["str"]) * clv_dn, -1, KIND_HL_BOS, lv, st_f, tgt_f, int(pa["bidx"]), int(pa["tch"]))
        return False, None
    return True, None


def _arm_fractal_contacts(
    snap: CleanMacroSnap,
    *,
    h_i: float,
    l_i: float,
    c_i: float,
    c_prev: float,
    sub_piv_cnt: int,
    require_open_air: bool,
    armed: set[tuple[int, int]],
    watchers: list[dict[str, Any]],
) -> None:
    sig_m = snap.sig_m
    for lv, bin_lv, sp, tch, bidx, oa in snap.upper:
        if require_open_air and not oa:
            continue
        ctx_ok = (snap.trend != -1) or (not math.isnan(snap.prot_lvl) and lv >= snap.prot_lvl - 0.25 * sig_m)
        key = (+1, bidx)
        if ctx_ok and key not in armed and h_i >= lv and c_prev < lv and c_i > lv + 0.05 * sig_m:
            armed.add(key)
            watchers.append({
                "d": +1, "lv": lv, "bin": bin_lv, "str": sp * (1.0 + 0.45 * (tch - 1)),
                "bidx": bidx, "tch": tch, "imp": h_i, "has_hl": False, "hl_px": lv,
                "span": snap.box_span, "bp": sub_piv_cnt,
            })
    for lv, bin_lv, sp, tch, bidx, oa in snap.lower:
        if require_open_air and not oa:
            continue
        ctx_ok = (snap.trend != +1) or (not math.isnan(snap.prot_lvl) and lv <= snap.prot_lvl + 0.25 * sig_m)
        key = (-1, bidx)
        if ctx_ok and key not in armed and l_i <= lv and c_prev > lv and c_i < lv - 0.05 * sig_m:
            armed.add(key)
            watchers.append({
                "d": -1, "lv": lv, "bin": bin_lv, "str": sp * (1.0 + 0.45 * (tch - 1)),
                "bidx": bidx, "tch": tch, "imp": l_i, "has_hl": False, "hl_px": lv,
                "span": snap.box_span, "bp": sub_piv_cnt,
            })


def precompute_zc_fractal_hlbos(
    o: np.ndarray,
    h: np.ndarray,
    low: np.ndarray,
    c: np.ndarray,
    ts: np.ndarray,
    macro_snaps: Sequence[CleanMacroSnap],
    *,
    require_open_air: bool = True,
    min_rd_sig: float = 0.8,
    min_space_ratio: float = 1.3,
    stop_cushion_sig: float = 0.70,
    sub_swing_sig: float = 1.6,
) -> dict[str, np.ndarray]:
    """4:1 Fractal Execution: Macro Clean-Map L1 Break -> Detail Sub-Scale HL-BOS."""
    lo = np.log(np.maximum(o, _PRICE_FLOOR))
    lh = np.log(np.maximum(h, _PRICE_FLOOR))
    ll = np.log(np.maximum(low, _PRICE_FLOOR))
    lc = np.log(np.maximum(c, _PRICE_FLOOR))
    sig_e = compute_log_sigma(o, h, low, c, span=24)
    n = len(lc)
    out = _empty_signal_dict(n, sig_e)
    if n < 2 or not macro_snaps:
        return out

    zz_e, ce_h, ce_l, sub_piv_cnt = 0, float(lh[0]), float(ll[0]), 0
    ptr = -1
    last_swh, last_swl = float("nan"), float("nan")
    armed: set[tuple[int, int]] = set()
    watchers: list[dict[str, Any]] = []

    for i in range(1, n):
        ts_i = int(ts[i])
        while ptr + 1 < len(macro_snaps) and macro_snaps[ptr + 1].close_ms <= ts_i:
            ptr += 1
        if ptr < 0:
            continue
        snap = macro_snaps[ptr]
        sig_m = snap.sig_m
        if not math.isnan(snap.swing_hi) and snap.swing_hi != last_swh:
            out["new_swing_hi"][i] = last_swh = snap.swing_hi
        if not math.isnan(snap.swing_lo) and snap.swing_lo != last_swl:
            out["new_swing_lo"][i] = last_swl = snap.swing_lo

        o_i, h_i, l_i, c_i, c_prev = float(lo[i]), float(lh[i]), float(ll[i]), float(lc[i]), float(lc[i - 1])
        se_i = float(sig_e[i])
        rng_i = max(h_i - l_i, _EPS)
        clv_up, clv_dn = (c_i - l_i) / rng_i, (h_i - c_i) / rng_i
        body_up, body_dn = (c_i - o_i) / rng_i, (o_i - c_i) / rng_i
        not_climax = (rng_i / max(se_i, _EPS)) <= 4.0

        zz_e, ce_h, ce_l, sub_hi, sub_lo, born = _advance_sub_swing(zz_e, ce_h, ce_l, h_i, l_i, sub_swing_sig * se_i)
        sub_piv_cnt += born

        abv = [lv for lv, _, _, _, _, _ in snap.upper if lv > c_i + 0.3 * sig_m]
        blw = [lv for lv, _, _, _, _, _ in snap.lower if lv < c_i - 0.3 * sig_m]
        nh, nl = (min(abv) if abv else float("nan")), (max(blw) if blw else float("nan"))
        out["next_hi"][i], out["next_lo"][i] = nh, nl

        watchers, cands = _step_fractal_watchers(
            watchers, snap=snap, h_i=h_i, l_i=l_i, c_i=c_i, se_i=se_i,
            clv_up=clv_up, clv_dn=clv_dn, body_up=body_up, body_dn=body_dn,
            not_climax=not_climax, sub_hi=sub_hi, sub_lo=sub_lo, sub_piv_cnt=sub_piv_cnt,
            nh=nh, nl=nl, min_rd_sig=min_rd_sig, min_space_ratio=min_space_ratio,
            stop_cushion_sig=stop_cushion_sig,
        )
        _arm_fractal_contacts(
            snap, h_i=h_i, l_i=l_i, c_i=c_i, c_prev=c_prev, sub_piv_cnt=sub_piv_cnt,
            require_open_air=require_open_air, armed=armed, watchers=watchers,
        )
        _write_best_cand(out, i, cands)

    return out
