"""Bitget USDT-perpetual REST v2 client (plain ``requests.Session`` + HMAC-SHA256).

Signing contract (official Bitget v2):
``sign = Base64(HMAC-SHA256(secret, timestamp + method.upper() + path_with_query + body))``.
Every retry regenerates ``ACCESS-TIMESTAMP`` and signature so transient jitter never
cascades into stale-timestamp rejections (``40008``). Credentials are injected via
``secrets_loader`` and are never echoed in logs or exceptions.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
import hashlib
import hmac
import json
import math
import threading
import time
from typing import Any
from urllib.parse import urlencode

import requests

from .exceptions import ExchangeError
from .timeframes import MS_PER_SECOND, tf_to_ms

BASE_URL = "https://api.bitget.com"
PRODUCT_TYPE = "USDT-FUTURES"
_DEFAULT_MARGIN_COIN = "USDT"

# Bitget REST v2 mix endpoints
EP_TICKERS = "/api/v2/mix/market/tickers"
EP_HISTORY_CANDLES = "/api/v2/mix/market/history-candles"
EP_CONTRACTS = "/api/v2/mix/market/contracts"
EP_FUNDING_HISTORY = "/api/v2/mix/market/history-fund-rate"
EP_ACCOUNTS = "/api/v2/mix/account/accounts"
EP_ACCOUNT_ONE = "/api/v2/mix/account/account"
EP_ACCOUNT_BILLS = "/api/v2/mix/account/bill"
EP_ALL_POSITION = "/api/v2/mix/position/all-position"
EP_SET_LEVERAGE = "/api/v2/mix/account/set-leverage"
EP_PLACE_ORDER = "/api/v2/mix/order/place-order"
EP_CANCEL_ORDER = "/api/v2/mix/order/cancel-order"
EP_PLACE_TPSL = "/api/v2/mix/order/place-tpsl-order"
EP_MODIFY_TPSL = "/api/v2/mix/order/modify-tpsl-order"
EP_CANCEL_PLAN = "/api/v2/mix/order/cancel-plan-order"
EP_ORDERS_PENDING = "/api/v2/mix/order/orders-pending"
EP_PLAN_PENDING = "/api/v2/mix/order/orders-plan-pending"
EP_PLAN_HISTORY = "/api/v2/mix/order/orders-plan-history"
EP_FILLS = "/api/v2/mix/order/fills"
EP_ORDER_DETAIL = "/api/v2/mix/order/detail"

RETRIES = 6
RETRY_BACKOFF_S = 1.5
TIMEOUT_S = 20

_HTTP_OK = 200
_HTTP_TOO_MANY_REQUESTS = 429
_CODE_OK = "00000"
_MAX_RETRY_AFTER_S = 60.0
_DEFAULT_429_WAIT_S = 3.0
_MAX_ERR_MSG_LEN = 160

UNIVERSE_MIN_USDT_VOLUME_24H = 3_000_000.0

# Exchange business error codes
ERR_TIMESTAMP_EXPIRED = "40008"
ERR_INVALID_SIGN = "40009"
ERR_INVALID_TIMESTAMP = "40012"
ERR_DUPLICATE_OID = "40786"
ERR_NO_POSITION = "22002"
ERR_INSUFFICIENT_POS = "43023"
ERR_INVALID_SCALE = "40808"
ERR_MIN_ORDER_SIZE = "45110"

_RESIGNABLE_CODES: frozenset[str] = frozenset({
    ERR_TIMESTAMP_EXPIRED,
    ERR_INVALID_SIGN,
    ERR_INVALID_TIMESTAMP,
})
_DETERMINISTIC_REJECT_CODES: frozenset[str] = frozenset({
    ERR_DUPLICATE_OID,
    ERR_NO_POSITION,
    ERR_INSUFFICIENT_POS,
    ERR_INVALID_SCALE,
    ERR_MIN_ORDER_SIZE,
})


class BitgetError(ExchangeError):
    """Exchange-layer HTTP, protocol, or network error (never contains credentials)."""


def _fmt_decimal(value: float) -> str:
    """Format finite numbers as plain decimal strings without scientific notation."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f"non-finite order numeric value: {value!r}")
    if val == 0.0:
        val = 0.0
    return format(Decimal(str(val)), "f")


