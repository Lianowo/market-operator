"""Comprehensive 8-Gate Mathematical Invariance & Production Suite for `market_operator` v2.1 Dual Core.

Verifies BOTH orthogonal sub-ledgers (`kinetic` + `elastic`) and BOTH exit modes (`OrthoA` & `HiWR55`):
  Gate 0: AST Zero Legacy Strategy Coupling (no imports of structure/level/events/routing/position/campaign/...).
  Gate 1: Exact Price Scale Invariance (`P -> alpha * P` for alpha in {1000.0, 0.0001, 1e-6}).
  Gate 2: Exact Zero-Volume & Random-Volume Invariance across BOTH sub-ledgers.
  Gate 3: Exact Additive Chart-Reflection Mirror Symmetry (`P' = M - P`) across BOTH sub-ledgers.
  Gate 4: Strict Causal Zero-Lookahead (`[:k]` vs `[:N]` bit-identical + `open_ts > decision_ts`).
  Gate 5: True Two-Independent-Sub-Ledger Isolation (`0.00` cross-contamination between Kinetic & Elastic).
  Gate 6: Production `DualCoreRunner` Paper/Live Execution, Native SL/TP + Half-BE Partial TP + `modify_stop_loss`, Restart, & RWA Gate.
  Gate 7: Exact RWA Closed-Session Flatline Invariance (`H == L` bars never pollute ATR/Kinetic/Elastic or fills).
  Gate 8: `small_account` & `small_account_hiwr` Monotonic HWM Tiered Auto-De-Risking (`4.0% -> 3.0% -> 2.0% -> 1.4%`).
"""

from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from market_operator.broker import ContractSpec
from market_operator.dual_config import DEFAULT_DUAL_CONFIG, load_dual_config
from market_operator.dual_ledger import (
    run_dual_subledger_replay,
    run_single_subledger_replay,
    run_unified_multipillar_replay,
)
from market_operator.dual_runner import DualCoreRunner, is_continuous_session_rwa
from market_operator.dual_signals import (
    compute_conviction_multiplier,
    compute_impulse_dominance,
    evaluate_elastic_signal,
    prepare_ohlc_series,
    scan_cascade_signals,
    scan_cohesive_leader_lag_signals,
    scan_kinetic_signals,
)

ROOT = Path(__file__).resolve().parents[1]
MS_4H = 14_400_000
LEGACY_FORBIDDEN = frozenset({
    "structure", "level", "events", "hypothesis", "routing",
    "position", "trigger", "scenario", "campaign", "replay", "engine",
})


