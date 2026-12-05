"""自动判定非加密(RWA)合约的底层真实交易时段(零写死标的、零写死日期)。

为什么必须自动化且带价格交叉核验:
Bitget 的合约接口**没有底层交易所/交易时段字段**(实测只有 ``isRwa=YES`` /
``fundInterval`` / ``maxLever``)。同一个 RWA 宇宙里混着美股现货、港股/韩股/
日股/A股/欧股、COMEX 金属、NYMEX 能源、即期外汇、24×7 代币化黄金以及未上市
合成合约。单靠 K 线成交分布会因 Bitget 盘前盘后合成交易而把美股与商品混在一起;
单靠 ticker 名称查外部接口又会产生撞名(例:原油合约与同代码消费股)。

本脚本用三层可证伪、零硬编码机制判定每只 RWA 合约的真实日历:
1. **结构标准层**: ``*HKDUSDT`` → ``hk_equity``; ISO-4217 6 字母外汇货币对 → ``fx``;
   ISO-4217 贵金属代码(XAU/XAG/XPT/XPD) → ``metal_futures``。
2. **权威交易所元数据 + 美元/港币价格交叉核验层**:
   查询公开行情元数据(Yahoo Finance v8 chart / v1 search,含对 ``(Derivatives)`` /
   ``GDS`` 包装标的的一次底层名称解包),按实时外汇汇率把标的价格换算为合约计价币种
   (``*HKDUSDT`` 用 HKD,其余 ``*USDT`` 严格用 USD),**必须满足 ``|Bitget价 - 权威价| / 权威价 <= 8%``**
   才采信其官方交易所代码(NMS/NYQ/PCX/BTS → ``us_equity``; CMX → ``metal_futures``;
   NYM/ICE → ``energy_futures``; CME/CBT → ``us_index_futures``; HKG → ``hk_equity``;
   KSC/KOE → ``kr_equity``; JPX/TYO → ``jp_equity``; TAI/TWO → ``tw_equity``;
   SHH/SHZ → ``cn_equity``; NSI/BSE → ``in_equity``; LSE/GER/FRA/PAR/AMS/SWX → ``eu_equity``;
   原生 24×7 非衍生品加密资产 ``CCC`` 且价差 <= 5% → ``crypto``)。
   价格交叉核验从根上杜绝同名撞车。
3. **DST 感知密度比兜底层**(针对未上市 Pre-IPO 或交易所专属合成合约,或 ``--no-external``):
   用合约自身工作日 1H K 线的『核心时段中位振幅 / 非核心时段中位振幅』(自动跟随 IANA 夏令时),
   并叠加 CME 17:00-18:00 ET 维护塌陷校验;仅在显著集中(>= 1.5x 且领先另一时区 >= 1.25x)时
   分配 ``us_equity`` / ``asia_equity``,其余保守落回 ``weekday_only``(再由运行时
   ``quiet_window`` 与 ``quote_guard`` 双重兜底)。

产物 ``data/calendars/assignments.json`` 由 ``market_operator.sessions`` 自动按 mtime
热加载,优先级: 运维覆盖(overrides.json) > 结构命名族(patterns) > 自动分派(assignments.json) > 兜底。

用法:
  python scripts/learn_sessions.py                         # 全量 isRwa=YES → assignments.json
  python scripts/learn_sessions.py --days 21 --workers 8
  python scripts/learn_sessions.py --symbols AUSDT,BUSDT --dry-run
  python scripts/learn_sessions.py --no-external           # 离线仅用 K 线密度兜底
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import re
import statistics
import sys
import threading
import time
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from market_operator import heartbeat as hb
from market_operator import paths, sessions
from market_operator.bitget_live import BitgetLiveClient
from market_operator.exceptions import ExchangeError
from market_operator.timeframes import MS_PER_DAY, MS_PER_SECOND

_LOG = logging.getLogger(__name__)

OUT_PATH = paths.data_dir() / "calendars" / "assignments.json"
ET = ZoneInfo("America/New_York")
MS_DAY = MS_PER_DAY
MS_HALF_HOUR = 1_800_000
CME_MAINT_HOUR_ET = 17
_MISS_DIFF = 999.0
_MIN_DENSITY_SAMPLE = 10
_NATIVE_TOKEN_PRICE_TOL = 0.05
_FUTURES_LEVER_HINT = 50.0
_FUTURES_FUND_INTERVAL_H = 4
_MAX_UNWRAP_CANDIDATES = 2
_PROGRESS_STEP = 25
_USER_AGENT = "Mozilla/5.0"

_DIRECT_INSTRUMENT_TYPES = frozenset({"EQUITY", "ETF", "INDEX", "FUTURE", "CURRENCY"})
_SEARCH_QUOTE_TYPES = frozenset({"EQUITY", "ETF", "FUTURE", "CURRENCY"})

# ISO-4217 贵金属标准代码(国际货币标准,非个股代码)
ISO_METALS = frozenset({"XAU", "XAG", "XPT", "XPD"})

# 纯交易所代码 → config/sessions.json 日历分类(零个股代码)
EXCHANGE_TO_CAL: Mapping[str, str] = MappingProxyType({
    # 美国现货股市(NYSE / Nasdaq / Arca / BATS / AMEX)
    "NMS": "us_equity", "NYQ": "us_equity", "NGM": "us_equity",
    "NCM": "us_equity", "ASE": "us_equity", "PCX": "us_equity",
    "BTS": "us_equity", "BATS": "us_equity", "NYS": "us_equity", "NAS": "us_equity",
    # 亚太现货股市
    "HKG": "hk_equity",
    "KSC": "kr_equity", "KOE": "kr_equity",
    "JPX": "jp_equity", "TYO": "jp_equity", "OSA": "jp_equity",
    "TAI": "tw_equity", "TWO": "tw_equity",
    "SHH": "cn_equity", "SHZ": "cn_equity",
    "NSI": "in_equity", "BSE": "in_equity",
    # 欧洲现货股市
    "LSE": "eu_equity", "GER": "eu_equity", "FRA": "eu_equity",
    "PAR": "eu_equity", "AMS": "eu_equity", "SWX": "eu_equity",
    "MIL": "eu_equity", "STO": "eu_equity", "CPH": "eu_equity", "HEL": "eu_equity",
    # 商品 / 指数期货与即期外汇
    "CMX": "metal_futures",
    "NYM": "energy_futures",
    "ICE": "energy_futures",
    "CME": "us_index_futures",
    "CBT": "us_index_futures",
    "CCY": "fx",
})

_DERIV_WRAPPER_MARKS = (
    "derivative", "tokenized", "xstock", "perpetual", "perp", "synthetic", "gds",
)
_STRIP_WRAPPER_RE = re.compile(
    r"\((?:derivatives|xstock|tokenized[^)]*)\)|\b(?:usd|gds|co\.,?\s*ltd\.?|inc\.?|jsc\s*ltd\.?|corp\.?|holdings?)\b",
    re.IGNORECASE,
)
_TWO_LETTER_PREFIX_RE = re.compile(r"^([A-Z]{2})([A-Z]{4,})$")
_FX_CURRENCIES = (
    "HKD", "KRW", "JPY", "TWD", "CNY", "EUR", "GBP",
    "INR", "CHF", "SEK", "DKK", "CAD", "AUD", "SGD",
)


def _to_float(val: object, default: float = 0.0) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str) and val.strip():
        try:
            return float(val)
        except ValueError:
            return default
    return default


def _to_int(val: object, default: int = 0) -> int:
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    if isinstance(val, str) and val.strip():
        try:
            return int(float(val))
        except ValueError:
            return default
    return default


def rwa_symbols(
    explicit: str | None,
    cli: BitgetLiveClient,
    *,
    specs: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[str]:
    if explicit:
        return sorted({s.strip().upper() for s in explicit.split(",") if s.strip()})
    rows = specs.values() if specs is not None else cli.contracts()
    return sorted({
        str(r.get("symbol"))
        for r in rows
        if r.get("symbol") and str(r.get("isRwa") or "").upper() == "YES"
    })


def fetch_bars(
    cli: BitgetLiveClient,
    symbol: str,
    days: int,
    granularity: str = "1H",
    page: int = 200,
) -> list[tuple[int, float, float, float, float, float]]:
    """按 endTime 往回翻,拿到 days 天的已收盘 K 线(升序去重)。"""
    end = int(time.time() * MS_PER_SECOND)
    start = end - int(days) * MS_DAY
    got: dict[int, tuple[int, float, float, float, float, float]] = {}
    cursor = end
    while cursor > start:
        rows = cli.history_candles(symbol, granularity, end_ms=cursor, limit=page)
        if not rows:
            break
        for bar in rows:
            got[int(bar[0])] = bar
        oldest = min(int(bar[0]) for bar in rows)
        if oldest <= start or oldest >= cursor:
            break
        cursor = oldest
    return [got[k] for k in sorted(got)]


class Masks:
    """日历窗口掩码((日历, ts) 线程安全缓存,避免逐标的重复时区换算)。"""

    def __init__(self, cfg: Mapping[str, Any]) -> None:
        self.cfg = cfg
        self._cache: dict[tuple[str, int], bool] = {}
        self._lock = threading.Lock()

    def of(self, calendar: str, ts: int) -> bool:
        key = (calendar, int(ts))
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        computed = sessions.in_session(calendar, int(ts), self.cfg)
        with self._lock:
            self._cache[key] = computed
        return computed


def _calendar_activity_stats(
    wd_rows: Sequence[tuple[int, float]],
    masks: Masks,
    cal: str,
    wd_sum: float,
) -> tuple[float, float]:
    """Compute ``(density_ratio, range_share)`` for ``cal`` in a single pass over ``wd_rows``."""
    ins: list[float] = []
    outs: list[float] = []
    in_sum = 0.0
    for ts, r in wd_rows:
        if masks.of(cal, ts + MS_HALF_HOUR):
            ins.append(r)
            in_sum += r
        else:
            outs.append(r)
    share = in_sum / wd_sum
    if len(ins) < _MIN_DENSITY_SAMPLE or len(outs) < _MIN_DENSITY_SAMPLE:
        return 1.0, share
    om = statistics.median(outs)
    density = (statistics.median(ins) / om) if om > 0.0 else 1.0
    return density, share


def features(bars: Sequence[tuple[Any, ...]], masks: Masks) -> dict[str, Any]:
    """DST 感知活动密度特征(range 比 volume 更真实反映价格发现)。"""
    wd_rows: list[tuple[int, float]] = []
    total_rng = 0.0
    wd_sum = 0.0
    for b in bars:
        ts = int(b[0])
        close = max(float(b[4]), 1e-12)
        rng = max(0.0, float(b[2]) - float(b[3])) / close
        total_rng += rng
        if masks.of("weekday_only", ts):
            wd_rows.append((ts, rng))
            wd_sum += rng
    total = total_rng or 1.0
    wd_denom = wd_sum or 1.0

    us_density, rth_share = _calendar_activity_stats(wd_rows, masks, "us_equity", wd_denom)
    asia_density, asia_share = _calendar_activity_stats(wd_rows, masks, "asia_equity", wd_denom)

    brk: list[float] = []
    rest: list[float] = []
    for ts, r in wd_rows:
        if datetime.fromtimestamp(ts / MS_PER_SECOND, ET).hour == CME_MAINT_HOUR_ET:
            brk.append(r)
        else:
            rest.append(r)
    med = statistics.median(rest) if rest else 0.0
    brk_ratio = (statistics.median(brk) / med) if brk and med > 0.0 else 9.9
    return {
        "us_density": round(us_density, 3),
        "asia_density": round(asia_density, 3),
        "rth": round(rth_share, 4),
        "asia": round(asia_share, 4),
        "brk": round(brk_ratio, 3),
        "weekend_share": round((total - wd_denom) / total, 4),
        "bars": len(bars),
    }


def classify(
    feats: Mapping[str, Any],
    *,
    min_bars: int = 60,
    density_min: float = 1.50,
    lead_mult: float = 1.25,
    brk_min: float = 0.50,
) -> tuple[str, str]:
    """K 线密度兜底判定(仅在权威交易所查无结果或离线模式下使用)。"""
    if int(feats["bars"]) < min_bars:
        return "weekday_only", "insufficient_bars"
    us_d = float(feats.get("us_density", 1.0))
    as_d = float(feats.get("asia_density", 1.0))
    brk = float(feats.get("brk", 9.9))
    if us_d >= density_min and us_d >= as_d * lead_mult and brk >= brk_min:
        return "us_equity", f"density_us={us_d:.2f}x"
    if as_d >= density_min and as_d >= us_d * lead_mult:
        return "asia_equity", f"density_asia={as_d:.2f}x"
    return "weekday_only", f"density_flat(us={us_d:.2f},as={as_d:.2f})"


def _yahoo_chart_meta(
    sess: requests.Session,
    ticker: str,
    timeout: float = 6.0,
) -> dict[str, Any] | None:
    try:
        r = sess.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=1d&interval=1d",
            timeout=timeout,
        )
        if r.status_code != 200:
            return None
        res = (r.json().get("chart") or {}).get("result") or []
        return (res[0].get("meta") or None) if res else None
    except (requests.RequestException, ValueError) as exc:
        _LOG.debug("Yahoo chart query failed for %s: %s", ticker, exc)
        return None


def _yahoo_search(
    sess: requests.Session,
    query: str,
    count: int = 8,
    timeout: float = 6.0,
) -> list[dict[str, Any]]:
    params: dict[str, str | int] = {"q": query, "quotesCount": count, "newsCount": 0}
    try:
        r = sess.get(
            "https://query2.finance.yahoo.com/v1/finance/search",
            params=params,
            timeout=timeout,
        )
        if r.status_code != 200:
            return []
        return list((r.json() or {}).get("quotes") or [])
    except (requests.RequestException, ValueError) as exc:
        _LOG.debug("Yahoo search query failed for %r: %s", query, exc)
        return []


def fetch_fx_to_usd(timeout: float = 5.0) -> dict[str, float]:
    """获取主要法币兑 USD 即期汇率,用于跨币种股票价格交叉核验。"""
    rates: dict[str, float] = {"USD": 1.0, "USX": 0.01}
    sess = requests.Session()
    sess.headers["User-Agent"] = _USER_AGENT
    for ccy in _FX_CURRENCIES:
        meta = _yahoo_chart_meta(sess, f"{ccy}USD=X", timeout=timeout)
        if not meta:
            continue
        px = _to_float(meta.get("regularMarketPrice"))
        if px > 0.0:
            rates[ccy] = px
    if "GBP" in rates:
        rates["GBp"] = rates["GBP"] * 0.01
    return rates


def price_matches_in_quote_ccy(
    symbol: str,
    bitget_px: float,
    meta: Mapping[str, object],
    fx_rates: Mapping[str, float],
    tol: float = 0.08,
) -> tuple[bool, float, float]:
    """按合约计价币种校验 Bitget 现价与外部权威价是否一致。

    返回 ``(是否匹配, 相对价差, 换算后的参考价)``。
    * ``*HKDUSDT`` 合约以 HKD 计价,仅匹配 HKD 标的价格;
    * 其余 ``*USDT`` 合约严格把外部价格按实时汇率换算为 USD 后比对,绝不用原始外币数额硬凑。
    """
    if bitget_px <= 0.0:
        return False, _MISS_DIFF, 0.0
    y_px = _to_float(meta.get("regularMarketPrice")) or _to_float(meta.get("chartPreviousClose"))
    if y_px <= 0.0:
        return False, _MISS_DIFF, 0.0
    ccy = str(meta.get("currency") or "USD")
    if symbol.endswith("HKDUSDT"):
        if ccy != "HKD":
            return False, _MISS_DIFF, 0.0
        ref_px = y_px
    else:
        rate = fx_rates.get(ccy)
        if rate is None or rate <= 0.0:
            return False, _MISS_DIFF, 0.0
        ref_px = y_px * float(rate)
    diff = abs(bitget_px - ref_px) / max(ref_px, 1e-12)
    return (diff <= tol), diff, ref_px


def _is_derivative_wrapper(meta_or_quote: Mapping[str, object]) -> bool:
    txt = " ".join(
        str(meta_or_quote.get(k) or "")
        for k in ("shortName", "longName", "shortname", "longname")
    ).lower()
    return any(m in txt for m in _DERIV_WRAPPER_MARKS)


def _unwrap_entity_name(raw_name: str) -> str:
    cleaned = _STRIP_WRAPPER_RE.sub(" ", str(raw_name or ""))
    cleaned = re.sub(r"[^A-Za-z0-9\s\-&]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _name_compatible(base: str, quote: Mapping[str, object]) -> bool:
    """确认 search 返回的标的名称或代码与待查前缀具备合理关联,防纯价格巧合。"""
    b = re.sub(r"[^A-Z0-9]", "", base.upper())
    if len(b) < 2:
        return False
    qsym = re.sub(r"[^A-Z0-9]", "", str(quote.get("symbol") or "").upper())
    qname = re.sub(
        r"[^A-Z0-9]",
        "",
        f"{quote.get('shortname') or ''}{quote.get('longname') or ''}".upper(),
    )
    return qsym.startswith(b) or b in qname or (len(b) >= 4 and b[:4] in qname)


def _verified_hit(
    *,
    cal: str,
    reason: str,
    ticker: str,
    exchange: str,
    instrument_type: str,
    bitget_px: float,
    ref_px: float,
    diff: float,
) -> dict[str, Any]:
    return {
        "calendar": cal,
        "reason": reason,
        "matched_ticker": ticker,
        "exchange": exchange,
        "instrument_type": instrument_type,
        "bitget_px": round(bitget_px, 6),
        "ref_px": round(ref_px, 6),
        "price_diff_pct": round(diff * 100.0, 2),
    }


def _resolve_direct_candidates(
    symbol: str,
    candidates: Sequence[str],
    bitget_px: float,
    fx_rates: Mapping[str, float],
    cals: Mapping[str, object],
    sess: requests.Session,
    tol: float,
) -> dict[str, Any] | None:
    for ticker in candidates:
        meta = _yahoo_chart_meta(sess, ticker)
        if not meta:
            continue
        exch = str(meta.get("exchangeName") or "").upper()
        itype = str(meta.get("instrumentType") or "").upper()
        cal = EXCHANGE_TO_CAL.get(exch)
        if not cal or cal not in cals or itype not in _DIRECT_INSTRUMENT_TYPES:
            continue
        ok, diff, ref_px = price_matches_in_quote_ccy(symbol, bitget_px, meta, fx_rates, tol=tol)
        if ok:
            return _verified_hit(
                cal=cal,
                reason="yahoo_direct_verified",
                ticker=ticker,
                exchange=exch,
                instrument_type=itype,
                bitget_px=bitget_px,
                ref_px=ref_px,
                diff=diff,
            )
    return None


def _match_from_quotes(
    symbol: str,
    quotes: Sequence[Mapping[str, Any]],
    *,
    check_name: bool,
    query_key: str,
    bitget_px: float,
    fx_rates: Mapping[str, float],
    cals: Mapping[str, object],
    sess: requests.Session,
    tol: float,
) -> dict[str, Any] | None:
    for q in quotes:
        exch = str(q.get("exchange") or "").upper()
        qtype = str(q.get("quoteType") or "").upper()
        qsym = str(q.get("symbol") or "")
        cal = EXCHANGE_TO_CAL.get(exch)
        if not qsym or not cal or cal not in cals or qtype not in _SEARCH_QUOTE_TYPES:
            continue
        if check_name and not _name_compatible(query_key, q):
            continue
        meta = _yahoo_chart_meta(sess, qsym)
        if not meta:
            continue
        ok, diff, ref_px = price_matches_in_quote_ccy(symbol, bitget_px, meta, fx_rates, tol=tol)
        if ok:
            return _verified_hit(
                cal=cal,
                reason="yahoo_search_verified",
                ticker=qsym,
                exchange=exch,
                instrument_type=qtype,
                bitget_px=bitget_px,
                ref_px=ref_px,
                diff=diff,
            )
    return None


def _match_native_crypto_token(
    symbol: str,
    base: str,
    bitget_px: float,
    fx_rates: Mapping[str, float],
    cals: Mapping[str, object],
    sess: requests.Session,
) -> dict[str, Any] | None:
    """Identify native 24x7 tokenized crypto assets (e.g. PAXG-USD) while rejecting wrapper derivatives."""
    if "crypto" not in cals:
        return None
    meta_c = _yahoo_chart_meta(sess, f"{base}-USD")
    if not meta_c:
        return None
    if (
        str(meta_c.get("exchangeName") or "").upper() != "CCC"
        or str(meta_c.get("instrumentType") or "").upper() != "CRYPTOCURRENCY"
        or _is_derivative_wrapper(meta_c)
    ):
        return None
    ok, diff, ref_px = price_matches_in_quote_ccy(
        symbol,
        bitget_px,
        meta_c,
        fx_rates,
        tol=_NATIVE_TOKEN_PRICE_TOL,
    )
    if not ok:
        return None
    return _verified_hit(
        cal="crypto",
        reason="yahoo_native_24x7_token",
        ticker=f"{base}-USD",
        exchange="CCC",
        instrument_type="CRYPTOCURRENCY",
        bitget_px=bitget_px,
        ref_px=ref_px,
        diff=diff,
    )


def _collect_search_quotes(sess: requests.Session, base: str) -> list[dict[str, Any]]:
    """Collect deduplicated Yahoo search quotes for ``base`` (plus split two-letter prefix form)."""
    search_queries = [base]
    m_pref = _TWO_LETTER_PREFIX_RE.match(base)
    if m_pref:
        search_queries.append(f"{m_pref.group(1)} {m_pref.group(2)}")
    quotes: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for sq in search_queries:
        for q in _yahoo_search(sess, sq):
            key = (str(q.get("symbol") or ""), str(q.get("exchange") or ""))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            quotes.append(q)
    return quotes


def _match_unwrapped_derivatives(
    symbol: str,
    base: str,
    quotes: Sequence[Mapping[str, Any]],
    bitget_px: float,
    fx_rates: Mapping[str, float],
    cals: Mapping[str, object],
    sess: requests.Session,
    tol: float,
) -> dict[str, Any] | None:
    """Perform second-hop lookup after unwrapping ``(Derivatives)`` / ``GDS`` labels."""
    unwrapped_names: list[str] = []
    seen_names: set[str] = set()
    base_upper = base.upper()
    for q in quotes:
        if not _is_derivative_wrapper(q):
            continue
        ent = _unwrap_entity_name(str(q.get("shortname") or q.get("longname") or ""))
        if ent and len(ent) >= 3 and ent.upper() != base_upper and ent not in seen_names:
            seen_names.add(ent)
            unwrapped_names.append(ent)
    for ent in unwrapped_names[:_MAX_UNWRAP_CANDIDATES]:
        hit = _match_from_quotes(
            symbol,
            _yahoo_search(sess, ent),
            check_name=False,
            query_key=ent,
            bitget_px=bitget_px,
            fx_rates=fx_rates,
            cals=cals,
            sess=sess,
            tol=tol,
        )
        if hit is not None:
            hit["reason"] = f"yahoo_unwrapped_verified:{ent}"
            return hit
    return None


def resolve_via_yahoo(
    symbol: str,
    spec: Mapping[str, object],
    bitget_px: float,
    fx_rates: Mapping[str, float],
    cals: Mapping[str, object],
    sess: requests.Session,
    tol: float = 0.08,
) -> dict[str, Any] | None:
    """权威交易所元数据 + 价格交叉核验解析。未通过价格核验一律返回 None。"""
    base = symbol.removesuffix("USDT")
    if base in ISO_METALS and "metal_futures" in cals:
        return {
            "calendar": "metal_futures",
            "reason": "iso4217_metal",
            "matched_ticker": base,
            "exchange": "CMX",
            "instrument_type": "FUTURE",
        }
    if bitget_px <= 0.0:
        return None

    bases = [base]
    if base.endswith("STOCK") and len(base) > 5:
        bases.append(base[:-5])
    prefer_fut = (
        _to_float(spec.get("maxLever")) >= _FUTURES_LEVER_HINT
        or _to_int(spec.get("fundInterval"), 8) == _FUTURES_FUND_INTERVAL_H
    )
    direct_cands = [
        cand
        for b in bases
        for cand in ([f"{b}=F", b] if prefer_fut else [b, f"{b}=F"])
    ]
    hit = _resolve_direct_candidates(symbol, direct_cands, bitget_px, fx_rates, cals, sess, tol)
    if hit is not None:
        return hit

    hit = _match_native_crypto_token(symbol, base, bitget_px, fx_rates, cals, sess)
    if hit is not None:
        return hit

    quotes = _collect_search_quotes(sess, base)
    hit = _match_from_quotes(
        symbol,
        quotes,
        check_name=True,
        query_key=base,
        bitget_px=bitget_px,
        fx_rates=fx_rates,
        cals=cals,
        sess=sess,
        tol=tol,
    )
    if hit is not None:
        return hit

    return _match_unwrapped_derivatives(symbol, base, quotes, bitget_px, fx_rates, cals, sess, tol)


class _SessionLearner:
    """Thread-safe parallel worker coordinating Yahoo metadata verification and OHLC density fallback."""

    def __init__(
        self,
        *,
        cfg: Mapping[str, Any],
        overrides: Mapping[str, str],
        specs: Mapping[str, Mapping[str, Any]],
        tickers: Mapping[str, Mapping[str, Any]],
        fx_rates: Mapping[str, float],
        days: int,
        granularity: str,
        no_external: bool,
        total_symbols: int,
    ) -> None:
        self.cfg = cfg
        self.cals: Mapping[str, object] = cfg.get("calendars") or {}
        self.masks = Masks(cfg)
        self.overrides = overrides
        self.specs = specs
        self.tickers = tickers
        self.fx_rates = fx_rates
        self.days = days
        self.granularity = granularity
        self.no_external = no_external
        self.total_symbols = total_symbols
        self._done = 0
        self._progress_lock = threading.Lock()
        self._tls = threading.local()

    def _http_session(self) -> requests.Session:
        sess: requests.Session | None = getattr(self._tls, "sess", None)
        if sess is None:
            sess = requests.Session()
            sess.headers["User-Agent"] = _USER_AGENT
            self._tls.sess = sess
        return sess

    def _bitget_client(self) -> BitgetLiveClient:
        client: BitgetLiveClient | None = getattr(self._tls, "bitget", None)
        if client is None:
            client = BitgetLiveClient(None)
            self._tls.bitget = client
        return client

    def resolve_symbol(self, sym: str) -> tuple[str, dict[str, Any]]:
        resolved, source = sessions.resolve_calendar(sym, self.cfg, self.overrides, {})
        if source in ("override", "pattern"):
            return sym, {"skipped": source, "calendar": resolved, "reason": f"rule_{source}"}
        sp = self.specs.get(sym) or {}
        tk = self.tickers.get(sym) or {}
        bitget_px = _to_float(tk.get("lastPr")) or _to_float(tk.get("markPrice"))
        if not self.no_external:
            hit = resolve_via_yahoo(sym, sp, bitget_px, self.fx_rates, self.cals, self._http_session())
            if hit is not None:
                return sym, {
                    **hit,
                    "fund_interval": sp.get("fundInterval"),
                    "max_lever": sp.get("maxLever"),
                }
        try:
            bars = fetch_bars(self._bitget_client(), sym, self.days, self.granularity)
        except (ExchangeError, requests.RequestException, OSError, ValueError) as exc:
            _LOG.warning("Candle fetch failed for %s (%s): %s", sym, type(exc).__name__, exc)
            return sym, {
                "skipped": f"fetch_error:{type(exc).__name__}",
                "calendar": "weekday_only",
            }
        feats = features(bars, self.masks)
        cal, why = classify(feats)
        return sym, {
            "calendar": cal,
            "reason": why,
            "fund_interval": sp.get("fundInterval"),
            "max_lever": sp.get("maxLever"),
            **feats,
        }

    def resolve_tracked(self, sym: str) -> tuple[str, dict[str, Any]]:
        out = self.resolve_symbol(sym)
        with self._progress_lock:
            self._done += 1
            if self._done % _PROGRESS_STEP == 0 or self._done == self.total_symbols:
                print(f"[learn] resolved {self._done}/{self.total_symbols}", flush=True)
        return out


def _write_assignments(
    out: Path,
    results: Mapping[str, Mapping[str, Any]],
    args: argparse.Namespace,
) -> None:
    assignments = {s: r["calendar"] for s, r in results.items() if r.get("calendar")}
    previous_doc: dict[str, Any] = {}
    if out.exists():
        try:
            previous_doc = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous_doc = {}
    diag = dict(previous_doc.get("diagnostics") or {}) if args.merge else {}
    if args.merge:
        assignments = {**(previous_doc.get("assignments") or {}), **assignments}
    diag.update(results)

    payload = {
        "schema": 2,
        "generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "method": "price_verified_exchange_taxonomy+dst_density_fallback",
        "params": {
            "days": args.days,
            "granularity": args.granularity,
            "external": not args.no_external,
        },
        "assignments": assignments,
        "diagnostics": diag,
    }
    if args.dry_run:
        print("[learn] dry-run, not written")
        return
    if (previous_doc.get("assignments") or {}) == assignments and previous_doc.get("schema") == 2:
        print("[learn] assignments unchanged, not written")
        return
    hb.write_atomic(out, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    print(f"[learn] wrote {out}")


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=None, help="逗号分隔;缺省取全部 isRwa=YES 合约")
    ap.add_argument("--days", type=int, default=21)
    ap.add_argument("--granularity", default="1H")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--out", default=str(OUT_PATH))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--merge",
        action="store_true",
        help="只更新本次给出的标的,其余沿用已有 assignments",
    )
    ap.add_argument(
        "--no-external",
        action="store_true",
        help="不查询外部权威交易所元数据,仅用 K 线密度兜底",
    )
    return ap


def _print_summary(results: Mapping[str, Mapping[str, Any]]) -> None:
    counts = Counter(str(r["calendar"]) for r in results.values())
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    print(f"[learn] symbols={len(results)} {summary}")
    fallback = [s for s, r in results.items() if r["calendar"] == "weekday_only"]
    if fallback:
        print(f"[learn] weekday_only={len(fallback)} e.g. {fallback[:10]}")


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    cli = BitgetLiveClient(None)
    specs = {str(c["symbol"]): c for c in cli.contracts() if c.get("symbol")}
    tickers = {str(t["symbol"]): t for t in cli.tickers() if t.get("symbol")}
    syms = rwa_symbols(args.symbols, cli, specs=specs)
    cfg = sessions.load_config()
    overrides = sessions.load_overrides()  # 运维显式覆盖优先,不再重复推断
    fx_rates = {} if args.no_external else fetch_fx_to_usd()
    if not args.no_external:
        print(f"[learn] fx_rates loaded={len(fx_rates)} symbols={len(syms)}", flush=True)

    learner = _SessionLearner(
        cfg=cfg,
        overrides=overrides,
        specs=specs,
        tickers=tickers,
        fx_rates=fx_rates,
        days=args.days,
        granularity=args.granularity,
        no_external=args.no_external,
        total_symbols=len(syms),
    )
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        results = dict(ex.map(learner.resolve_tracked, syms))

    _print_summary(results)
    _write_assignments(Path(args.out), results, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
