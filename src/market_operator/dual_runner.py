"""Minimal Production Paper / Live Orthogonal Dual-Core Runner (`dual_runner.py`).

Clean, auditable, fail-closed two-sub-ledger runtime (`kinetic` + `elastic`) built purely on
neutral infrastructure (`bitget_live`, `capacity`, `sessions`, `heartbeat`, `paths`,
`secrets_loader`, `tg`) and `dual_signals` (100% live/backtest parity).

Zero imports from legacy strategy modules (`structure`, `level`, `events`, `hypothesis`,
`routing`, `position`, `trigger`, `scenario`, `campaign`, `replay`, `engine`).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from . import capacity, paths, sessions
from .bitget_live import BitgetError, BitgetLiveClient
from .broker import ContractSpec
from .charts import render_bw_kline_png
from .dual_config import DEFAULT_DUAL_CONFIG, DualCoreConfig, SubLedgerConfig, load_dual_config
from .dual_signals import (
    CoreSignal,
    compute_conviction_multiplier,
    evaluate_elastic_signal,
    prepare_ohlc_series,
    scan_cascade_signals,
    scan_cohesive_leader_lag_signals,
    scan_kinetic_signals,
)
from .exceptions import ConfigurationError, CredentialsError
from .heartbeat import HeartbeatGuard, SCHEMA as HB_SCHEMA, SingletonLock, iso_utc, now_ms, write_atomic
from .secrets_loader import REQUIRED_BITGET, load_secrets
from .tg import TelegramNotifier
from .timeframes import tf_to_ms

_LOG = logging.getLogger(__name__)


def _floor_step(value: float, step: float, places: int) -> float:
    if step <= 0.0:
        return round(float(value), max(0, int(places)))
    d_val = Decimal(str(value))
    d_step = Decimal(str(step))
    units = int((d_val / d_step).to_integral_value(rounding="ROUND_FLOOR"))
    return round(float(Decimal(units) * d_step), max(0, int(places)))


def _round_px(price: float, places: int) -> float:
    return round(float(price), max(0, int(places)))


def is_continuous_session_rwa(symbol: str) -> bool:
    """True when an RWA symbol trades on a 23h/24h continuous market (CME metals/energy/index/FX or 24x7 gold).

    Derived purely from `config/sessions.json` calendar shape (`always_open` / `daily_session`),
    with ZERO hardcoded ticker symbols.
    """
    scfg = sessions.load_config()
    sov = sessions.load_overrides()
    cal_name, _src = sessions.resolve_calendar(symbol, scfg, sov)
    cal = (scfg.get("calendars") or {}).get(cal_name) or {}
    return bool(cal.get("always_open")) or (cal.get("daily_session") is not None)


def _resample_closed_bars(
    bars: list[tuple[int, float, float, float, float, float]],
    target_ms: int,
    min_bars_per_bucket: int = 2,
) -> list[tuple[int, float, float, float, float, float]]:
    """Causally aggregate finer closed OHLCV bars onto UTC-aligned coarser buckets."""
    buckets: dict[int, list[tuple[int, float, float, float, float, float]]] = {}
    for b in bars:
        bk = (int(b[0]) // target_ms) * target_ms
        buckets.setdefault(bk, []).append(b)
    out: list[tuple[int, float, float, float, float, float]] = []
    for bk in sorted(buckets.keys()):
        grp = buckets[bk]
        if len(grp) < min_bars_per_bucket:
            continue
        out.append((
            bk,
            float(grp[0][1]),
            max(float(x[2]) for x in grp),
            min(float(x[3]) for x in grp),
            float(grp[-1][4]),
            sum(float(x[5]) for x in grp),
        ))
    return out


@dataclass
class DualPosition:
    """Single active position owned exclusively by one independent sub-ledger."""

    sub_ledger: str
    symbol: str
    direction: int
    qty: float
    entry_price: float
    stop_price: float
    init_risk: float
    risk_usdt: float
    opened_ts_ms: int
    decision_ts_ms: int
    best_price: float
    tp_price: float | None = None
    tp1_price: float | None = None
    tp1_qty: float = 0.0
    tp1_hit: bool = False
    bars_held: int = 0
    stop_order_id: str | None = None
    tp_order_id: str | None = None
    tp1_order_id: str | None = None
    trade_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DualPosition:
        return cls(
            sub_ledger=str(raw["sub_ledger"]),
            symbol=str(raw["symbol"]),
            direction=int(raw["direction"]),
            qty=float(raw["qty"]),
            entry_price=float(raw["entry_price"]),
            stop_price=float(raw["stop_price"]),
            init_risk=float(raw["init_risk"]),
            risk_usdt=float(raw["risk_usdt"]),
            opened_ts_ms=int(raw["opened_ts_ms"]),
            decision_ts_ms=int(raw["decision_ts_ms"]),
            best_price=float(raw["best_price"]),
            tp_price=float(raw["tp_price"]) if raw.get("tp_price") is not None else None,
            tp1_price=float(raw["tp1_price"]) if raw.get("tp1_price") is not None else None,
            tp1_qty=float(raw.get("tp1_qty", 0.0)),
            tp1_hit=bool(raw.get("tp1_hit", False)),
            bars_held=int(raw.get("bars_held", 0)),
            stop_order_id=str(raw["stop_order_id"]) if raw.get("stop_order_id") else None,
            tp_order_id=str(raw["tp_order_id"]) if raw.get("tp_order_id") else None,
            tp1_order_id=str(raw["tp1_order_id"]) if raw.get("tp1_order_id") else None,
            trade_id=str(raw.get("trade_id") or uuid.uuid4().hex[:12]),
        )


@dataclass
class SubLedgerRuntime:
    """Self-contained runtime book for ONE independent sub-ledger (`kinetic` or `elastic`)."""

    name: str
    cash: float
    peak_cash: float = 0.0
    positions: dict[str, DualPosition] = field(default_factory=dict)
    last_processed_ts: dict[str, int] = field(default_factory=dict)
    opens: int = 0
    closes: int = 0
    realized_pnl: float = 0.0

    def __post_init__(self) -> None:
        if self.peak_cash <= 0.0:
            self.peak_cash = float(self.cash)
        else:
            self.peak_cash = max(float(self.peak_cash), float(self.cash))

    def effective_risk_frac(self, sl_cfg: SubLedgerConfig) -> float:
        """Resolve active single-trade risk fraction from HWM cash tiers (100% Broker parity)."""
        self.peak_cash = max(float(self.peak_cash), float(self.cash))
        return capacity.resolve_dynamic_risk_tier(
            self.peak_cash,
            sl_cfg.dynamic_risk_tiers,
            sl_cfg.risk_frac,
        )

    def equity_mtm(self, marks: Mapping[str, float]) -> float:
        upnl = sum(
            p.direction * (float(marks.get(sym, p.entry_price)) - p.entry_price) * p.qty
            for sym, p in self.positions.items()
        )
        return float(self.cash) + upnl

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "cash": self.cash,
            "peak_cash": self.peak_cash,
            "positions": {s: p.to_dict() for s, p in self.positions.items()},
            "last_processed_ts": dict(self.last_processed_ts),
            "opens": self.opens,
            "closes": self.closes,
            "realized_pnl": self.realized_pnl,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SubLedgerRuntime:
        cash = float(raw["cash"])
        return cls(
            name=str(raw["name"]),
            cash=cash,
            peak_cash=float(raw.get("peak_cash", cash)),
            positions={s: DualPosition.from_dict(p) for s, p in (raw.get("positions") or {}).items()},
            last_processed_ts={str(k): int(v) for k, v in (raw.get("last_processed_ts") or {}).items()},
            opens=int(raw.get("opens", 0)),
            closes=int(raw.get("closes", 0)),
            realized_pnl=float(raw.get("realized_pnl", 0.0)),
        )


class DualCoreRunner:
    """Production Paper / Live execution loop for the Orthogonal Dual-Core (`kinetic` + `elastic`)."""

    def __init__(
        self,
        cfg: DualCoreConfig,
        *,
        mode: str,
        client: BitgetLiveClient | None = None,
        clients_by_ledger: Mapping[str, BitgetLiveClient] | None = None,
        notifier: Any = None,
        secrets: Mapping[str, str] | None = None,
        runtime_dir: Path | None = None,
        clock_ms: Callable[[], int] | None = None,
        session_block_fn: Callable[..., str | None] | None = None,
    ) -> None:
        if mode not in ("paper", "live"):
            raise ConfigurationError(f"DualCoreRunner mode must be 'paper' or 'live', got {mode!r}")
        self.cfg = cfg
        self.mode = mode
        self._clock = clock_ms or now_ms
        self._block_fn = session_block_fn or sessions.block_reason
        self.hedge_mode = (cfg.execution.position_mode == "hedge_mode")

        base_dir = Path(runtime_dir) if runtime_dir is not None else paths.resolve(
            cfg.runtime.paper_dir if mode == "paper" else cfg.runtime.live_dir
        )
        self.runtime_dir = base_dir
        self.state_path = base_dir / "state.json"
        self.heartbeat_path = base_dir / "heartbeat.json"
        self.lock_path = base_dir / "runner.lock"
        self.journal_path = base_dir / "journal.jsonl"

        sec: dict[str, str] = {}
        if secrets is not None:
            sec = dict(secrets)
        else:
            sec_path = paths.resolve(cfg.runtime.credentials_source)
            req = REQUIRED_BITGET if mode == "live" else ()
            try:
                sec = dict(load_secrets(sec_path if sec_path.exists() else None, required=req))
            except CredentialsError as exc:
                if mode == "live":
                    raise ConfigurationError(f"Live mode requires valid Bitget credentials: {exc}") from exc
                sec = {}

        default_client = client or BitgetLiveClient(sec)
        self.is_unified = (cfg.architecture == "unified" and bool(cfg.sleeves))
        active_cfgs = cfg.active_sleeves()
        self.sleeve_order: list[str] = [sl.name for sl in active_cfgs]
        self.clients: dict[str, BitgetLiveClient] = {
            sl.name: (clients_by_ledger or {}).get(sl.name, default_client)
            for sl in active_cfgs
        }
        self.dedicated_accounts = (not self.is_unified) and (len({id(c) for c in self.clients.values()}) > 1)
        self.market_client = default_client

        if notifier is not None:
            self.tg = notifier
        elif cfg.runtime.notify_telegram and sec.get("TELEGRAM_BOT_TOKEN") and sec.get("TELEGRAM_CHAT_ID"):
            self.tg = TelegramNotifier(sec, async_mode=True)
        else:
            self.tg = None

        eq0 = float(cfg.runtime.paper_equity0)
        self.unified_cash: float = eq0
        self.unified_peak_cash: float = eq0
        self.sub_cfgs: dict[str, SubLedgerConfig] = {sl.name: sl for sl in active_cfgs}
        if self.is_unified:
            self.sub_ledgers: dict[str, SubLedgerRuntime] = {
                sl.name: SubLedgerRuntime(sl.name, cash=eq0, peak_cash=eq0)
                for sl in active_cfgs
            }
        else:
            self.sub_ledgers = {
                "kinetic": SubLedgerRuntime("kinetic", cash=eq0 * cfg.kinetic.weight),
                "elastic": SubLedgerRuntime("elastic", cash=eq0 * cfg.elastic.weight),
            }

        self.started_ms = int(self._clock())
        self.loop_ts_ms = self.started_ms
        self._step_started_ms = 0
        self.step_count = 0
        self.status = "starting"
        self.contracts: dict[str, ContractSpec] = {}
        self.universe_syms: list[str] = []
        self.marks: dict[str, float] = {}
        self._live_marks: dict[str, float] = {}
        self.taker_fee_by_sym: dict[str, float] = {}
        self.maker_fee_by_sym: dict[str, float] = {}
        self.spread_by_sym: dict[str, float] = {}
        self.basis_by_sym: dict[str, float] = {}
        self._last_ticker_ms: int = 0
        self._last_bars: dict[tuple[str, str], tuple[list[tuple[int, float, float, float, float, float]], str]] = {}
        self._candle_cache: dict[tuple[str, str], list[tuple[int, float, float, float, float, float]]] = {}
        self._candle_warm: set[tuple[str, str]] = set()
        self._last_candle_fetch_ms: dict[tuple[str, str], int] = {}
        self._last_universe_ms = 0
        self._last_reconcile_ms = 0
        self.daily_utc_day: str = ""
        self.daily_start_equity: float = 0.0
        self.daily_halted: bool = False
        self.daily_signals: int = 0
        self.daily_opens: int = 0
        self.daily_closes: int = 0

        self._load_state()

    def _sync_unified_cash(self, new_cash: float, *, reset_peak: bool = False) -> None:
        """Keep unified collateral balance and monotonic HWM peak mirrored across sleeves."""
        self.unified_cash = float(new_cash)
        if reset_peak:
            self.unified_peak_cash = self.unified_cash
        else:
            self.unified_peak_cash = max(self.unified_peak_cash, self.unified_cash)
        for sl in self.sub_ledgers.values():
            sl.cash = self.unified_cash
            sl.peak_cash = self.unified_peak_cash

    def _sync_unified_cash_from_exchange(self, *, reset_peak: bool = False) -> None:
        """Sync unified realized cash from live Bitget equity minus live exchange unrealized PnL."""
        bal = self.market_client.balance()
        exch_eq = float(bal["equity"])
        exch_upnl = 0.0
        try:
            live_pos = self.market_client.positions() or []
            exch_upnl = sum(float(p.get("unrealized_pl") or 0.0) for p in live_pos)
            for p in live_pos:
                sym_p = str(p.get("symbol") or "")
                mp = float(p.get("mark_price") or 0.0)
                if sym_p and mp > 0.0:
                    self._live_marks[sym_p] = mp
                    self.marks[sym_p] = mp
        except BitgetError:
            exch_upnl = self._total_upnl()
        true_cash = max(0.0, exch_eq - exch_upnl)
        self._sync_unified_cash(true_cash, reset_peak=reset_peak)

    def _unified_tier_mult(self) -> float:
        tiers = self.cfg.unified_tiers_scale
        if not tiers:
            return 1.0
        self.unified_peak_cash = max(self.unified_peak_cash, self.unified_cash)
        mult = float(tiers[-1][1])
        for cap_eq, m_v in tiers:
            if self.unified_peak_cash < float(cap_eq):
                mult = float(m_v)
                break
        return mult

    def effective_sleeve_risk_frac(self, sl: SubLedgerRuntime, sl_cfg: SubLedgerConfig) -> float:
        if self.is_unified:
            return float(sl_cfg.risk_frac) * self._unified_tier_mult()
        return sl.effective_risk_frac(sl_cfg)

    def _sleeve_tp_and_hold(self, sl_cfg: SubLedgerConfig) -> tuple[float, int]:
        sk = sl_cfg.kind or sl_cfg.name
        strat = self.cfg.strategy
        if sk == "kinetic":
            return (
                float(sl_cfg.tp_r if sl_cfg.tp_r is not None else strat.kinetic_rr),
                int(sl_cfg.max_hold if sl_cfg.max_hold is not None else strat.kinetic_max_hold),
            )
        if sk == "leader_lag":
            return (
                float(sl_cfg.tp_r if sl_cfg.tp_r is not None else strat.ll_tp_r),
                int(sl_cfg.max_hold if sl_cfg.max_hold is not None else strat.ll_max_hold),
            )
        if sk == "cascade":
            return (
                float(sl_cfg.tp_r if sl_cfg.tp_r is not None else strat.cascade_tp_r),
                int(sl_cfg.max_hold if sl_cfg.max_hold is not None else strat.cascade_max_hold),
            )
        return (
            float(sl_cfg.tp_r if sl_cfg.tp_r is not None else strat.elastic_tp_r),
            int(sl_cfg.max_hold if sl_cfg.max_hold is not None else strat.elastic_max_hold),
        )

    def _total_upnl(self) -> float:
        return sum(
            p.direction * (float(self.marks.get(sym, p.entry_price)) - p.entry_price) * p.qty
            for sl in self.sub_ledgers.values()
            for sym, p in sl.positions.items()
        )

    def total_equity_mtm(self) -> float:
        if self.is_unified:
            return float(self.unified_cash) + self._total_upnl()
        return sum(sl.equity_mtm(self.marks) for sl in self.sub_ledgers.values())

    def total_cash(self) -> float:
        if self.is_unified:
            return float(self.unified_cash)
        return sum(float(sl.cash) for sl in self.sub_ledgers.values())

    def active_position_count(self) -> int:
        return sum(len(sl.positions) for sl in self.sub_ledgers.values())

    def _notify(
        self,
        kind: str,
        text: str,
        *,
        png_factory: Callable[[], bytes | None] | None = None,
    ) -> None:
        if self.tg is None:
            return
        with suppress(Exception):
            if png_factory is not None:
                self.tg.send(kind, text, png_factory=png_factory)
            else:
                self.tg.send(kind, text)

    def _make_chart_factory(
        self,
        sl_name: str,
        sym: str,
        *,
        title_tag: str,
        entry: float,
        stop: float | None,
        tp: float | None,
        direction: int,
    ) -> Callable[[], bytes | None] | None:
        if self.tg is None or not self.cfg.runtime.chart_on_fill:
            return None
        cached = self._last_bars.get((sl_name, sym))
        if not cached or not cached[0]:
            return None
        bars_snap = list(cached[0][-96:])
        tf_label = cached[1]

        def _render() -> bytes | None:
            return render_bw_kline_png(
                bars_snap,
                symbol=sym,
                tf_label=tf_label,
                title_tag=title_tag,
                entry_price=entry,
                stop_price=stop,
                target_price=tp,
                direction=direction,
                max_bars=96,
            )

        return _render

    def _update_daily_guard(self, ts_ms: int) -> None:
        """Track UTC-day equity anchor, emit daily Telegram summary on rollover, and trip daily loss halt."""
        day_str = datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
        eq_now = max(0.0, self.total_equity_mtm())
        if not self.daily_utc_day:
            self.daily_utc_day = day_str
            self.daily_start_equity = max(eq_now, self.total_cash())
            self.daily_halted = False
            return
        if day_str != self.daily_utc_day:
            prev_day = self.daily_utc_day
            day_pnl = eq_now - self.daily_start_equity
            pk = self.unified_peak_cash if self.is_unified else sum(s.peak_cash for s in self.sub_ledgers.values())
            dd_frac = max(0.0, (pk - eq_now) / pk) if pk > 0.0 else 0.0
            self._log_event("DAILY_ROLLUP", {
                "date": prev_day, "equity": round(eq_now, 4), "day_pnl": round(day_pnl, 4),
                "signals": self.daily_signals, "opens": self.daily_opens, "closes": self.daily_closes,
                "positions": self.active_position_count(), "drawdown_frac": round(dd_frac, 4),
            })
            if self.tg is not None:
                with suppress(Exception):
                    self.tg.send_daily(
                        date=prev_day, equity=eq_now, day_pnl=day_pnl,
                        n_signals=self.daily_signals, n_fills=self.daily_opens + self.daily_closes,
                        n_positions=self.active_position_count(), drawdown_frac=dd_frac,
                    )
            self.daily_utc_day = day_str
            self.daily_start_equity = max(eq_now, self.total_cash())
            self.daily_halted = False
            self.daily_signals = 0
            self.daily_opens = 0
            self.daily_closes = 0
            return

        max_loss = float(self.cfg.runtime.max_daily_loss_frac)
        if max_loss > 0.0 and self.daily_start_equity > 0.0 and not self.daily_halted:
            loss_frac = (self.daily_start_equity - eq_now) / self.daily_start_equity
            if loss_frac >= max_loss:
                self.daily_halted = True
                self._log_event("DAILY_LOSS_HALT", {
                    "date": day_str, "start_equity": round(self.daily_start_equity, 4),
                    "equity": round(eq_now, 4), "loss_frac": round(loss_frac, 4), "limit": max_loss,
                })
                self._notify(
                    "alert",
                    f"🛑 触发单日亏损熔断 ({day_str} UTC)\n"
                    f"日初权益 {self.daily_start_equity:.2f}U → 当前 {eq_now:.2f}U (-{loss_frac*100:.1f}% >= {max_loss*100:.1f}%)\n"
                    f"今日暂停新开仓（在仓原生止损/止盈继续运行），次日 UTC 00:00 自动解除",
                )

    def _log_event(self, kind: str, payload: Mapping[str, Any]) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        row = {"ts_ms": int(self._clock()), "utc": iso_utc(int(self._clock())), "kind": kind, **payload}
        with self.journal_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _journal(self, kind: str, rec: Mapping[str, Any]) -> None:
        """HeartbeatGuard journal hook."""
        self._log_event(kind, rec)

    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        sls = raw.get("sub_ledgers") or {}
        if self.is_unified and "unified_cash" in raw:
            self.unified_cash = float(raw["unified_cash"])
            self.unified_peak_cash = max(self.unified_cash, float(raw.get("unified_peak_cash", self.unified_cash)))
        for name in self.sleeve_order:
            if name in sls:
                self.sub_ledgers[name] = SubLedgerRuntime.from_dict(sls[name])
            if self.is_unified:
                self.sub_ledgers[name].cash = self.unified_cash
                self.sub_ledgers[name].peak_cash = self.unified_peak_cash
        self.step_count = int(raw.get("step_count", 0))
        daily = raw.get("daily") or {}
        if isinstance(daily, Mapping) and daily.get("utc_day"):
            self.daily_utc_day = str(daily["utc_day"])
            self.daily_start_equity = float(daily.get("start_equity") or 0.0)
            self.daily_halted = bool(daily.get("halted", False))
            self.daily_signals = int(daily.get("signals", 0))
            self.daily_opens = int(daily.get("opens", 0))
            self.daily_closes = int(daily.get("closes", 0))

    def save_state(self) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        doc: dict[str, Any] = {
            "schema": 4 if self.is_unified else 2,
            "version": "market-operator-v4.0-penta-core" if self.is_unified else "market-operator-dual-core-v2.1",
            "architecture": self.cfg.architecture,
            "mode": self.mode,
            "profile": self.cfg.profile,
            "saved_at_utc": iso_utc(int(self._clock())),
            "step_count": self.step_count,
            "sub_ledgers": {k: v.to_dict() for k, v in self.sub_ledgers.items()},
            "daily": {
                "utc_day": self.daily_utc_day,
                "start_equity": self.daily_start_equity,
                "halted": self.daily_halted,
                "signals": self.daily_signals,
                "opens": self.daily_opens,
                "closes": self.daily_closes,
            },
        }
        if self.is_unified:
            doc["unified_cash"] = self.unified_cash
            doc["unified_peak_cash"] = self.unified_peak_cash
        write_atomic(self.state_path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")

    def heartbeat_doc(
        self,
        ts_ms: int | None = None,
        *,
        status: str | None = None,
        guard: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = int(self._clock() if ts_ms is None else ts_ms)
        pos_detail = []
        for sl_name in self.sleeve_order:
            sl = self.sub_ledgers[sl_name]
            for p in sl.positions.values():
                pos_detail.append({
                    "sub_ledger": sl.name,
                    "symbol": p.symbol,
                    "direction": p.direction,
                    "qty": p.qty,
                    "entry": p.entry_price,
                    "stop": p.stop_price,
                    "tp1": p.tp1_price,
                    "tp1_hit": p.tp1_hit,
                    "tp": p.tp_price,
                    "mark": self.marks.get(p.symbol, p.entry_price),
                    "bars_held": p.bars_held,
                    "stop_order_id": p.stop_order_id,
                })
        sl_hb: dict[str, Any] = {}
        for sl_name in self.sleeve_order:
            sl = self.sub_ledgers[sl_name]
            sl_cfg = self.sub_cfgs[sl_name]
            sl_hb[sl_name] = {
                "equity": round(sl.equity_mtm(self.marks), 4),
                "cash": round(sl.cash, 4),
                "peak_cash": round(sl.peak_cash, 4),
                "active_risk_frac": round(self.effective_sleeve_risk_frac(sl, sl_cfg), 4),
                "positions": len(sl.positions),
                "opens": sl.opens,
                "closes": sl.closes,
            }
        eq_now = self.total_equity_mtm()
        day_pnl_pct = (
            ((eq_now - self.daily_start_equity) / self.daily_start_equity * 100.0)
            if self.daily_start_equity > 0.0
            else 0.0
        )
        hb: dict[str, Any] = {
            "schema": HB_SCHEMA,
            "pid": os.getpid(),
            "ts_ms": now,
            "started_ms": self.started_ms,
            "loop_ts_ms": self.loop_ts_ms,
            "step_started_ms": self._step_started_ms,
            "step_count": self.step_count,
            "saved_at_utc": iso_utc(now),
            "architecture": self.cfg.architecture,
            "mode": self.mode,
            "profile": self.cfg.profile,
            "status": status or self.status,
            "equity": round(eq_now, 4),
            "cash": round(self.total_cash(), 4),
            "peak_cash": round(self.unified_peak_cash if self.is_unified else sum(s.peak_cash for s in self.sub_ledgers.values()), 4),
            "daily_utc_day": self.daily_utc_day,
            "daily_start_equity": round(self.daily_start_equity, 4),
            "daily_pnl_pct": round(day_pnl_pct, 2),
            "daily_halted": self.daily_halted,
            "sub_ledgers": sl_hb,
            "positions": len(pos_detail),
            "positions_detail": pos_detail,
        }
        if guard is not None:
            hb["guard"] = dict(guard)
        return hb

    def write_heartbeat(self) -> dict[str, Any]:
        hb = self.heartbeat_doc()
        write_atomic(self.heartbeat_path, json.dumps(hb, ensure_ascii=False, indent=2) + "\n")
        return hb

    def _ingest_tickers(self, raw_tickers: Any) -> None:
        """Update per-symbol live spread, real-time mark price, and mark-vs-index basis from Bitget."""
        got_any = False
        for row in raw_tickers or ():
            sym = str(row.get("symbol") or "")
            if not sym:
                continue
            got_any = True
            with suppress(TypeError, ValueError):
                bid = float(row.get("bidPr") or 0.0)
                ask = float(row.get("askPr") or 0.0)
                if bid > 0.0 and ask >= bid:
                    mid = 0.5 * (bid + ask)
                    self.spread_by_sym[sym] = (ask - bid) / mid
            mp = 0.0
            with suppress(TypeError, ValueError):
                mp = float(row.get("markPrice") or row.get("lastPr") or 0.0)
                if mp > 0.0:
                    self._live_marks[sym] = mp
                    self.marks[sym] = mp
            with suppress(TypeError, ValueError):
                idx_p = float(row.get("indexPrice") or 0.0)
                if mp > 0.0 and idx_p > 0.0:
                    self.basis_by_sym[sym] = abs(mp - idx_p) / idx_p
        if got_any:
            self._last_ticker_ms = int(self._clock())

    def symbol_cost_profile(self, sym: str) -> tuple[float, float, float]:
        """Return `(taker_fee, per_side_slip, round_trip_cost)` using live contract fee + live spread when available."""
        taker_f = float(self.taker_fee_by_sym.get(sym, self.cfg.execution.taker_fee))
        if sym in self.spread_by_sym:
            spread = max(0.0, float(self.spread_by_sym[sym]))
            return taker_f, 0.5 * spread, 2.0 * taker_f + spread
        slip = float(self.cfg.execution.slippage_per_side)
        return taker_f, slip, 2.0 * (taker_f + slip)

    def refresh_universe(self, now: int) -> None:
        raw_contracts = self.market_client.contracts()
        raw_tickers = self.market_client.tickers()
        specs_all = {
            str(c["symbol"]): ContractSpec.from_entry(c)
            for c in raw_contracts
            if c.get("symbol")
        }
        for c in raw_contracts:
            sym_c = str(c.get("symbol") or "")
            if not sym_c:
                continue
            with suppress(TypeError, ValueError):
                if c.get("takerFeeRate") not in (None, ""):
                    self.taker_fee_by_sym[sym_c] = float(c["takerFeeRate"])
                if c.get("makerFeeRate") not in (None, ""):
                    self.maker_fee_by_sym[sym_c] = float(c["makerFeeRate"])
        self._ingest_tickers(raw_tickers)
        uni_cfg = self.cfg.universe
        selected = self.market_client.universe(
            thresholds={
                "crypto": {"min_usdt_volume_24h": uni_cfg.crypto_min_usdt_volume_24h},
                "rwa": {"min_usdt_volume_24h": uni_cfg.rwa_min_usdt_volume_24h},
                "rwa_no_volume_filter": uni_cfg.rwa_no_volume_filter,
            },
            tickers=raw_tickers,
            contracts=raw_contracts,
        )
        ticker_by_sym = {str(t["symbol"]): t for t in raw_tickers if t.get("symbol")}
        max_cry_sp = float(self.cfg.execution.max_spread_bps_crypto)
        crypto_syms = [
            s for s in selected
            if s in specs_all and not specs_all[s].is_rwa
            and (s not in self.spread_by_sym or self.spread_by_sym[s] * 10_000.0 <= max_cry_sp)
        ]
        rwa_syms = [s for s in selected if s in specs_all and specs_all[s].is_rwa]
        crypto_syms.sort(key=lambda s: BitgetLiveClient._usdt_volume(ticker_by_sym.get(s, {})), reverse=True)
        rwa_syms.sort(key=lambda s: BitgetLiveClient._usdt_volume(ticker_by_sym.get(s, {})), reverse=True)
        final_syms = sorted(set(crypto_syms[: uni_cfg.max_crypto_symbols] + rwa_syms[: uni_cfg.max_rwa_symbols]))
        for sl in self.sub_ledgers.values():
            for s in sl.positions:
                if s in specs_all and s not in final_syms:
                    final_syms.append(s)
        self.contracts = {s: specs_all[s] for s in final_syms if s in specs_all}
        self.universe_syms = sorted(self.contracts.keys())
        self._last_universe_ms = now

    def _order_sides(self, direction: int, *, is_open: bool) -> tuple[str, str | None, str]:
        hold_side = "long" if direction > 0 else "short"
        if self.hedge_mode:
            side = "buy" if direction > 0 else "sell"
            trade_side = "open" if is_open else "close"
            return side, trade_side, hold_side
        if is_open:
            side = "buy" if direction > 0 else "sell"
        else:
            side = "sell" if direction > 0 else "buy"
        return side, None, hold_side

    def _handle_tp1_partial(self, sl: SubLedgerRuntime, pos: DualPosition, tp1_px: float) -> None:
        """Realize partial TP1 harvest and apply Half-BE protective stop tightening."""
        spec = self.contracts[pos.symbol]
        q1 = min(pos.qty, pos.tp1_qty)
        if q1 <= 0.0:
            pos.tp1_hit = True
            return

        gross_pnl = pos.direction * (tp1_px - pos.entry_price) * q1
        maker_f = float(self.maker_fee_by_sym.get(pos.symbol, self.cfg.execution.maker_fee))
        fee = q1 * tp1_px * maker_f
        net_pnl = gross_pnl - fee
        if self.is_unified:
            self._sync_unified_cash(self.unified_cash + net_pnl)
        else:
            sl.cash += net_pnl
            sl.peak_cash = max(float(sl.peak_cash), float(sl.cash))
        sl.realized_pnl += net_pnl
        pos.qty = round(max(0.0, pos.qty - q1), spec.size_place)
        pos.tp1_hit = True

        shift_r = self.cfg.strategy.kinetic_stop_shift_r
        if shift_r is not None and pos.qty >= spec.size_min:
            cand_stop = _round_px(pos.entry_price + pos.direction * float(shift_r) * pos.init_risk, spec.price_place)
            if (pos.direction > 0 and pos.stop_price < cand_stop) or (pos.direction < 0 and pos.stop_price > cand_stop):
                if self.mode == "live" and pos.stop_order_id:
                    with suppress(BitgetError):
                        self.clients[sl.name].modify_stop_loss(
                            pos.symbol, order_id=pos.stop_order_id, trigger_price=cand_stop
                        )
                pos.stop_price = cand_stop

        self._log_event("REDUCE", {
            "sub_ledger": sl.name, "symbol": pos.symbol, "direction": pos.direction,
            "qty": q1, "rem_qty": pos.qty, "price": tp1_px, "new_stop": pos.stop_price,
            "net_pnl": round(net_pnl, 4), "reason": "KINETIC_TP1_PARTIAL",
        })
        if pos.qty < spec.size_min:
            sl.closes += 1
            sl.positions.pop(pos.symbol, None)

    def reconcile_live_positions(self) -> list[str]:
        """Sync local sleeve state against Bitget live exchange positions (handles native SL/TP fills)."""
        if self.mode != "live":
            return []
        actions: list[str] = []
        live_open_by_client: dict[int, set[tuple[str, str]]] = {}
        any_closed = False
        for sl_name in self.sleeve_order:
            sl = self.sub_ledgers[sl_name]
            if not sl.positions:
                continue
            cli = self.clients[sl_name]
            cid = id(cli)
            if cid not in live_open_by_client:
                try:
                    raw_pos = cli.positions() or []
                except BitgetError as exc:
                    _LOG.warning("Live reconcile positions() failed for %s: %s", sl_name, exc)
                    continue
                open_set: set[tuple[str, str]] = set()
                for row in raw_pos:
                    sym_r = str(row.get("symbol") or "")
                    tot = float(row.get("qty") or row.get("total") or row.get("available") or 0.0)
                    hside = str(row.get("holdSide") or "").lower()
                    if not hside and row.get("direction") is not None:
                        with suppress(TypeError, ValueError):
                            d_val = int(row["direction"])
                            if d_val > 0:
                                hside = "long"
                            elif d_val < 0:
                                hside = "short"
                    if sym_r and tot > 0.0 and hside in ("long", "short"):
                        open_set.add((sym_r, hside))
                live_open_by_client[cid] = open_set

            open_set = live_open_by_client[cid]
            closed_syms = [
                sym for sym, p in sl.positions.items()
                if (sym, "long" if p.direction > 0 else "short") not in open_set
            ]
            if not closed_syms:
                continue
            any_closed = True

            for sym in closed_syms:
                pos = sl.positions.pop(sym)
                for oid in (pos.stop_order_id, pos.tp_order_id, pos.tp1_order_id):
                    if oid:
                        with suppress(BitgetError):
                            cli.cancel_tpsl_order(sym, oid)
                sl.closes += 1
                self._log_event("RECONCILE_CLOSED", {
                    "sub_ledger": sl_name, "symbol": sym, "direction": pos.direction,
                    "entry": pos.entry_price, "stop": pos.stop_price, "tp": pos.tp_price,
                    "reason": "EXCHANGE_NATIVE_SL_OR_TP",
                })
                actions.append(f"EXCH_CLOSED:{sl_name}:{sym}")
                self._notify(
                    "fill",
                    f"🔔 [{sl_name}] {sym} {'多' if pos.direction > 0 else '空'}单已在交易所原生平仓（止盈或止损成交）\n"
                    f"入场 {pos.entry_price:.6g} | 止损 {pos.stop_price:.6g} | 止盈 {pos.tp_price}",
                )

            if not self.is_unified:
                with suppress(BitgetError):
                    bal = cli.balance()
                    exch_eq = float(bal["equity"])
                    if self.dedicated_accounts:
                        sl.cash = exch_eq
                        sl.peak_cash = max(sl.peak_cash, sl.cash)
                    else:
                        other_name = "elastic" if sl_name == "kinetic" else "kinetic"
                        other_eq = self.sub_ledgers[other_name].equity_mtm(self.marks)
                        rem_eq = max(0.0, exch_eq - other_eq)
                        sl.cash = rem_eq - sum(
                            p.direction * (float(self.marks.get(s, p.entry_price)) - p.entry_price) * p.qty
                            for s, p in sl.positions.items()
                        )
                        sl.peak_cash = max(sl.peak_cash, sl.cash)

        if any_closed and self.is_unified:
            with suppress(BitgetError):
                self._sync_unified_cash_from_exchange()

        if actions:
            self.save_state()
        return actions

    def ensure_stop_protection(self, *, alert_prefix: str = "风控巡检") -> dict[str, int]:
        """Verify every live open position has an active native exchange stop-loss; re-arm or exit if breached."""
        out = {"checked": 0, "placed": 0, "exited": 0, "errors": 0}
        if self.mode != "live":
            return out

        live_stops_by_cid: dict[int, dict[tuple[str, str], set[str]]] = {}
        live_pos_by_cid: dict[int, set[tuple[str, str]]] = {}
        changed = False

        for sl_name in self.sleeve_order:
            sl = self.sub_ledgers[sl_name]
            if not sl.positions:
                continue
            cli = self.clients[sl_name]
            cid = id(cli)
            if cid not in live_stops_by_cid:
                try:
                    raw_pos = cli.positions() or []
                    raw_tpsl = cli.tpsl_orders_pending() or {}
                except BitgetError as exc:
                    _LOG.warning("Stop protection audit failed (%s): %s", sl_name, exc)
                    out["errors"] += 1
                    continue
                pos_set: set[tuple[str, str]] = set()
                for row in raw_pos:
                    sym_r = str(row.get("symbol") or "")
                    tot = float(row.get("qty") or row.get("total") or row.get("available") or 0.0)
                    hside = str(row.get("holdSide") or "").lower()
                    if not hside and row.get("direction") is not None:
                        with suppress(TypeError, ValueError):
                            d_v = int(row["direction"])
                            hside = "long" if d_v > 0 else ("short" if d_v < 0 else "")
                    if sym_r and tot > 0.0 and hside in ("long", "short"):
                        pos_set.add((sym_r, hside))
                live_pos_by_cid[cid] = pos_set

                rows = raw_tpsl.get("entrustedList") if isinstance(raw_tpsl, Mapping) else raw_tpsl
                stop_map: dict[tuple[str, str], set[str]] = defaultdict(set)
                for row in rows or ():
                    oid = str(row.get("orderId") or "")
                    sym_r = str(row.get("symbol") or "")
                    ptype = str(row.get("planType") or "").lower()
                    if not oid or not sym_r or ptype in ("profit_plan", "pos_profit"):
                        continue
                    hside = str(row.get("holdSide") or row.get("posSide") or "").lower()
                    stop_map[(sym_r, hside)].add(oid)
                live_stops_by_cid[cid] = stop_map

            pos_set = live_pos_by_cid[cid]
            stop_map = live_stops_by_cid[cid]
            for sym, pos in list(sl.positions.items()):
                hside = "long" if pos.direction > 0 else "short"
                if (sym, hside) not in pos_set:
                    continue
                out["checked"] += 1
                live_ids = stop_map.get((sym, hside), set()) | stop_map.get((sym, ""), set())
                if live_ids:
                    if not pos.stop_order_id or pos.stop_order_id not in live_ids:
                        pos.stop_order_id = sorted(live_ids)[0]
                        changed = True
                    continue

                # Native stop order is MISSING on exchange! Check if price already breached stop!
                cur_px = float(self.marks.get(sym) or 0.0)
                breached = cur_px > 0.0 and (
                    (pos.direction > 0 and cur_px <= pos.stop_price)
                    or (pos.direction < 0 and cur_px >= pos.stop_price)
                )
                if breached:
                    self._close_position(sl, pos, cur_px, "STOP_PROTECTION_BREACHED", maker=False)
                    out["exited"] += 1
                    changed = True
                    self._notify(
                        "alert",
                        f"🛡️ {alert_prefix}：[{sl_name}] {sym} 缺失原生止损且现价 {cur_px:.6g} 已穿破防线 {pos.stop_price:.6g}，已立即市价平仓避险",
                    )
                    continue

                spec = self.contracts.get(sym)
                trig = _round_px(pos.stop_price, spec.price_place if spec else 4)
                try:
                    sl_res = cli.place_stop_loss(
                        sym, trigger_price=trig, hold_side=hside, client_oid=f"dc_sl_{pos.trade_id}_r"
                    )
                    new_oid = str((sl_res or {}).get("orderId") or "") or None
                    pos.stop_order_id = new_oid
                    out["placed"] += 1
                    changed = True
                    self._log_event("STOP_REARMED", {
                        "sub_ledger": sl_name, "symbol": sym, "direction": pos.direction,
                        "stop_price": trig, "order_id": new_oid, "by": alert_prefix,
                    })
                    self._notify(
                        "alert",
                        f"🛡️ {alert_prefix}：[{sl_name}] {sym} 检测到原生止损缺失，已自动补挂止损 @ {trig:.6g}",
                    )
                except BitgetError as exc:
                    out["errors"] += 1
                    _LOG.warning("Failed to re-arm stop loss for %s: %s", sym, exc)

        if changed:
            self.save_state()
        return out

    def _close_position(self, sl: SubLedgerRuntime, pos: DualPosition, exit_px: float, reason: str, *, maker: bool = False) -> None:
        client = self.clients[sl.name]
        spec = self.contracts.get(pos.symbol)
        fill_px = float(exit_px)
        taker_f, slip_s, _rt = self.symbol_cost_profile(pos.symbol)
        maker_f = float(self.maker_fee_by_sym.get(pos.symbol, self.cfg.execution.maker_fee))
        fee_rate = maker_f if maker else taker_f

        if self.mode == "live":
            side, trade_side, _hs = self._order_sides(pos.direction, is_open=False)
            for oid in (pos.stop_order_id, pos.tp_order_id, pos.tp1_order_id):
                if oid:
                    with suppress(BitgetError):
                        client.cancel_tpsl_order(pos.symbol, oid)
            try:
                res = client.place_market_order(
                    pos.symbol, side=side, size=pos.qty, client_oid=f"dc_x_{pos.trade_id}_{now_ms()%100000}",
                    trade_side=trade_side,
                )
            except BitgetError as exc:
                _LOG.warning("Market close %s (%s) returned exchange error (likely already closed natively): %s", pos.symbol, reason, exc)
                res = {}
            order_id = str(res.get("orderId") or "")
            if order_id:
                with suppress(BitgetError):
                    det = client.order_detail(pos.symbol, order_id)
                    if float(det.get("priceAvg") or 0.0) > 0.0:
                        fill_px = float(det["priceAvg"])
        else:
            slip = 0.0 if maker else slip_s
            fill_px = exit_px * (1.0 - slip) if pos.direction > 0 else exit_px * (1.0 + slip)

        gross_pnl = pos.direction * (fill_px - pos.entry_price) * pos.qty
        fee = pos.qty * fill_px * fee_rate
        net_pnl = gross_pnl - fee
        if self.is_unified:
            self._sync_unified_cash(self.unified_cash + net_pnl)
        else:
            sl.cash += net_pnl
            sl.peak_cash = max(float(sl.peak_cash), float(sl.cash))
        sl.realized_pnl += net_pnl
        sl.closes += 1
        self.daily_closes += 1
        sl.positions.pop(pos.symbol, None)
        self._log_event("CLOSE", {
            "sub_ledger": sl.name, "symbol": pos.symbol, "direction": pos.direction,
            "qty": pos.qty, "entry": pos.entry_price, "exit": fill_px,
            "net_pnl": round(net_pnl, 4), "reason": reason, "spec_rwa": bool(spec.is_rwa) if spec else False,
        })
        self._notify(
            "fill",
            f"{'✅' if net_pnl >= 0 else '🛑'} [{sl.name}] 平仓 {pos.symbol} {'多' if pos.direction > 0 else '空'} ({reason})\n"
            f"入场 {pos.entry_price:.6g} → 出场 {fill_px:.6g} | 净盈亏 {net_pnl:+.2f}U | 账户现金 {self.total_cash():.2f}U",
            png_factory=self._make_chart_factory(
                sl.name, pos.symbol, title_tag=f"EXIT {sl.name.upper()} {reason}",
                entry=pos.entry_price, stop=pos.stop_price, tp=pos.tp_price, direction=pos.direction,
            ),
        )

    def _open_position(self, sl: SubLedgerRuntime, sl_cfg: SubLedgerConfig, sym: str, sig: CoreSignal, fill_ref_px: float) -> bool:
        spec = self.contracts[sym]
        client = self.clients[sl.name]

        # Single-account hedge-mode de-dup: never collide same (symbol, direction) across sleeves
        if self.is_unified or (self.mode == "live" and not self.dedicated_accounts):
            for other_name, other_sl in self.sub_ledgers.items():
                if other_name == sl.name:
                    continue
                other_pos = other_sl.positions.get(sym)
                if other_pos is not None and other_pos.direction == sig.direction:
                    return False

        taker_f, slip, rt_cost = self.symbol_cost_profile(sym)
        est_px = fill_ref_px * (1.0 + slip) if sig.direction > 0 else fill_ref_px * (1.0 - slip)
        risk_per_unit = sig.direction * (est_px - sig.stop_price)
        if risk_per_unit <= 0.0:
            return False

        capital = max(0.0, float(self.unified_cash if self.is_unified else sl.cash))
        eq_now = max(capital, self.total_equity_mtm() if self.is_unified else sl.equity_mtm(self.marks))
        skind = sl_cfg.kind or sl.name
        conv_mult = compute_conviction_multiplier(skind, sig, self.cfg.strategy)
        risk_frac = self.effective_sleeve_risk_frac(sl, sl_cfg) * conv_mult
        raw_qty = (risk_frac * capital) / risk_per_unit
        max_qty_lev = (self.cfg.execution.leverage_cap * eq_now) / max(est_px, 1e-12)
        qty = _floor_step(min(raw_qty, max_qty_lev), spec.size_step, spec.size_place)
        if qty < spec.size_min or (qty * est_px) < spec.min_trade_usdt:
            return False

        # Unified-collateral portfolio & directional stop-risk guard (exact Broker parity!)
        if self.is_unified and capital > 0.0:
            new_risk = qty * risk_per_unit
            tot_risk = sum(p.risk_usdt for s_l in self.sub_ledgers.values() for p in s_l.positions.values())
            dir_risk = sum(
                p.risk_usdt for s_l in self.sub_ledgers.values() for p in s_l.positions.values()
                if p.direction == sig.direction
            )
            if (tot_risk + new_risk) > float(self.cfg.unified_portfolio_stop_risk_frac) * capital:
                return False
            if (dir_risk + new_risk) > float(self.cfg.unified_directional_stop_risk_frac) * capital:
                return False

        strat = self.cfg.strategy
        stop_px = _round_px(sig.stop_price, spec.price_place)
        trade_id = uuid.uuid4().hex[:12]
        stop_oid: str | None = None
        tp_oid: str | None = None
        tp1_oid: str | None = None
        fill_px = est_px

        if self.mode == "live":
            side, trade_side, hold_side = self._order_sides(sig.direction, is_open=True)
            hs_arg = hold_side if self.hedge_mode else None
            with suppress(BitgetError):
                client.set_leverage(sym, int(self.cfg.execution.leverage_cap), hold_side=hs_arg)
            try:
                res = client.place_market_order(
                    sym, side=side, size=qty, client_oid=f"dc_o_{trade_id}",
                    trade_side=trade_side, preset_stop_loss=stop_px,
                )
            except BitgetError as exc:
                msg = str(exc)
                if "25159" in msg:
                    m_lev = re.search(r"(\d+)\s*[xX]", msg)
                    fallback_lev = max(1, min(int(m_lev.group(1)), int(self.cfg.execution.leverage_cap))) if m_lev else 10
                    _LOG.warning("Leverage cap 25159 on %s; retrying with %dx leverage", sym, fallback_lev)
                    with suppress(BitgetError):
                        client.set_leverage(sym, fallback_lev, hold_side=hs_arg)
                    qty_fb = _floor_step(min(raw_qty, (fallback_lev * eq_now) / max(est_px, 1e-12)), spec.size_step, spec.size_place)
                    if qty_fb < spec.size_min or (qty_fb * est_px) < spec.min_trade_usdt:
                        return False
                    qty = qty_fb
                    try:
                        res = client.place_market_order(
                            sym, side=side, size=qty, client_oid=f"dc_o_{trade_id}_r",
                            trade_side=trade_side, preset_stop_loss=stop_px,
                        )
                    except BitgetError as exc2:
                        _LOG.warning("Market open retry failed on %s (%dx): %s", sym, fallback_lev, exc2)
                        return False
                else:
                    _LOG.warning("Market open rejected on %s (%s): %s", sym, sl.name, exc)
                    return False
            order_id = str(res.get("orderId") or "")
            if order_id:
                with suppress(BitgetError):
                    det = client.order_detail(sym, order_id)
                    if float(det.get("priceAvg") or 0.0) > 0.0:
                        fill_px = float(det["priceAvg"])

        actual_risk = abs(fill_px - stop_px)
        tp_r_v, _max_hold = self._sleeve_tp_and_hold(sl_cfg)
        skind = sl_cfg.kind or sl.name
        tp1_px: float | None = None
        tp1_qty = 0.0
        if skind == "kinetic" and float(strat.kinetic_tp1_frac) < 0.999:
            q1 = _floor_step(qty * float(strat.kinetic_tp1_frac), spec.size_step, spec.size_place)
            if q1 >= spec.size_min and (qty - q1) >= spec.size_min:
                tp1_px = _round_px(fill_px + sig.direction * float(strat.kinetic_tp1_r) * actual_risk, spec.price_place)
                tp1_qty = q1
            tp_px = _round_px(fill_px + sig.direction * tp_r_v * actual_risk, spec.price_place)
        else:
            tp_px = _round_px(fill_px + sig.direction * tp_r_v * actual_risk, spec.price_place)

        if self.mode == "live":
            _side, _tside, hold_side = self._order_sides(sig.direction, is_open=True)
            sl_res = client.place_stop_loss(sym, trigger_price=stop_px, hold_side=hold_side, client_oid=f"dc_sl_{trade_id}")
            stop_oid = str(sl_res.get("orderId") or "") or None
            if tp1_px is not None and tp1_qty >= spec.size_min:
                tp1_res = client.place_partial_take_profit(
                    sym, trigger_price=tp1_px, size=tp1_qty, hold_side=hold_side, client_oid=f"dc_tp1_{trade_id}"
                )
                tp1_oid = str(tp1_res.get("orderId") or "") or None
            tp_res = client.place_take_profit(sym, trigger_price=tp_px, hold_side=hold_side, client_oid=f"dc_tp_{trade_id}")
            tp_oid = str(tp_res.get("orderId") or "") or None

        fee = qty * fill_px * taker_f
        if self.is_unified:
            self._sync_unified_cash(self.unified_cash - fee)
        else:
            sl.cash -= fee
        sl.opens += 1
        self.daily_opens += 1
        sl.positions[sym] = DualPosition(
            sub_ledger=sl.name,
            symbol=sym,
            direction=sig.direction,
            qty=qty,
            entry_price=fill_px,
            stop_price=stop_px,
            init_risk=actual_risk,
            risk_usdt=qty * actual_risk,
            opened_ts_ms=int(self._clock()),
            decision_ts_ms=sig.decision_ts,
            best_price=fill_px,
            tp_price=tp_px,
            tp1_price=tp1_px,
            tp1_qty=tp1_qty,
            tp1_hit=False,
            stop_order_id=stop_oid,
            tp_order_id=tp_oid,
            tp1_order_id=tp1_oid,
            trade_id=trade_id,
        )
        self._log_event("OPEN", {
            "sub_ledger": sl.name, "symbol": sym, "direction": sig.direction,
            "qty": qty, "entry": fill_px, "stop": stop_px, "tp1": tp1_px, "tp": tp_px,
            "risk_frac": risk_frac, "conviction_mult": round(conv_mult, 3),
            "risk_usdt": round(qty * actual_risk, 4),
            "rt_cost_bps": round(rt_cost * 10_000.0, 2),
            "spread_bps": round(self.spread_by_sym.get(sym, 0.0) * 10_000.0, 2),
            "basis_bps": round(self.basis_by_sym.get(sym, 0.0) * 10_000.0, 2),
        })
        self._notify(
            "fill",
            f"🚀 [{sl.name}] {'做多' if sig.direction > 0 else '做空'} {sym} ({self.mode}/{self.cfg.profile})\n"
            f"入场 {fill_px:.6g} | 止损 {stop_px:.6g} | 止盈 {tp_px:.6g}\n"
            f"数量 {qty} | 单笔风险 {qty * actual_risk:.2f}U ({risk_frac*100:.1f}%) | 实时成本 {rt_cost*10000:.1f}bps",
            png_factory=self._make_chart_factory(
                sl.name, sym, title_tag=f"OPEN {sl.name.upper()} {'LONG' if sig.direction > 0 else 'SHORT'}",
                entry=fill_px, stop=stop_px, tp=tp_px, direction=sig.direction,
            ),
        )
        return True

    def step_on_series(
        self,
        series_by_sym: Mapping[str, Mapping[str, Any]],
        *,
        elastic_series_by_sym: Mapping[str, Mapping[str, Any]] | None = None,
        series_by_sleeve: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Deterministic single step over pre-fetched closed OHLC series (used by live loop & unit tests)."""
        ts_now = int(self._clock() if now is None else now)
        self.loop_ts_ms = ts_now
        self.step_count += 1
        self.status = "ok"

        el_map = elastic_series_by_sym if elastic_series_by_sym is not None else series_by_sym
        slv_series: dict[str, Mapping[str, Mapping[str, Any]]] = {}
        for sl_name in self.sleeve_order:
            if series_by_sleeve is not None and sl_name in series_by_sleeve:
                slv_series[sl_name] = series_by_sleeve[sl_name]
            else:
                sk = self.sub_cfgs[sl_name].kind or sl_name
                slv_series[sl_name] = el_map if sk in ("elastic", "elastic_fast") else series_by_sym

        latest_bar_close_ts: dict[str, int] = {}
        for sl_name, smap in slv_series.items():
            for sym, s in smap.items():
                if len(s["c"]) > 0:
                    bars_list = s.get("bars")
                    if bars_list:
                        bms_v = int(s.get("bar_ms") or 0)
                        tf_lbl = f"{bms_v // 3_600_000}H" if bms_v >= 3_600_000 else f"{bms_v // 60_000}M"
                        self._last_bars[(sl_name, sym)] = (list(bars_list[-96:]), tf_lbl)
                    if sym in self._live_marks:
                        self.marks[sym] = self._live_marks[sym]
                    else:
                        bar_end_ts = int(s["ts"][-1]) + int(s["bar_ms"])
                        if bar_end_ts >= latest_bar_close_ts.get(sym, -1):
                            latest_bar_close_ts[sym] = bar_end_ts
                            self.marks[sym] = float(s["c"][-1])

        self._update_daily_guard(ts_now)
        stale_live_quote = (
            self.mode == "live"
            and self._last_ticker_ms > 0
            and float(self.cfg.execution.max_quote_age_seconds) > 0.0
            and (ts_now - self._last_ticker_ms) > int(float(self.cfg.execution.max_quote_age_seconds) * 1000.0)
        )

        # Compute live causal Cross-Sectional Rank per asset class (used by Kinetic)
        kin_smap = slv_series.get("kinetic", series_by_sym)
        by_ac_ret: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for sym, s in kin_smap.items():
            if sym in self.contracts and len(s["ret30"]) > 0:
                by_ac_ret[self.contracts[sym].asset_class].append((sym, float(s["ret30"][-1])))
        xs_rank: dict[str, float] = {}
        for _ac, pairs in by_ac_ret.items():
            pairs.sort(key=lambda x: x[1])
            m = len(pairs)
            for ri, (sym, _v) in enumerate(pairs):
                xs_rank[sym] = ri / max(m - 1, 1)

        actions: dict[str, list[str]] = {name: [] for name in self.sleeve_order}

        # Run all active orthogonal sleeves in strict priority order with independent per-sleeve slot budgets
        for sl_name in self.sleeve_order:
            smap = slv_series[sl_name]
            sl = self.sub_ledgers[sl_name]
            sl_cfg = self.sub_cfgs[sl_name]
            skind = sl_cfg.kind or sl_name
            asset_classes = {self.contracts[s].asset_class for s in smap if s in self.contracts}
            eff_max_per_ac = sl_cfg.max_positions if len(asset_classes) <= 1 else sl_cfg.max_per_ac
            _tp_r, max_hold = self._sleeve_tp_and_hold(sl_cfg)
            cands: list[tuple[float, str, CoreSignal, float]] = []

            ll_latest: dict[str, dict[int, list[CoreSignal]]] = {}
            if skind == "leader_lag":
                ac_by_sym = {s: self.contracts[s].asset_class for s in smap if s in self.contracts}
                ll_latest = scan_cohesive_leader_lag_signals(smap, ac_by_sym, self.cfg.strategy, latest_only=True)

            for sym, s in smap.items():
                if sym not in self.contracts or len(s["c"]) < 45:
                    continue
                last_i = len(s["c"]) - 1
                last_bar_ts = int(s["ts"][last_i])
                if last_bar_ts <= sl.last_processed_ts.get(sym, -1):
                    continue
                sl.last_processed_ts[sym] = last_bar_ts

                if self.contracts[sym].is_rwa and not bool(s["active_mask"][last_i]):
                    continue

                h_i, l_i, c_i = float(s["h"][last_i]), float(s["l"][last_i]), float(s["c"][last_i])
                pos = sl.positions.get(sym)

                # 1. Manage existing position on closed bar (Protective Stop ALWAYS before TP!)
                if pos is not None:
                    pos.bars_held += 1
                    pos.best_price = max(pos.best_price, h_i) if pos.direction > 0 else min(pos.best_price, l_i)
                    if self.mode == "paper":
                        hit_stop = (l_i <= pos.stop_price) if pos.direction > 0 else (h_i >= pos.stop_price)
                        if hit_stop:
                            self._close_position(sl, pos, pos.stop_price, "PROTECTIVE_STOP", maker=False)
                            actions[sl_name].append(f"STOP:{sym}")
                            continue
                        if skind == "kinetic" and pos.tp1_price is not None and not pos.tp1_hit:
                            hit_tp1 = (h_i > pos.tp1_price) if pos.direction > 0 else (l_i < pos.tp1_price)
                            if hit_tp1:
                                self._handle_tp1_partial(sl, pos, float(pos.tp1_price))
                                actions[sl_name].append(f"TP1:{sym}")
                                if sym not in sl.positions:
                                    continue
                        if pos.tp_price is not None:
                            hit_tp = (h_i > pos.tp_price) if pos.direction > 0 else (l_i < pos.tp_price)
                            if hit_tp:
                                self._close_position(sl, pos, float(pos.tp_price), f"{sl_name.upper()}_TP", maker=True)
                                actions[sl_name].append(f"TP:{sym}")
                                continue
                    else:
                        if skind == "kinetic" and pos.tp1_price is not None and not pos.tp1_hit:
                            hit_tp1 = (h_i > pos.tp1_price) if pos.direction > 0 else (l_i < pos.tp1_price)
                            if hit_tp1:
                                self._handle_tp1_partial(sl, pos, float(pos.tp1_price))
                                actions[sl_name].append(f"TP1:{sym}")
                                if sym not in sl.positions:
                                    continue
                    if pos.bars_held >= max_hold:
                        self._close_position(sl, pos, c_i, f"{sl_name.upper()}_TIMEOUT", maker=False)
                        actions[sl_name].append(f"TIMEOUT:{sym}")
                        continue
                    continue

                # 2. Scan fresh closed-bar entry signals for this sleeve
                if skind == "kinetic":
                    sigs = scan_kinetic_signals(s, self.cfg.strategy).get(last_i, [])
                elif skind == "leader_lag":
                    sigs = ll_latest.get(sym, {}).get(last_i, [])
                elif skind == "cascade":
                    sigs = scan_cascade_signals(s, self.cfg.strategy).get(last_i, [])
                else:
                    el_sig = evaluate_elastic_signal(s, last_i, self.cfg.strategy)
                    sigs = [el_sig] if el_sig is not None else []
                if not sigs:
                    continue
                self.daily_signals += len(sigs)
                if self.daily_halted or stale_live_quote:
                    continue

                if self.contracts[sym].is_rwa:
                    bar_close_ms = last_bar_ts + int(s["bar_ms"])
                    if self._block_fn(True, sym, bar_close_ms, s["bars"][last_i], history=s["bars"][max(0, last_i - 30) : last_i]) is not None:
                        continue
                    if sym in self.spread_by_sym and (self.spread_by_sym[sym] * 10_000.0) > float(self.cfg.execution.max_spread_bps_rwa):
                        continue
                    if sym in self.basis_by_sym and (self.basis_by_sym[sym] * 10_000.0) > float(self.cfg.execution.max_basis_bps_rwa):
                        continue
                elif sym in self.spread_by_sym and (self.spread_by_sym[sym] * 10_000.0) > float(self.cfg.execution.max_spread_bps_crypto):
                    continue

                _tf, _sp, sym_rt_cost = self.symbol_cost_profile(sym)
                for sg in sigs:
                    risk_px = sg.direction * (sg.ref_price - sg.stop_price)
                    if sg.stop_price <= 0.0 or risk_px < self.cfg.strategy.min_stop_cost_mult * sym_rt_cost * sg.ref_price:
                        continue
                    if skind == "kinetic":
                        xs_al = xs_rank.get(sym, 0.5) if sg.direction > 0 else (1.0 - xs_rank.get(sym, 0.5))
                        prio = sg.priority + 0.5 * xs_al
                    else:
                        prio = sg.priority
                    cands.append((prio, sym, sg, c_i))

            # 3. Admit highest-priority candidates strictly within this sleeve's own slot budget
            cands.sort(key=lambda x: (-x[0], x[1]))
            ac_cnt = Counter(self.contracts[s].asset_class for s in sl.positions if s in self.contracts)
            ac_dir_cnt = Counter((self.contracts[s].asset_class, p.direction) for s, p in sl.positions.items() if s in self.contracts)
            slots_left = sl_cfg.max_positions - len(sl.positions)

            for _prio, sym, sg, fill_ref in cands:
                if slots_left <= 0:
                    break
                ac = self.contracts[sym].asset_class
                if ac_cnt[ac] >= eff_max_per_ac or ac_dir_cnt[(ac, sg.direction)] >= sl_cfg.max_same_dir_per_ac:
                    continue
                if sym in sl.positions:
                    continue
                if self._open_position(sl, sl_cfg, sym, sg, fill_ref):
                    ac_cnt[ac] += 1
                    ac_dir_cnt[(ac, sg.direction)] += 1
                    slots_left -= 1
                    actions[sl_name].append(f"OPEN:{sym}:{sg.direction:+d}")

        self.save_state()
        hb = self.write_heartbeat()
        hb["actions"] = actions
        return hb

    def _fetch_closed_bars(
        self,
        sym: str,
        gran: str,
        now: int,
        target_bars: int,
    ) -> list[tuple[int, float, float, float, float, float]]:
        cache_key = (sym, gran)
        cached = self._candle_cache.get(cache_key, [])
        bms = tf_to_ms(gran)
        if cached and (cache_key in self._candle_warm or len(cached) >= target_bars):
            next_close_ms = int(cached[-1][0]) + 2 * bms
            if now < next_close_ms:
                return cached
            last_fetch = self._last_candle_fetch_ms.get(cache_key, 0)
            min_interval = 10_000 if (now - next_close_ms) < 300_000 else 180_000
            if (now - last_fetch) < min_interval:
                return cached
            self._last_candle_fetch_ms[cache_key] = now
            fresh = self.market_client.history_candles(sym, granularity=gran, end_ms=now, limit=20)
            merged = {b[0]: b for b in cached}
            for b in fresh:
                merged[b[0]] = b
            out = sorted(merged.values(), key=lambda x: x[0])[-target_bars:]
            self._candle_cache[cache_key] = out
            self._candle_warm.add(cache_key)
            return out

        merged_all: dict[int, tuple[int, float, float, float, float, float]] = {b[0]: b for b in cached}
        cursor_end = now
        max_pages = max(1, (int(target_bars) + 199) // 200)
        for _ in range(max_pages):
            page = self.market_client.history_candles(sym, granularity=gran, end_ms=cursor_end, limit=200)
            if not page:
                break
            prev_len = len(merged_all)
            for b in page:
                merged_all[b[0]] = b
            if len(merged_all) >= target_bars or len(merged_all) == prev_len:
                break
            cursor_end = min(b[0] for b in page) - 1
        out = sorted(merged_all.values(), key=lambda x: x[0])[-target_bars:]
        self._candle_cache[cache_key] = out
        if out:
            self._candle_warm.add(cache_key)
            self._last_candle_fetch_ms[cache_key] = now
        return out

    def step_once_network(self) -> dict[str, Any]:
        """Reconcile live fills, verify native stop protection, fetch closed candles, and execute one step."""
        now = int(self._clock())
        self._step_started_ms = now
        try:
            if self.mode == "live":
                self.reconcile_live_positions()
                if (now - self._last_reconcile_ms) >= int(self.cfg.runtime.reconcile_seconds * 1000):
                    if self.is_unified:
                        with suppress(BitgetError):
                            self._sync_unified_cash_from_exchange()
                    self.ensure_stop_protection()
                    self._last_reconcile_ms = now
            hb = self._step_once_network_body(now)
            self.loop_ts_ms = int(self._clock())
            self.write_heartbeat()
            return hb
        finally:
            self._step_started_ms = 0

    def _step_once_network_body(self, now: int) -> dict[str, Any]:
        if not self.universe_syms or (now - self._last_universe_ms) >= int(self.cfg.runtime.universe_refresh_seconds * 1000):
            self.refresh_universe(now)
        else:
            with suppress(BitgetError):
                self._ingest_tickers(self.market_client.tickers())

        kin_series: dict[str, dict[str, Any]] = {}
        el_fast_series: dict[str, dict[str, Any]] = {}
        el_slow_series: dict[str, dict[str, Any]] = {}
        ll_series: dict[str, dict[str, Any]] = {}

        c_kin_tf = self.cfg.execution.crypto_granularity
        c_el_tf = self.cfg.execution.elastic_crypto_granularity
        r_tf = self.cfg.execution.rwa_granularity
        r_cont_tf = self.cfg.execution.rwa_continuous_granularity
        c_lim = int(self.cfg.universe.candle_history_bars)
        r_lim = int(self.cfg.universe.rwa_candle_history_bars)
        r_slow_ms = tf_to_ms(self.cfg.execution.elastic_slow_rwa_granularity)

        for sym in self.universe_syms:
            spec = self.contracts[sym]
            if spec.is_rwa:
                is_cont = is_continuous_session_rwa(sym)
                kin_r_tf = r_cont_tf if is_cont else r_tf
                bars_r_2h: list[tuple[int, float, float, float, float, float]] = []
                try:
                    bars_k = self._fetch_closed_bars(sym, kin_r_tf, now, c_lim if kin_r_tf == "4H" else r_lim)
                    if len(bars_k) >= 45:
                        kin_series[sym] = prepare_ohlc_series(bars_k, tf_to_ms(kin_r_tf), self.cfg.strategy)
                    if kin_r_tf == r_tf:
                        bars_r_2h = bars_k
                except BitgetError as exc:
                    _LOG.warning("Candle fetch failed for %s (%s): %s", sym, kin_r_tf, exc)

                if kin_r_tf == r_tf and sym in kin_series:
                    el_fast_series[sym] = kin_series[sym]
                    ll_series[sym] = kin_series[sym]
                else:
                    try:
                        bars_r_2h = self._fetch_closed_bars(sym, r_tf, now, r_lim)
                        if len(bars_r_2h) >= 45:
                            s_2h = prepare_ohlc_series(bars_r_2h, tf_to_ms(r_tf), self.cfg.strategy)
                            el_fast_series[sym] = s_2h
                            ll_series[sym] = s_2h
                    except BitgetError as exc:
                        _LOG.warning("Candle fetch failed for %s (%s): %s", sym, r_tf, exc)

                if is_cont and kin_r_tf == self.cfg.execution.elastic_slow_rwa_granularity and sym in kin_series:
                    el_slow_series[sym] = kin_series[sym]
                elif bars_r_2h:
                    bars_4h_loc = _resample_closed_bars(bars_r_2h, r_slow_ms, min_bars_per_bucket=2)
                    if len(bars_4h_loc) >= 75:
                        el_slow_series[sym] = prepare_ohlc_series(bars_4h_loc, r_slow_ms, self.cfg.strategy)
            else:
                try:
                    bars_k = self._fetch_closed_bars(sym, c_kin_tf, now, c_lim)
                    if len(bars_k) >= 45:
                        s_4h = prepare_ohlc_series(bars_k, tf_to_ms(c_kin_tf), self.cfg.strategy)
                        kin_series[sym] = s_4h
                        ll_series[sym] = s_4h
                        el_slow_series[sym] = s_4h
                except BitgetError as exc:
                    _LOG.warning("Candle fetch failed for %s (%s): %s", sym, c_kin_tf, exc)
                if c_el_tf == c_kin_tf and sym in kin_series:
                    el_fast_series[sym] = kin_series[sym]
                else:
                    try:
                        bars_e = self._fetch_closed_bars(sym, c_el_tf, now, c_lim)
                        if len(bars_e) >= 45:
                            el_fast_series[sym] = prepare_ohlc_series(bars_e, tf_to_ms(c_el_tf), self.cfg.strategy)
                    except BitgetError as exc:
                        _LOG.warning("Candle fetch failed for %s (%s): %s", sym, c_el_tf, exc)

        if self.is_unified:
            smap_by_slv = {
                "kinetic": kin_series,
                "leader_lag": ll_series,
                "elastic_fast": el_fast_series,
                "elastic_slow": el_slow_series,
                "cascade": el_slow_series,
            }
            return self.step_on_series(kin_series, elastic_series_by_sym=el_fast_series, series_by_sleeve=smap_by_slv, now=now)
        return self.step_on_series(kin_series, elastic_series_by_sym=el_fast_series, now=now)

    def run_forever(self, *, max_steps: int | None = None) -> dict[str, Any]:
        """Fail-closed singleton loop (acquires lock, runs steps, writes heartbeat)."""
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        last_hb: dict[str, Any] = {}
        with SingletonLock(self.lock_path):
            if self.mode == "live":
                seen_cids: set[int] = set()
                for name, cli in self.clients.items():
                    if id(cli) in seen_cids:
                        continue
                    seen_cids.add(id(cli))
                    cli.require_credentials()
                    bal = cli.balance()
                    if self.dedicated_accounts:
                        self.sub_ledgers[name].cash = float(bal["equity"])
                        self.sub_ledgers[name].peak_cash = max(self.sub_ledgers[name].peak_cash, self.sub_ledgers[name].cash)
                if self.is_unified:
                    self._sync_unified_cash_from_exchange(reset_peak=(self.step_count == 0))
                    self._last_reconcile_ms = int(self._clock())
                elif not self.dedicated_accounts:
                    bal = self.clients["kinetic"].balance()
                    tot = float(bal["equity"])
                    if self.step_count == 0:
                        self.sub_ledgers["kinetic"].cash = tot * self.cfg.kinetic.weight
                        self.sub_ledgers["elastic"].cash = tot * self.cfg.elastic.weight
                        self.sub_ledgers["kinetic"].peak_cash = self.sub_ledgers["kinetic"].cash
                        self.sub_ledgers["elastic"].peak_cash = self.sub_ledgers["elastic"].cash
                self._update_daily_guard(int(self._clock()))
                self.save_state()
                self.write_heartbeat()
                tot_now = self.total_cash()
                if self.is_unified:
                    r_desc = " / ".join(
                        f"{n}:{self.effective_sleeve_risk_frac(self.sub_ledgers[n], self.sub_cfgs[n])*100:.1f}%"
                        for n in self.sleeve_order
                    )
                    self._notify(
                        "alert",
                        f"🟢 Market Operator v4.0 五核重装实盘已启动 ({self.cfg.profile})\n"
                        f"已落袋本金 {tot_now:.2f}U | 实时总权益 {self.total_equity_mtm():.2f}U | 单日熔断 -{self.cfg.runtime.max_daily_loss_frac*100:.0f}%\n"
                        f"五核风险: {r_desc}\n"
                        f"护栏: 原生止损巡检 + 心跳自熔断 + 点差/基差闸门 + K线战报图",
                    )
                else:
                    self._notify(
                        "alert",
                        f"🟢 Market Operator v2.1 实盘已启动 ({self.cfg.profile})\n"
                        f"总权益 {tot_now:.2f}U | 分配 Kinetic {self.cfg.kinetic.weight*100:.0f}% ({self.sub_ledgers['kinetic'].cash:.2f}U) "
                        f"+ Elastic {self.cfg.elastic.weight*100:.0f}% ({self.sub_ledgers['elastic'].cash:.2f}U)\n"
                        f"周期: Crypto(4H/1H) · 商品RWA(4H/2H) · 股票RWA(2H) · 实时点差动态门槛",
                    )

            hb_guard: HeartbeatGuard | None = None
            if self.mode == "live" and max_steps is None and float(self.cfg.runtime.stall_seconds) > 0.0:
                hb_guard = HeartbeatGuard(
                    self,
                    path=self.heartbeat_path,
                    poll_s=float(self.cfg.runtime.poll_seconds),
                    stall_s=float(self.cfg.runtime.stall_seconds),
                    self_fence_s=float(self.cfg.runtime.self_fence_seconds),
                    notifier=self.tg,
                )
                hb_guard.start()

            steps_done = 0
            consec_errors = 0
            try:
                while max_steps is None or steps_done < max_steps:
                    try:
                        last_hb = self.step_once_network()
                        consec_errors = 0
                    except Exception as exc:
                        consec_errors += 1
                        self.status = "degraded"
                        _LOG.exception("DualCoreRunner step failed (consecutive=%d): %s", consec_errors, exc)
                        self.write_heartbeat()
                        if consec_errors in (3, 10):
                            self._notify("alert", f"⚠️ DualCoreRunner 连续异常 ({consec_errors}次): {type(exc).__name__}: {str(exc)[:180]}")
                        if max_steps is not None:
                            raise
                    steps_done += 1
                    if max_steps is not None and steps_done >= max_steps:
                        break
                    time.sleep(max(1.0, float(self.cfg.runtime.poll_seconds)))
            finally:
                if hb_guard is not None:
                    hb_guard.stop()
                if self.tg is not None:
                    with suppress(Exception):
                        self.tg.flush(timeout_s=5.0)
        return last_hb


def build_dual_runner(
    config_path: str | Path = DEFAULT_DUAL_CONFIG,
    *,
    mode: str,
    profile: str | None = None,
    secrets_file: str | Path | None = None,
) -> DualCoreRunner:
    cfg = load_dual_config(config_path, profile=profile)
    sec = dict(load_secrets(Path(secrets_file))) if secrets_file is not None else None
    return DualCoreRunner(cfg, mode=mode, secrets=sec)