def _retry_after_from_429(resp: Any, default_s: float = _DEFAULT_429_WAIT_S) -> float:
    """Parse HTTP 429 retry delay from ``Retry-After`` header or JSON body."""
    retry_after = default_s
    headers = getattr(resp, "headers", None)
    if isinstance(headers, Mapping):
        raw_hdr = headers.get("Retry-After")
        if raw_hdr is not None:
            try:
                retry_after = float(raw_hdr)
            except (TypeError, ValueError):
                retry_after = default_s
    try:
        limited = resp.json()
    except (ValueError, TypeError, AttributeError):
        return retry_after
    if isinstance(limited, Mapping):
        hint = limited.get("parameters") or limited.get("data") or {}
        if isinstance(hint, Mapping) and hint.get("retry_after") is not None:
            try:
                retry_after = float(hint["retry_after"])
            except (TypeError, ValueError):
                return retry_after
    return retry_after


class BitgetLiveClient:
    """Bitget REST v2 client initialized from ``secrets_loader.load_secrets()``."""

    def __init__(
        self,
        secrets: Mapping[str, Any] | None = None,
        *,
        product_type: str = PRODUCT_TYPE,
        session: requests.Session | None = None,
        base_url: str = BASE_URL,
        max_retries: int = RETRIES,
        clock: Callable[[], int] = lambda: int(time.time() * MS_PER_SECOND),
    ) -> None:
        sec = secrets or {}
        self._key = str(sec.get("BITGET_API_KEY", ""))
        self._secret = str(sec.get("BITGET_SECRET_KEY", ""))
        self._pass = str(sec.get("BITGET_PASSPHRASE", ""))
        self.product_type = product_type
        self.base_url = base_url.rstrip("/")
        self.max_retries = int(max_retries)
        self._clock = clock
        self.api_errors = 0
        self._custom_session = session is not None
        self.session = session or requests.Session()
        self._owner_tid = threading.get_ident()
        self._tls = threading.local()

    def _http_session(self) -> requests.Session:
        """Return a thread-safe ``requests.Session`` (preserving injected sessions and main-thread ``self.session``)."""
        if self._custom_session or threading.get_ident() == self._owner_tid:
            return self.session
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            self._tls.session = sess
        return sess

    # -- Signing & Transport --------------------------------------------------

    @staticmethod
    def query_string(params: Mapping[str, Any]) -> str:
        """Encode GET query parameters identically for signing and transport."""
        return urlencode({k: str(v) for k, v in params.items() if v is not None})

    def _sign(self, timestamp: str, method: str, path_with_query: str, body: str) -> str:
        prehash = f"{timestamp}{method.upper()}{path_with_query}{body}"
        digest = hmac.new(
            self._secret.encode("utf-8"),
            prehash.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        return base64.b64encode(digest).decode("ascii")

    def _headers(self, method: str, path_with_query: str, body: str) -> dict[str, str]:
        ts = str(self._clock())
        return {
            "ACCESS-KEY": self._key,
            "ACCESS-SIGN": self._sign(ts, method, path_with_query, body),
            "ACCESS-TIMESTAMP": ts,
            "ACCESS-PASSPHRASE": self._pass,
            "Content-Type": "application/json",
            "locale": "zh-CN",
        }

    def _send_http(self, method: str, url: str, headers: dict[str, str], body_s: str) -> Any:
        upper = method.upper()
        sess = self._http_session()
        if upper == "GET":
            return sess.get(url, headers=headers, timeout=TIMEOUT_S)
        return sess.request(upper, url, headers=headers, data=body_s, timeout=TIMEOUT_S)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
        signed: bool = False,
    ) -> Any:
        qs = self.query_string(params or {})
        path_q = f"{path}?{qs}" if qs else path
        body_s = json.dumps(body, separators=(",", ":")) if body else ""
        url = f"{self.base_url}{path_q}"
        last_err: Exception | None = None

        for attempt in range(self.max_retries):
            # Regenerate ACCESS-TIMESTAMP on every attempt to avoid amplifying 40008 jitter.
            headers = self._headers(method, path_q, body_s) if signed else {}
            try:
                resp = self._send_http(method, url, headers, body_s)
                if resp.status_code == _HTTP_TOO_MANY_REQUESTS:
                    retry_after = _retry_after_from_429(resp)
                    last_err = BitgetError(f"bitget 429 retry_after={retry_after}")
                    if attempt + 1 < self.max_retries:
                        time.sleep(min(_MAX_RETRY_AFTER_S, max(0.0, retry_after)))
                    continue
                payload = resp.json()
                if resp.status_code == _HTTP_OK and payload.get("code") == _CODE_OK:
                    return payload.get("data")
                code = str(payload.get("code"))
                last_err = BitgetError(
                    f"bitget {resp.status_code} code={code}: {str(payload.get('msg'))[:_MAX_ERR_MSG_LEN]}"
                )
                if code in _RESIGNABLE_CODES and attempt + 1 < self.max_retries:
                    continue
                if code in _DETERMINISTIC_REJECT_CODES:
                    break
            except (requests.RequestException, ValueError) as exc:
                last_err = exc
            if attempt + 1 < self.max_retries:
                time.sleep(RETRY_BACKOFF_S * (attempt + 1))

        self.api_errors += 1
        raise BitgetError(
            f"{method} {path} failed after {self.max_retries} tries: {type(last_err).__name__} {last_err}"
        )

    # -- Public Market Endpoints ----------------------------------------------

    def tickers(self) -> list[dict[str, Any]]:
        return self._request("GET", EP_TICKERS, params={"productType": self.product_type}) or []

    @staticmethod
    def usdt_volume(ticker: Mapping[str, Any]) -> float:
        """Extract 24h USDT notional volume (falls back to ``baseVolume * lastPr``)."""
        for key in ("usdtVolume", "quoteVolume"):
            val = ticker.get(key)
            if val not in (None, ""):
                return float(val)
        return float(ticker.get("baseVolume") or 0.0) * float(ticker.get("lastPr") or 0.0)

    def universe(
        self,
        thresholds: Mapping[str, Any] | float | None = None,
        tickers: Sequence[Mapping[str, Any]] | None = None,
        contracts: Sequence[Mapping[str, Any]] | None = None,
        rwa_no_volume_filter: bool | None = None,
    ) -> list[str]:
        """Filter tradable USDT perpetual universe across crypto and RWA contracts."""
        if isinstance(thresholds, Mapping):
            uni: dict[str, Any] = dict(thresholds)
        elif thresholds is None:
            uni = {}
        else:
            uni = {"crypto": {"min_usdt_volume_24h": float(thresholds)}}
        crypto_min = float(
            (uni.get("crypto") or {}).get(
                "min_usdt_volume_24h",
                uni.get("min_usdt_volume_24h", UNIVERSE_MIN_USDT_VOLUME_24H),
            )
            or 0.0
        )
        rwa_min = float((uni.get("rwa") or {}).get("min_usdt_volume_24h", crypto_min) or 0.0)
        skip_rwa_volume = (
            bool(uni.get("rwa_no_volume_filter"))
            if rwa_no_volume_filter is None
            else bool(rwa_no_volume_filter)
        )

        specs = {str(c["symbol"]): c for c in (contracts or ()) if c.get("symbol")}
        out: set[str] = set()
        for row in tickers if tickers is not None else self.tickers():
            sym = row.get("symbol")
            if not sym:
                continue
            sym_s = str(sym)
            spec = specs.get(sym_s)
            if spec is not None and str(spec.get("symbolStatus") or "normal").strip().lower() != "normal":
                continue
            is_rwa = str((spec or {}).get("isRwa") or "").strip().upper() == "YES"
            if is_rwa and skip_rwa_volume:
                out.add(sym_s)
                continue
            floor = rwa_min if is_rwa else crypto_min
            if self.usdt_volume(row) > floor:
                out.add(sym_s)
        return sorted(out)

    def history_candles(
        self,
        symbol: str,
        granularity: str = "2H",
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int = 200,
    ) -> list[tuple[int, float, float, float, float, float]]:
        """Fetch closed historical candles ascending as ``(ts, o, h, l, c, v)``."""
        step = tf_to_ms(granularity)
        now = int(time.time() * MS_PER_SECOND)
        end_ts = now if end_ms is None else int(end_ms)
        params: dict[str, Any] = {
            "symbol": symbol,
            "productType": self.product_type,
            "granularity": granularity,
            "limit": int(limit),
            "endTime": end_ts,
        }
        if start_ms is not None:
            params["startTime"] = int(start_ms)
        raw = self._request("GET", EP_HISTORY_CANDLES, params=params) or []
        bars = sorted(
            {
                int(r[0]): (int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
                for r in raw
            }.values()
        )
        return [b for b in bars if b[0] + step <= end_ts and (start_ms is None or b[0] >= int(start_ms))]

    def contracts(self) -> list[dict[str, Any]]:
        return self._request("GET", EP_CONTRACTS, params={"productType": self.product_type}) or []

    def rwa_symbols(self) -> list[str]:
        """Return sorted list of active RWA contract symbols."""
        return sorted(
            str(c["symbol"])
            for c in self.contracts()
            if c.get("symbol") and str(c.get("isRwa") or "").strip().upper() == "YES"
        )

    def funding_rate_history(
        self,
        symbol: str,
        *,
        page_size: int = 100,
        page_no: int = 1,
    ) -> list[dict[str, Any]]:
        return (
            self._request(
                "GET",
                EP_FUNDING_HISTORY,
                params={
                    "symbol": symbol,
                    "productType": self.product_type,
                    "pageSize": int(page_size),
                    "pageNo": int(page_no),
                },
            )
            or []
        )

    # -- Private Account, Position, & Order Endpoints -------------------------

    def require_credentials(self) -> None:
        if not (self._key and self._secret and self._pass):
            raise BitgetError("缺少 Bitget 凭证(键名见 secrets_loader;值不回显)")

    def balance(self, margin_coin: str = _DEFAULT_MARGIN_COIN) -> dict[str, Any]:
        self.require_credentials()
        data = self._request("GET", EP_ACCOUNTS, signed=True, params={"productType": self.product_type})
        rows = data if isinstance(data, list) else [data]
        row = next((r for r in rows or [] if r.get("marginCoin") == margin_coin), (rows or [{}])[0]) or {}
        return {
            "available": float(row.get("available") or 0.0),
            "equity": float(row.get("usdtEquity", row.get("equity")) or 0.0),
            "unrealized_pl": float(row.get("unrealizedPL") or 0.0),
            "raw_keys": sorted(row.keys()),
        }

    def account_bills(
        self,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        id_less_than: str | None = None,
        business_type: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        self.require_credentials()
        params: dict[str, Any] = {"productType": self.product_type, "limit": int(limit)}
        if start_ms is not None:
            params["startTime"] = int(start_ms)
        if end_ms is not None:
            params["endTime"] = int(end_ms)
        if id_less_than is not None:
            params["idLessThan"] = str(id_less_than)
        if business_type is not None:
            params["businessType"] = str(business_type)
        data = self._request("GET", EP_ACCOUNT_BILLS, signed=True, params=params)
        return data if isinstance(data, dict) else {"bills": data or []}

    def positions(self) -> list[dict[str, Any]]:
        self.require_credentials()
        data = self._request("GET", EP_ALL_POSITION, signed=True, params={"productType": self.product_type}) or []
        out: list[dict[str, Any]] = []
        for p in data:
            side = str(p.get("holdSide") or "").lower()
            qty = float(p.get("total") or 0.0)
            if qty <= 0.0:
                continue
            out.append({
                "symbol": str(p.get("symbol")),
                "direction": +1 if side == "long" else (-1 if side == "short" else 0),
                "qty": qty,
                "entry_price": float(p.get("openPriceAvg") or 0.0),
                "mark_price": float(p.get("markPrice") or 0.0),
                "unrealized_pl": float(p.get("unrealizedPL") or 0.0),
                "leverage": float(p.get("leverage") or 0.0),
            })
        return out

    def position_mode(self, symbol: str) -> str:
        self.require_credentials()
        data = self._request(
            "GET",
            EP_ACCOUNT_ONE,
            signed=True,
            params={"symbol": symbol, "marginCoin": _DEFAULT_MARGIN_COIN, "productType": self.product_type},
        )
        row = data[0] if isinstance(data, list) and data else (data or {})
        return str(row.get("posMode") or "")

    def set_leverage(
        self,
        symbol: str,
        leverage: int,
        hold_side: str | None = None,
    ) -> dict[str, Any]:
        self.require_credentials()
        body: dict[str, Any] = {
            "symbol": symbol,
            "productType": self.product_type,
            "marginCoin": _DEFAULT_MARGIN_COIN,
            "leverage": str(int(leverage)),
        }
        if hold_side:
            body["holdSide"] = hold_side
        return self._request("POST", EP_SET_LEVERAGE, signed=True, body=body) or {}

    def _place_order(
        self,
        symbol: str,
        *,
        order_type: str,
        side: str,
        size: float,
        client_oid: str,
        price: float | None = None,
        force: str | None = None,
        trade_side: str | None = None,
        preset_stop_loss: float | None = None,
    ) -> dict[str, Any]:
        self.require_credentials()
        body: dict[str, Any] = {
            "symbol": symbol,
            "productType": self.product_type,
            "marginMode": "crossed",
            "marginCoin": _DEFAULT_MARGIN_COIN,
            "size": _fmt_decimal(size),
            "side": side,
            "orderType": order_type,
            "clientOid": client_oid,
        }
        if price is not None:
            body["price"] = _fmt_decimal(price)
        if force:
            body["force"] = force
        if trade_side:
            body["tradeSide"] = trade_side
        if preset_stop_loss is not None:
            body["presetStopLossPrice"] = _fmt_decimal(preset_stop_loss)
            body["presetStopLossTriggerType"] = "mark_price"
        return self._request("POST", EP_PLACE_ORDER, signed=True, body=body) or {}

    def place_limit_order(
        self,
        symbol: str,
        *,
        side: str,
        size: float,
        price: float,
        client_oid: str,
        trade_side: str | None = None,
        preset_stop_loss: float | None = None,
    ) -> dict[str, Any]:
        """Place a GTC limit order (``tradeSide`` provided under ``hedge_mode``)."""
        return self._place_order(
            symbol,
            order_type="limit",
            side=side,
            size=size,
            price=price,
            force="gtc",
            client_oid=client_oid,
            trade_side=trade_side,
            preset_stop_loss=preset_stop_loss,
        )

    def place_market_order(
        self,
        symbol: str,
        *,
        side: str,
        size: float,
        client_oid: str,
        trade_side: str | None = None,
        preset_stop_loss: float | None = None,
    ) -> dict[str, Any]:
        """Place a market order (``tradeSide`` provided under ``hedge_mode``)."""
        return self._place_order(
            symbol,
            order_type="market",
            side=side,
            size=size,
            client_oid=client_oid,
            trade_side=trade_side,
            preset_stop_loss=preset_stop_loss,
        )

    def place_tpsl(
        self,
        symbol: str,
        *,
        plan_type: str,
        trigger_price: float,
        hold_side: str,
        client_oid: str,
        trigger_type: str = "mark_price",
    ) -> dict[str, Any]:
        """Place a native position-level TPSL order (only ``pos_loss`` / ``pos_profit``)."""
        self.require_credentials()
        if plan_type not in ("pos_loss", "pos_profit"):
            raise ValueError(f"place_tpsl 只接受仓位级 pos_loss/pos_profit,收到 {plan_type!r}")
        body = {
            "symbol": symbol,
            "productType": self.product_type,
            "marginCoin": _DEFAULT_MARGIN_COIN,
            "planType": plan_type,
            "triggerPrice": _fmt_decimal(trigger_price),
            "triggerType": trigger_type,
            "executePrice": "0",
            "holdSide": hold_side,
            "clientOid": client_oid,
        }
        return self._request("POST", EP_PLACE_TPSL, signed=True, body=body) or {}

    def place_stop_loss(
        self,
        symbol: str,
        *,
        trigger_price: float,
        hold_side: str,
        client_oid: str,
        trigger_type: str = "mark_price",
    ) -> dict[str, Any]:
        return self.place_tpsl(
            symbol,
            plan_type="pos_loss",
            trigger_price=trigger_price,
            hold_side=hold_side,
            client_oid=client_oid,
            trigger_type=trigger_type,
        )

    def place_take_profit(
        self,
        symbol: str,
        *,
        trigger_price: float,
        hold_side: str,
        client_oid: str,
        trigger_type: str = "mark_price",
    ) -> dict[str, Any]:
        return self.place_tpsl(
            symbol,
            plan_type="pos_profit",
            trigger_price=trigger_price,
            hold_side=hold_side,
            client_oid=client_oid,
            trigger_type=trigger_type,
        )

    def modify_stop_loss(
        self,
        symbol: str,
        *,
        order_id: str,
        trigger_price: float,
    ) -> dict[str, Any]:
        """Amend position-level stop-loss without cancelling existing protection."""
        self.require_credentials()
        return (
            self._request(
                "POST",
                EP_MODIFY_TPSL,
                signed=True,
                body={
                    "symbol": symbol,
                    "productType": self.product_type,
                    "marginCoin": _DEFAULT_MARGIN_COIN,
                    "orderId": str(order_id),
                    "triggerPrice": _fmt_decimal(trigger_price),
                    "triggerType": "mark_price",
                    "executePrice": "0",
                    "size": "",
                },
            )
            or {}
        )

    def place_partial_take_profit(
        self,
        symbol: str,
        *,
        trigger_price: float,
        size: float,
        hold_side: str,
        client_oid: str,
    ) -> dict[str, Any]:
        """Place fixed-quantity partial take-profit plan executing at market on last-price touch."""
        self.require_credentials()
        if size <= 0.0:
            raise ValueError("take-profit size must be positive")
        return (
            self._request(
                "POST",
                EP_PLACE_TPSL,
                signed=True,
                body={
                    "symbol": symbol,
                    "productType": self.product_type,
                    "marginCoin": _DEFAULT_MARGIN_COIN,
                    "planType": "profit_plan",
                    "triggerPrice": _fmt_decimal(trigger_price),
                    "triggerType": "fill_price",
                    "executePrice": "0",
                    "holdSide": hold_side,
                    "size": _fmt_decimal(size),
                    "clientOid": client_oid,
                },
            )
            or {}
        )

    def tpsl_order_history(self, symbol: str, order_id: str) -> list[dict[str, Any]]:
        self.require_credentials()
        data = (
            self._request(
                "GET",
                EP_PLAN_HISTORY,
                signed=True,
                params={
                    "symbol": symbol,
                    "productType": self.product_type,
                    "planType": "profit_loss",
                    "orderId": str(order_id),
                },
            )
            or {}
        )
        return (data.get("entrustedList") or []) if isinstance(data, dict) else (data or [])

    def cancel_order(self, symbol: str, order_id: str) -> dict[str, Any]:
        self.require_credentials()
        return (
            self._request(
                "POST",
                EP_CANCEL_ORDER,
                signed=True,
                body={"symbol": symbol, "productType": self.product_type, "orderId": str(order_id)},
            )
            or {}
        )

    def cancel_tpsl_order(self, symbol: str, order_id: str) -> dict[str, Any]:
        """Cancel a resting TPSL order via ``orderIdList``."""
        self.require_credentials()
        return (
            self._request(
                "POST",
                EP_CANCEL_PLAN,
                signed=True,
                body={
                    "symbol": symbol,
                    "productType": self.product_type,
                    "orderIdList": [{"orderId": str(order_id)}],
                },
            )
            or {}
        )

    def cancel_plan_order(
        self,
        symbol: str,
        order_id: str,
        plan_type: str = "loss_plan",
    ) -> dict[str, Any]:
        """Cancel a legacy single-orderId plan order (e.g. ``loss_plan``)."""
        self.require_credentials()
        return (
            self._request(
                "POST",
                EP_CANCEL_PLAN,
                signed=True,
                body={
                    "symbol": symbol,
                    "productType": self.product_type,
                    "marginCoin": _DEFAULT_MARGIN_COIN,
                    "orderId": str(order_id),
                    "planType": str(plan_type),
                },
            )
            or {}
        )

    def orders_pending(self, symbol: str | None = None) -> list[dict[str, Any]]:
        self.require_credentials()
        params: dict[str, Any] = {"productType": self.product_type}
        if symbol:
            params["symbol"] = symbol
        return self._request("GET", EP_ORDERS_PENDING, signed=True, params=params) or []

    def tpsl_orders_pending(self, symbol: str | None = None) -> list[dict[str, Any]]:
        self.require_credentials()
        params: dict[str, Any] = {"productType": self.product_type, "planType": "profit_loss"}
        if symbol:
            params["symbol"] = symbol
        return self._request("GET", EP_PLAN_PENDING, signed=True, params=params) or []

    def recent_fills(self, symbol: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        self.require_credentials()
        params: dict[str, Any] = {"productType": self.product_type, "limit": int(limit)}
        if symbol:
            params["symbol"] = symbol
        return self._request("GET", EP_FILLS, signed=True, params=params) or []

    def order_detail(self, symbol: str, order_id: str) -> dict[str, Any]:
        self.require_credentials()
        data = self._request(
            "GET",
            EP_ORDER_DETAIL,
            signed=True,
            params={"symbol": symbol, "productType": self.product_type, "orderId": str(order_id)},
        )
        if isinstance(data, list):
            return data[0] if data else {}
        return data or {}


__all__ = [
    "BASE_URL",
    "ERR_DUPLICATE_OID",
    "ERR_INSUFFICIENT_POS",
    "ERR_INVALID_SCALE",
    "ERR_INVALID_SIGN",
    "ERR_INVALID_TIMESTAMP",
    "ERR_MIN_ORDER_SIZE",
    "ERR_NO_POSITION",
    "ERR_TIMESTAMP_EXPIRED",
    "PRODUCT_TYPE",
    "UNIVERSE_MIN_USDT_VOLUME_24H",
    "BitgetError",
    "BitgetLiveClient",
]