def _make_synthetic_ohlcv(n: int = 420, seed: int = 42, base_price: float = 1000.0) -> list[tuple[int, float, float, float, float, float]]:
    """Generate multi-regime trending OHLCV bars with periodic panic dips so BOTH Kinetic & Elastic trigger cleanly."""
    rng = np.random.default_rng(seed)
    t0 = 1_730_000_000_000
    px = float(base_price)
    bars: list[tuple[int, float, float, float, float, float]] = []
    for i in range(n):
        cycle = (i // 85) % 2
        drift = +0.0075 if cycle == 0 else -0.0075
        o = px
        # Inject periodic sharp counter-trend panic flush inside sustained trend so Elastic triggers reliably
        in_phase = i % 85
        if in_phase in (45, 65):
            ret = (-0.042 if cycle == 0 else +0.042) + float(rng.normal(0.0, 0.004))
        elif in_phase in (46, 66):
            ret = (+0.025 if cycle == 0 else -0.025) + float(rng.normal(0.0, 0.004))
        else:
            ret = drift + float(rng.normal(0.0, 0.011))
        c = max(o * (1.0 + ret), base_price * 0.1)
        wick_up = abs(float(rng.normal(0.0, 0.007))) * o
        wick_dn = abs(float(rng.normal(0.0, 0.007))) * o
        h = max(o, c) + wick_up
        lo = max(min(o, c) - wick_dn, base_price * 0.05)
        vol = float(rng.uniform(100.0, 50_000.0))
        bars.append((t0 + i * MS_4H, o, h, lo, c, vol))
        px = c
    return bars


def _reflect_bars(bars: list[tuple[int, float, float, float, float, float]], mirror_m: float) -> list[tuple[int, float, float, float, float, float]]:
    """Exact additive chart reflection P' = M - P (swaps High <-> Low, flips Bull <-> Bear)."""
    return [(ts, mirror_m - o, mirror_m - lo, mirror_m - h, mirror_m - c, v) for ts, o, h, lo, c, v in bars]


def _scale_bars(bars: list[tuple[int, float, float, float, float, float]], alpha: float) -> list[tuple[int, float, float, float, float, float]]:
    return [(ts, o * alpha, h * alpha, lo * alpha, c * alpha, v) for ts, o, h, lo, c, v in bars]


def test_gate_0_ast_zero_legacy_strategy_coupling() -> None:
    """New core modules must have ZERO AST imports from legacy strategy modules."""
    targets = [
        ROOT / "src" / "market_operator" / "dual_config.py",
        ROOT / "src" / "market_operator" / "dual_signals.py",
        ROOT / "src" / "market_operator" / "dual_ledger.py",
        ROOT / "src" / "market_operator" / "dual_runner.py",
        ROOT / "scripts" / "dual_runner.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = set(alias.name.split("."))
                    assert not (parts & LEGACY_FORBIDDEN), f"{path.name} imports forbidden legacy module: {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod_parts = set((node.module or "").split("."))
                assert not (mod_parts & LEGACY_FORBIDDEN), f"{path.name} imports from forbidden legacy module: {node.module}"
                for alias in node.names:
                    assert alias.name not in LEGACY_FORBIDDEN, f"{path.name} imports forbidden symbol: {alias.name}"


@pytest.mark.parametrize("alpha", [1000.0, 0.0001, 1e-6])
def test_gate_1_exact_price_scale_invariance(alpha: float) -> None:
    """Scaling all prices by alpha > 0 leaves dimensionless features & signals invariant and scales stops linearly."""
    cfg = load_dual_config(DEFAULT_DUAL_CONFIG)
    bars_base = _make_synthetic_ohlcv(n=450, seed=7, base_price=500.0)
    bars_scaled = _scale_bars(bars_base, alpha)

    s_base = prepare_ohlc_series(bars_base, MS_4H, cfg.strategy)
    s_scaled = prepare_ohlc_series(bars_scaled, MS_4H, cfg.strategy)

    np.testing.assert_allclose(s_scaled["atr14"], s_base["atr14"] * alpha, rtol=1e-11, atol=0.0)
    np.testing.assert_allclose(s_scaled["ret30"], s_base["ret30"], rtol=1e-11, atol=1e-12)
    np.testing.assert_allclose(s_scaled["z_slow"], s_base["z_slow"], rtol=1e-11, atol=1e-12)
    np.testing.assert_allclose(s_scaled["z_ema"], s_base["z_ema"], rtol=1e-11, atol=1e-12)

    for idx in (80, 160, 240, 320):
        l1 = compute_impulse_dominance(s_base["h"], s_base["l"], s_base["c"], idx, cfg.strategy.win_imp)
        l2 = compute_impulse_dominance(s_scaled["h"], s_scaled["l"], s_scaled["c"], idx, cfg.strategy.win_imp)
        assert l2 == pytest.approx(l1, rel=1e-11, abs=1e-12)

    k_base = scan_kinetic_signals(s_base, cfg.strategy)
    k_scaled = scan_kinetic_signals(s_scaled, cfg.strategy)
    assert len(k_base) > 3, "Synthetic fixture should produce Kinetic signals"
    assert sorted(k_base.keys()) == sorted(k_scaled.keys())
    for idx in k_base:
        assert len(k_base[idx]) == len(k_scaled[idx])
        for sb, ss in zip(k_base[idx], k_scaled[idx]):
            assert ss.direction == sb.direction
            assert ss.pool_age == sb.pool_age
            assert ss.priority == pytest.approx(sb.priority, rel=1e-11, abs=1e-12)
            assert ss.meta_b == pytest.approx(sb.meta_b, rel=1e-11, abs=1e-12)
            assert ss.stop_price == pytest.approx(sb.stop_price * alpha, rel=1e-11, abs=0.0)

    el_hits = 0
    for idx in range(len(bars_base)):
        eb = evaluate_elastic_signal(s_base, idx, cfg.strategy)
        es = evaluate_elastic_signal(s_scaled, idx, cfg.strategy)
        assert (eb is None) == (es is None)
        if eb is not None and es is not None:
            el_hits += 1
            assert es.direction == eb.direction
            assert es.priority == pytest.approx(eb.priority, rel=1e-11, abs=1e-12)
            assert es.stop_price == pytest.approx(eb.stop_price * alpha, rel=1e-11, abs=0.0)
    assert el_hits >= 2, "Synthetic fixture should produce ElasticPullback signals"


def test_gate_2_exact_zero_and_random_volume_invariance() -> None:
    """Zero volume or extreme random volume spikes must produce BIT-IDENTICAL signals across both sub-ledgers."""
    cfg = load_dual_config(DEFAULT_DUAL_CONFIG)
    bars = _make_synthetic_ohlcv(n=450, seed=13)
    rng = np.random.default_rng(999)
    bars_zero_v = [(ts, o, h, lo, c, 0.0) for ts, o, h, lo, c, _v in bars]
    bars_wild_v = [(ts, o, h, lo, c, float(rng.uniform(0.0, 1e12))) for ts, o, h, lo, c, _v in bars]

    s0 = prepare_ohlc_series(bars, MS_4H, cfg.strategy)
    sz = prepare_ohlc_series(bars_zero_v, MS_4H, cfg.strategy)
    sw = prepare_ohlc_series(bars_wild_v, MS_4H, cfg.strategy)

    for s_alt in (sz, sw):
        assert np.array_equal(s_alt["atr14"], s0["atr14"])
        assert np.array_equal(s_alt["ret30"], s0["ret30"])
        assert np.array_equal(s_alt["z_slow"], s0["z_slow"])
        assert np.array_equal(s_alt["z_ema"], s0["z_ema"])
        assert scan_kinetic_signals(s_alt, cfg.strategy) == scan_kinetic_signals(s0, cfg.strategy)
        for idx in range(len(bars)):
            assert evaluate_elastic_signal(s_alt, idx, cfg.strategy) == evaluate_elastic_signal(s0, idx, cfg.strategy)


def test_gate_3_exact_additive_chart_reflection_mirror_symmetry() -> None:
    """Additive chart reflection P' = M - P must negate continuous features and map Long <-> Short 1-to-1."""
    cfg = load_dual_config(DEFAULT_DUAL_CONFIG)
    bars = _make_synthetic_ohlcv(n=450, seed=21, base_price=1000.0)
    mirror_m = max(b[2] for b in bars) * 3.0 + 5000.0
    bars_ref = _reflect_bars(bars, mirror_m)

    s_orig = prepare_ohlc_series(bars, MS_4H, cfg.strategy)
    s_ref = prepare_ohlc_series(bars_ref, MS_4H, cfg.strategy)

    np.testing.assert_allclose(s_ref["atr14"], s_orig["atr14"], rtol=1e-11, atol=1e-10)
    np.testing.assert_allclose(s_ref["ret30"], -s_orig["ret30"], rtol=1e-11, atol=1e-11)
    np.testing.assert_allclose(s_ref["z_slow"], -s_orig["z_slow"], rtol=1e-11, atol=1e-11)
    np.testing.assert_allclose(s_ref["z_ema"], -s_orig["z_ema"], rtol=1e-10, atol=1e-10)

    for idx in (75, 150, 225, 300, 375):
        l_orig = compute_impulse_dominance(s_orig["h"], s_orig["l"], s_orig["c"], idx, cfg.strategy.win_imp)
        l_ref = compute_impulse_dominance(s_ref["h"], s_ref["l"], s_ref["c"], idx, cfg.strategy.win_imp)
        assert l_ref == pytest.approx(-l_orig, rel=1e-11, abs=1e-11)

    k_orig = scan_kinetic_signals(s_orig, cfg.strategy)
    k_ref = scan_kinetic_signals(s_ref, cfg.strategy)
    assert len(k_orig) > 3
    assert sorted(k_orig.keys()) == sorted(k_ref.keys())
    for idx in k_orig:
        so_list = sorted(k_orig[idx], key=lambda x: x.direction)
        sr_list = sorted(k_ref[idx], key=lambda x: -x.direction)
        assert len(so_list) == len(sr_list)
        for so, sr in zip(so_list, sr_list):
            assert sr.direction == -so.direction
            assert sr.pool_age == so.pool_age
            assert sr.priority == pytest.approx(so.priority, rel=1e-10, abs=1e-10)
            assert sr.meta_b == pytest.approx(so.meta_b, rel=1e-10, abs=1e-10)
            assert sr.stop_price == pytest.approx(mirror_m - so.stop_price, rel=1e-10, abs=1e-8)

    el_count = 0
    for idx in range(len(bars)):
        eo = evaluate_elastic_signal(s_orig, idx, cfg.strategy)
        er = evaluate_elastic_signal(s_ref, idx, cfg.strategy)
        assert (eo is None) == (er is None)
        if eo is not None and er is not None:
            el_count += 1
            assert er.direction == -eo.direction
            assert er.priority == pytest.approx(eo.priority, rel=1e-10, abs=1e-10)
            assert er.stop_price == pytest.approx(mirror_m - eo.stop_price, rel=1e-10, abs=1e-8)
    assert el_count >= 2


def test_gate_4_strict_causal_zero_lookahead() -> None:
    """Truncating bars to `[:cut]` vs full `[:N]` must produce bit-identical features & signals, and `open_ts > decision_ts`."""
    cfg = load_dual_config(DEFAULT_DUAL_CONFIG)
    bars = _make_synthetic_ohlcv(n=450, seed=31)
    s_full = prepare_ohlc_series(bars, MS_4H, cfg.strategy)
    k_full = scan_kinetic_signals(s_full, cfg.strategy)

    for cut in (95, 200, 320):
        s_cut = prepare_ohlc_series(bars[:cut], MS_4H, cfg.strategy)
        assert np.array_equal(s_cut["atr14"], s_full["atr14"][:cut])
        assert np.array_equal(s_cut["ret30"], s_full["ret30"][:cut])
        assert np.array_equal(s_cut["z_slow"], s_full["z_slow"][:cut])
        assert np.array_equal(s_cut["z_ema"], s_full["z_ema"][:cut])

        k_cut = scan_kinetic_signals(s_cut, cfg.strategy)
        k_full_prefix = {idx: sigs for idx, sigs in k_full.items() if idx < cut}
        assert k_cut == k_full_prefix

        for idx in range(cut):
            assert evaluate_elastic_signal(s_cut, idx, cfg.strategy) == evaluate_elastic_signal(s_full, idx, cfg.strategy)

    specs = {
        f"SYM{i}USDT": ContractSpec(f"SYM{i}USDT", 0.001, 0.001, 3, 4, 5.0, is_rwa=False)
        for i in range(4)
    }
    smap = {
        f"SYM{i}USDT": prepare_ohlc_series(_make_synthetic_ohlcv(n=450, seed=100 + i), MS_4H, cfg.strategy)
        for i in range(4)
    }
    res = run_dual_subledger_replay(smap, specs, cfg, equity0=1000.0)
    assert res["n_all"] > 0
    assert res["sub_ledgers"]["kinetic"]["n_all"] > 0
    assert res["sub_ledgers"]["elastic"]["n_all"] > 0
    for tr in res["trades"]:
        assert int(tr["open_ts"]) > int(tr["decision_ts"])


def test_gate_5_true_two_independent_subledger_isolation() -> None:
    """Sub-Ledger A (`kinetic`) must be 100% unaffected (`0.00` diff) by Sub-Ledger B (`elastic`) activity."""
    cfg = load_dual_config(DEFAULT_DUAL_CONFIG)
    specs = {
        f"COIN{i}USDT": ContractSpec(f"COIN{i}USDT", 0.001, 0.001, 3, 4, 5.0, is_rwa=False)
        for i in range(6)
    }
    smap = {
        f"COIN{i}USDT": prepare_ohlc_series(_make_synthetic_ohlcv(n=450, seed=200 + i), MS_4H, cfg.strategy)
        for i in range(6)
    }

    solo_kin = run_single_subledger_replay(
        smap, specs, cfg.kinetic, cfg.strategy, cfg.execution, equity0=1000.0 * cfg.kinetic.weight
    )
    solo_el = run_single_subledger_replay(
        smap, specs, cfg.elastic, cfg.strategy, cfg.execution, equity0=1000.0 * cfg.elastic.weight
    )
    dual = run_dual_subledger_replay(smap, specs, cfg, equity0=1000.0)

    assert dual["sub_ledgers"]["kinetic"]["eq"] == solo_kin["eq"]
    assert dual["sub_ledgers"]["kinetic"]["cash"] == solo_kin["cash"]
    assert dual["sub_ledgers"]["kinetic"]["n"] == solo_kin["n"]
    assert dual["sub_ledgers"]["elastic"]["eq"] == solo_el["eq"]
    assert dual["sub_ledgers"]["elastic"]["cash"] == solo_el["cash"]
    assert dual["sub_ledgers"]["elastic"]["n"] == solo_el["n"]
    assert dual["eq"] == pytest.approx(solo_kin["eq"] + solo_el["eq"], abs=0.02)
    assert dual["cash"] == pytest.approx(solo_kin["cash"] + solo_el["cash"], abs=0.02)

    cfg_stressed_el = replace(cfg, elastic=replace(cfg.elastic, max_positions=1, risk_frac=0.05))
    dual_stressed = run_dual_subledger_replay(smap, specs, cfg_stressed_el, equity0=1000.0)
    assert dual_stressed["sub_ledgers"]["kinetic"] == dual["sub_ledgers"]["kinetic"]


class _MockBitgetClient:
    """Deterministic in-memory Bitget mock verifying live order/SL/TP1/TP2/modify calls without network."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._seq = 0

    def require_credentials(self) -> None:
        return None

    def balance(self, margin_coin: str = "USDT") -> dict[str, Any]:
        return {"available": 1000.0, "equity": 1000.0, "unrealized_pl": 0.0}

    def set_leverage(self, symbol: str, leverage: int, hold_side: str | None = None) -> dict[str, Any]:
        self.calls.append(("set_leverage", {"symbol": symbol, "leverage": leverage, "hold_side": hold_side}))
        return {}

    def place_market_order(self, symbol: str, **kwargs: Any) -> dict[str, Any]:
        self._seq += 1
        self.calls.append(("place_market_order", {"symbol": symbol, **kwargs}))
        return {"orderId": f"m_{self._seq}"}

    def order_detail(self, symbol: str, order_id: str) -> dict[str, Any]:
        return {}

    def place_stop_loss(self, symbol: str, **kwargs: Any) -> dict[str, Any]:
        self._seq += 1
        self.calls.append(("place_stop_loss", {"symbol": symbol, **kwargs}))
        return {"orderId": f"sl_{self._seq}"}

    def place_take_profit(self, symbol: str, **kwargs: Any) -> dict[str, Any]:
        self._seq += 1
        self.calls.append(("place_take_profit", {"symbol": symbol, **kwargs}))
        return {"orderId": f"tp_{self._seq}"}

    def place_partial_take_profit(self, symbol: str, **kwargs: Any) -> dict[str, Any]:
        self._seq += 1
        self.calls.append(("place_partial_take_profit", {"symbol": symbol, **kwargs}))
        return {"orderId": f"tp1_{self._seq}"}

    def modify_stop_loss(self, symbol: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("modify_stop_loss", {"symbol": symbol, **kwargs}))
        return {}

    def cancel_tpsl_order(self, symbol: str, order_id: str) -> dict[str, Any]:
        self.calls.append(("cancel_tpsl_order", {"symbol": symbol, "order_id": order_id}))
        return {}

    def positions(self) -> list[dict[str, Any]]:
        return []


def test_gate_6_production_runner_paper_live_half_be_and_rwa_gate(tmp_path: Path) -> None:
    """Verify DualCoreRunner atomic restart, RWA calendar gate, Live SL/TP, and HiWR55 Half-BE partial harvest."""
    cfg_st = load_dual_config(DEFAULT_DUAL_CONFIG, profile="steady")
    bars_a = _make_synthetic_ohlcv(n=320, seed=55, base_price=500.0)
    bars_rwa = _make_synthetic_ohlcv(n=320, seed=55, base_price=200.0)
    s_a = prepare_ohlc_series(bars_a, MS_4H, cfg_st.strategy)
    k_sigs = scan_kinetic_signals(s_a, cfg_st.strategy)
    first_k_idx = sorted(k_sigs.keys())[0]

    # 1. Paper mode + RWA session block test + atomic state reload
    mock_cli = _MockBitgetClient()
    runner = DualCoreRunner(
        cfg_st,
        mode="paper",
        client=mock_cli,
        notifier=None,
        secrets={},
        runtime_dir=tmp_path / "dual_paper",
        clock_ms=lambda: int(bars_a[first_k_idx][0]) + MS_4H,
        session_block_fn=lambda is_rwa, sym, moment, bar, history=None: "RWA_MARKET_CLOSED" if is_rwa else None,
    )
    runner.contracts = {
        "BTCUSDT": ContractSpec("BTCUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=False),
        "NVDAUSDT": ContractSpec("NVDAUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=True),
    }
    hb = runner.step_on_series({
        "BTCUSDT": prepare_ohlc_series(bars_a[: first_k_idx + 1], MS_4H, cfg_st.strategy),
        "NVDAUSDT": prepare_ohlc_series(bars_rwa[: first_k_idx + 1], MS_4H, cfg_st.strategy),
    })
    assert hb["status"] == "ok"
    assert "BTCUSDT" in runner.sub_ledgers["kinetic"].positions
    assert "NVDAUSDT" not in runner.sub_ledgers["kinetic"].positions
    assert mock_cli.calls == []

    restarted = DualCoreRunner(
        cfg_st, mode="paper", client=mock_cli, notifier=None, secrets={}, runtime_dir=tmp_path / "dual_paper"
    )
    assert "BTCUSDT" in restarted.sub_ledgers["kinetic"].positions
    assert restarted.sub_ledgers["kinetic"].positions["BTCUSDT"].tp_price is not None
    assert restarted.step_count == 1

    # 2. Live mode with HiWR55 (`small_account_hiwr`): verifies place_partial_take_profit + Half-BE modify_stop_loss!
    cfg_hw = load_dual_config(DEFAULT_DUAL_CONFIG, profile="small_account_hiwr")
    assert cfg_hw.strategy.kinetic_tp1_frac == pytest.approx(0.40)
    assert cfg_hw.strategy.kinetic_stop_shift_r == pytest.approx(-0.5)
    assert cfg_hw.strategy.kinetic_rr == pytest.approx(3.5)

    live_cli = _MockBitgetClient()
    live_runner = DualCoreRunner(
        cfg_hw,
        mode="live",
        client=live_cli,
        notifier=None,
        secrets={"BITGET_API_KEY": "k", "BITGET_API_SECRET": "s", "BITGET_API_PASSPHRASE": "p"},
        runtime_dir=tmp_path / "dual_live_hiwr",
        clock_ms=lambda: int(bars_a[first_k_idx][0]) + MS_4H,
    )
    live_runner.contracts = {"BTCUSDT": ContractSpec("BTCUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=False)}
    live_runner.step_on_series({"BTCUSDT": prepare_ohlc_series(bars_a[: first_k_idx + 1], MS_4H, cfg_hw.strategy)})

    call_names = [c[0] for c in live_cli.calls]
    assert "place_market_order" in call_names
    assert "place_stop_loss" in call_names
    assert "place_partial_take_profit" in call_names
    assert "place_take_profit" in call_names
    pos = live_runner.sub_ledgers["kinetic"].positions["BTCUSDT"]
    assert pos.tp1_price is not None and pos.tp1_qty > 0.0 and not pos.tp1_hit
    orig_stop = pos.stop_price
    orig_qty = pos.qty

    # Feed a next closed bar that penetrates TP1 (without hitting stop or TP2) -> triggers partial harvest + Half-BE!
    next_ts = int(bars_a[first_k_idx][0]) + MS_4H
    if pos.direction > 0:
        hit_bar = (next_ts, pos.entry_price, pos.tp1_price * 1.005, pos.entry_price * 0.999, pos.tp1_price, 1000.0)
    else:
        hit_bar = (next_ts, pos.entry_price, pos.entry_price * 1.001, pos.tp1_price * 0.995, pos.tp1_price, 1000.0)
    bars_next = list(bars_a[: first_k_idx + 1]) + [hit_bar]
    live_runner.step_on_series({"BTCUSDT": prepare_ohlc_series(bars_next, MS_4H, cfg_hw.strategy)}, now=next_ts + MS_4H)

    pos_after = live_runner.sub_ledgers["kinetic"].positions["BTCUSDT"]
    assert pos_after.tp1_hit is True
    assert pos_after.qty < orig_qty
    assert (pos_after.direction * (pos_after.stop_price - orig_stop)) > 0.0
    assert any(c[0] == "modify_stop_loss" for c in live_cli.calls)

    # Simulate normalized BitgetLiveClient.positions() still reporting all open positions -> reconcile MUST NOT close any!
    open_snapshot = [
        {"symbol": s, "direction": p.direction, "qty": p.qty}
        for sl_ in live_runner.sub_ledgers.values()
        for s, p in sl_.positions.items()
    ]
    live_cli.positions = lambda: open_snapshot  # type: ignore[method-assign]
    assert live_runner.reconcile_live_positions() == []
    assert "BTCUSDT" in live_runner.sub_ledgers["kinetic"].positions

    # Simulate native exchange SL/TP fill: exchange reports 0 open positions -> reconcile removes locally WITHOUT duplicate market close!
    live_cli.positions = lambda: []  # type: ignore[method-assign]
    m_before = sum(1 for c in live_cli.calls if c[0] == "place_market_order")
    rec_actions = live_runner.reconcile_live_positions()
    assert any("BTCUSDT" in a for a in rec_actions)
    assert "BTCUSDT" not in live_runner.sub_ledgers["kinetic"].positions
    assert sum(1 for c in live_cli.calls if c[0] == "place_market_order") == m_before
    assert any(c[0] == "cancel_tpsl_order" for c in live_cli.calls)


def test_gate_7_rwa_flatline_invariance() -> None:
    """Interleaving closed-session flatlines (`H == L`) must leave active-bar features, signals, and fills invariant."""
    cfg = load_dual_config(DEFAULT_DUAL_CONFIG)
    base_bars = _make_synthetic_ohlcv(n=450, seed=77, base_price=250.0)
    t0 = 1_730_000_000_000
    step_ms = 7_200_000

    padded_bars: list[tuple[int, float, float, float, float, float]] = []
    orig_to_padded: list[int] = []
    cur_ts = t0
    first_px = base_bars[0][1]
    for _ in range(10):
        padded_bars.append((cur_ts, first_px, first_px, first_px, first_px, 0.0))
        cur_ts += step_ms

    for i, (_ts, o, h, lo, c, v) in enumerate(base_bars):
        orig_to_padded.append(len(padded_bars))
        padded_bars.append((cur_ts, o, h, lo, c, v))
        cur_ts += step_ms
        if (i + 1) % 4 == 0:
            for _ in range(8):
                padded_bars.append((cur_ts, c, c, c, c, 0.0))
                cur_ts += step_ms

    last_c = base_bars[-1][4]
    for _ in range(6):
        padded_bars.append((cur_ts, last_c, last_c, last_c, last_c, 0.0))
        cur_ts += step_ms

    s_base = prepare_ohlc_series(base_bars, step_ms, cfg.strategy)
    s_pad = prepare_ohlc_series(padded_bars, step_ms, cfg.strategy)
    idx_arr = np.array(orig_to_padded, dtype=np.int64)

    assert np.array_equal(s_pad["act_idx"], idx_arr)
    assert np.array_equal(s_pad["atr14"][idx_arr], s_base["atr14"])
    assert np.array_equal(s_pad["ret30"][idx_arr], s_base["ret30"])
    assert np.array_equal(s_pad["z_slow"][idx_arr], s_base["z_slow"])
    assert np.array_equal(s_pad["z_ema"][idx_arr], s_base["z_ema"])
    assert np.all(s_pad["atr14"][:10] == 0.0)
    assert np.all(s_pad["z_slow"][:10] == 0.0)
    assert s_pad["atr14"][orig_to_padded[3] + 1] == s_base["atr14"][3]
    assert s_pad["z_ema"][orig_to_padded[99] + 1] == s_base["z_ema"][99]

    k_base = scan_kinetic_signals(s_base, cfg.strategy)
    k_pad = scan_kinetic_signals(s_pad, cfg.strategy)
    assert len(k_base) > 3
    padded_idx_set = set(orig_to_padded)
    assert all(k in padded_idx_set for k in k_pad)
    assert sorted(k_pad.keys()) == sorted(orig_to_padded[k] for k in k_base)
    for i_orig, sigs_b in k_base.items():
        sigs_p = k_pad[orig_to_padded[i_orig]]
        assert len(sigs_p) == len(sigs_b)
        for sb, sp in zip(sigs_b, sigs_p):
            assert sp.direction == sb.direction
            assert sp.ref_price == sb.ref_price
            assert sp.stop_price == sb.stop_price
            assert sp.priority == sb.priority
            assert sp.meta_b == sb.meta_b
            assert sp.pool_age == sb.pool_age

    el_hits = 0
    for j in range(len(padded_bars)):
        if j not in padded_idx_set:
            assert evaluate_elastic_signal(s_pad, j, cfg.strategy) is None
    for i_orig, j_pad in enumerate(orig_to_padded):
        eb = evaluate_elastic_signal(s_base, i_orig, cfg.strategy)
        ep = evaluate_elastic_signal(s_pad, j_pad, cfg.strategy)
        assert (eb is None) == (ep is None)
        if eb is not None and ep is not None:
            el_hits += 1
            assert ep.direction == eb.direction
            assert ep.ref_price == eb.ref_price
            assert ep.stop_price == eb.stop_price
            assert ep.priority == eb.priority
    assert el_hits >= 2

    cut = orig_to_padded[179] + 3
    s_cut = prepare_ohlc_series(padded_bars[:cut], step_ms, cfg.strategy)
    assert np.array_equal(s_cut["atr14"], s_pad["atr14"][:cut])
    assert np.array_equal(s_cut["z_ema"], s_pad["z_ema"][:cut])
    assert scan_kinetic_signals(s_cut, cfg.strategy) == {k: v for k, v in k_pad.items() if k < cut}

    spec_rwa = {"NVDAUSDT": ContractSpec("NVDAUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=True)}
    res = run_single_subledger_replay(
        {"NVDAUSDT": s_pad}, spec_rwa, cfg.kinetic, cfg.strategy, cfg.execution,
        equity0=1000.0, session_block_fn=lambda *a, **kw: None,
    )
    assert res["n_all"] > 0
    active_ts_set = {int(s_pad["ts"][j]) for j in orig_to_padded}
    for row in res["ledger"]:
        if row.get("kind") in ("OPEN", "EXIT", "LIMIT_FILL"):
            assert int(row["ts"]) in active_ts_set


def test_gate_8_small_account_tiered_derisking(tmp_path: Path) -> None:
    """Verify `small_account` & `small_account_hiwr` monotonic HWM auto-de-risking in Runner & Broker."""
    for prof in ("small_account", "small_account_hiwr"):
        cfg = load_dual_config(DEFAULT_DUAL_CONFIG, profile=prof)
        assert cfg.profile == prof
        assert cfg.kinetic.risk_frac == pytest.approx(0.040)
        assert cfg.kinetic.dynamic_risk_tiers == (
            (2500.0, 0.040),
            (15000.0, 0.030),
            (50000.0, 0.020),
            (1_000_000_000.0, 0.014),
        )
        assert cfg.elastic.dynamic_risk_tiers == cfg.kinetic.dynamic_risk_tiers
        doc = cfg.to_dict()
        assert doc["elastic"]["dynamic_risk_tiers"][-1] == [1_000_000_000.0, 0.014]

    cfg = load_dual_config(DEFAULT_DUAL_CONFIG, profile="small_account")
    assert cfg.architecture == "unified"
    assert [sl.name for sl in cfg.active_sleeves()] == ["kinetic", "leader_lag", "elastic_fast", "elastic_slow", "cascade"]
    runner = DualCoreRunner(
        cfg, mode="paper", client=_MockBitgetClient(), notifier=None, secrets={}, runtime_dir=tmp_path / "sa_paper"
    )
    sl_k = runner.sub_ledgers["kinetic"]
    cfg_k = runner.sub_cfgs["kinetic"]
    runner._sync_unified_cash(250.0, reset_peak=True)
    assert runner.effective_sleeve_risk_frac(sl_k, cfg_k) == pytest.approx(0.035)
    runner._sync_unified_cash(2600.0)
    assert runner.effective_sleeve_risk_frac(sl_k, cfg_k) == pytest.approx(0.035 * 0.75)
    runner._sync_unified_cash(1800.0)  # monotonic HWM: never re-levers back up!
    assert runner.effective_sleeve_risk_frac(sl_k, cfg_k) == pytest.approx(0.035 * 0.75)
    runner._sync_unified_cash(16_000.0)
    assert runner.effective_sleeve_risk_frac(sl_k, cfg_k) == pytest.approx(0.035 * 0.50)
    runner._sync_unified_cash(55_000.0)
    assert runner.effective_sleeve_risk_frac(sl_k, cfg_k) == pytest.approx(0.035 * 0.35)
    runner.save_state()

    reloaded = DualCoreRunner(
        cfg, mode="paper", client=_MockBitgetClient(), notifier=None, secrets={}, runtime_dir=tmp_path / "sa_paper"
    )
    assert reloaded.unified_peak_cash == pytest.approx(55_000.0)
    assert reloaded.effective_sleeve_risk_frac(reloaded.sub_ledgers["kinetic"], reloaded.sub_cfgs["kinetic"]) == pytest.approx(0.035 * 0.35)

    # Also verify partitioned small_account_hiwr HWM tiering!
    cfg_hw = load_dual_config(DEFAULT_DUAL_CONFIG, profile="small_account_hiwr")
    r_hw = DualCoreRunner(
        cfg_hw, mode="paper", client=_MockBitgetClient(), notifier=None, secrets={}, runtime_dir=tmp_path / "sa_hw"
    )
    sl_e = r_hw.sub_ledgers["elastic"]
    cfg_e = r_hw.sub_cfgs["elastic"]
    sl_e.cash = 250.0
    sl_e.peak_cash = 250.0
    assert sl_e.effective_risk_frac(cfg_e) == pytest.approx(0.040)
    sl_e.cash = 2600.0
    assert sl_e.effective_risk_frac(cfg_e) == pytest.approx(0.030)
    sl_e.cash = 1800.0
    assert sl_e.effective_risk_frac(cfg_e) == pytest.approx(0.030)

    specs = {"COIN0USDT": ContractSpec("COIN0USDT", 0.0001, 0.0001, 4, 4, 5.0, is_rwa=False)}
    smap = {"COIN0USDT": prepare_ohlc_series(_make_synthetic_ohlcv(n=450, seed=42, base_price=500.0), MS_4H, cfg.strategy)}
    res_small = run_single_subledger_replay(smap, specs, cfg.kinetic, cfg.strategy, cfg.execution, equity0=250.0)
    res_large = run_single_subledger_replay(smap, specs, cfg.kinetic, cfg.strategy, cfg.execution, equity0=100_000.0)
    assert len(res_small["trades"]) > 0 and len(res_large["trades"]) > 0
    assert float(res_small["trades"][0]["risk_usdt"]) / 250.0 == pytest.approx(0.040, rel=0.05)
    assert float(res_large["trades"][0]["risk_usdt"]) / 100_000.0 == pytest.approx(0.014, rel=0.05)


def test_gate_9_live_dynamic_fee_and_spread_cost_gate(tmp_path: Path) -> None:
    """Verify DualCoreRunner ingests per-symbol live contract fee + live bid/ask spread to compute dynamic stop gates."""
    cfg = load_dual_config(DEFAULT_DUAL_CONFIG, profile="steady")
    bars = _make_synthetic_ohlcv(n=320, seed=55, base_price=500.0)
    s = prepare_ohlc_series(bars, MS_4H, cfg.strategy)
    first_k_idx = sorted(scan_kinetic_signals(s, cfg.strategy).keys())[0]
    sig = scan_kinetic_signals(s, cfg.strategy)[first_k_idx][0]
    sig_stop_pct = abs(sig.ref_price - sig.stop_price) / sig.ref_price

    runner = DualCoreRunner(
        cfg,
        mode="paper",
        client=_MockBitgetClient(),
        notifier=None,
        secrets={},
        runtime_dir=tmp_path / "dyn_cost",
        clock_ms=lambda: int(bars[first_k_idx][0]) + MS_4H,
        session_block_fn=lambda *a, **kw: None,
    )
    runner.contracts = {
        "TIGHTUSDT": ContractSpec("TIGHTUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=False),
        "WIDEUSDT": ContractSpec("WIDEUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=False),
        "RWASPREADUSDT": ContractSpec("RWASPREADUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=True),
    }
    runner.taker_fee_by_sym = {"TIGHTUSDT": 0.0004, "WIDEUSDT": 0.0006, "RWASPREADUSDT": 0.0006}
    # TIGHT: 0.02 bps spread; WIDE: huge spread that pushes 8x rt_cost above sig_stop_pct; RWA: 35 bps > 25 bps cap
    huge_spread = max(0.005, sig_stop_pct / 4.0)
    runner._ingest_tickers([
        {"symbol": "TIGHTUSDT", "bidPr": "500.00", "askPr": "500.001"},
        {"symbol": "WIDEUSDT", "bidPr": "500.0", "askPr": str(500.0 * (1.0 + huge_spread))},
        {"symbol": "RWASPREADUSDT", "bidPr": "500.0", "askPr": str(500.0 * 1.0035)},
    ])

    tf_tight, _sp_t, rt_tight = runner.symbol_cost_profile("TIGHTUSDT")
    assert tf_tight == pytest.approx(0.0004)
    assert rt_tight == pytest.approx(0.0008 + 0.001 / 500.0005, rel=1e-4)

    sub_series = prepare_ohlc_series(bars[: first_k_idx + 1], MS_4H, cfg.strategy)
    runner.step_on_series({"TIGHTUSDT": sub_series, "WIDEUSDT": sub_series, "RWASPREADUSDT": sub_series})

    assert "TIGHTUSDT" in runner.sub_ledgers["kinetic"].positions
    assert "WIDEUSDT" not in runner.sub_ledgers["kinetic"].positions
    assert "RWASPREADUSDT" not in runner.sub_ledgers["kinetic"].positions

    # Verify optimal 70/30 default weights vs 50/50 high_wr override and continuous-RWA 4H routing (zero hardcoded tickers)
    cfg_sa = load_dual_config(DEFAULT_DUAL_CONFIG, profile="small_account")
    cfg_hw = load_dual_config(DEFAULT_DUAL_CONFIG, profile="small_account_hiwr")
    assert cfg_sa.kinetic.weight == pytest.approx(0.70)
    assert cfg_sa.elastic.weight == pytest.approx(0.30)
    assert cfg_hw.kinetic.weight == pytest.approx(0.50)
    assert cfg_hw.elastic.weight == pytest.approx(0.50)
    assert cfg_sa.execution.rwa_continuous_granularity == "4H"
    assert is_continuous_session_rwa("XAUUSDT") is True
    assert is_continuous_session_rwa("BZUSDT") is True
    assert is_continuous_session_rwa("PAXGUSDT") is True
    assert is_continuous_session_rwa("NVDAUSDT") is False
    assert is_continuous_session_rwa("AAPLUSDT") is False


def _make_cohesive_universe(
    n: int = 120,
    seed: int = 101,
    shock_idx: int = 90,
    shock_dir: int = +1,
    cohesive: bool = True,
) -> dict[str, list[tuple[int, float, float, float, float, float]]]:
    """Build a 14-asset universe: 3 low-vol emergent leaders + 11 high-beta assets (2 lagging on shock bar)."""
    rng = np.random.default_rng(seed)
    t0 = 1_730_000_000_000
    factor = rng.normal(0.0, 0.010, size=n)
    universe: dict[str, list[tuple[int, float, float, float, float, float]]] = {}

    for k in range(14):
        is_leader = k < 3
        is_laggard = k in (12, 13)
        sym = f"SYM{k:02d}USDT"
        px = 1000.0 + k * 50.0
        vol_scale = 0.004 if is_leader else 0.018
        bars: list[tuple[int, float, float, float, float, float]] = []
        for i in range(n):
            o = px
            if i == shock_idx:
                if is_leader:
                    ret = shock_dir * 0.025
                elif is_laggard:
                    ret = 0.0005  # lags behind leader shock!
                else:
                    ret = shock_dir * 0.030
            elif cohesive:
                beta = 0.6 if is_leader else 1.5
                ret = beta * float(factor[i]) + float(rng.normal(0.0, vol_scale * 0.35))
            else:
                ret = float(rng.normal(0.0, vol_scale))
            c = max(o * (1.0 + ret), 10.0)
            pad = abs(float(rng.normal(0.0, vol_scale * 0.3))) * o + o * 0.001
            h = max(o, c) + pad
            lo = max(min(o, c) - pad, 1.0)
            bars.append((t0 + i * MS_4H, o, h, lo, c, float(rng.uniform(50.0, 9000.0))))
            px = c
        universe[sym] = bars
    return universe


def test_gate_10_cohesive_leader_lag_invariance_and_unified_quad_core(tmp_path: Path) -> None:
    """Verify Pillar 3 Cohesive LeaderLag (Scale/Zero-Vol/Mirror/Causal/Flatline/Cohesion Gate) + v3.0 Unified Quad-Core."""
    cfg = load_dual_config(DEFAULT_DUAL_CONFIG, profile="steady")
    assert cfg.architecture == "unified"
    assert [sl.name for sl in cfg.active_sleeves()] == ["kinetic", "leader_lag", "elastic_fast", "elastic_slow", "cascade"]

    uni_coh = _make_cohesive_universe(n=120, seed=101, shock_idx=90, shock_dir=+1, cohesive=True)
    uni_het = _make_cohesive_universe(n=120, seed=202, shock_idx=90, shock_dir=+1, cohesive=False)
    ac_map = {s: "crypto" for s in uni_coh}

    s_coh = {s: prepare_ohlc_series(b, MS_4H, cfg.strategy) for s, b in uni_coh.items()}
    s_het = {s: prepare_ohlc_series(b, MS_4H, cfg.strategy) for s, b in uni_het.items()}

    # 1. Cohesive universe emits on shock_idx=90 for lagging assets; heterogeneous uncorrelated universe emits ZERO!
    sigs_coh = scan_cohesive_leader_lag_signals(s_coh, ac_map, cfg.strategy)
    sigs_het = scan_cohesive_leader_lag_signals(s_het, ac_map, cfg.strategy)
    assert any(90 in mp for mp in sigs_coh.values())
    assert "SYM12USDT" in sigs_coh and 90 in sigs_coh["SYM12USDT"]
    assert sigs_coh["SYM12USDT"][90][0].direction == +1
    assert sum(len(mp) for mp in sigs_het.values()) == 0

    # 2. Exact Price Scale Invariance (alpha = 1000.0 and 0.0001)
    for alpha in (1000.0, 0.0001):
        s_sc = {s: prepare_ohlc_series(_scale_bars(b, alpha), MS_4H, cfg.strategy) for s, b in uni_coh.items()}
        sigs_sc = scan_cohesive_leader_lag_signals(s_sc, ac_map, cfg.strategy)
        assert sorted(sigs_sc.keys()) == sorted(sigs_coh.keys())
        for sym, mp_b in sigs_coh.items():
            assert sorted(sigs_sc[sym].keys()) == sorted(mp_b.keys())
            for idx, lst_b in mp_b.items():
                sb, ss = lst_b[0], sigs_sc[sym][idx][0]
                assert ss.direction == sb.direction
                assert ss.stop_price == pytest.approx(sb.stop_price * alpha, rel=1e-10)
                assert ss.priority == pytest.approx(sb.priority, rel=1e-10)
                assert ss.meta_a == pytest.approx(sb.meta_a, rel=1e-10)
                assert ss.meta_b == pytest.approx(sb.meta_b, rel=1e-10)

    # 3. Exact Zero-Volume Invariance
    s_zv = {
        s: prepare_ohlc_series([(t, o, h, l, c, 0.0) for t, o, h, l, c, _ in b], MS_4H, cfg.strategy)
        for s, b in uni_coh.items()
    }
    assert scan_cohesive_leader_lag_signals(s_zv, ac_map, cfg.strategy) == sigs_coh

    # 4. Exact Additive Mirror Symmetry (`P' = M_sym - P`, centered at 2*p0 so leader vol ordering is preserved)
    mirror_m = {s: 2.0 * b[0][1] for s, b in uni_coh.items()}
    s_mir = {s: prepare_ohlc_series(_reflect_bars(b, mirror_m[s]), MS_4H, cfg.strategy) for s, b in uni_coh.items()}
    sigs_mir = scan_cohesive_leader_lag_signals(s_mir, ac_map, cfg.strategy)
    assert "SYM12USDT" in sigs_mir and 90 in sigs_mir["SYM12USDT"]
    sb90 = sigs_coh["SYM12USDT"][90][0]
    sm90 = sigs_mir["SYM12USDT"][90][0]
    assert sm90.direction == -sb90.direction
    assert sm90.stop_price == pytest.approx(mirror_m["SYM12USDT"] - sb90.stop_price, rel=1e-10)
    assert sm90.meta_a == pytest.approx(sb90.meta_a, rel=1e-10)
    assert sm90.meta_b == pytest.approx(sb90.meta_b, rel=1e-10)
    assert sm90.priority == pytest.approx(sb90.priority, rel=1e-10)

    # 5. Strict Causal Zero-Lookahead + `latest_only=True` live parity
    s_cut = {s: prepare_ohlc_series(b[:91], MS_4H, cfg.strategy) for s, b in uni_coh.items()}
    sigs_latest = scan_cohesive_leader_lag_signals(s_cut, ac_map, cfg.strategy, latest_only=True)
    assert "SYM12USDT" in sigs_latest and 90 in sigs_latest["SYM12USDT"]
    assert sigs_latest["SYM12USDT"][90] == sigs_coh["SYM12USDT"][90]

    # 6. Unified-Collateral Quad-Core Replay (`run_unified_multipillar_replay`) & Live/Paper Runner Parity
    specs = {s: ContractSpec(s, 0.001, 0.001, 3, 2, 5.0, is_rwa=False) for s in uni_coh}
    res_uni = run_unified_multipillar_replay(
        {"kinetic": s_coh, "leader_lag": s_coh, "elastic_fast": s_coh, "elastic_slow": s_coh},
        specs, cfg, equity0=500.0, single_acct_dedup=True,
    )
    assert res_uni["liq"] == 0
    assert res_uni["sleeves"]["leader_lag"]["n"] >= 1

    runner = DualCoreRunner(
        cfg, mode="paper", client=_MockBitgetClient(), notifier=None, secrets={}, runtime_dir=tmp_path / "uni_v3",
        clock_ms=lambda: int(uni_coh["SYM12USDT"][90][0]) + MS_4H,
    )
    runner.contracts = specs
    hb = runner.step_on_series(
        s_cut,
        series_by_sleeve={"kinetic": s_cut, "leader_lag": s_cut, "elastic_fast": s_cut, "elastic_slow": s_cut},
    )
    assert hb["status"] == "ok"
    assert hb["architecture"] == "unified"
    assert len(runner.sub_ledgers["leader_lag"].positions) >= 1
    assert set(hb["sub_ledgers"].keys()) == {"kinetic", "leader_lag", "elastic_fast", "elastic_slow", "cascade"}


def test_gate_11_live_exchange_cash_marks_and_smart_bar_cache(tmp_path: Path) -> None:
    """Verify Bug A (live cash excludes exchange uPnL), Bug B (live/fresher marks never overwritten by stale 4H), Bug C (bar-close cache)."""
    cfg = load_dual_config(DEFAULT_DUAL_CONFIG, profile="small_account")
    cli = _MockBitgetClient()
    cli.balance = lambda margin_coin="USDT": {"available": 203.75, "equity": 214.78, "unrealized_pl": 11.03}  # type: ignore[method-assign]
    cli.positions = lambda: [  # type: ignore[method-assign]
        {"symbol": "BEUSDT", "direction": 1, "qty": 0.57, "entry_price": 227.94, "mark_price": 231.93, "unrealized_pl": 2.27},
        {"symbol": "SSPCUSDT", "direction": -1, "qty": 42.59, "entry_price": 8.1815, "mark_price": 8.086, "unrealized_pl": 8.76},
    ]

    fetch_calls: list[tuple[str, str, int]] = []
    t0 = 1_730_000_000_000
    base_bars = [(t0 + i * MS_4H, 100.0, 102.0, 99.0, 101.0 + 0.01 * i, 0.0) for i in range(60)]

    def _mock_hist(sym: str, granularity: str = "4H", end_ms: int = 0, limit: int = 200):
        fetch_calls.append((sym, granularity, limit))
        return [b for b in base_bars if b[0] + MS_4H <= end_ms][-limit:]

    cli.history_candles = _mock_hist  # type: ignore[method-assign]

    runner = DualCoreRunner(
        cfg, mode="live", client=cli, notifier=None,
        secrets={"BITGET_API_KEY": "k", "BITGET_API_SECRET": "s", "BITGET_API_PASSPHRASE": "p"},
        runtime_dir=tmp_path / "live_sync",
    )
    # 1. Bug A: _sync_unified_cash_from_exchange must separate realized cash (203.75) from live uPnL (+11.03)!
    runner._sync_unified_cash_from_exchange(reset_peak=True)
    assert runner.unified_cash == pytest.approx(203.75, abs=0.01)
    assert runner.unified_peak_cash == pytest.approx(203.75, abs=0.01)
    assert runner.marks["BEUSDT"] == pytest.approx(231.93)

    # 2. Bug B: Live ticker marks must NOT be overwritten by older closed 4H candles in step_on_series!
    runner._ingest_tickers([{"symbol": "BEUSDT", "bidPr": "231.8", "askPr": "232.0", "markPrice": "231.95"}])
    bars_2h = [(t0 + i * 7_200_000, 220.0, 225.0, 219.0, 224.0, 0.0) for i in range(50)]
    bars_4h_stale = [(t0 + i * MS_4H, 210.0, 215.0, 209.0, 212.0, 0.0) for i in range(20)]
    s_2h = prepare_ohlc_series(bars_2h, 7_200_000, cfg.strategy)
    s_4h_stale = prepare_ohlc_series(bars_4h_stale, MS_4H, cfg.strategy)
    runner.contracts = {
        "BEUSDT": ContractSpec("BEUSDT", 0.01, 0.01, 2, 2, 5.0, is_rwa=True),
        "PAPERUSDT": ContractSpec("PAPERUSDT", 0.01, 0.01, 2, 2, 5.0, is_rwa=True),
    }
    runner.step_on_series(
        {"BEUSDT": s_2h, "PAPERUSDT": s_2h},
        series_by_sleeve={
            "kinetic": {"BEUSDT": s_2h, "PAPERUSDT": s_2h},
            "leader_lag": {"BEUSDT": s_2h, "PAPERUSDT": s_2h},
            "elastic_fast": {"BEUSDT": s_2h, "PAPERUSDT": s_2h},
            "elastic_slow": {"BEUSDT": s_4h_stale, "PAPERUSDT": s_4h_stale},
        },
    )
    assert runner.marks["BEUSDT"] == pytest.approx(231.95)   # live mark preserved!
    assert runner.marks["PAPERUSDT"] == pytest.approx(224.0)  # fresher 2H close preserved over stale 4H (212.0)!

    # 3. Bug C: Smart bar-close cache skips redundant REST calls before next bar closes, then fetches immediately on bar close!
    last_bar_ts = base_bars[-2][0]  # bar #58 open; closes at last_bar_ts + MS_4H
    now_just_closed = last_bar_ts + MS_4H + 5_000
    got1 = runner._fetch_closed_bars("BTCUSDT", "4H", now_just_closed, target_bars=220)
    assert len(got1) == 59
    calls_after_warm = len(fetch_calls)
    # 20 minutes later (still before next 4H close): ZERO extra API calls!
    got2 = runner._fetch_closed_bars("BTCUSDT", "4H", now_just_closed + 1_200_000, target_bars=220)
    assert got2 == got1
    assert len(fetch_calls) == calls_after_warm
    # Right after next 4H bar closes: immediately fetches limit=20 and picks up bar #59!
    got3 = runner._fetch_closed_bars("BTCUSDT", "4H", last_bar_ts + 2 * MS_4H + 5_000, target_bars=220)
    assert len(fetch_calls) == calls_after_warm + 1
    assert len(got3) == 60


def _make_cascade_bars(n: int = 90, cas_end_idx: int = 70, direction: int = +1, base_price: float = 1000.0) -> list[tuple[int, float, float, float, float, float]]:
    """Construct calm OHLCV series with a clean contiguous 5-bar institutional cascade ending at `cas_end_idx`."""
    t0 = 1_730_000_000_000
    px = float(base_price)
    bars: list[tuple[int, float, float, float, float, float]] = []
    for i in range(n):
        o = px
        if cas_end_idx - 4 <= i <= cas_end_idx:
            step = direction * 0.014 * base_price
            c = o + step
            h = max(o, c) + 0.002 * base_price
            lo = min(o, c) - 0.002 * base_price
        else:
            step = (0.0015 if i % 2 == 0 else -0.0015) * base_price
            c = o + step
            h = max(o, c) + 0.004 * base_price
            lo = min(o, c) - 0.004 * base_price
        bars.append((t0 + i * MS_4H, o, h, lo, c, 1000.0 + i * 10.0))
        px = c
    return bars


def test_gate_12_cascade_pillar_conviction_and_v4_penta_core(tmp_path: Path) -> None:
    """Verify Pillar 5 Cascade invariances, Kinetic Conviction Sizing, v4.0 Penta-Core, & v3->v4 state migration."""
    cfg = load_dual_config(DEFAULT_DUAL_CONFIG, profile="steady")
    bars = _make_cascade_bars(n=180, cas_end_idx=85, direction=+1, base_price=1000.0)
    s_base = prepare_ohlc_series(bars, MS_4H, cfg.strategy)
    c_base = scan_cascade_signals(s_base, cfg.strategy)
    assert 85 in c_base and len(c_base[85]) == 1
    sig85 = c_base[85][0]
    assert sig85.direction == +1 and sig85.sub_ledger == "cascade"

    # 1. Scale invariance
    for alpha in (1000.0, 0.0001):
        s_sc = prepare_ohlc_series(_scale_bars(bars, alpha), MS_4H, cfg.strategy)
        c_sc = scan_cascade_signals(s_sc, cfg.strategy)
        assert sorted(c_sc.keys()) == sorted(c_base.keys())
        assert c_sc[85][0].direction == sig85.direction
        assert c_sc[85][0].stop_price == pytest.approx(sig85.stop_price * alpha, rel=1e-11)
        assert c_sc[85][0].priority == pytest.approx(sig85.priority, rel=1e-11)

    # 2. Zero-volume invariance
    s_zv = prepare_ohlc_series([(t, o, h, lo, c, 0.0) for t, o, h, lo, c, _ in bars], MS_4H, cfg.strategy)
    assert scan_cascade_signals(s_zv, cfg.strategy) == c_base

    # 3. Additive mirror symmetry (P' = M - P)
    mirror_m = 5000.0
    s_mir = prepare_ohlc_series(_reflect_bars(bars, mirror_m), MS_4H, cfg.strategy)
    c_mir = scan_cascade_signals(s_mir, cfg.strategy)
    assert sorted(c_mir.keys()) == sorted(c_base.keys())
    assert c_mir[85][0].direction == -sig85.direction
    assert c_mir[85][0].stop_price == pytest.approx(mirror_m - sig85.stop_price, rel=1e-10)
    assert c_mir[85][0].priority == pytest.approx(sig85.priority, rel=1e-10)

    # 4. Strict causality + firing on the freshest last bar (live bar-close parity!)
    s_cut = prepare_ohlc_series(bars[:86], MS_4H, cfg.strategy)
    c_cut = scan_cascade_signals(s_cut, cfg.strategy)
    assert 85 in c_cut and c_cut[85] == c_base[85]

    # 5. Contiguous-bar continuity law: injecting an overnight 16h gap inside the 5-bar cascade blocks it!
    bars_gapped = [
        (ts + (4 * MS_4H if i >= 83 else 0), o, h, lo, c, v)
        for i, (ts, o, h, lo, c, v) in enumerate(bars)
    ]
    c_gap = scan_cascade_signals(prepare_ohlc_series(bars_gapped, MS_4H, cfg.strategy), cfg.strategy)
    assert 85 not in c_gap

    # 6. Centered mean-1.0 Kinetic Conviction Sizing bounds & neutrality
    from market_operator.dual_signals import CoreSignal
    sg_mid = CoreSignal("kinetic", 10, 0, +1, 100.0, 95.0, 0.62, meta_a=0.62)
    sg_hi = CoreSignal("kinetic", 10, 0, +1, 100.0, 95.0, 1.00, meta_a=1.00)
    sg_lo = CoreSignal("kinetic", 10, 0, +1, 100.0, 95.0, 0.25, meta_a=0.25)
    assert compute_conviction_multiplier("kinetic", sg_mid, cfg.strategy) == pytest.approx(1.0)
    assert compute_conviction_multiplier("kinetic", sg_hi, cfg.strategy) == pytest.approx(1.25)
    assert compute_conviction_multiplier("kinetic", sg_lo, cfg.strategy) == pytest.approx(0.7521, rel=1e-3)
    assert compute_conviction_multiplier("cascade", sg_hi, cfg.strategy) == pytest.approx(1.0)
    assert compute_conviction_multiplier("kinetic", sg_hi, replace(cfg.strategy, kinetic_conviction_sizing=False)) == pytest.approx(1.0)

    # 7. Seamless v3.0 (4-sleeve) -> v4.0 (5-sleeve) state.json upgrade preserves open live positions!
    import json
    v3_state_dir = tmp_path / "v3_to_v4"
    v3_state_dir.mkdir(parents=True, exist_ok=True)
    v3_state = {
        "schema": 3, "version": "market-operator-v3.0-quad-core", "architecture": "unified",
        "mode": "paper", "profile": "small_account", "step_count": 600,
        "unified_cash": 203.75, "unified_peak_cash": 205.0,
        "sub_ledgers": {
            "kinetic": {
                "name": "kinetic", "cash": 203.75, "peak_cash": 205.0,
                "positions": {
                    "BEUSDT": {
                        "sub_ledger": "kinetic", "symbol": "BEUSDT", "direction": 1, "qty": 0.57,
                        "entry_price": 227.94, "stop_price": 214.54, "init_risk": 13.4, "risk_usdt": 7.64,
                        "opened_ts_ms": 1, "decision_ts_ms": 1, "best_price": 231.93, "tp_price": 263.9,
                        "tp1_price": None, "tp1_qty": 0.0, "tp1_hit": False, "bars_held": 0,
                        "stop_order_id": "sl1", "tp_order_id": "tp1", "tp1_order_id": None, "trade_id": "t1",
                    }
                },
                "last_processed_ts": {}, "opens": 5, "closes": 0, "realized_pnl": 0.0,
            },
            "leader_lag": {"name": "leader_lag", "cash": 203.75, "peak_cash": 205.0, "positions": {}, "last_processed_ts": {}, "opens": 0, "closes": 0, "realized_pnl": 0.0},
            "elastic_fast": {"name": "elastic_fast", "cash": 203.75, "peak_cash": 205.0, "positions": {}, "last_processed_ts": {}, "opens": 0, "closes": 0, "realized_pnl": 0.0},
            "elastic_slow": {"name": "elastic_slow", "cash": 203.75, "peak_cash": 205.0, "positions": {}, "last_processed_ts": {}, "opens": 0, "closes": 0, "realized_pnl": 0.0},
        },
    }
    (v3_state_dir / "state.json").write_text(json.dumps(v3_state), encoding="utf-8")
    cfg_sa = load_dual_config(DEFAULT_DUAL_CONFIG, profile="small_account")
    r4 = DualCoreRunner(cfg_sa, mode="paper", client=_MockBitgetClient(), notifier=None, secrets={}, runtime_dir=v3_state_dir)
    assert "BEUSDT" in r4.sub_ledgers["kinetic"].positions
    assert "cascade" in r4.sub_ledgers and r4.sub_ledgers["cascade"].cash == pytest.approx(203.75)

    # 8. v4.0 Penta-Core replay executes Cascade sleeve cleanly with 0 liquidations + crypto spread cap!
    specs = {"CASUSDT": ContractSpec("CASUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=False)}
    res_p = run_unified_multipillar_replay(
        {"cascade": {"CASUSDT": s_base}},
        specs, cfg, equity0=500.0, single_acct_dedup=True,
    )
    assert res_p["liq"] == 0 and res_p["sleeves"]["cascade"]["n"] >= 1

    # 9. Crypto max_spread_bps_crypto (15bp) gate blocks illiquid wide-spread crypto while admitting tight crypto
    r_sp = DualCoreRunner(
        cfg, mode="paper", client=_MockBitgetClient(), notifier=None, secrets={},
        runtime_dir=tmp_path / "cry_spread", clock_ms=lambda: int(bars[85][0]) + MS_4H,
    )
    r_sp.contracts = {
        "TIGHTCUSDT": ContractSpec("TIGHTCUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=False),
        "JUNKUSDT": ContractSpec("JUNKUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=False),
    }
    r_sp._ingest_tickers([
        {"symbol": "TIGHTCUSDT", "bidPr": "1000.0", "askPr": "1000.2"},  # 2bp <= 15bp
        {"symbol": "JUNKUSDT", "bidPr": "1000.0", "askPr": "1003.0"},    # 30bp > 15bp
    ])
    r_sp.step_on_series(
        {},
        series_by_sleeve={"cascade": {"TIGHTCUSDT": s_cut, "JUNKUSDT": s_cut}},
    )
    assert "TIGHTCUSDT" in r_sp.sub_ledgers["cascade"].positions
    assert "JUNKUSDT" not in r_sp.sub_ledgers["cascade"].positions


def test_gate_13_lightweight_ops_armor_shell(tmp_path: Path) -> None:
    """Verify Daily Breaker + UTC Rollup, RWA Basis/Stale Gate, Stop Watchdog, Chart PNG, Supervisor & Status."""
    import importlib.util

    cfg = load_dual_config(DEFAULT_DUAL_CONFIG, profile="steady")
    assert cfg.runtime.max_daily_loss_frac == pytest.approx(0.06)
    assert cfg.execution.max_basis_bps_rwa == pytest.approx(100.0)
    assert cfg.runtime.chart_on_fill is True

    class _MockNotifier:
        def __init__(self) -> None:
            self.sent: list[tuple[str, str, bytes | None]] = []
            self.daily_calls: list[dict[str, Any]] = []
            self.alerts: list[str] = []

        def send(self, kind: str, text: str, *, png_factory: Any = None, **_kw: Any) -> bool:
            png = png_factory() if callable(png_factory) else None
            self.sent.append((kind, text, png))
            return True

        def send_alert(self, text: str) -> bool:
            self.alerts.append(text)
            return True

        def send_daily(self, **kw: Any) -> bool:
            self.daily_calls.append(kw)
            return True

        def flush(self, timeout_s: float = 5.0) -> None:
            return None

    bars = _make_cascade_bars(n=180, cas_end_idx=85, direction=+1, base_price=1000.0)
    s_cut = prepare_ohlc_series(bars[:86], MS_4H, cfg.strategy)
    ts_sig = int(bars[85][0]) + MS_4H
    clock_box = [ts_sig]
    tg = _MockNotifier()

    # 1. RWA Basis Gate (>100bp blocked) + Chart PNG rendered on valid fill!
    r = DualCoreRunner(
        cfg, mode="paper", client=_MockBitgetClient(), notifier=tg, secrets={},
        runtime_dir=tmp_path / "ops_armor", clock_ms=lambda: clock_box[0],
        session_block_fn=lambda *a, **kw: None,
    )
    r.contracts = {
        "OKRWAUSDT": ContractSpec("OKRWAUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=True),
        "BADBASISUSDT": ContractSpec("BADBASISUSDT", 0.001, 0.001, 3, 2, 5.0, is_rwa=True),
    }
    r._ingest_tickers([
        {"symbol": "OKRWAUSDT", "bidPr": "1000.0", "askPr": "1000.2", "markPrice": "1000.1", "indexPrice": "1000.0"},
        {"symbol": "BADBASISUSDT", "bidPr": "1000.0", "askPr": "1000.2", "markPrice": "1015.0", "indexPrice": "1000.0"},  # 150bp!
    ])
    hb = r.step_on_series({}, series_by_sleeve={"cascade": {"OKRWAUSDT": s_cut, "BADBASISUSDT": s_cut}})
    assert "OKRWAUSDT" in r.sub_ledgers["cascade"].positions
    assert "BADBASISUSDT" not in r.sub_ledgers["cascade"].positions
    assert hb["daily_halted"] is False
    fill_msgs = [m for m in tg.sent if m[0] == "fill"]
    assert len(fill_msgs) == 1 and fill_msgs[0][2] is not None and fill_msgs[0][2][:8] == b"\x89PNG\r\n\x1a\n"

    # 2. Daily Loss Circuit Breaker trips at >= 6% drawdown, persists, blocks new opens, and resets next UTC day with daily rollup!
    r._sync_unified_cash(r.daily_start_equity * 0.90)  # -10% >= 6% limit
    r._update_daily_guard(clock_box[0])
    assert r.daily_halted is True
    assert any(m[0] == "alert" and "单日亏损熔断" in m[1] for m in tg.sent)
    r.save_state()
    r_reloaded = DualCoreRunner(
        cfg, mode="paper", client=_MockBitgetClient(), notifier=tg, secrets={},
        runtime_dir=tmp_path / "ops_armor", clock_ms=lambda: clock_box[0],
    )
    assert r_reloaded.daily_halted is True

    # Advance to next UTC day -> emits daily summary and lifts halt!
    clock_box[0] = ts_sig + 86_400_000
    r_reloaded._update_daily_guard(clock_box[0])
    assert r_reloaded.daily_halted is False
    assert len(tg.daily_calls) == 1

    # 3. Exchange Native Stop-Protection Watchdog: auto-rearms missing stop AND market-exits if already breached!
    cli_live = _MockBitgetClient()
    cli_live.positions = lambda: [  # type: ignore[method-assign]
        {"symbol": "SAFEUSDT", "direction": 1, "qty": 1.0, "entry_price": 100.0, "mark_price": 102.0, "unrealized_pl": 2.0},
        {"symbol": "BREACHUSDT", "direction": 1, "qty": 1.0, "entry_price": 100.0, "mark_price": 90.0, "unrealized_pl": -10.0},
    ]
    cli_live.tpsl_orders_pending = lambda: {"entrustedList": []}  # type: ignore[method-assign]
    r_live = DualCoreRunner(
        cfg, mode="live", client=cli_live, notifier=tg,
        secrets={"BITGET_API_KEY": "k", "BITGET_API_SECRET": "s", "BITGET_API_PASSPHRASE": "p"},
        runtime_dir=tmp_path / "stop_watch",
    )
    from market_operator.dual_runner import DualPosition
    r_live.contracts = {
        "SAFEUSDT": ContractSpec("SAFEUSDT", 0.01, 0.01, 2, 2, 5.0, is_rwa=False),
        "BREACHUSDT": ContractSpec("BREACHUSDT", 0.01, 0.01, 2, 2, 5.0, is_rwa=False),
    }
    r_live.marks = {"SAFEUSDT": 102.0, "BREACHUSDT": 90.0}
    r_live.sub_ledgers["kinetic"].positions["SAFEUSDT"] = DualPosition(
        "kinetic", "SAFEUSDT", 1, 1.0, 100.0, 95.0, 5.0, 5.0, 1, 1, 102.0, tp_price=115.0, stop_order_id="gone1"
    )
    r_live.sub_ledgers["kinetic"].positions["BREACHUSDT"] = DualPosition(
        "kinetic", "BREACHUSDT", 1, 1.0, 100.0, 95.0, 5.0, 5.0, 1, 1, 100.0, tp_price=115.0, stop_order_id="gone2"
    )
    prot = r_live.ensure_stop_protection(alert_prefix="测试巡检")
    assert prot["placed"] == 1 and prot["exited"] == 1
    assert "SAFEUSDT" in r_live.sub_ledgers["kinetic"].positions
    assert r_live.sub_ledgers["kinetic"].positions["SAFEUSDT"].stop_order_id.startswith("sl_")
    assert "BREACHUSDT" not in r_live.sub_ledgers["kinetic"].positions

    # 4. Lightweight Supervisor (`scripts/dual_supervisor.py`) & Status CLI (`scripts/dual_status.py`)
    sup_spec = importlib.util.spec_from_file_location("dual_supervisor", ROOT / "scripts" / "dual_supervisor.py")
    sup_mod = importlib.util.module_from_spec(sup_spec)
    assert sup_spec and sup_spec.loader
    sup_spec.loader.exec_module(sup_mod)

    st_spec = importlib.util.spec_from_file_location("dual_status", ROOT / "scripts" / "dual_status.py")
    st_mod = importlib.util.module_from_spec(st_spec)
    assert st_spec and st_spec.loader
    st_spec.loader.exec_module(st_mod)

    sup_dir = tmp_path / "sup_test"
    sup_dir.mkdir(parents=True, exist_ok=True)
    spawned: list[list[str]] = []
    killed: list[int] = []
    sup = sup_mod.DualSupervisor(
        cfg, config_path=DEFAULT_DUAL_CONFIG, mode="live", runtime_dir=sup_dir, notifier=tg,
        spawner=lambda argv, **kw: spawned.append(list(argv)) or 9999,
        terminator=lambda pid, **kw: killed.append(int(pid)) or True,
        alive_checker=lambda pid: pid == 9999,
    )
    # Missing heartbeat -> triggers restart
    res_miss = sup.check_once(at_ms=1_000_000)
    assert res_miss["action"] == "restart" and res_miss["new_pid"] == 9999 and len(spawned) == 1

    # Fresh heartbeat -> healthy no-op
    (sup_dir / "heartbeat.json").write_text(
        '{"schema":1,"pid":9999,"ts_ms":1000000,"loop_ts_ms":990000,"started_ms":900000,"status":"ok","cash":200,"equity":210,"positions":1}',
        encoding="utf-8",
    )
    res_ok = sup.check_once(at_ms=1_000_000)
    assert res_ok["action"] == "none" and res_ok["kind"] == "ok"

    # Stalled heartbeat (>300s) -> kills old PID 9999 and respawns!
    res_st = sup.check_once(at_ms=1_400_000)
    assert res_st["action"] == "restart" and killed == [9999] and len(spawned) == 2

    # Status dashboard renders clean summary text
    snap = st_mod.build_status_snapshot(DEFAULT_DUAL_CONFIG, mode="live", runtime_dir=sup_dir)
    txt = st_mod.format_status_text(snap)
    assert "Market Operator v4.0" in txt and "Cash=200.00U" in txt



