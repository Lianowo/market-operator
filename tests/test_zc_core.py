"""Unit, Invariance, Causality, Quality-Gate, Ledger & Runner tests for v8.0 Clean-Map PURE5 Core."""

from __future__ import annotations

from collections.abc import Mapping
import copy
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from market_operator.broker import ContractSpec
from market_operator.exceptions import ConfigurationError
from market_operator.heartbeat import OK
from market_operator.timeframes import MS_4H, MS_PER_DAY, MS_PER_HOUR
from market_operator.zc_config import (
    DEFAULT_ZC_CONFIG,
    ZCConfig,
    ZCStreamConfig,
    load_zc_config,
    parse_zc_config,
    resolve_equity_tier_mult,
    resolve_stream_stage1_frac,
)
from market_operator.zc_ledger import ZCStreamInput, load_csv_bars, run_zc_unified_replay
from market_operator.zc_runner import (
    ZCPosition,
    ZCRunner,
    build_zc_status_snapshot,
    format_zc_status_text,
)
from market_operator.zc_signals import (
    KIND_HL_BOS,
    KIND_SPRING,
    CleanLiquidityEngine,
    OhlcBar,
    compute_macro_trend_series,
    cost_to_stop_ok,
    evaluate_kline_quality,
    extract_clean_macro_snaps,
    precompute_zc_clean_plans,
    precompute_zc_fractal_hlbos,
    prepare_zc_series,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_synthetic_ohlc(
    n: int = 450,
    *,
    seed: int = 42,
    vol: float = 0.015,
    base: float = 100.0,
    bar_ms: int = MS_4H,
    start_ms: int = 1_700_000_000_000,
) -> dict[str, Any]:
    """Generate realistic multi-regime synthetic OHLCV with oscillations and breakouts."""
    rng = np.random.default_rng(seed)
    ts = np.arange(n, dtype=np.int64) * bar_ms + start_ms
    o = np.empty(n, dtype=np.float64)
    h = np.empty(n, dtype=np.float64)
    low = np.empty(n, dtype=np.float64)
    c = np.empty(n, dtype=np.float64)
    v = np.empty(n, dtype=np.float64)
    px = base
    for i in range(n):
        wave = 0.004 * math.sin(i / 18.0) + (0.006 if 180 <= i <= 220 else (-0.005 if 300 <= i <= 340 else 0.0))
        ret = wave + rng.normal(0.0, vol)
        o_i = px
        c_i = max(1e-4, o_i * math.exp(ret))
        wick_up = abs(rng.normal(0.0, vol * 0.6))
        wick_dn = abs(rng.normal(0.0, vol * 0.6))
        h_i = max(o_i, c_i) * math.exp(wick_up)
        l_i = min(o_i, c_i) * math.exp(-wick_dn)
        o[i], h[i], low[i], c[i] = o_i, h_i, l_i, c_i
        v[i] = 1000.0 * (1.0 + abs(ret) / max(vol, 1e-6))
        px = c_i
    return {"ts": ts, "o": o, "h": h, "l": low, "c": c, "v": v, "bar_ms": bar_ms}


def _bars_from_series(ser: Mapping[str, Any]) -> list[OhlcBar]:
    vol = ser.get("v")
    return [
        (
            int(ser["ts"][i]),
            float(ser["o"][i]),
            float(ser["h"][i]),
            float(ser["l"][i]),
            float(ser["c"][i]),
            float(vol[i]) if vol is not None else 1000.0,
        )
        for i in range(len(ser["ts"]))
    ]


# ---------------------------------------------------------------------------
# 1. Config Schema, Profiles & Fail-Closed Validation
# ---------------------------------------------------------------------------


def test_zc_config_profiles_and_defaults() -> None:
    snw = load_zc_config(DEFAULT_ZC_CONFIG)
    htf = load_zc_config(DEFAULT_ZC_CONFIG, profile="htf_snowball")
    run = load_zc_config(DEFAULT_ZC_CONFIG, profile="runner_snowball")
    con = load_zc_config(DEFAULT_ZC_CONFIG, profile="conservative")
    bal = load_zc_config(DEFAULT_ZC_CONFIG, profile="balanced")
    gro = load_zc_config(DEFAULT_ZC_CONFIG, profile="growth")

    assert snw.profile == "snowball"
    assert [s.name for s in snw.enabled_streams()] == [
        "breakout_4h",
        "fractal_4h",
        "intraday_1h",
        "spring_4h",
        "spring_1d",
    ]
    assert {s.timeframe for s in snw.enabled_streams()} == {"1D", "4H", "1H"}
    assert snw.strategy.spring_4h_require_htf is False
    assert htf.strategy.spring_4h_require_htf is True
    assert math.isclose(snw.strategy.stage1_partial_frac, 0.50)
    assert math.isclose(snw.strategy.spring_stage1_partial_frac, 0.35)
    assert math.isclose(run.strategy.spring_stage1_partial_frac, 0.0)
    assert snw.strategy.be_include_fees is True
    assert con.portfolio.risk_multiplier < bal.portfolio.risk_multiplier < gro.portfolio.risk_multiplier < snw.portfolio.risk_multiplier
    assert snw.portfolio.max_total_same_dir == 4
    assert snw.portfolio.max_same_dir_crypto == 4
    assert snw.portfolio.max_same_dir_rwa == 2
    assert snw.runtime.state_dir == "runtime/zc"

    # Verify Role-Matched Stage-1 partial resolver (trend 0.50 / spring 0.35 / runner 0.00 / explicit override)
    assert math.isclose(resolve_stream_stage1_frac(snw.streams["breakout_4h"], snw.strategy), 0.50)
    assert math.isclose(resolve_stream_stage1_frac(snw.streams["spring_4h"], snw.strategy), 0.35)
    assert math.isclose(resolve_stream_stage1_frac(run.streams["spring_4h"], run.strategy), 0.0)
    custom_stream = ZCStreamConfig(name="spring_4h", stage1_partial_frac=0.25)
    assert math.isclose(resolve_stream_stage1_frac(custom_stream, snw.strategy), 0.25)

    # Verify Capital-Tier automatic step-down curve (sprint small -> protect large)
    assert math.isclose(resolve_equity_tier_mult(150.0, snw.portfolio), 3.0)
    assert math.isclose(resolve_equity_tier_mult(5_000.0, snw.portfolio), 2.4)
    assert math.isclose(resolve_equity_tier_mult(30_000.0, snw.portfolio), 1.8)
    assert math.isclose(resolve_equity_tier_mult(200_000.0, snw.portfolio), 1.35)


def test_zc_config_fail_closed_rejects_bad_inputs() -> None:
    raw = json.loads(DEFAULT_ZC_CONFIG.read_text(encoding="utf-8"))

    bad_key = copy.deepcopy(raw)
    bad_key["unexpected_flag"] = True
    with pytest.raises(ConfigurationError, match="Unknown keys"):
        parse_zc_config(bad_key)

    with pytest.raises(ConfigurationError, match="Unknown zc_core profile"):
        parse_zc_config(raw, profile="turbo_yolo")

    bad_risk = copy.deepcopy(raw)
    bad_risk["streams"]["breakout_4h"]["risk_frac"] = 0.50
    with pytest.raises(ConfigurationError, match="risk_frac"):
        parse_zc_config(bad_risk)

    bad_tf = copy.deepcopy(raw)
    bad_tf["streams"]["intraday_1h"]["timeframe"] = "15m"
    with pytest.raises(ConfigurationError, match="timeframe"):
        parse_zc_config(bad_tf)

    bad_s1 = copy.deepcopy(raw)
    bad_s1["strategy"]["spring_stage1_partial_frac"] = 1.5
    with pytest.raises(ConfigurationError, match="spring_stage1_partial_frac"):
        parse_zc_config(bad_s1)

    bad_gap = copy.deepcopy(raw)
    bad_gap["execution"]["max_adverse_gap_r"] = -0.1
    with pytest.raises(ConfigurationError, match="max_adverse_gap_r"):
        parse_zc_config(bad_gap)

    all_off = copy.deepcopy(raw)
    for row in all_off["streams"].values():
        row["enabled"] = False
    with pytest.raises(ConfigurationError, match="at least one"):
        parse_zc_config(all_off)


# ---------------------------------------------------------------------------
# 2. Layer-1 Complete-Linkage Band Merge, Flip Zones & Causal POC
# ---------------------------------------------------------------------------


def test_clean_liquidity_engine_band_invariants_and_poc() -> None:
    cfg = load_zc_config().strategy
    btc_4h = REPO_ROOT / "data" / "raw" / "BTCUSDT_4h.csv"
    ser = prepare_zc_series(load_csv_bars(btc_4h)[:600], MS_4H) if btc_4h.exists() else _make_synthetic_ohlc(500, seed=13)
    eng = CleanLiquidityEngine(ser["o"], ser["h"], ser["l"], ser["c"], ser["v"], cfg=cfg)

    max_upper_seen = 0
    max_lower_seen = 0
    saw_poc = False
    for i in range(1, eng.n):
        st = eng.step(i)
        max_upper_seen = max(max_upper_seen, len(eng.upper))
        max_lower_seen = max(max_lower_seen, len(eng.lower))
        if i >= 30 and math.isfinite(st.poc_lp):
            saw_poc = True
        for p in eng.upper:
            assert p.band_in <= p.lvl + 1e-12
            assert p.touches >= 1
        for p in eng.lower:
            assert p.band_in >= p.lvl - 1e-12
            assert p.touches >= 1

    assert max_upper_seen >= 2
    assert max_lower_seen >= 2
    assert saw_poc is True


# ---------------------------------------------------------------------------
# 3. Exact Scale(1e-4) & Mirror(1/P) 0-Diff Invariance Across All 5 PURE5 Engines
# ---------------------------------------------------------------------------


def _assert_scale_and_mirror(
    base: Mapping[str, np.ndarray],
    scaled: Mapping[str, np.ndarray],
    mirror: Mapping[str, np.ndarray],
    scale_k: float,
) -> None:
    assert np.array_equal(scaled["entry_dir"], base["entry_dir"])
    assert np.array_equal(scaled["entry_kind"], base["entry_kind"])
    assert np.array_equal(mirror["entry_dir"], -base["entry_dir"])
    assert np.array_equal(mirror["entry_kind"], base["entry_kind"])

    idx = np.flatnonzero(base["entry_dir"] != 0)
    log_k = math.log(scale_k)
    for i in idx:
        assert math.isclose(float(scaled["entry_stop"][i]), float(base["entry_stop"][i]) + log_k, abs_tol=1e-8)
        assert math.isclose(float(mirror["entry_stop"][i]), -float(base["entry_stop"][i]), abs_tol=1e-8)
        if not math.isnan(float(base["entry_target"][i])):
            assert math.isclose(float(scaled["entry_target"][i]), float(base["entry_target"][i]) + log_k, abs_tol=1e-8)
            assert math.isclose(float(mirror["entry_target"][i]), -float(base["entry_target"][i]), abs_tol=1e-8)


def test_scale_and_mirror_invariance_all_pure5_engines() -> None:
    cfg = load_zc_config()
    k = 1e-4
    btc_4h = REPO_ROOT / "data" / "raw" / "BTCUSDT_4h.csv"
    btc_1h = REPO_ROOT / "data" / "raw" / "BTCUSDT_1h.csv"
    btc_1d = REPO_ROOT / "data" / "raw" / "BTCUSDT_1d.csv"

    if btc_4h.exists() and btc_1h.exists() and btc_1d.exists():
        s4 = prepare_zc_series(load_csv_bars(btc_4h)[:900], MS_4H)
        s1 = prepare_zc_series(load_csv_bars(btc_1h)[:3600], MS_PER_HOUR)
        sd = prepare_zc_series(load_csv_bars(btc_1d)[:500], MS_PER_DAY)
    else:
        s4 = _make_synthetic_ohlc(500, seed=7, bar_ms=MS_4H)
        s1 = _make_synthetic_ohlc(1200, seed=11, bar_ms=MS_PER_HOUR)
        sd = _make_synthetic_ohlc(400, seed=19, bar_ms=MS_PER_DAY)

    # 1) Macro trend state series (1D)
    tr_d = compute_macro_trend_series(
        sd["o"], sd["h"], sd["l"], sd["c"], sd["ts"], MS_PER_DAY, birth_swing_sig=cfg.strategy.birth_swing_sig
    )
    tr_d_s = compute_macro_trend_series(
        sd["o"] * k, sd["h"] * k, sd["l"] * k, sd["c"] * k, sd["ts"], MS_PER_DAY, birth_swing_sig=cfg.strategy.birth_swing_sig
    )
    tr_d_m = compute_macro_trend_series(
        1.0 / sd["o"], 1.0 / sd["l"], 1.0 / sd["h"], 1.0 / sd["c"], sd["ts"], MS_PER_DAY, birth_swing_sig=cfg.strategy.birth_swing_sig
    )
    assert np.array_equal(tr_d[0], tr_d_s[0]) and np.array_equal(tr_d[1], tr_d_s[1])
    assert np.array_equal(tr_d[0], tr_d_m[0]) and np.array_equal(tr_d_m[1], -tr_d[1])

    # 2) Clean-Map 4H Breakout & Spring (both PURE5 and HTF5 modes)
    for req_htf in (False, True):
        p4 = precompute_zc_clean_plans(
            s4["o"], s4["h"], s4["l"], s4["c"], s4["v"], s4["ts"], cfg.strategy,
            macro_tr_pair=tr_d, spring_require_htf=req_htf,
        )
        p4_s = precompute_zc_clean_plans(
            s4["o"] * k, s4["h"] * k, s4["l"] * k, s4["c"] * k, s4["v"], s4["ts"], cfg.strategy,
            macro_tr_pair=tr_d_s, spring_require_htf=req_htf,
        )
        p4_m = precompute_zc_clean_plans(
            1.0 / s4["o"], 1.0 / s4["l"], 1.0 / s4["h"], 1.0 / s4["c"], s4["v"], s4["ts"], cfg.strategy,
            macro_tr_pair=tr_d_m, spring_require_htf=req_htf,
        )
        _assert_scale_and_mirror(p4["breakout"], p4_s["breakout"], p4_m["breakout"], k)
        _assert_scale_and_mirror(p4["spring"], p4_s["spring"], p4_m["spring"], k)

    # 3) Clean-Map 1D Spring
    pd_res = precompute_zc_clean_plans(sd["o"], sd["h"], sd["l"], sd["c"], sd["v"], sd["ts"], cfg.strategy)
    pd_s = precompute_zc_clean_plans(sd["o"] * k, sd["h"] * k, sd["l"] * k, sd["c"] * k, sd["v"], sd["ts"], cfg.strategy)
    pd_m = precompute_zc_clean_plans(1.0 / sd["o"], 1.0 / sd["l"], 1.0 / sd["h"], 1.0 / sd["c"], sd["v"], sd["ts"], cfg.strategy)
    _assert_scale_and_mirror(pd_res["spring"], pd_s["spring"], pd_m["spring"], k)

    # 4) 4:1 Fractal 1D->4H HL-BOS (`fractal_4h`)
    sn_1d = extract_clean_macro_snaps(
        sd["o"], sd["h"], sd["l"], sd["c"], sd["v"], sd["ts"], MS_PER_DAY,
        cfg=cfg.strategy, min_prom=cfg.strategy.fractal_1d_min_prom, open_air_sig=cfg.strategy.open_air_sig,
    )
    sn_1d_s = extract_clean_macro_snaps(
        sd["o"] * k, sd["h"] * k, sd["l"] * k, sd["c"] * k, sd["v"], sd["ts"], MS_PER_DAY,
        cfg=cfg.strategy, min_prom=cfg.strategy.fractal_1d_min_prom, open_air_sig=cfg.strategy.open_air_sig,
    )
    sn_1d_m = extract_clean_macro_snaps(
        1.0 / sd["o"], 1.0 / sd["l"], 1.0 / sd["h"], 1.0 / sd["c"], sd["v"], sd["ts"], MS_PER_DAY,
        cfg=cfg.strategy, min_prom=cfg.strategy.fractal_1d_min_prom, open_air_sig=cfg.strategy.open_air_sig,
    )
    f4 = precompute_zc_fractal_hlbos(s4["o"], s4["h"], s4["l"], s4["c"], s4["ts"], sn_1d)
    f4_s = precompute_zc_fractal_hlbos(s4["o"] * k, s4["h"] * k, s4["l"] * k, s4["c"] * k, s4["ts"], sn_1d_s)
    f4_m = precompute_zc_fractal_hlbos(1.0 / s4["o"], 1.0 / s4["l"], 1.0 / s4["h"], 1.0 / s4["c"], s4["ts"], sn_1d_m)
    _assert_scale_and_mirror(f4, f4_s, f4_m, k)

    # 5) 4:1 Fractal 4H->1H HL-BOS (`intraday_1h`)
    sn_4h = extract_clean_macro_snaps(
        s4["o"], s4["h"], s4["l"], s4["c"], s4["v"], s4["ts"], MS_4H,
        cfg=cfg.strategy, min_prom=cfg.strategy.fractal_1h_min_prom,
        require_cluster=cfg.strategy.fractal_1h_only_clusters, open_air_sig=cfg.strategy.open_air_sig,
    )
    sn_4h_s = extract_clean_macro_snaps(
        s4["o"] * k, s4["h"] * k, s4["l"] * k, s4["c"] * k, s4["v"], s4["ts"], MS_4H,
        cfg=cfg.strategy, min_prom=cfg.strategy.fractal_1h_min_prom,
        require_cluster=cfg.strategy.fractal_1h_only_clusters, open_air_sig=cfg.strategy.open_air_sig,
    )
    sn_4h_m = extract_clean_macro_snaps(
        1.0 / s4["o"], 1.0 / s4["l"], 1.0 / s4["h"], 1.0 / s4["c"], s4["v"], s4["ts"], MS_4H,
        cfg=cfg.strategy, min_prom=cfg.strategy.fractal_1h_min_prom,
        require_cluster=cfg.strategy.fractal_1h_only_clusters, open_air_sig=cfg.strategy.open_air_sig,
    )
    f1 = precompute_zc_fractal_hlbos(s1["o"], s1["h"], s1["l"], s1["c"], s1["ts"], sn_4h)
    f1_s = precompute_zc_fractal_hlbos(s1["o"] * k, s1["h"] * k, s1["l"] * k, s1["c"] * k, s1["ts"], sn_4h_s)
    f1_m = precompute_zc_fractal_hlbos(1.0 / s1["o"], 1.0 / s1["l"], 1.0 / s1["h"], 1.0 / s1["c"], s1["ts"], sn_4h_m)
    _assert_scale_and_mirror(f1, f1_s, f1_m, k)


def test_strict_zero_lookahead_causality() -> None:
    cfg = load_zc_config()
    s4 = _make_synthetic_ohlc(400, seed=99, bar_ms=MS_4H)
    s1 = _make_synthetic_ohlc(1200, seed=101, bar_ms=MS_PER_HOUR, start_ms=int(s4["ts"][0]))
    cut_4h = 260
    cut_ms = int(s4["ts"][cut_4h])
    cut_1h = int(np.searchsorted(s1["ts"], cut_ms, side="right")) - 1

    base_plans = precompute_zc_clean_plans(s4["o"], s4["h"], s4["l"], s4["c"], s4["v"], s4["ts"], cfg.strategy)
    base_snaps = extract_clean_macro_snaps(s4["o"], s4["h"], s4["l"], s4["c"], s4["v"], s4["ts"], MS_4H, cfg=cfg.strategy)
    base_frac = precompute_zc_fractal_hlbos(s1["o"], s1["h"], s1["l"], s1["c"], s1["ts"], base_snaps)

    o4, h4, l4, c4, v4 = s4["o"].copy(), s4["h"].copy(), s4["l"].copy(), s4["c"].copy(), s4["v"].copy()
    o4[cut_4h + 1 :] *= 3.5
    h4[cut_4h + 1 :] *= 4.0
    l4[cut_4h + 1 :] *= 2.5
    c4[cut_4h + 1 :] *= 3.8
    v4[cut_4h + 1 :] *= 9.0

    o1, h1, l1, c1 = s1["o"].copy(), s1["h"].copy(), s1["l"].copy(), s1["c"].copy()
    o1[cut_1h + 1 :] *= 2.8
    h1[cut_1h + 1 :] *= 3.2
    l1[cut_1h + 1 :] *= 2.0
    c1[cut_1h + 1 :] *= 3.0

    mut_plans = precompute_zc_clean_plans(o4, h4, l4, c4, v4, s4["ts"], cfg.strategy)
    mut_snaps = extract_clean_macro_snaps(o4, h4, l4, c4, v4, s4["ts"], MS_4H, cfg=cfg.strategy)
    mut_frac = precompute_zc_fractal_hlbos(o1, h1, l1, c1, s1["ts"], mut_snaps)

    keys = ("entry_dir", "entry_kind", "entry_stop", "entry_target", "new_swing_hi", "new_swing_lo", "next_hi", "next_lo")
    for plan in ("breakout", "spring"):
        for key in keys:
            np.testing.assert_array_equal(base_plans[plan][key][: cut_4h + 1], mut_plans[plan][key][: cut_4h + 1])
    for key in keys:
        np.testing.assert_array_equal(base_frac[key][: cut_1h + 1], mut_frac[key][: cut_1h + 1])


# ---------------------------------------------------------------------------
# 4. Five Universal Physical Contract Quality Gates
# ---------------------------------------------------------------------------


def test_kline_quality_and_cost_to_stop_gates() -> None:
    q = load_zc_config().quality

    healthy = _make_synthetic_ohlc(350, seed=3, vol=0.012)
    ok, why, _ = evaluate_kline_quality(healthy["o"], healthy["h"], healthy["l"], healthy["c"], q, min_bars=300)
    assert ok is True
    assert why == "OK"

    ok_s, why_s, _ = evaluate_kline_quality(healthy["o"][:120], healthy["h"][:120], healthy["l"][:120], healthy["c"][:120], q, min_bars=300)
    assert not ok_s and why_s.startswith("SHORT_HISTORY")

    # SOXL-like 17.8% overnight gap rejected purely from OHLC
    gap_o, gap_h, gap_l, gap_c = healthy["o"].copy(), healthy["h"].copy(), healthy["l"].copy(), healthy["c"].copy()
    gap_o[200] = gap_c[199] * 1.178
    gap_h[200] = gap_o[200] * 1.01
    gap_l[200] = gap_o[200] * 0.99
    gap_c[200] = gap_o[200] * 1.005
    ok_g, why_g, _ = evaluate_kline_quality(gap_o, gap_h, gap_l, gap_c, q, min_bars=300)
    assert not ok_g and why_g.startswith("MAX_GAP")

    # Dead / halted flat bars rejected
    ok_f, why_f, _ = evaluate_kline_quality(healthy["o"], healthy["o"].copy(), healthy["o"].copy(), healthy["o"], q, min_bars=300)
    assert not ok_f and why_f.startswith("FLAT_BARS")

    # Cost-to-stop gate (round-trip 0.16%): 3% stop passes (5.3% <= 8%), 0.6% stop rejected (26.7% > 8%)
    assert cost_to_stop_ok(100.0, 97.0, 0.0016, q.max_cost_to_stop_ratio) is True
    assert cost_to_stop_ok(100.0, 99.4, 0.0016, q.max_cost_to_stop_ratio) is False


# ---------------------------------------------------------------------------
# 5. Single-Ledger Replay Invariants (Role-Matched Stage-1, BE_FEE, Gap Guard, Caps)
# ---------------------------------------------------------------------------


def _craft_controlled_series_and_events(
    *,
    direction: int = 1,
    entry_bar: int = 85,
    stop_px: float = 95.0,
    target_px: float = 108.0,
    swing_bar: int = 92,
    swing_px: float = 104.0,
    open_86: float = 100.0,
) -> tuple[dict[str, Any], dict[str, np.ndarray]]:
    n = 110
    ts = np.arange(n, dtype=np.int64) * MS_4H + 1_700_000_000_000
    o = np.full(n, 100.0, dtype=np.float64)
    h = np.full(n, 101.0, dtype=np.float64)
    low = np.full(n, 99.0, dtype=np.float64)
    c = np.full(n, 100.0, dtype=np.float64)
    v = np.full(n, 1000.0, dtype=np.float64)
    o[86] = open_86
    h[86] = max(open_86, 101.0)
    low[86] = min(open_86, 99.0)
    if direction == 1:
        h[90], c[90] = 109.0, 108.5
        o[91], h[91], low[91], c[91] = 108.5, 110.0, 107.0, 109.0
        o[92], h[92], low[92], c[92] = 109.0, 111.0, 107.5, 110.0
        o[95], h[95], low[95], c[95] = 106.0, 106.5, 101.0, 102.0
    else:
        low[90], c[90] = 91.0, 91.5
        o[91], h[91], low[91], c[91] = 91.5, 93.0, 90.0, 91.0
        o[92], h[92], low[92], c[92] = 91.0, 92.5, 89.0, 90.0
        o[95], h[95], low[95], c[95] = 94.0, 99.0, 93.5, 98.0

    ev: dict[str, np.ndarray] = {
        "sig": np.full(n, 0.01, dtype=np.float64),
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
    ev["entry_dir"][entry_bar] = direction
    ev["entry_kind"][entry_bar] = KIND_SPRING if direction == -1 else KIND_HL_BOS
    ev["entry_lvl"][entry_bar] = math.log(100.0)
    ev["entry_stop"][entry_bar] = math.log(stop_px)
    ev["entry_target"][entry_bar] = math.log(target_px)
    ev["entry_score"][entry_bar] = 10.0
    if direction == 1:
        ev["new_swing_lo"][swing_bar] = math.log(swing_px)
    else:
        ev["new_swing_hi"][swing_bar] = math.log(swing_px)
    return {"ts": ts, "o": o, "h": h, "l": low, "c": c, "v": v, "bar_ms": MS_4H}, ev


def test_single_ledger_be_fee_role_partials_and_caps() -> None:
    cfg = load_zc_config()
    ser, ev = _craft_controlled_series_and_events()
    contracts = {
        "RWA1USDT": ContractSpec("RWA1USDT", 0.01, 0.01, 2, 2, 5.0, is_rwa=True),
        "RWA2USDT": ContractSpec("RWA2USDT", 0.01, 0.01, 2, 2, 5.0, is_rwa=True),
        "RWA3USDT": ContractSpec("RWA3USDT", 0.01, 0.01, 2, 2, 5.0, is_rwa=True),
        "RWA4USDT": ContractSpec("RWA4USDT", 0.01, 0.01, 2, 2, 5.0, is_rwa=True),
        "BTCUSDT": ContractSpec("BTCUSDT", 0.01, 0.01, 2, 2, 5.0, is_rwa=False),
    }
    stream = ZCStreamInput(
        name="spring_4h",
        timeframe="4H",
        series_map=dict.fromkeys(contracts, ser),
        events_map=dict.fromkeys(contracts, ev),
        risk_frac=0.025,
        max_positions=4,
        stage1_partial_frac=0.35,
    )
    res = run_zc_unified_replay(cfg=cfg, streams=[stream], contracts=contracts, equity0=500.0, record_trades=True)

    # Per-asset-class cap (`max_same_dir_rwa = 2`) caps RWA longs at 2 while allowing BTCUSDT -> 3 total trades!
    assert res["n"] == 3
    assert res["ac_cap_skips"] == 2
    assert sum(1 for t in res["trades"] if t["asset_class"] == "rwa") == 2
    assert sum(1 for t in res["trades"] if t["asset_class"] == "crypto") == 1

    # Verify Stage-1 partial + BE_FEE (strictly above entry_px for longs!) + strictly monotonic swing trail
    for tr in res["trades"]:
        assert tr["partial_bar"] == 90
        assert tr["reason"] == "TRAIL_STOP"
        assert tr["pnl"] > 0.0
        stops = [px for _, px in tr["stop_hist"]]
        assert len(stops) == 3  # init stop -> BE_FEE -> higher swing low
        assert stops[1] > tr["entry_px"]  # BE_FEE strictly clears round-trip fees + slippage
        assert stops == sorted(stops)

    # Verify 0.00 BE-only runner mode (`runner_snowball`): promotes to BE_FEE at bar 90 without closing partial!
    stream_s00 = ZCStreamInput(
        name="spring_4h",
        timeframe="4H",
        series_map={"BTCUSDT": ser},
        events_map={"BTCUSDT": ev},
        risk_frac=0.025,
        max_positions=3,
        stage1_partial_frac=0.0,
    )
    res_s00 = run_zc_unified_replay(
        cfg=load_zc_config(profile="runner_snowball"),
        streams=[stream_s00],
        contracts={"BTCUSDT": contracts["BTCUSDT"]},
        equity0=500.0,
        record_trades=True,
    )
    assert res_s00["n"] == 1
    tr0 = res_s00["trades"][0]
    assert tr0["partial_bar"] == 90
    assert tr0["reason"] == "TRAIL_STOP"
    assert tr0["stop_hist"][1][1] > tr0["entry_px"]

    # Verify SHORT BE_FEE moves strictly BELOW entry_px
    ser_sh, ev_sh = _craft_controlled_series_and_events(direction=-1, stop_px=105.0, target_px=92.0, swing_px=96.0)
    res_sh = run_zc_unified_replay(
        cfg=cfg,
        streams=[ZCStreamInput("spring_4h", "4H", {"BTCUSDT": ser_sh}, {"BTCUSDT": ev_sh}, 0.025, 3, 0.35)],
        contracts={"BTCUSDT": contracts["BTCUSDT"]},
        equity0=500.0,
        record_trades=True,
    )
    assert res_sh["n"] == 1
    assert res_sh["trades"][0]["stop_hist"][1][1] < res_sh["trades"][0]["entry_px"]

    # Verify adverse open-gap guard (`max_adverse_gap_r = 0.35`) blocks bar-86 open gap > 0.35R (open 97.5 vs close 100, R=5 -> 0.50R)
    ser_gap, ev_gap = _craft_controlled_series_and_events(open_86=97.5)
    res_gap = run_zc_unified_replay(
        cfg=cfg,
        streams=[ZCStreamInput("breakout_4h", "4H", {"BTCUSDT": ser_gap}, {"BTCUSDT": ev_gap}, 0.025, 3, 0.50)],
        contracts={"BTCUSDT": contracts["BTCUSDT"]},
        equity0=500.0,
    )
    assert res_gap["n"] == 0


# ---------------------------------------------------------------------------
# 6. ZCRunner End-to-End Mock Exchange (3-TF PURE5, Physical Gates & Persistence)
# ---------------------------------------------------------------------------


class _FakeBitgetClient:
    """Minimal mock Bitget client for deterministic runner & quality-gate tests."""

    def __init__(self, bars_by_tf_sym: Mapping[tuple[str, str], list[OhlcBar]]) -> None:
        self._bars = bars_by_tf_sym
        self.requested_granularities: set[str] = set()

    @staticmethod
    def usdt_volume(ticker: Mapping[str, Any]) -> float:
        return float(ticker.get("usdtVolume") or 0.0)

    def contracts(self) -> list[dict[str, Any]]:
        return [
            {"symbol": "BTCUSDT", "minTradeNum": "0.001", "sizeMultiplier": "0.001", "volumePlace": "3", "pricePlace": "2", "minTradeUSDT": "5", "isRwa": "NO", "symbolStatus": "normal"},
            {"symbol": "NVDAUSDT", "minTradeNum": "0.01", "sizeMultiplier": "0.01", "volumePlace": "2", "pricePlace": "2", "minTradeUSDT": "5", "isRwa": "YES", "symbolStatus": "normal"},
            {"symbol": "SOXLUSDT", "minTradeNum": "0.01", "sizeMultiplier": "0.01", "volumePlace": "2", "pricePlace": "2", "minTradeUSDT": "5", "isRwa": "YES", "symbolStatus": "normal"},
            {"symbol": "BADSPREADUSDT", "minTradeNum": "0.01", "sizeMultiplier": "0.01", "volumePlace": "2", "pricePlace": "2", "minTradeUSDT": "5", "isRwa": "YES", "symbolStatus": "normal"},
            {"symbol": "THINRWAUSDT", "minTradeNum": "0.01", "sizeMultiplier": "0.01", "volumePlace": "2", "pricePlace": "2", "minTradeUSDT": "5", "isRwa": "YES", "symbolStatus": "normal"},
        ]

    def tickers(self) -> list[dict[str, Any]]:
        return [
            {"symbol": "BTCUSDT", "lastPr": "100.0", "bidPr": "99.98", "askPr": "100.02", "usdtVolume": "500000000"},
            {"symbol": "NVDAUSDT", "lastPr": "100.0", "bidPr": "99.97", "askPr": "100.03", "usdtVolume": "12000000"},
            {"symbol": "SOXLUSDT", "lastPr": "100.0", "bidPr": "99.97", "askPr": "100.03", "usdtVolume": "8000000"},
            {"symbol": "BADSPREADUSDT", "lastPr": "100.0", "bidPr": "99.75", "askPr": "100.25", "usdtVolume": "9000000"},
            {"symbol": "THINRWAUSDT", "lastPr": "100.0", "bidPr": "99.98", "askPr": "100.02", "usdtVolume": "200000"},
        ]

    def history_candles(
        self,
        symbol: str,
        granularity: str = "4H",
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int = 200,
    ) -> list[OhlcBar]:
        _ = start_ms
        self.requested_granularities.add(granularity)
        if granularity.startswith("1D"):
            tf, step = "1D", MS_PER_DAY
        elif granularity == "4H":
            tf, step = "4H", MS_4H
        else:
            tf, step = "1H", MS_PER_HOUR
        rows = self._bars.get((tf, symbol), [])
        if end_ms is not None:
            rows = [b for b in rows if b[0] + step <= end_ms]
        return rows[-limit:]


def test_zc_runner_physical_gates_3tf_state_persistence_and_status(tmp_path: Path) -> None:
    cfg: ZCConfig = load_zc_config()
    start_ms = 1_700_000_000_000
    ser_4h_ok = _make_synthetic_ohlc(350, seed=5, vol=0.012, bar_ms=MS_4H, start_ms=start_ms)
    ser_1h_ok = _make_synthetic_ohlc(400, seed=6, vol=0.008, bar_ms=MS_PER_HOUR, start_ms=start_ms)
    ser_1d_ok = _make_synthetic_ohlc(120, seed=7, vol=0.020, bar_ms=MS_PER_DAY, start_ms=start_ms)
    ser_4h_gap = _make_synthetic_ohlc(350, seed=5, vol=0.012, bar_ms=MS_4H, start_ms=start_ms)
    ser_4h_gap["o"][200] = ser_4h_gap["c"][199] * 1.18
    ser_4h_gap["h"][200] = ser_4h_gap["o"][200] * 1.01
    ser_4h_gap["l"][200] = ser_4h_gap["o"][200] * 0.99
    ser_4h_gap["c"][200] = ser_4h_gap["o"][200] * 1.005

    bars_map: dict[tuple[str, str], list[OhlcBar]] = {
        ("4H", "BTCUSDT"): _bars_from_series(ser_4h_ok),
        ("1H", "BTCUSDT"): _bars_from_series(ser_1h_ok),
        ("1D", "BTCUSDT"): _bars_from_series(ser_1d_ok),
        ("4H", "NVDAUSDT"): _bars_from_series(ser_4h_ok),
        ("1H", "NVDAUSDT"): _bars_from_series(ser_1h_ok),
        ("1D", "NVDAUSDT"): _bars_from_series(ser_1d_ok),
        ("4H", "SOXLUSDT"): _bars_from_series(ser_4h_gap),
        ("1H", "SOXLUSDT"): _bars_from_series(ser_1h_ok),
        ("1D", "SOXLUSDT"): _bars_from_series(ser_1d_ok),
    }
    fake = _FakeBitgetClient(bars_map)
    runner = ZCRunner(cfg, mode="paper", client=fake, runtime_dir=tmp_path)  # type: ignore[arg-type]
    now_t = max(int(ser_4h_ok["ts"][-1]) + MS_4H, int(ser_1d_ok["ts"][-1]) + MS_PER_DAY)
    hb = runner.step_once(ts_ms=now_t)

    # Gate 1 rejected BADSPREADUSDT (50 bps > 15 bps) & THINRWAUSDT (200k < 1M)
    assert runner.universe_crypto == ["BTCUSDT"]
    assert set(runner.universe_rwa) == {"NVDAUSDT", "SOXLUSDT"}
    # Gate 2 rejected SOXLUSDT purely on 18% OHLC gap while keeping NVDAUSDT & BTCUSDT!
    assert "SOXLUSDT" in runner.kline_rejected
    assert runner.kline_rejected["SOXLUSDT"].startswith("MAX_GAP")
    assert "NVDAUSDT" not in runner.kline_rejected
    assert "BTCUSDT" not in runner.kline_rejected
    # Verify strictly 3 native TFs fetched (`1D`, `4H`, `1H`) and ZERO `15m` API calls
    assert "15m" not in fake.requested_granularities
    assert "4H" in fake.requested_granularities
    assert "1H" in fake.requested_granularities
    assert any(g.startswith("1D") for g in fake.requested_granularities)
    # Verify multi-page candle fetch has ZERO skipped bars across 200-bar page boundaries
    fetched_btc = runner._bars_cache[("4H", "BTCUSDT")]
    assert len(fetched_btc) == 350
    assert all(fetched_btc[i][0] - fetched_btc[i - 1][0] == MS_4H for i in range(1, len(fetched_btc)))
    assert hb["step_count"] == 1
    assert (tmp_path / "state.json").exists()
    assert (tmp_path / "heartbeat.json").exists()

    # Status snapshot & dashboard formatter report OK and v8.0 Clean-Map PURE5
    snap = build_zc_status_snapshot(DEFAULT_ZC_CONFIG, mode="paper", runtime_dir=tmp_path)
    assert snap["health"] == OK
    text = format_zc_status_text(snap)
    assert "Market Operator v8.0 Clean-Map PURE5" in text
    assert "kline_rejected=1" in text
    for sname in ("breakout_4h", "fractal_4h", "intraday_1h", "spring_4h", "spring_1d"):
        assert sname in text

    # Paper position persistence & reload across restarts (including role-matched stage1_frac!)
    runner.positions["BTCUSDT"] = ZCPosition(
        stream="spring_4h",
        timeframe="4H",
        symbol="BTCUSDT",
        asset_class="crypto",
        direction=1,
        kind=KIND_SPRING,
        qty=1.0,
        orig_qty=1.0,
        entry_price=100.0,
        stop_price=95.0,
        init_stop=95.0,
        target_price=108.0,
        opened_ts_ms=start_ms,
        decision_ts_ms=start_ms,
        stage1_frac=0.35,
    )
    runner._save_state(now_t)
    reloaded = ZCRunner(cfg, mode="paper", client=fake, runtime_dir=tmp_path)  # type: ignore[arg-type]
    assert "BTCUSDT" in reloaded.positions
    assert reloaded.positions["BTCUSDT"].stop_price == 95.0
    assert math.isclose(reloaded.positions["BTCUSDT"].stage1_frac, 0.35)
    assert reloaded.positions["BTCUSDT"].kind == KIND_SPRING
    assert reloaded.positions["BTCUSDT"].stream == "spring_4h"
    assert reloaded.positions["BTCUSDT"].direction == 1
    assert KIND_HL_BOS == 1


# ---------------------------------------------------------------------------
# 7. ZCSupervisor, External-Position Collision Guard & Clean CLI
# ---------------------------------------------------------------------------


def test_zc_supervisor_restarts_dead_pid_and_respects_budget(tmp_path: Path) -> None:
    import sys

    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import zc_supervisor as sup_mod

    cfg = load_zc_config(DEFAULT_ZC_CONFIG, profile="snowball")
    spawned: list[list[str]] = []
    alerts: list[str] = []

    class _FakeTg:
        def send_alert(self, text: str) -> None:
            alerts.append(text)

    def _spawner(argv: Any, *, cwd: Path, stdout_path: Path, stderr_path: Path) -> int:
        _ = (cwd, stdout_path, stderr_path)
        spawned.append(list(argv))
        return 42_000 + len(spawned)

    sup = sup_mod.ZCSupervisor(
        cfg,
        config_path=DEFAULT_ZC_CONFIG,
        mode="live",
        runtime_dir=tmp_path,
        notifier=_FakeTg(),
        spawner=_spawner,
        terminator=lambda pid, timeout=10.0: True,
        alive_checker=lambda pid: False,
    )
    # No heartbeat yet -> spawns zc_runner.py cleanly
    res1 = sup.check_once(at_ms=1_700_000_000_000)
    assert res1["action"] == "restart"
    assert res1["new_pid"] == 42_001
    assert len(spawned) == 1
    assert any("zc_runner.py" in arg for arg in spawned[0])
    assert "--profile" in spawned[0] and "snowball" in spawned[0]
    assert len(alerts) == 1

    # Healthy heartbeat with live PID -> no-op
    now_t = 1_700_000_050_000
    (tmp_path / "heartbeat.json").write_text(
        json.dumps({"schema": 1, "pid": 42_001, "status": "ok", "ts_ms": now_t}),
        encoding="utf-8",
    )
    sup._alive = lambda pid: pid == 42_001
    res2 = sup.check_once(at_ms=now_t + 5_000)
    assert res2["action"] == "none"


def test_zc_runner_external_position_guard_and_cli_aliases(tmp_path: Path) -> None:
    from market_operator.cli import _build_parser

    # Clean primary commands + backwards-compatible aliases both parse
    ap = _build_parser()
    assert ap.parse_args(["run", "--mode", "live", "--profile", "snowball"]).cmd == "run"
    assert ap.parse_args(["status", "--mode", "live"]).cmd == "status"
    assert ap.parse_args(["backtest", "--profile", "snowball"]).cmd == "backtest"
    assert ap.parse_args(["zc-status", "--mode", "paper"]).cmd == "zc-status"

    # External exchange position prevents duplicate/conflicting entry
    class _LiveFake(_FakeBitgetClient):
        def balance(self) -> dict[str, Any]:
            return {"equity": 200.0, "unrealized_pl": 0.0}

        def position_mode(self, symbol: str) -> str:
            _ = symbol
            return "hedge_mode"

        def positions(self) -> list[dict[str, Any]]:
            return [{"symbol": "BTCUSDT", "direction": -1, "qty": 0.05, "entry_price": 100.0, "mark_price": 100.0}]

    cfg = load_zc_config()
    fake = _LiveFake({})
    runner = ZCRunner(cfg, mode="live", client=fake, runtime_dir=tmp_path)  # type: ignore[arg-type]
    # Live mode initializes daily baseline from real synced balance, never paper_initial_equity
    assert runner.daily_utc_day == ""
    assert runner.daily_start_equity == 0.0
    runner._ensure_live_account_sync()
    runner._update_daily_breaker(1_700_000_000_000)
    assert math.isclose(runner.daily_start_equity, 200.0)
    assert runner.daily_halted is False
    runner._reconcile_live_positions(1_700_000_000_000)
    assert "BTCUSDT" in runner.external_symbols
    assert math.isclose(runner.external_notional, 5.0)

