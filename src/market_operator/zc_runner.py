"""Production Paper / Live Bitget Runner for Zero-Clock Clean-Map PURE5 Core.

Executes the verified 3-timeframe (``1D / 4H / 1H``) 5-stream Clean Liquidity Map core
(``breakout_4h``, ``fractal_4h``, ``intraday_1h``, ``spring_4h``, ``spring_1d``)
with 5 universal asset-agnostic physical contract quality gates:
  1. Equal liquidity & bid-ask spread enforcement on both crypto and RWA contracts.
  2. Physical K-line continuity, gap-risk, and history depth check (``evaluate_kline_quality``).
  3. Active session & dead-water entry guard for RWA contracts (``sessions.block_reason``).
  4. Live friction-to-stop-width gate (``(2 * taker_fee + live_spread) / stop_dist <= 8%``)
     plus adverse open-gap safety guard.
  5. Per-asset-class same-direction concentration cap, leverage caps, and daily loss breaker.

State, locks, heartbeats, and journals live strictly in ``runtime/zc`` (live) or
``runtime/zc_paper`` (paper), completely isolated from ``runtime/dual``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import uuid

import numpy as np

from . import paths, sessions
from .bitget_live import BitgetError, BitgetLiveClient
from .broker import ContractSpec, floor_step
from .exceptions import ConfigurationError, CredentialsError
from .heartbeat import (
    SCHEMA as HB_SCHEMA,
)
from .heartbeat import (
    HeartbeatGuard,
    SingletonLock,
    beat_age_seconds,
    classify,
    iso_utc,
    now_ms,
    read_heartbeat,
    write_atomic,
)
from .secrets_loader import REQUIRED_BITGET, load_secrets
from .tg import TelegramNotifier
from .timeframes import MS_4H, MS_PER_DAY, MS_PER_HOUR, MS_PER_SECOND, bitget_granularity
from .zc_config import (
    DEFAULT_ZC_CONFIG,
    ZCConfig,
    ZCStreamConfig,
    load_zc_config,
    resolve_equity_tier_mult,
    resolve_stream_stage1_frac,
)
from .zc_signals import (
    KIND_HL_BOS,
    KIND_SPRING,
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

_LOG = logging.getLogger(__name__)

_BPS_SCALE = 10_000.0
_CANDLE_PAGE_LIMIT = 200
_CANDLE_INCR_LIMIT = 20
_CANDLE_WORKERS = 4
_DEFAULT_PRICE_PLACE = 4
_ERR_LEVERAGE_CAP = "25159"
_LEVERAGE_RE = re.compile(r"(\d+)\s*[xX]")
_MAX_ERR_LEN = 180
_OID_PREFIX = "zc8"
_TF_BAR_MS: Mapping[str, int] = {"1D": MS_PER_DAY, "4H": MS_4H, "1H": MS_PER_HOUR}

_KIND_LABELS: Mapping[int, str] = {
    KIND_HL_BOS: "HL_BOS",
    KIND_SPRING: "SPRING",
}


def _round_px(price: float, places: int) -> float:
    return round(float(price), max(0, int(places)))


def _parse_float(value: Any, default: float = 0.0) -> float:
    if value in (None, ""):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _utc_day_str(ts_ms: int) -> str:
    return datetime.fromtimestamp(int(ts_ms) / float(MS_PER_SECOND), tz=UTC).strftime("%Y-%m-%d")


def _new_oid(tag: str) -> str:
    return f"{_OID_PREFIX}_{tag}_{uuid.uuid4().hex[:12]}"


def _resolve_runtime_dir(cfg: ZCConfig, mode: str, runtime_dir: Path | None) -> Path:
    if runtime_dir is not None:
        return Path(runtime_dir)
    base = str(cfg.runtime.state_dir).rstrip("/\\")
    rel = base if mode == "live" else f"{base}_paper"
    return paths.resolve(rel)


def _ticker_spread_bps(ticker: Mapping[str, Any]) -> tuple[float, float] | None:
    """Return ``(mid_price, spread_bps)`` from a Bitget ticker row, or None if invalid."""
    bid = _parse_float(ticker.get("bidPr"))
    ask = _parse_float(ticker.get("askPr"))
    last = _parse_float(ticker.get("lastPr"))
    if bid > 0.0 and ask > 0.0 and ask >= bid:
        mid = 0.5 * (bid + ask)
        return mid, (ask - bid) / mid * _BPS_SCALE
    if last > 0.0 and bid <= 0.0 and ask <= 0.0:
        return last, 0.0
    return None


@dataclass
class ZCPosition:
    """Single active zero-clock position owned by one stream (1 position per symbol max)."""

    stream: str
    timeframe: str
    symbol: str
    asset_class: str
    direction: int
    kind: int
    qty: float
    orig_qty: float
    entry_price: float
    stop_price: float
    init_stop: float
    target_price: float | None
    opened_ts_ms: int
    decision_ts_ms: int
    stage1_frac: float = 0.50
    partial_done: bool = False
    trails: int = 0
    realized_pnl: float = 0.0
    stop_order_id: str = ""
    tp1_order_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, doc: Mapping[str, Any]) -> ZCPosition:
        tp = doc.get("target_price")
        raw_s1 = doc.get("stage1_frac")
        return cls(
            stream=str(doc["stream"]),
            timeframe=str(doc["timeframe"]),
            symbol=str(doc["symbol"]),
            asset_class=str(doc.get("asset_class") or "crypto"),
            direction=int(doc["direction"]),
            kind=int(doc.get("kind") or 0),
            qty=float(doc["qty"]),
            orig_qty=float(doc.get("orig_qty") or doc["qty"]),
            entry_price=float(doc["entry_price"]),
            stop_price=float(doc["stop_price"]),
            init_stop=float(doc.get("init_stop") or doc["stop_price"]),
            target_price=float(tp) if tp is not None and math.isfinite(float(tp)) else None,
            opened_ts_ms=int(doc.get("opened_ts_ms") or 0),
            decision_ts_ms=int(doc.get("decision_ts_ms") or 0),
            stage1_frac=float(raw_s1) if raw_s1 is not None else 0.50,
            partial_done=bool(doc.get("partial_done", False)),
            trails=int(doc.get("trails") or 0),
            realized_pnl=float(doc.get("realized_pnl") or 0.0),
            stop_order_id=str(doc.get("stop_order_id") or ""),
            tp1_order_id=str(doc.get("tp1_order_id") or ""),
        )


@dataclass(frozen=True)
class _CandidateSignal:
    score: float
    stream: ZCStreamConfig
    symbol: str
    direction: int
    kind: int
    stop_price: float
    target_price: float | None
    decision_ts_ms: int
    last_bar: OhlcBar


def _fetch_paginated_candles(
    client: BitgetLiveClient,
    symbol: str,
    timeframe: str,
    *,
    target_bars: int,
    existing: Sequence[OhlcBar],
    end_ms: int,
) -> list[OhlcBar]:
    """Fetch closed candles incrementally when cached, or paginate backwards on cold start."""
    gran = bitget_granularity(timeframe)
    if len(existing) >= target_bars // 2:
        tail = client.history_candles(symbol, gran, end_ms=end_ms, limit=_CANDLE_INCR_LIMIT)
        merged = {int(b[0]): b for b in existing}
        for bar in tail:
            merged[int(bar[0])] = bar
        ordered = [merged[k] for k in sorted(merged)]
        return ordered[-target_bars:]

    collected: dict[int, OhlcBar] = {}
    cursor = int(end_ms)
    pages = max(1, math.ceil(target_bars / _CANDLE_PAGE_LIMIT))
    for _ in range(pages):
        chunk = client.history_candles(symbol, gran, end_ms=cursor, limit=_CANDLE_PAGE_LIMIT)
        if not chunk:
            break
        for bar in chunk:
            collected[int(bar[0])] = bar
        oldest = int(chunk[0][0])
        if len(chunk) < _CANDLE_PAGE_LIMIT or len(collected) >= target_bars or oldest >= cursor:
            break
        cursor = oldest
    ordered = [collected[k] for k in sorted(collected)]
    return ordered[-target_bars:]


def _extract_stop_orders(raw_tpsl: Any) -> dict[tuple[str, str], str]:
    rows = raw_tpsl.get("entrustedList") if isinstance(raw_tpsl, Mapping) else raw_tpsl
    out: dict[tuple[str, str], str] = {}
    for row in rows or ():
        oid = str(row.get("orderId") or "")
        sym = str(row.get("symbol") or "")
        ptype = str(row.get("planType") or "").lower()
        hside = str(row.get("holdSide") or row.get("posSide") or "").lower()
        if oid and sym and ptype not in ("profit_plan", "pos_profit"):
            out[(sym, hside)] = oid
    return out


class ZCRunner:
    """Zero-Clock 3-Layer Clean-Map PURE5 Paper / Live Runner."""

    def __init__(
        self,
        cfg: ZCConfig,
        *,
        mode: str = "paper",
        client: BitgetLiveClient | None = None,
        notifier: TelegramNotifier | None = None,
        runtime_dir: Path | None = None,
    ) -> None:
        if mode not in ("paper", "live"):
            raise ConfigurationError(f"mode must be 'paper' or 'live', got {mode!r}")
        self.cfg = cfg
        self.mode = mode
        self.client = client or BitgetLiveClient()
        self.notifier = notifier
        self.runtime_dir = _resolve_runtime_dir(cfg, mode, runtime_dir)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.lock_path = self.runtime_dir / "runner.lock"
        self.state_path = self.runtime_dir / "state.json"
        self.heartbeat_path = self.runtime_dir / "heartbeat.json"
        self.journal_path = self.runtime_dir / "journal.jsonl"

        self.started_ms = now_ms()
        self.loop_ts_ms = self.started_ms
        self.step_started_ms = self.started_ms
        self.step_count = 0
        self.status = "starting"
        self.last_error = ""
        self._state_lock = threading.Lock()

        # Runtime state persisted across restarts
        self.cash = float(cfg.runtime.paper_initial_equity) if self.mode == "paper" else 0.0
        self.peak_cash = self.cash
        self.daily_utc_day = _utc_day_str(self.started_ms) if self.mode == "paper" else ""
        self.daily_start_equity = self.cash
        self.daily_halted = False
        self.realized_pnl = 0.0
        self.total_fees = 0.0
        self.positions: dict[str, ZCPosition] = {}
        self.last_bar_ts: dict[str, int] = {}
        self.stream_stats: dict[str, dict[str, int]] = {
            sc.name: {"opens": 0, "closes": 0, "partials": 0, "trails": 0}
            for sc in cfg.streams.values()
        }

        # Live market & universe caches
        self.contracts: dict[str, ContractSpec] = {}
        self.marks: dict[str, float] = {}
        self.spreads_bps: dict[str, float] = {}
        self.universe_crypto: list[str] = []
        self.universe_rwa: list[str] = []
        self.kline_rejected: dict[str, str] = {}
        self.last_universe_ms = 0
        self._bars_cache: dict[tuple[str, str], list[OhlcBar]] = {}
        self._pos_mode: str | None = None
        self._leverage_set: set[str] = set()
        self.external_symbols: set[str] = set()
        self.external_notional = 0.0

        self._load_state()

    # -- Persistence & Telemetry ---------------------------------------------

    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            doc = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _LOG.warning("zc state load failed (%s); starting fresh", exc)
            return
        if not isinstance(doc, Mapping):
            return
        self.cash = _parse_float(doc.get("cash"), self.cash)
        self.peak_cash = _parse_float(doc.get("peak_cash"), self.cash)
        self.daily_utc_day = str(doc.get("daily_utc_day") or self.daily_utc_day)
        self.daily_start_equity = _parse_float(doc.get("daily_start_equity"), self.cash)
        self.daily_halted = bool(doc.get("daily_halted", False))
        self.realized_pnl = _parse_float(doc.get("realized_pnl"), 0.0)
        self.total_fees = _parse_float(doc.get("total_fees"), 0.0)
        self.step_count = int(doc.get("step_count") or 0)
        self.last_bar_ts = {str(k): int(v) for k, v in (doc.get("last_bar_ts") or {}).items()}
        for sym, pdoc in (doc.get("positions") or {}).items():
            if isinstance(pdoc, Mapping):
                self.positions[str(sym)] = ZCPosition.from_dict(pdoc)
        for sname, sdoc in (doc.get("stream_stats") or {}).items():
            if sname in self.stream_stats and isinstance(sdoc, Mapping):
                for key in ("opens", "closes", "partials", "trails"):
                    self.stream_stats[sname][key] = int(sdoc.get(key) or 0)

    def _save_state(self, ts_ms: int) -> None:
        payload = {
            "schema": 2,
            "version": self.cfg.version,
            "mode": self.mode,
            "profile": self.cfg.profile,
            "saved_at_utc": iso_utc(ts_ms),
            "cash": round(self.cash, 6),
            "peak_cash": round(self.peak_cash, 6),
            "daily_utc_day": self.daily_utc_day,
            "daily_start_equity": round(self.daily_start_equity, 6),
            "daily_halted": self.daily_halted,
            "realized_pnl": round(self.realized_pnl, 6),
            "total_fees": round(self.total_fees, 6),
            "step_count": self.step_count,
            "positions": {sym: pos.to_dict() for sym, pos in sorted(self.positions.items())},
            "last_bar_ts": dict(self.last_bar_ts),
            "stream_stats": dict(self.stream_stats),
            "universe": {
                "crypto": list(self.universe_crypto),
                "rwa": list(self.universe_rwa),
                "kline_rejected_count": len(self.kline_rejected),
                "kline_rejected_sample": dict(list(self.kline_rejected.items())[:15]),
            },
        }
        write_atomic(self.state_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def _journal(self, kind: str, payload: Mapping[str, Any]) -> None:
        rec = {"ts_ms": now_ms(), "ts_utc": iso_utc(now_ms()), "kind": kind, **dict(payload)}
        try:
            with self.journal_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as exc:
            _LOG.warning("zc journal write failed (%s): %s", kind, exc)

    def _alert(self, msg: str) -> None:
        if self.notifier is not None and self.notifier.ops_configured:
            self.notifier.send_alert(msg)

    def _signal_notify(self, msg: str) -> None:
        self._alert(msg)

    def _equity(self) -> float:
        mtm = sum(
            p.direction * p.qty * (self.marks.get(sym, p.entry_price) - p.entry_price)
            for sym, p in self.positions.items()
        )
        return self.cash + mtm

    def _be_stop_price(self, pos: ZCPosition) -> float:
        if not self.cfg.strategy.be_include_fees:
            return pos.entry_price
        rt_cost = 2.0 * (self.cfg.execution.taker_fee_rate + self.cfg.execution.slip_rate)
        return pos.entry_price * (1.0 + rt_cost) if pos.direction > 0 else pos.entry_price * (1.0 - rt_cost)

    # -- GuardableRunner Protocol --------------------------------------------

    def active_position_count(self) -> int:
        return len(self.positions)

    def record_guard_event(self, kind: str, payload: Mapping[str, Any]) -> None:
        self._journal(kind, payload)

    def heartbeat_doc(
        self,
        ts_ms: int | None = None,
        *,
        status: str | None = None,
        guard: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = int(ts_ms if ts_ms is not None else now_ms())
        eq = self._equity()
        day_pnl = (
            (eq - self.daily_start_equity) / self.daily_start_equity * 100.0
            if self.daily_start_equity > 0.0
            else 0.0
        )
        streams_view: dict[str, dict[str, Any]] = {}
        for sc in self.cfg.streams.values():
            st = self.stream_stats.get(sc.name, {})
            streams_view[sc.name] = {
                "enabled": sc.enabled,
                "timeframe": sc.timeframe,
                "risk_frac": sc.risk_frac,
                "stage1_frac": resolve_stream_stage1_frac(sc, self.cfg.strategy),
                "max_positions": sc.max_positions,
                "positions": sum(1 for p in self.positions.values() if p.stream == sc.name),
                "opens": int(st.get("opens", 0)),
                "closes": int(st.get("closes", 0)),
                "partials": int(st.get("partials", 0)),
                "trails": int(st.get("trails", 0)),
            }
        pos_detail = [
            {
                "stream": p.stream,
                "timeframe": p.timeframe,
                "symbol": sym,
                "asset_class": p.asset_class,
                "direction": p.direction,
                "kind": _KIND_LABELS.get(p.kind, str(p.kind)),
                "qty": p.qty,
                "entry": p.entry_price,
                "mark": self.marks.get(sym, p.entry_price),
                "stop": p.stop_price,
                "tp": p.target_price,
                "partial_done": p.partial_done,
                "trails": p.trails,
            }
            for sym, p in sorted(self.positions.items())
        ]
        return {
            "schema": HB_SCHEMA,
            "version": self.cfg.version,
            "mode": self.mode,
            "profile": self.cfg.profile,
            "pid": os.getpid(),
            "status": status or self.status,
            "ts_ms": ts,
            "started_ms": self.started_ms,
            "loop_ts_ms": self.loop_ts_ms,
            "step_started_ms": self.step_started_ms,
            "saved_at_utc": iso_utc(ts),
            "step_count": self.step_count,
            "cash": round(self.cash, 4),
            "equity": round(eq, 4),
            "peak_cash": round(self.peak_cash, 4),
            "active_risk_mult": round(resolve_equity_tier_mult(eq, self.cfg.portfolio), 3),
            "daily_utc_day": self.daily_utc_day,
            "daily_pnl_pct": round(day_pnl, 3),
            "daily_halted": self.daily_halted,
            "universe_counts": {
                "crypto": len(self.universe_crypto),
                "rwa": len(self.universe_rwa),
                "kline_rejected": len(self.kline_rejected),
            },
            "streams": streams_view,
            "positions_detail": pos_detail,
            "last_error": self.last_error,
            "guard": dict(guard) if guard is not None else {},
        }

    def ensure_stop_protection(self, *, alert_prefix: str = "ZC守护") -> dict[str, int]:
        """Verify every live open position has an active native exchange stop-loss."""
        if self.mode != "live" or not self.positions:
            return {"checked": len(self.positions), "placed": 0, "exited": 0, "errors": 0}
        checked, placed, errors = 0, 0, 0
        try:
            stop_map = _extract_stop_orders(self.client.tpsl_orders_pending())
        except BitgetError as exc:
            _LOG.warning("%s failed to query tpsl_orders_pending: %s", alert_prefix, exc)
            return {"checked": 0, "placed": 0, "exited": 0, "errors": 1}
        for sym, pos in list(self.positions.items()):
            checked += 1
            hside = "long" if pos.direction > 0 else "short"
            if (sym, hside) in stop_map:
                pos.stop_order_id = stop_map[(sym, hside)]
                continue
            try:
                spec = self.contracts.get(sym)
                px = _round_px(pos.stop_price, spec.price_place if spec else _DEFAULT_PRICE_PLACE)
                res = self.client.place_stop_loss(sym, trigger_price=px, hold_side=hside, client_oid=_new_oid("sl"))
                pos.stop_order_id = str(res.get("orderId") or "")
                placed += 1
                self._journal("stop_restored", {"symbol": sym, "stop": px, "order_id": pos.stop_order_id})
            except BitgetError as exc:
                errors += 1
                _LOG.warning("%s failed to restore SL for %s: %s", alert_prefix, sym, exc)
        return {"checked": checked, "placed": placed, "exited": 0, "errors": errors}

    # -- Gate 1: Equal Liquidity & Spread Universe Refresh -------------------

    def refresh_universe(self, ts_ms: int, *, force: bool = False) -> None:
        """Refresh contracts, live quotes, and Gate-1 liquidity/spread universe (crypto & RWA)."""
        q = self.cfg.quality
        need_refresh = force or (ts_ms - self.last_universe_ms) >= int(self.cfg.runtime.universe_refresh_seconds * MS_PER_SECOND)
        tickers = self.client.tickers()
        raw_contracts = self.client.contracts() if (need_refresh or not self.contracts) else []
        status_map: dict[str, str] = {}
        for row in raw_contracts:
            sym = str(row.get("symbol") or "")
            if not sym:
                continue
            status_map[sym] = str(row.get("symbolStatus") or "normal").strip().lower()
            self.contracts[sym] = ContractSpec.from_entry(row)

        crypto_cands: list[tuple[float, str]] = []
        rwa_cands: list[tuple[float, str]] = []
        for tk in tickers:
            sym = str(tk.get("symbol") or "")
            spec = self.contracts.get(sym)
            if not sym or spec is None:
                continue
            quote = _ticker_spread_bps(tk)
            if quote is None:
                continue
            mid, sp_bps = quote
            self.marks[sym] = mid
            self.spreads_bps[sym] = sp_bps
            if not need_refresh:
                continue
            if (status_map and status_map.get(sym, "normal") != "normal") or sp_bps > q.max_spread_bps:
                continue
            vol = self.client.usdt_volume(tk)
            if spec.is_rwa:
                if vol >= q.min_usdt_volume_24h_rwa:
                    rwa_cands.append((vol, sym))
            elif vol >= q.min_usdt_volume_24h_crypto:
                crypto_cands.append((vol, sym))

        if not need_refresh:
            return
        crypto_cands.sort(reverse=True)
        rwa_cands.sort(reverse=True)
        self.universe_crypto = [sym for _, sym in crypto_cands[: q.max_crypto_symbols]]
        self.universe_rwa = [sym for _, sym in rwa_cands[: q.max_rwa_symbols]]
        self.last_universe_ms = ts_ms

    # -- Concurrent Multi-TF Candle Fetch & Gate 2 K-line Health -------------

    def _fetch_batch_tf(
        self,
        symbols: Sequence[str],
        timeframe: str,
        target_bars: int,
        ts_ms: int,
    ) -> dict[str, list[OhlcBar]]:
        out: dict[str, list[OhlcBar]] = {}
        if not symbols:
            return out

        def _fetch_one(sym: str) -> tuple[str, list[OhlcBar]]:
            prev = self._bars_cache.get((timeframe, sym), ())
            bars = _fetch_paginated_candles(
                self.client, sym, timeframe, target_bars=target_bars, existing=prev, end_ms=ts_ms
            )
            return sym, bars

        with ThreadPoolExecutor(max_workers=_CANDLE_WORKERS) as pool:
            futs = [pool.submit(_fetch_one, sym) for sym in symbols]
            for fut in as_completed(futs):
                try:
                    sym, bars = fut.result()
                except BitgetError as exc:
                    _LOG.warning("candle fetch failed (%s): %s", timeframe, exc)
                    continue
                if bars:
                    self._bars_cache[(timeframe, sym)] = bars
                    out[sym] = bars
        return out

    def _filter_kline_healthy(
        self,
        bars_4h: Mapping[str, list[OhlcBar]],
    ) -> dict[str, dict[str, Any]]:
        """Gate 2: Filter 4H universe purely by physical K-line continuity, gaps & history."""
        q = self.cfg.quality
        healthy: dict[str, dict[str, Any]] = {}
        rejected: dict[str, str] = {}
        for sym, bars in bars_4h.items():
            ser = prepare_zc_series(bars, MS_4H)
            ok, why, _ = evaluate_kline_quality(
                ser["o"], ser["h"], ser["l"], ser["c"], q, min_bars=q.min_history_bars_4h
            )
            if ok or sym in self.positions:
                healthy[sym] = ser
            else:
                rejected[sym] = why
        self.kline_rejected = rejected
        return healthy

    # -- Exchange Sync & Daily Breaker ---------------------------------------

    def _update_daily_breaker(self, ts_ms: int) -> None:
        day = _utc_day_str(ts_ms)
        eq = self._equity()
        if eq > self.peak_cash:
            self.peak_cash = eq
        if day != self.daily_utc_day:
            self.daily_utc_day = day
            self.daily_start_equity = max(eq, 1e-6)
            self.daily_halted = False
            return
        if self.daily_start_equity > 0.0:
            drop = (self.daily_start_equity - eq) / self.daily_start_equity
            if drop >= self.cfg.runtime.max_daily_loss_frac and not self.daily_halted:
                self.daily_halted = True
                self._journal("daily_halt", {"day": day, "drop_frac": round(drop, 4), "equity": round(eq, 4)})
                self._alert(f"ZC8 触发当日亏损熔断 ({drop:.1%} >= {self.cfg.runtime.max_daily_loss_frac:.1%}), 停止开新仓")

    def _ensure_live_account_sync(self) -> None:
        if self.mode != "live":
            return
        bal = self.client.balance()
        if bal.get("equity", 0.0) > 0.0:
            self.cash = float(bal["equity"]) - float(bal.get("unrealized_pl") or 0.0)
        if self._pos_mode is None and self.universe_crypto:
            self._pos_mode = self.client.position_mode(self.universe_crypto[0])

    def _reconcile_live_positions(self, ts_ms: int) -> None:
        if self.mode != "live":
            return
        raw_pos = self.client.positions()
        live_map: dict[tuple[str, int], dict[str, Any]] = {
            (str(p["symbol"]), int(p["direction"])): p for p in raw_pos if float(p.get("qty") or 0.0) > 0.0
        }
        ext_syms: set[str] = set()
        ext_notional = 0.0
        for (sym, d), row in live_map.items():
            tracked = self.positions.get(sym)
            if tracked is None or tracked.direction != d:
                ext_syms.add(sym)
                px = _parse_float(row.get("mark_price") or row.get("entry_price"), 0.0)
                ext_notional += float(row["qty"]) * px
        self.external_symbols = ext_syms
        self.external_notional = ext_notional

        for sym, pos in list(self.positions.items()):
            live_row = live_map.get((sym, pos.direction))
            if live_row is None:
                self._close_tracked_live_position(pos, ts_ms)
                continue
            avg_px = _parse_float(live_row.get("entry_price"), 0.0)
            if avg_px > 0.0:
                pos.entry_price = avg_px
            live_qty = float(live_row["qty"])
            thr = 1.0 - 0.55 * pos.stage1_frac
            if not pos.partial_done and pos.stage1_frac > 0.0 and live_qty <= pos.orig_qty * thr:
                self._promote_live_after_partial(pos, live_qty, ts_ms)
            else:
                pos.qty = live_qty

    def _close_tracked_live_position(self, pos: ZCPosition, ts_ms: int) -> None:
        self.positions.pop(pos.symbol, None)
        if pos.stream in self.stream_stats:
            self.stream_stats[pos.stream]["closes"] += 1
        for oid in (pos.stop_order_id, pos.tp1_order_id):
            if oid:
                try:
                    self.client.cancel_tpsl_order(pos.symbol, oid)
                except BitgetError as exc:
                    _LOG.debug("cancel stale tpsl %s/%s ignored: %s", pos.symbol, oid, exc)
        self._journal("live_closed_detected", {"symbol": pos.symbol, "stream": pos.stream, "ts_ms": ts_ms})
        self._signal_notify(
            f"ZC8 实盘平仓完成 | [{pos.stream}] {pos.symbol} {'LONG' if pos.direction > 0 else 'SHORT'}"
        )

    def _promote_live_after_partial(self, pos: ZCPosition, live_qty: float, ts_ms: int) -> None:
        pos.qty = live_qty
        pos.partial_done = True
        pos.tp1_order_id = ""
        if pos.stream in self.stream_stats:
            self.stream_stats[pos.stream]["partials"] += 1
        be_px = self._be_stop_price(pos)
        if (pos.direction > 0 and be_px > pos.stop_price) or (pos.direction < 0 and be_px < pos.stop_price):
            self._apply_stop_update(pos, be_px, ts_ms, reason="STAGE1_BE_FEE")
        self._signal_notify(
            f"ZC8 一阶段止盈+推保本 | [{pos.stream}] {pos.symbol} 剩余={live_qty:g} SL→{pos.stop_price:.6g}"
        )

    # -- Position Management (Paper & Live) ----------------------------------

    def _apply_stop_update(self, pos: ZCPosition, new_stop: float, ts_ms: int, *, reason: str) -> None:
        spec = self.contracts.get(pos.symbol)
        px = _round_px(new_stop, spec.price_place if spec else _DEFAULT_PRICE_PLACE)
        if (pos.direction > 0 and px <= pos.stop_price) or (pos.direction < 0 and px >= pos.stop_price):
            return
        if self.mode == "live":
            hside = "long" if pos.direction > 0 else "short"
            try:
                if pos.stop_order_id:
                    self.client.modify_stop_loss(pos.symbol, order_id=pos.stop_order_id, trigger_price=px)
                else:
                    res = self.client.place_stop_loss(pos.symbol, trigger_price=px, hold_side=hside, client_oid=_new_oid("sl"))
                    pos.stop_order_id = str(res.get("orderId") or "")
            except BitgetError as exc:
                _LOG.warning("modify_stop_loss failed for %s -> %s: %s", pos.symbol, px, exc)
                return
        pos.stop_price = px
        pos.trails += 1
        if pos.stream in self.stream_stats:
            self.stream_stats[pos.stream]["trails"] += 1
        self._journal("stop_trail", {"symbol": pos.symbol, "stream": pos.stream, "stop": px, "reason": reason, "ts_ms": ts_ms})

    def _manage_paper_bar(
        self,
        pos: ZCPosition,
        bar: OhlcBar,
        ev: Mapping[str, np.ndarray],
        bar_idx: int,
        ts_ms: int,
    ) -> bool:
        """Simulate stop-out and Stage-1 partial/BE_FEE in paper mode; return False if closed."""
        o_i, h_i, l_i = float(bar[1]), float(bar[2]), float(bar[3])
        fee_r = self.cfg.execution.taker_fee_rate
        slip_r = self.cfg.execution.slip_rate
        stopped = (pos.direction > 0 and l_i <= pos.stop_price) or (pos.direction < 0 and h_i >= pos.stop_price)
        if stopped:
            raw_px = min(o_i, pos.stop_price) if pos.direction > 0 else max(o_i, pos.stop_price)
            self._close_paper_position(pos, raw_px, fee_r, slip_r, reason="STOP")
            return False
        if not pos.partial_done and pos.target_price is not None:
            hit = (pos.direction > 0 and h_i >= pos.target_price) or (pos.direction < 0 and l_i <= pos.target_price)
            if hit:
                return self._execute_paper_partial(pos, ev, bar_idx, o_i, ts_ms)
        return True

    def _close_paper_position(
        self,
        pos: ZCPosition,
        raw_px: float,
        fee_r: float,
        slip_r: float,
        *,
        reason: str,
    ) -> None:
        fpx = raw_px * (1.0 - slip_r) if pos.direction > 0 else raw_px * (1.0 + slip_r)
        pnl = pos.direction * pos.qty * (fpx - pos.entry_price)
        fee = pos.qty * fpx * fee_r
        self.cash += pnl - fee
        self.realized_pnl += pnl - fee
        self.total_fees += fee
        self.positions.pop(pos.symbol, None)
        if pos.stream in self.stream_stats:
            self.stream_stats[pos.stream]["closes"] += 1
        self._journal(
            "paper_close",
            {"symbol": pos.symbol, "stream": pos.stream, "reason": reason, "exit_px": fpx, "pnl": round(pos.realized_pnl + pnl - fee, 4)},
        )

    def _execute_paper_partial(
        self,
        pos: ZCPosition,
        ev: Mapping[str, np.ndarray],
        bar_idx: int,
        o_i: float,
        ts_ms: int,
    ) -> bool:
        spec = self.contracts.get(pos.symbol)
        if spec is None or pos.target_price is None:
            return True
        slip_r, fee_r = self.cfg.execution.slip_rate, self.cfg.execution.taker_fee_rate
        raw_t = max(o_i, pos.target_price) if pos.direction > 0 else min(o_i, pos.target_price)
        if pos.stage1_frac >= 0.999:
            self._close_paper_position(pos, raw_t, fee_r, slip_r, reason="FULL_TP")
            return False
        if pos.stage1_frac > 0.0:
            qh = floor_step(pos.qty * pos.stage1_frac, spec.size_step, spec.size_place)
            if qh >= spec.size_min and (pos.qty - qh) >= spec.size_min:
                fpx = raw_t * (1.0 - slip_r) if pos.direction > 0 else raw_t * (1.0 + slip_r)
                pnl = pos.direction * qh * (fpx - pos.entry_price)
                fee = qh * fpx * fee_r
                self.cash += pnl - fee
                self.realized_pnl += pnl - fee
                self.total_fees += fee
                pos.qty -= qh
                pos.realized_pnl += pnl - fee
                self._journal("paper_partial", {"symbol": pos.symbol, "stream": pos.stream, "qty": qh, "px": fpx, "pnl": round(pnl - fee, 4)})
        pos.partial_done = True
        if pos.stream in self.stream_stats:
            self.stream_stats[pos.stream]["partials"] += 1
        self._apply_stop_update(pos, self._be_stop_price(pos), ts_ms, reason="STAGE1_BE_FEE")
        nxt = float(ev["next_hi"][bar_idx]) if pos.direction > 0 else float(ev["next_lo"][bar_idx])
        pos.target_price = math.exp(nxt) if not math.isnan(nxt) else None
        return True

    def _manage_stream_positions(
        self,
        stream_name: str,
        bars_map: Mapping[str, list[OhlcBar]],
        events_map: Mapping[str, Mapping[str, np.ndarray]],
        ts_ms: int,
    ) -> None:
        pad_sig = self.cfg.strategy.trail_pad_sig
        for sym, pos in list(self.positions.items()):
            if pos.stream != stream_name:
                continue
            bars = bars_map.get(sym)
            ev = events_map.get(sym)
            if not bars or ev is None:
                continue
            idx = len(bars) - 1
            bar = bars[idx]
            if int(bar[0]) <= pos.decision_ts_ms:
                continue
            if self.mode == "paper" and not self._manage_paper_bar(pos, bar, ev, idx, ts_ms):
                continue
            if self.mode == "live" and not pos.partial_done and pos.stage1_frac <= 0.0 and pos.target_price is not None:
                h_i, l_i = float(bar[2]), float(bar[3])
                if (pos.direction > 0 and h_i >= pos.target_price) or (pos.direction < 0 and l_i <= pos.target_price):
                    pos.partial_done = True
                    self._apply_stop_update(pos, self._be_stop_price(pos), ts_ms, reason="STAGE1_BE_FEE")
            c_i = float(bar[4])
            pad_m = math.exp(pad_sig * float(ev["sig"][idx]))
            sw = float(ev["new_swing_lo"][idx]) if pos.direction > 0 else float(ev["new_swing_hi"][idx])
            if math.isnan(sw):
                continue
            cand_stop = (math.exp(sw) / pad_m) if pos.direction > 0 else (math.exp(sw) * pad_m)
            safe = (cand_stop < c_i) if pos.direction > 0 else (cand_stop > c_i)
            if safe:
                self._apply_stop_update(pos, cand_stop, ts_ms, reason="SWING_TRAIL")

    # -- Signal Collection & Entry Gates 3/4/5 -------------------------------

    def _collect_stream_signals(
        self,
        sc: ZCStreamConfig,
        bars_map: Mapping[str, list[OhlcBar]],
        events_map: Mapping[str, Mapping[str, np.ndarray]],
        ts_ms: int,
    ) -> list[_CandidateSignal]:
        out: list[_CandidateSignal] = []
        bar_ms = _TF_BAR_MS.get(sc.timeframe, MS_4H)
        max_age_ms = int(float(self.cfg.execution.max_signal_age_seconds) * MS_PER_SECOND)
        for sym, ev in events_map.items():
            bars = bars_map.get(sym)
            if not bars:
                continue
            idx = len(bars) - 1
            bar_ts = int(bars[idx][0])
            key = f"{sc.name}:{sym}"
            if bar_ts <= self.last_bar_ts.get(key, -1):
                continue
            self.last_bar_ts[key] = bar_ts
            if max_age_ms > 0 and (ts_ms - (bar_ts + bar_ms)) > max_age_ms:
                continue
            ed = int(ev["entry_dir"][idx])
            if ed == 0 or sym in self.positions or sym in self.external_symbols:
                continue
            st_log = float(ev["entry_stop"][idx])
            tg_log = float(ev["entry_target"][idx])
            if math.isnan(st_log):
                continue
            out.append(
                _CandidateSignal(
                    score=float(ev["entry_score"][idx]) * float(sc.priority_mult),
                    stream=sc,
                    symbol=sym,
                    direction=ed,
                    kind=int(ev["entry_kind"][idx]),
                    stop_price=math.exp(st_log),
                    target_price=math.exp(tg_log) if not math.isnan(tg_log) else None,
                    decision_ts_ms=bar_ts,
                    last_bar=bars[idx],
                )
            )
        return out

    def _entry_caps_ok(self, cand: _CandidateSignal, spec: ContractSpec) -> tuple[bool, str]:
        pf = self.cfg.portfolio
        if self.daily_halted:
            return False, "DAILY_HALTED"
        if cand.symbol in self.positions or cand.symbol in self.external_symbols:
            return False, "SYM_OPEN"
        if len(self.positions) >= pf.max_total_positions:
            return False, "MAX_TOTAL_POS"
        if sum(1 for p in self.positions.values() if p.direction == cand.direction) >= pf.max_total_same_dir:
            return False, "MAX_SAME_DIR"
        same_ac = sum(
            1 for p in self.positions.values()
            if p.direction == cand.direction and p.asset_class == spec.asset_class
        )
        ac_cap = pf.max_same_dir_rwa if spec.is_rwa else pf.max_same_dir_crypto
        if same_ac >= ac_cap:
            return False, "MAX_SAME_DIR_AC"
        if sum(1 for p in self.positions.values() if p.stream == cand.stream.name) >= cand.stream.max_positions:
            return False, "MAX_STREAM_POS"
        return True, "OK"

    def _check_rwa_session(self, cand: _CandidateSignal, spec: ContractSpec, ts_ms: int) -> str | None:
        if not spec.is_rwa or not self.cfg.quality.require_continuous_rwa:
            return None
        hist = self._bars_cache.get((cand.stream.timeframe, cand.symbol), ())[-48:]
        return sessions.block_reason(True, cand.symbol, ts_ms, bar=cand.last_bar, history=hist)

    def _ensure_leverage(self, symbol: str, hold_side: str) -> None:
        if symbol in self._leverage_set:
            return
        lev = self.cfg.portfolio.default_leverage
        try:
            self.client.set_leverage(symbol, lev, hold_side=hold_side if self._pos_mode == "hedge_mode" else None)
            self._leverage_set.add(symbol)
        except BitgetError as exc:
            msg = str(exc)
            match = _LEVERAGE_RE.search(msg) if _ERR_LEVERAGE_CAP in msg else None
            if match:
                capped = max(1, min(lev, int(match.group(1))))
                self.client.set_leverage(symbol, capped, hold_side=hold_side if self._pos_mode == "hedge_mode" else None)
                self._leverage_set.add(symbol)
            else:
                _LOG.warning("set_leverage failed for %s: %s", symbol, exc)

    def _execute_entry(self, cand: _CandidateSignal, ts_ms: int) -> None:
        spec = self.contracts.get(cand.symbol)
        if spec is None:
            return
        ok_caps, why_caps = self._entry_caps_ok(cand, spec)
        if not ok_caps:
            self._journal("entry_skip", {"symbol": cand.symbol, "stream": cand.stream.name, "why": why_caps})
            return
        rwa_blk = self._check_rwa_session(cand, spec, ts_ms)
        if rwa_blk is not None:
            self._journal("entry_skip", {"symbol": cand.symbol, "stream": cand.stream.name, "why": rwa_blk})
            return

        sig_close = float(cand.last_bar[4])
        mark = self.marks.get(cand.symbol, sig_close)
        stop_px = _round_px(cand.stop_price, spec.price_place)
        if (cand.direction > 0 and mark <= stop_px) or (cand.direction < 0 and mark >= stop_px):
            self._journal("entry_skip", {"symbol": cand.symbol, "stream": cand.stream.name, "why": "STOP_CROSSED"})
            return

        max_gap = float(self.cfg.execution.max_adverse_gap_r)
        if max_gap > 0.0:
            r_sig = abs(sig_close - stop_px)
            adv = (sig_close - mark) if cand.direction > 0 else (mark - sig_close)
            if adv > max_gap * r_sig:
                self._journal("entry_skip", {"symbol": cand.symbol, "stream": cand.stream.name, "why": "ADVERSE_GAP"})
                return

        live_spread_frac = self.spreads_bps.get(cand.symbol, 0.0) / _BPS_SCALE
        rt_cost = 2.0 * self.cfg.execution.taker_fee_rate + max(live_spread_frac, 2.0 * self.cfg.execution.slip_rate)
        if not cost_to_stop_ok(mark, stop_px, rt_cost, self.cfg.quality.max_cost_to_stop_ratio):
            self._journal("entry_skip", {"symbol": cand.symbol, "stream": cand.stream.name, "why": "COST_TO_STOP"})
            return

        slip_r = self.cfg.execution.slip_rate
        fill_px = mark * (1.0 + slip_r) if cand.direction > 0 else mark * (1.0 - slip_r)
        rpu = abs(fill_px - stop_px)
        eq_now = max(self._equity(), 1e-6)
        pf = self.cfg.portfolio
        eff_rf = cand.stream.risk_frac * resolve_equity_tier_mult(eq_now, pf)
        gross = self.external_notional + sum(p.qty * self.marks.get(sk, p.entry_price) for sk, p in self.positions.items())
        rem = max(0.0, pf.max_gross_lev * eq_now - gross)
        tnot = min((eff_rf * eq_now / max(rpu, 1e-12)) * fill_px, pf.max_sym_lev * eq_now, rem)
        qty = floor_step(tnot / fill_px, spec.size_step, spec.size_place)
        min_not = max(spec.min_trade_usdt, self.cfg.execution.min_notional_usdt)
        if qty < spec.size_min or qty * fill_px < min_not:
            self._journal("entry_skip", {"symbol": cand.symbol, "stream": cand.stream.name, "why": "MIN_NOTIONAL"})
            return

        tp_px = _round_px(cand.target_price, spec.price_place) if cand.target_price is not None else None
        s1_frac = resolve_stream_stage1_frac(cand.stream, self.cfg.strategy)
        if self.mode == "live":
            self._open_live_order(cand, spec, qty, fill_px, stop_px, tp_px, s1_frac, ts_ms)
            return
        self._open_paper_position(cand, spec, qty, fill_px, stop_px, tp_px, s1_frac, ts_ms)

    def _open_paper_position(
        self,
        cand: _CandidateSignal,
        spec: ContractSpec,
        qty: float,
        fill_px: float,
        stop_px: float,
        tp_px: float | None,
        s1_frac: float,
        ts_ms: int,
    ) -> None:
        fee = qty * fill_px * self.cfg.execution.taker_fee_rate
        self.cash -= fee
        self.total_fees += fee
        self.positions[cand.symbol] = ZCPosition(
            stream=cand.stream.name,
            timeframe=cand.stream.timeframe,
            symbol=cand.symbol,
            asset_class=spec.asset_class,
            direction=cand.direction,
            kind=cand.kind,
            qty=qty,
            orig_qty=qty,
            entry_price=fill_px,
            stop_price=stop_px,
            init_stop=stop_px,
            target_price=tp_px,
            opened_ts_ms=ts_ms,
            decision_ts_ms=cand.decision_ts_ms,
            stage1_frac=s1_frac,
            realized_pnl=-fee,
        )
        self.stream_stats[cand.stream.name]["opens"] += 1
        self._journal(
            "paper_open",
            {
                "symbol": cand.symbol,
                "stream": cand.stream.name,
                "dir": cand.direction,
                "kind": _KIND_LABELS.get(cand.kind, str(cand.kind)),
                "qty": qty,
                "entry": fill_px,
                "stop": stop_px,
                "tp": tp_px,
                "stage1_frac": s1_frac,
            },
        )

    def _open_live_order(
        self,
        cand: _CandidateSignal,
        spec: ContractSpec,
        qty: float,
        ref_px: float,
        stop_px: float,
        tp_px: float | None,
        s1_frac: float,
        ts_ms: int,
    ) -> None:
        side = "buy" if cand.direction > 0 else "sell"
        hside = "long" if cand.direction > 0 else "short"
        tside = "open" if self._pos_mode == "hedge_mode" else None
        self._ensure_leverage(cand.symbol, hside)
        try:
            self.client.place_market_order(
                cand.symbol,
                side=side,
                size=qty,
                client_oid=_new_oid("open"),
                trade_side=tside,
                preset_stop_loss=stop_px,
            )
        except BitgetError as exc:
            self._journal("live_open_error", {"symbol": cand.symbol, "stream": cand.stream.name, "err": str(exc)[:_MAX_ERR_LEN]})
            self._alert(f"ZC8 开仓失败 {cand.symbol}: {str(exc)[:120]}")
            return

        stop_oid, tp_oid = self._attach_live_tpsl(cand.symbol, spec, qty, hside, stop_px, tp_px, s1_frac)
        self.positions[cand.symbol] = ZCPosition(
            stream=cand.stream.name,
            timeframe=cand.stream.timeframe,
            symbol=cand.symbol,
            asset_class=spec.asset_class,
            direction=cand.direction,
            kind=cand.kind,
            qty=qty,
            orig_qty=qty,
            entry_price=ref_px,
            stop_price=stop_px,
            init_stop=stop_px,
            target_price=tp_px,
            opened_ts_ms=ts_ms,
            decision_ts_ms=cand.decision_ts_ms,
            stage1_frac=s1_frac,
            stop_order_id=stop_oid,
            tp1_order_id=tp_oid,
        )
        self.stream_stats[cand.stream.name]["opens"] += 1
        self._journal("live_open", {"symbol": cand.symbol, "stream": cand.stream.name, "dir": cand.direction, "qty": qty, "stop": stop_px, "tp": tp_px})
        tp_txt = f"{tp_px:.6g}" if tp_px is not None else "-"
        self._signal_notify(
            f"ZC8 实盘开仓 | [{cand.stream.name}] {cand.symbol} {'LONG' if cand.direction > 0 else 'SHORT'} "
            f"qty={qty:g} ref={ref_px:.6g} SL={stop_px:.6g} TP1={tp_txt} (s1={s1_frac:.0%})"
        )

    def _attach_live_tpsl(
        self,
        symbol: str,
        spec: ContractSpec,
        qty: float,
        hold_side: str,
        stop_px: float,
        tp_px: float | None,
        s1_frac: float,
    ) -> tuple[str, str]:
        stop_oid = ""
        tp_oid = ""
        try:
            smap = _extract_stop_orders(self.client.tpsl_orders_pending(symbol))
            stop_oid = smap.get((symbol, hold_side), "")
            if not stop_oid:
                res = self.client.place_stop_loss(symbol, trigger_price=stop_px, hold_side=hold_side, client_oid=_new_oid("sl"))
                stop_oid = str(res.get("orderId") or "")
        except BitgetError as exc:
            _LOG.warning("attach stop_loss failed for %s: %s", symbol, exc)

        if tp_px is not None and s1_frac > 0.0:
            qh = floor_step(qty * s1_frac, spec.size_step, spec.size_place)
            if qh >= spec.size_min and (qty - qh) >= spec.size_min:
                try:
                    res_tp = self.client.place_partial_take_profit(
                        symbol, trigger_price=tp_px, size=qh, hold_side=hold_side, client_oid=_new_oid("tp1")
                    )
                    tp_oid = str(res_tp.get("orderId") or "")
                except BitgetError as exc:
                    _LOG.warning("attach partial tp1 failed for %s: %s", symbol, exc)
        return stop_oid, tp_oid

    # -- Main Evaluation Cycle (3 Native Timeframes: 1D / 4H / 1H) -----------

    def _evaluate_streams(
        self,
        bars_4h: Mapping[str, list[OhlcBar]],
        s4h: Mapping[str, dict[str, Any]],
        ts_ms: int,
    ) -> list[_CandidateSignal]:
        st = self.cfg.strategy
        rt = self.cfg.runtime
        active = self.cfg.enabled_streams()
        names = {sc.name for sc in active}

        healthy_syms = sorted(s4h)
        need_1h = "intraday_1h" in names
        need_1d = bool({"breakout_4h", "fractal_4h", "spring_1d"} & names) or st.spring_4h_require_htf
        bars_1h = self._fetch_batch_tf(healthy_syms, "1H", rt.candle_history_bars_1h, ts_ms) if need_1h else {}
        bars_1d = self._fetch_batch_tf(healthy_syms, "1D", rt.candle_history_bars_1d, ts_ms) if need_1d else {}

        s1d = {
            sym: prepare_zc_series(bars, MS_PER_DAY)
            for sym, bars in bars_1d.items()
            if len(bars) >= self.cfg.quality.min_history_bars_1d
        }
        tr_1d = {
            sym: compute_macro_trend_series(s["o"], s["h"], s["l"], s["c"], s["ts"], MS_PER_DAY, birth_swing_sig=st.birth_swing_sig)
            for sym, s in s1d.items()
        }
        plans_4h: dict[str, dict[str, dict[str, np.ndarray]]] = {}
        if "breakout_4h" in names or "spring_4h" in names:
            plans_4h = {
                sym: precompute_zc_clean_plans(
                    s["o"], s["h"], s["l"], s["c"], s["v"], s["ts"], st,
                    macro_tr_pair=tr_1d.get(sym), spring_require_htf=st.spring_4h_require_htf,
                )
                for sym, s in s4h.items()
            }

        snaps_1d: dict[str, list[CleanMacroSnap]] = {}
        if "fractal_4h" in names:
            snaps_1d = {
                sym: extract_clean_macro_snaps(
                    s["o"], s["h"], s["l"], s["c"], s["v"], s["ts"], MS_PER_DAY,
                    cfg=st, min_prom=st.fractal_1d_min_prom, require_cluster=False, open_air_sig=st.open_air_sig,
                )
                for sym, s in s1d.items()
            }
        snaps_4h: dict[str, list[CleanMacroSnap]] = {}
        if "intraday_1h" in names:
            snaps_4h = {
                sym: extract_clean_macro_snaps(
                    s["o"], s["h"], s["l"], s["c"], s["v"], s["ts"], MS_4H,
                    cfg=st, min_prom=st.fractal_1h_min_prom, require_cluster=st.fractal_1h_only_clusters, open_air_sig=0.0,
                )
                for sym, s in s4h.items()
            }

        cands: list[_CandidateSignal] = []
        for sc in active:
            b_map, ev_map = self._resolve_stream_events(
                sc, bars_4h, s4h, bars_1h, bars_1d, s1d, plans_4h, snaps_1d, snaps_4h
            )
            self._manage_stream_positions(sc.name, b_map, ev_map, ts_ms)
            cands.extend(self._collect_stream_signals(sc, b_map, ev_map, ts_ms))
        return cands

    def _resolve_stream_events(
        self,
        sc: ZCStreamConfig,
        bars_4h: Mapping[str, list[OhlcBar]],
        s4h: Mapping[str, dict[str, Any]],
        bars_1h: Mapping[str, list[OhlcBar]],
        bars_1d: Mapping[str, list[OhlcBar]],
        s1d: Mapping[str, dict[str, Any]],
        plans_4h: Mapping[str, Mapping[str, dict[str, np.ndarray]]],
        snaps_1d: Mapping[str, list[CleanMacroSnap]],
        snaps_4h: Mapping[str, list[CleanMacroSnap]],
    ) -> tuple[Mapping[str, list[OhlcBar]], dict[str, dict[str, np.ndarray]]]:
        st = self.cfg.strategy
        if sc.name == "breakout_4h":
            return bars_4h, {sym: plans_4h[sym]["breakout"] for sym in plans_4h}
        if sc.name == "spring_4h":
            return bars_4h, {sym: plans_4h[sym]["spring"] for sym in plans_4h}
        if sc.name == "fractal_4h":
            return bars_4h, {
                sym: precompute_zc_fractal_hlbos(
                    s["o"], s["h"], s["l"], s["c"], s["ts"], snaps_1d[sym],
                    require_open_air=True, min_rd_sig=0.8, min_space_ratio=1.3,
                    stop_cushion_sig=st.fractal_stop_cushion_sig, sub_swing_sig=st.fractal_sub_swing_sig,
                )
                for sym, s in s4h.items()
                if sym in snaps_1d
            }
        if sc.name == "intraday_1h":
            ev_1h: dict[str, dict[str, np.ndarray]] = {}
            for sym, bars in bars_1h.items():
                if sym in snaps_4h and len(bars) >= self.cfg.quality.min_history_bars_1h:
                    s = prepare_zc_series(bars, MS_PER_HOUR)
                    ev_1h[sym] = precompute_zc_fractal_hlbos(
                        s["o"], s["h"], s["l"], s["c"], s["ts"], snaps_4h[sym],
                        require_open_air=False, min_rd_sig=0.6, min_space_ratio=1.2,
                        stop_cushion_sig=st.fractal_stop_cushion_sig, sub_swing_sig=st.fractal_sub_swing_sig,
                    )
            return bars_1h, ev_1h
        return bars_1d, {
            sym: precompute_zc_clean_plans(s["o"], s["h"], s["l"], s["c"], s["v"], s["ts"], st)["spring"]
            for sym, s in s1d.items()
        }

    def step_once(self, ts_ms: int | None = None) -> dict[str, Any]:
        """Run one deterministic poll/scan/execute cycle and persist state + heartbeat."""
        ts = int(ts_ms if ts_ms is not None else now_ms())
        self.step_started_ms = ts
        self.status = "running"
        with self._state_lock:
            self.refresh_universe(ts)
            self._ensure_live_account_sync()
            self._reconcile_live_positions(ts)

            scan_syms = sorted(set(self.universe_crypto) | set(self.universe_rwa) | set(self.positions))
            bars_4h = self._fetch_batch_tf(scan_syms, "4H", self.cfg.runtime.candle_history_bars_4h, ts)
            s4h = self._filter_kline_healthy(bars_4h)

            cands = self._evaluate_streams(bars_4h, s4h, ts)
            cands.sort(key=lambda x: x.score, reverse=True)
            self._update_daily_breaker(ts)
            for cand in cands:
                self._execute_entry(cand, ts)

            self.step_count += 1
            self.loop_ts_ms = now_ms()
            self.status = "ok"
            self.last_error = ""
            self._save_state(self.loop_ts_ms)
            hb = self.heartbeat_doc(self.loop_ts_ms)
            write_atomic(self.heartbeat_path, json.dumps(hb, ensure_ascii=False, indent=2) + "\n")
            return hb

    def run_forever(self, *, max_steps: int | None = None) -> dict[str, Any]:
        """Acquire singleton lock, run watchdog + poll loop until ``max_steps`` or KeyboardInterrupt."""
        poll_s = max(1.0, float(self.cfg.runtime.poll_interval_seconds))
        with SingletonLock(self.lock_path):
            guard = HeartbeatGuard(
                self,
                path=self.heartbeat_path,
                poll_s=max(5.0, min(30.0, poll_s)),
                stall_s=float(self.cfg.runtime.supervisor_ok_seconds),
                notifier=self.notifier,
                protect_on_stall=(self.mode == "live"),
            )
            if max_steps is None or max_steps > 1:
                guard.start()
            last_hb: dict[str, Any] = {}
            steps_done = 0
            try:
                while max_steps is None or steps_done < max_steps:
                    try:
                        last_hb = self.step_once()
                    except (BitgetError, OSError, ValueError) as exc:
                        self.last_error = f"{type(exc).__name__}: {str(exc)[:_MAX_ERR_LEN]}"
                        self.status = "error"
                        _LOG.warning("zc step error: %s", self.last_error)
                        self._journal("step_error", {"err": self.last_error})
                    steps_done += 1
                    if max_steps is not None and steps_done >= max_steps:
                        break
                    time.sleep(poll_s)
            finally:
                guard.stop()
                if self.notifier is not None:
                    self.notifier.flush(timeout_s=5.0)
            return last_hb


# ---------------------------------------------------------------------------
# Factory & Status Helpers
# ---------------------------------------------------------------------------


def build_zc_runner(
    config_path: str | Path = DEFAULT_ZC_CONFIG,
    *,
    mode: str = "paper",
    profile: str | None = None,
    secrets_file: str | Path | None = None,
    client: BitgetLiveClient | None = None,
    runtime_dir: Path | None = None,
) -> ZCRunner:
    """Construct a fail-closed ``ZCRunner`` from config and optional secrets."""
    cfg = load_zc_config(config_path, profile=profile)
    notifier: TelegramNotifier | None = None
    resolved_client = client
    if resolved_client is None:
        sec_src: str | Path | None = secrets_file
        if sec_src is None and cfg.runtime.credentials_source:
            cand_sec = paths.resolve(cfg.runtime.credentials_source)
            sec_src = cand_sec if cand_sec.exists() else None
        if mode == "live":
            sec = load_secrets(sec_src, required=REQUIRED_BITGET)
            resolved_client = BitgetLiveClient(sec)
            notifier = TelegramNotifier(sec, async_mode=True) if cfg.runtime.notify_telegram else None
        else:
            try:
                sec = load_secrets(sec_src, required=())
            except CredentialsError:
                sec = {}
            resolved_client = BitgetLiveClient(sec)
            notifier = TelegramNotifier(sec, async_mode=True) if (sec and cfg.runtime.notify_telegram) else None
    return ZCRunner(cfg, mode=mode, client=resolved_client, notifier=notifier, runtime_dir=runtime_dir)


def build_zc_status_snapshot(
    config_path: str | Path = DEFAULT_ZC_CONFIG,
    *,
    mode: str = "live",
    profile: str | None = None,
    runtime_dir: Path | None = None,
) -> dict[str, Any]:
    """Read and classify the zero-clock runner heartbeat into a structured snapshot."""
    cfg = load_zc_config(config_path, profile=profile)
    rdir = _resolve_runtime_dir(cfg, mode, runtime_dir)
    hb = read_heartbeat(rdir / "heartbeat.json")
    age = beat_age_seconds(hb)
    health = classify(
        age,
        str(hb.get("status") or "") if hb else None,
        ok_s=float(cfg.runtime.supervisor_ok_seconds),
        stale_s=float(cfg.runtime.supervisor_stale_seconds),
    )
    return {
        "health": health,
        "age_s": round(age, 1) if age is not None else None,
        "runtime_dir": str(rdir),
        "heartbeat": hb,
    }


def format_zc_status_text(snap: Mapping[str, Any]) -> str:
    """Render a concise human-readable dashboard for ``mo zc-status``."""
    hb = snap.get("heartbeat") or {}
    if not hb:
        return f"[Market Operator v8.0 Clean-Map PURE5] health={snap['health']} (no heartbeat at {snap['runtime_dir']})"
    cash = float(hb.get("cash") or 0.0)
    eq = float(hb.get("equity") or 0.0)
    uc = hb.get("universe_counts") or {}
    lines = [
        f"=== Market Operator v8.0 Clean-Map PURE5 ({hb.get('mode')}/{hb.get('profile')}) ===",
        (
            f"Health   : {str(snap['health']).upper()} | status={hb.get('status')} "
            f"| age={snap['age_s']}s | pid={hb.get('pid')} | step={hb.get('step_count')}"
        ),
        f"Updated  : {hb.get('saved_at_utc')}",
        (
            f"Capital  : Cash={cash:.2f}U | Equity={eq:.2f}U | uPnL={eq - cash:+.2f}U "
            f"| Peak={float(hb.get('peak_cash') or 0.0):.2f}U | Gear={float(hb.get('active_risk_mult') or 1.0):.2f}x"
        ),
        (
            f"Daily    : {hb.get('daily_utc_day') or '-'} | PnL={float(hb.get('daily_pnl_pct') or 0.0):+.2f}% "
            f"| Halted={'YES' if hb.get('daily_halted') else 'NO'}"
        ),
        (
            f"Universe : crypto={int(uc.get('crypto') or 0)} | rwa={int(uc.get('rwa') or 0)} "
            f"| kline_rejected={int(uc.get('kline_rejected') or 0)}"
        ),
        "",
        "Streams:",
    ]
    for sname, sdoc in (hb.get("streams") or {}).items():
        tag = "ON " if sdoc.get("enabled") else "OFF"
        lines.append(
            f"  - [{tag}] {sname:15s} ({sdoc.get('timeframe')!s:3s}) "
            f"| risk={float(sdoc.get('risk_frac') or 0.0) * 100:4.2f}% "
            f"| s1={float(sdoc.get('stage1_frac') if sdoc.get('stage1_frac') is not None else 0.5) * 100:3.0f}% "
            f"| pos={int(sdoc.get('positions') or 0)}/{int(sdoc.get('max_positions') or 0)} "
            f"| opens={int(sdoc.get('opens') or 0)} partials={int(sdoc.get('partials') or 0)} "
            f"trails={int(sdoc.get('trails') or 0)} closes={int(sdoc.get('closes') or 0)}"
        )

    pos_list = hb.get("positions_detail") or []
    lines.append("")
    lines.append(f"Open Positions ({len(pos_list)}):")
    if not pos_list:
        lines.append("  (none)")
        return "\n".join(lines)
    for p in pos_list:
        d = int(p.get("direction") or 1)
        ent = float(p.get("entry") or 0.0)
        mrk = float(p.get("mark") or ent)
        qty = float(p.get("qty") or 0.0)
        pnl_u = d * (mrk - ent) * qty
        tp_val = p.get("tp")
        tp_s = f"{float(tp_val):.5g}" if tp_val is not None else "-"
        lines.append(
            f"  - [{p.get('stream')!s:12s}] {p.get('symbol')!s:10s} ({p.get('asset_class')!s:6s}) "
            f"{'LONG ' if d > 0 else 'SHORT'} qty={qty:<7g} ent={ent:<9.5g} mrk={mrk:<9.5g} "
            f"uPnL={pnl_u:+6.2f}U SL={float(p.get('stop') or 0.0):<9.5g} TP={tp_s}"
        )
    return "\n".join(lines)


__all__ = [
    "ZCPosition",
    "ZCRunner",
    "build_zc_runner",
    "build_zc_status_snapshot",
    "format_zc_status_text",
]
