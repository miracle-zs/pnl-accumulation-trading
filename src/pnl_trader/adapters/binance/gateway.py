"""Binance USDⓈ-M Futures REST adapter.

This adapter is deliberately constructed with an injected ``httpx.AsyncClient``.
The caller owns its lifetime and supplies API credentials; no request is
made merely by constructing the gateway.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from collections import deque
from decimal import Decimal, InvalidOperation
from typing import Callable, Mapping
from urllib.parse import urlencode

import httpx

from ...application.errors import (
    ExchangeAccessError,
    ExchangeOperationError,
    ExchangeResponseError,
    InstrumentRulesUnavailableError,
    UnsupportedLeverageError,
)
from ...application.models import (
    AccountSnapshot,
    ExchangeInstrument,
    ExchangeOrderSnapshot,
    ExchangeOrderStatus,
    ExchangePosition,
    InstrumentRules,
    MarketOrderRequest,
    MarketQuantityRules,
    OrderSide,
    SubmissionCertainty,
    SubmissionResult,
)
from ...clock import current_epoch_ms
from ...domain.models import TradeFillRecord, ZERO


BINANCE_USDM_FUTURES_URL = "https://fapi.binance.com"
BINANCE_RECV_WINDOW_MS = 5_000
EXCHANGE_INFO_CACHE_TTL_MS = 14 * 60 * 1_000
ORDER_SUBMISSION_LIMIT_10S = 299
ORDER_SUBMISSION_LIMIT_1M = 1_199
ORDER_SUBMISSION_WINDOW_10S_SECONDS = 10.0
ORDER_SUBMISSION_WINDOW_1M_SECONDS = 60.0
ORDER_WINDOW_WAKE_MARGIN_SECONDS = 0.01
REQUEST_WEIGHT_PAUSE_AT_1M = 1_800
REQUEST_WEIGHT_PAUSE_SECONDS = 60.0
ORDER_FILL_RECONCILIATION_RETRY_DELAYS_SECONDS = (0.25, 0.5, 1.0)
logger = logging.getLogger(__name__)


class BinanceApiError(ExchangeOperationError):
    def __init__(self, status_code: int, code: int, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(f"HTTP {status_code}; code={code}; {message}")

    @property
    def execution_unknown(self) -> bool:
        if self.status_code in {418, 429}:
            return False
        if self.code in {-1003, -1008}:
            return False
        if self.status_code == 503:
            message = self.message.lower()
            if "service unavailable" in message or "internal error; unable to process" in message:
                return False
            return True
        if self.code in {-1000, -1001, -1006, -1007, -1016}:
            return True
        return (
            self.status_code == 408
            or self.status_code >= 500
        )


class BinanceProtocolError(ExchangeResponseError):
    """The exchange response could not be interpreted safely."""


class BinanceFuturesGateway:
    """ExchangeGatewayPort implementation for one-way USDⓈ-M futures."""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        api_key: str,
        api_secret: str,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        if not api_key or not api_secret:
            raise ValueError("api_key and api_secret must not be empty")
        self._client = client
        self._api_key = api_key
        self._api_secret = api_secret.encode("utf-8")
        self._clock_ms = current_epoch_ms if clock_ms is None else clock_ms
        self._exchange_info_cache: tuple[int, tuple[ExchangeInstrument, ...]] | None = None
        self._exchange_info_by_symbol: dict[str, ExchangeInstrument] = {}
        self._orders_in_last_10_seconds: deque[float] = deque()
        self._orders_in_last_minute: deque[float] = deque()
        self._request_weight_pause_until = 0.0

    async def set_leverage(self, symbol: str, leverage: int) -> int:
        """Set initial leverage and return Binance's confirmed setting."""

        try:
            payload = await self._request_json(
                "POST",
                "/fapi/v1/leverage",
                params={"symbol": symbol, "leverage": str(leverage)},
                signed=True,
            )
        except BinanceApiError as exc:
            if exc.code != -4028:
                raise
            raise UnsupportedLeverageError(symbol, leverage, str(exc)) from exc

        if not isinstance(payload, dict):
            raise BinanceProtocolError("leverage response must be an object")
        if payload["symbol"] != symbol:
            raise BinanceProtocolError("leverage response does not match the requested symbol")
        actual_leverage = _integer(payload["leverage"], "leverage")
        if actual_leverage != leverage:
            raise BinanceProtocolError(
                f"Binance confirmed {actual_leverage}x for {symbol}, requested {leverage}x"
            )
        return actual_leverage

    async def get_instrument_rules(self, symbol: str) -> InstrumentRules:
        await self.get_exchange_info_snapshot()
        instrument = self._exchange_info_by_symbol.get(symbol)
        if instrument is None:
            raise InstrumentRulesUnavailableError(
                f"exchangeInfo does not contain {symbol}"
            )
        if instrument.rules is None:
            raise InstrumentRulesUnavailableError(
                f"exchangeInfo does not contain usable market rules for {symbol}"
            )
        return instrument.rules

    async def get_exchange_info_snapshot(self) -> tuple[ExchangeInstrument, ...]:
        """Fetch the complete symbol catalog, preserving rows with unusable order filters."""

        now_ms = self._clock_ms()
        cached = self._exchange_info_cache
        if cached is not None and now_ms - cached[0] < EXCHANGE_INFO_CACHE_TTL_MS:
            return cached[1]

        payload = await self._request_json("GET", "/fapi/v1/exchangeInfo")
        if not isinstance(payload, dict):
            raise BinanceProtocolError("exchangeInfo response must be an object")
        symbols = payload["symbols"]
        if not isinstance(symbols, list):
            raise BinanceProtocolError("exchangeInfo response is missing its symbols list")
        if not symbols:
            raise BinanceProtocolError("exchangeInfo returned an empty symbols list")

        instruments: list[ExchangeInstrument] = []
        for index, row in enumerate(symbols):
            if not isinstance(row, dict):
                raise BinanceProtocolError(f"exchangeInfo row {index} must be an object")
            symbol = _required_text(row["symbol"], "symbol")
            quote_asset = _required_text(row["quoteAsset"], "quoteAsset")
            margin_asset = _required_text(row["marginAsset"], "marginAsset")
            contract_type = _required_text(row["contractType"], "contractType")
            status = _required_text(row["status"], "status")
            raw_underlying_type = row["underlyingType"]
            if not isinstance(raw_underlying_type, str):
                raise BinanceProtocolError(
                    f"exchangeInfo row {index} has invalid underlyingType"
                )
            underlying_type = raw_underlying_type
            raw_underlying_sub_types = row["underlyingSubType"]
            if not isinstance(raw_underlying_sub_types, list) or any(
                not isinstance(value, str) or not value
                for value in raw_underlying_sub_types
            ):
                raise BinanceProtocolError(
                    f"exchangeInfo row {index} has invalid underlyingSubType"
                )
            is_target_underlying = (
                underlying_type in {"COIN", "INDEX"}
                or "RWA" in raw_underlying_sub_types
            )
            needs_rules = (
                quote_asset == "USDT"
                and margin_asset == "USDT"
                and contract_type == "PERPETUAL"
                and status in {"TRADING", "PRE_DELIVERING"}
                and is_target_underlying
            )
            rules = (
                _parse_instrument_rules(
                    row,
                    symbol=symbol,
                    contract_type=contract_type,
                    status=status,
                    quote_asset=quote_asset,
                    margin_asset=margin_asset,
                )
                if needs_rules
                else None
            )
            instruments.append(
                ExchangeInstrument(
                    symbol=symbol,
                    quote_asset=quote_asset,
                    margin_asset=margin_asset,
                    contract_type=contract_type,
                    status=status,
                    underlying_type=underlying_type,
                    underlying_sub_types=tuple(raw_underlying_sub_types),
                    rules=rules,
                )
            )

        result = tuple(instruments)
        self._exchange_info_by_symbol = {item.symbol: item for item in result}
        self._exchange_info_cache = (now_ms, result)
        return result

    async def get_latest_prices(self) -> dict[str, Decimal]:
        """Fetch the latest market prices for all USDⓈ-M symbols in one request."""

        payload = await self._request_json(
            "GET",
            "/fapi/v2/ticker/price",
        )
        if not isinstance(payload, list):
            raise BinanceProtocolError("ticker price response must be a list")
        prices: dict[str, Decimal] = {}
        for row in payload:
            if not isinstance(row, dict):
                raise BinanceProtocolError("ticker price row must be an object")
            symbol = _required_text(row["symbol"], "symbol")
            if symbol in prices:
                raise BinanceProtocolError("ticker price response contains duplicate symbols")
            price = _decimal(row["price"], "price")
            if price <= ZERO:
                raise BinanceProtocolError("ticker price must be positive")
            prices[symbol] = price
        if not prices:
            raise BinanceProtocolError("ticker price response must not be empty")
        return prices

    async def get_position_snapshot(self) -> tuple[ExchangePosition, ...]:
        """Fetch position quantities for all USDⓈ-M symbols."""

        payload = await self._request_json(
            "GET",
            "/fapi/v3/positionRisk",
            signed=True,
        )
        if not isinstance(payload, list):
            raise BinanceProtocolError("positionRisk response must be a list")
        positions: list[ExchangePosition] = []
        for index, row in enumerate(payload):
            if not isinstance(row, dict):
                raise BinanceProtocolError(f"positionRisk row {index} must be an object")
            symbol = _required_text(row["symbol"], f"positionRisk row {index} symbol")
            position_side = _required_text(
                row["positionSide"], f"positionRisk row {index} positionSide"
            )
            positions.append(
                ExchangePosition(
                    symbol=symbol,
                    position_side=position_side,
                    position_amt=_decimal(row["positionAmt"], "positionAmt"),
                )
            )
        return tuple(positions)

    async def get_account_snapshot(self) -> AccountSnapshot:
        """Fetch account values for the dashboard in one request."""

        payload = await self._request_json(
            "GET",
            "/fapi/v3/account",
            signed=True,
        )
        if not isinstance(payload, dict):
            raise BinanceProtocolError("account response must be an object")
        positions = payload["positions"]
        if not isinstance(positions, list):
            raise BinanceProtocolError("account response must contain positions")
        notionals = []
        for row in positions:
            if not isinstance(row, dict):
                raise BinanceProtocolError("account position must be an object")
            notionals.append(abs(_decimal(row["notional"], "notional")))
        return AccountSnapshot(
            equity=_decimal(payload["totalMarginBalance"], "totalMarginBalance"),
            unrealized_pnl=_decimal(payload["totalUnrealizedProfit"], "totalUnrealizedProfit"),
            available_balance=_decimal(payload["availableBalance"], "availableBalance"),
            position_notional=sum(notionals, ZERO),
        )

    async def submit_market_order(self, request: MarketOrderRequest) -> SubmissionResult:
        params = {
            "symbol": request.symbol,
            "side": request.side,
            "type": "MARKET",
            "quantity": format(request.quantity, "f"),
            "newClientOrderId": request.client_order_id,
            "reduceOnly": str(request.side == "SELL").lower(),
            "newOrderRespType": "RESULT",
        }
        logger.info(
            "submitting market order: symbol=%s side=%s quantity=%s",
            request.symbol, request.side, params["quantity"],
        )
        try:
            payload = await self._request_json(
                "POST",
                "/fapi/v1/order",
                params=params,
                signed=True,
            )
            order = (
                None if isinstance(payload, dict) and "cumQuote" not in payload
                else _parse_order_snapshot(payload)
            )
        except ExchangeAccessError:
            raise
        except BinanceApiError as exc:
            certainty = (
                SubmissionCertainty.UNKNOWN
                if exc.execution_unknown
                else SubmissionCertainty.REJECTED
            )
            return SubmissionResult(certainty, detail=str(exc))
        except ExchangeOperationError as exc:
            return SubmissionResult(
                SubmissionCertainty.UNKNOWN,
                detail=f"submit result could not be confirmed ({exc}); lookup required",
            )
        except BinanceProtocolError as exc:
            return SubmissionResult(
                SubmissionCertainty.UNKNOWN,
                detail=f"submit response could not be confirmed ({exc}); lookup required",
            )

        if order is None or order.status is ExchangeOrderStatus.NEW:
            last_lookup_error: Exception | None = None
            for delay in (None, *ORDER_FILL_RECONCILIATION_RETRY_DELAYS_SECONDS):
                if delay is not None:
                    await asyncio.sleep(delay)
                try:
                    looked_up = await self.lookup_order(
                        request.symbol, request.client_order_id
                    )
                except BinanceProtocolError as exc:
                    last_lookup_error = exc
                    continue
                except (
                    ExchangeAccessError,
                    ExchangeOperationError,
                    ExchangeResponseError,
                    TimeoutError,
                ) as exc:
                    if order is not None:
                        break
                    return SubmissionResult(
                        SubmissionCertainty.UNKNOWN,
                        detail=f"submit response requires order lookup ({type(exc).__name__})",
                    )
                if looked_up is not None:
                    order = looked_up
                    last_lookup_error = None
                    if order.status is not ExchangeOrderStatus.NEW:
                        break
            if order is None:
                detail = (
                    f"submit response requires order lookup ({type(last_lookup_error).__name__})"
                    if last_lookup_error is not None
                    else "submit response requires order lookup; order not found"
                )
                return SubmissionResult(
                    SubmissionCertainty.UNKNOWN,
                    detail=detail,
                )

        if order.status is ExchangeOrderStatus.REJECTED:
            return SubmissionResult(
                SubmissionCertainty.REJECTED,
                detail="exchange returned a REJECTED order status",
            )
        return SubmissionResult(SubmissionCertainty.ACCEPTED, order=order)

    async def reserve_order_submission(self) -> None:
        """Keep this account below both Binance new-order rate limits."""

        while True:
            await self._wait_for_request_weight_capacity()
            now = time.monotonic()
            while (
                self._orders_in_last_10_seconds
                and now - self._orders_in_last_10_seconds[0]
                >= ORDER_SUBMISSION_WINDOW_10S_SECONDS
            ):
                self._orders_in_last_10_seconds.popleft()
            while (
                self._orders_in_last_minute
                and now - self._orders_in_last_minute[0]
                >= ORDER_SUBMISSION_WINDOW_1M_SECONDS
            ):
                self._orders_in_last_minute.popleft()

            wait_seconds: list[float] = []
            if len(self._orders_in_last_10_seconds) >= ORDER_SUBMISSION_LIMIT_10S:
                wait_seconds.append(
                    self._orders_in_last_10_seconds[0]
                    + ORDER_SUBMISSION_WINDOW_10S_SECONDS
                    - now
                )
            if len(self._orders_in_last_minute) >= ORDER_SUBMISSION_LIMIT_1M:
                wait_seconds.append(
                    self._orders_in_last_minute[0]
                    + ORDER_SUBMISSION_WINDOW_1M_SECONDS
                    - now
                )

            if not wait_seconds:
                self._orders_in_last_10_seconds.append(now)
                self._orders_in_last_minute.append(now)
                return

            delay = max(wait_seconds) + ORDER_WINDOW_WAKE_MARGIN_SECONDS
            logger.info(
                "Binance order rate limit reached; waiting %.2f seconds "
                "(last_10s=%d, last_1m=%d)",
                delay,
                len(self._orders_in_last_10_seconds),
                len(self._orders_in_last_minute),
            )
            await asyncio.sleep(delay)

    async def _wait_for_request_weight_capacity(self) -> None:
        delay = self._request_weight_pause_until - time.monotonic()
        if delay > 0:
            logger.info(
                "Binance IP request weight is high; waiting %.2f seconds",
                delay,
            )
            await asyncio.sleep(delay)

    async def lookup_order(
        self,
        symbol: str,
        client_order_id: str,
    ) -> ExchangeOrderSnapshot | None:
        try:
            payload = await self._request_json(
                "GET",
                "/fapi/v1/order",
                params={"symbol": symbol, "origClientOrderId": client_order_id},
                signed=True,
            )
        except BinanceApiError as exc:
            if exc.code == -2013:
                return None
            raise
        if not isinstance(payload, dict):
            raise BinanceProtocolError("query order response must be an object")
        if payload["symbol"] != symbol or payload["clientOrderId"] != client_order_id:
            raise BinanceProtocolError("query order response does not match the requested order")
        return _parse_order_snapshot(payload)

    async def list_order_fills(
        self,
        symbol: str,
        order_snapshot: ExchangeOrderSnapshot,
        order_side: OrderSide,
    ) -> tuple[TradeFillRecord, ...]:
        order_id = order_snapshot.exchange_order_id
        params = {"symbol": symbol, "orderId": order_id, "limit": "1000"}
        for attempt in range(len(ORDER_FILL_RECONCILIATION_RETRY_DELAYS_SECONDS) + 1):
            payload = await self._request_json(
                "GET",
                "/fapi/v1/userTrades",
                params=params,
                signed=True,
            )
            if not isinstance(payload, list):
                raise BinanceProtocolError("userTrades response must be a list")
            fills = tuple(
                _parse_trade_fill(row, symbol, order_side, order_id)
                for row in payload
            )
            total_qty = sum((fill.qty for fill in fills), ZERO)
            total_quote = sum((fill.price * fill.qty for fill in fills), ZERO)
            reconciles = (
                total_qty == order_snapshot.executed_qty
                and total_quote == order_snapshot.cumulative_quote
            )
            if reconciles:
                return fills
            if attempt == len(ORDER_FILL_RECONCILIATION_RETRY_DELAYS_SECONDS):
                raise BinanceProtocolError(
                    "userTrades do not reconcile with the order totals"
                )
            await asyncio.sleep(
                ORDER_FILL_RECONCILIATION_RETRY_DELAYS_SECONDS[attempt]
            )

    async def list_symbol_fills(
        self,
        symbol: str,
        *,
        limit: int = 1000,
    ) -> tuple[TradeFillRecord, ...]:
        """Fetch recent executed fills for one symbol regardless of order origin."""

        payload = await self._request_json(
            "GET",
            "/fapi/v1/userTrades",
            params={"symbol": symbol, "limit": str(limit)},
            signed=True,
        )
        if not isinstance(payload, list):
            raise BinanceProtocolError("userTrades response must be a list")
        return tuple(
            _parse_trade_fill(row, symbol, None, None)
            for row in payload
        )

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        signed: bool = False,
    ) -> object:
        """Send a REST request and validate its JSON response.

        Idempotent reads retry transport failures, server errors, and rate limits
        three times with exponential backoff. Order submissions are never retried
        here: after a transport failure their exchange outcome must be looked up
        by client order ID before the system can decide what to do next.
        """

        request_params = dict(params or {})
        read_only = method == "GET"
        max_attempts = 4 if read_only else 1
        headers = {"Accept": "application/json"}
        if signed:
            headers["X-MBX-APIKEY"] = self._api_key

        for attempt in range(max_attempts):
            if not (method == "POST" and path == "/fapi/v1/order"):
                await self._wait_for_request_weight_capacity()
            attempt_params = dict(request_params)
            if signed:
                attempt_params["timestamp"] = str(self._clock_ms())
                attempt_params["recvWindow"] = str(BINANCE_RECV_WINDOW_MS)
                encoded = urlencode(attempt_params)
                signature = hmac.new(
                    self._api_secret,
                    encoded.encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                url = f"{BINANCE_USDM_FUTURES_URL}{path}?{encoded}&signature={signature}"
                attempt_params = None
            else:
                url = f"{BINANCE_USDM_FUTURES_URL}{path}"

            try:
                response = await self._client.request(
                    method,
                    url,
                    params=attempt_params,
                    headers=headers,
                )
            except httpx.TransportError as exc:
                if attempt + 1 >= max_attempts:
                    raise ExchangeOperationError(
                        f"Binance {method} {path} transport failed after "
                        f"{attempt + 1} attempts ({type(exc).__name__})"
                    ) from exc
                await asyncio.sleep(1 << attempt)
                continue

            used_weight = response.headers.get("X-MBX-USED-WEIGHT-1M")
            if path != "/fapi/v2/ticker/price" and used_weight is not None:
                observed_weight = int(used_weight)
                if observed_weight >= REQUEST_WEIGHT_PAUSE_AT_1M:
                    self._request_weight_pause_until = max(
                        self._request_weight_pause_until,
                        time.monotonic() + REQUEST_WEIGHT_PAUSE_SECONDS,
                    )
            if used_weight is not None:
                logger.debug(
                    "Binance request usage: path=%s status=%s used_weight_1m=%s order_count_1m=%s",
                    path,
                    response.status_code,
                    used_weight,
                    response.headers.get("X-MBX-ORDER-COUNT-1M"),
                )
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                try:
                    pause_seconds = (
                        float(retry_after)
                        if retry_after is not None
                        else REQUEST_WEIGHT_PAUSE_SECONDS
                    )
                    if pause_seconds <= 0:
                        pause_seconds = REQUEST_WEIGHT_PAUSE_SECONDS
                except ValueError:
                    pause_seconds = REQUEST_WEIGHT_PAUSE_SECONDS
                self._request_weight_pause_until = max(
                    self._request_weight_pause_until,
                    time.monotonic() + pause_seconds,
                )
                logger.warning(
                    "Binance rate limit response: path=%s used_weight_1m=%s order_count_1m=%s retry_after=%s",
                    path,
                    used_weight,
                    response.headers.get("X-MBX-ORDER-COUNT-1M"),
                    response.headers.get("Retry-After"),
                )

            retryable_response = response.status_code == 429 or response.status_code >= 500
            if read_only and retryable_response and attempt + 1 < max_attempts:
                if response.status_code == 429:
                    continue
                delay_seconds = 1 << attempt
                await asyncio.sleep(delay_seconds)
                continue
            break

        if response.status_code in {401, 403, 418}:
            raise ExchangeAccessError(
                f"Binance denied {method} {path}: HTTP {response.status_code}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise BinanceProtocolError("exchange returned a non-JSON response") from exc

        if not isinstance(payload, dict):
            if response.status_code >= 400:
                raise BinanceProtocolError("error response must be an object")
            return payload
        if "code" in payload:
            code = payload["code"]
            if isinstance(code, bool) or not isinstance(code, int):
                raise BinanceProtocolError("code is not an integer")
            if code in {-1002, -1022, -2014, -2015}:
                raise ExchangeAccessError(
                    f"Binance denied {method} {path}: code={code}"
                )
            if response.status_code >= 400 or code < 0:
                raise BinanceApiError(
                    response.status_code,
                    code,
                    _required_text(payload["msg"], "msg"),
                )
        elif response.status_code >= 400:
            raise BinanceProtocolError("error response is missing code")
        return payload


def _parse_instrument_rules(
    row: Mapping[str, object],
    *,
    symbol: str,
    contract_type: str,
    status: str,
    quote_asset: str,
    margin_asset: str,
) -> InstrumentRules:
    filters = row["filters"]
    if not isinstance(filters, list):
        raise BinanceProtocolError("exchangeInfo symbol is missing filters")
    by_type: dict[str, dict[str, object]] = {}
    for item in filters:
        if not isinstance(item, dict):
            raise BinanceProtocolError("exchangeInfo filter must be an object")
        filter_type = _required_text(item["filterType"], "filterType")
        if filter_type in by_type:
            raise BinanceProtocolError(
                f"{symbol} has duplicate {filter_type} filters"
            )
        by_type[filter_type] = item
    market_filter = by_type.get("MARKET_LOT_SIZE")
    if not isinstance(market_filter, dict):
        raise BinanceProtocolError(f"{symbol} has no MARKET_LOT_SIZE filter")

    min_qty = _decimal(market_filter["minQty"], "minQty")
    max_qty = _decimal(market_filter["maxQty"], "maxQty")
    step_size = _decimal(market_filter["stepSize"], "stepSize")
    notional_filter = by_type.get("MIN_NOTIONAL")
    if not isinstance(notional_filter, dict):
        raise BinanceProtocolError(f"{symbol} has no MIN_NOTIONAL filter")
    min_market_notional = _decimal(notional_filter["notional"], "notional")

    return InstrumentRules(
        symbol=symbol,
        contract_type=contract_type,
        status=status,
        quote_asset=quote_asset,
        margin_asset=margin_asset,
        market_quantity=MarketQuantityRules(
            min_qty=min_qty,
            max_qty=max_qty,
            step_size=step_size,
        ),
        min_market_notional=min_market_notional,
    )


def _parse_order_snapshot(payload: object) -> ExchangeOrderSnapshot:
    if not isinstance(payload, dict):
        raise BinanceProtocolError("order response must be an object")
    raw_status = _required_text(payload["status"], "status")
    try:
        status = ExchangeOrderStatus(raw_status)
    except ValueError as exc:
        raise BinanceProtocolError(f"unsupported order status {raw_status!r}") from exc
    executed_qty = _decimal(payload["executedQty"], "executedQty")
    cumulative_quote = _decimal(payload["cumQuote"], "cumQuote")
    exchange_order_id = str(_integer(payload["orderId"], "orderId"))
    try:
        return ExchangeOrderSnapshot(
            status=status,
            executed_qty=executed_qty,
            cumulative_quote=cumulative_quote,
            exchange_order_id=exchange_order_id,
        )
    except ValueError as exc:
        raise BinanceProtocolError(str(exc)) from exc


def _parse_trade_fill(
    row: Mapping[str, object],
    symbol: str,
    order_side: OrderSide | None,
    expected_order_id: str | None,
) -> TradeFillRecord:
    if not isinstance(row, dict):
        raise BinanceProtocolError("userTrades row must be an object")
    exchange_order_id = str(_integer(row["orderId"], "orderId"))
    if expected_order_id is not None and exchange_order_id != expected_order_id:
        raise BinanceProtocolError("userTrades returned a fill for a different order")
    side = _required_text(row["side"], "side")
    if side not in {"BUY", "SELL"}:
        raise BinanceProtocolError(f"unsupported userTrades fill side {side!r}")
    if order_side is not None and side != order_side:
        raise BinanceProtocolError("userTrades fill side does not match its order")
    trade_symbol = row["symbol"]
    if trade_symbol != symbol:
        raise BinanceProtocolError("userTrades returned a fill for a different symbol")
    commission_asset = _required_text(row["commissionAsset"], "commissionAsset")
    return TradeFillRecord(
        symbol=symbol,
        exchange_trade_id=str(_integer(row["id"], "id")),
        side=side,
        price=_decimal(row["price"], "price"),
        qty=_decimal(row["qty"], "qty"),
        realized_pnl=_decimal(row["realizedPnl"], "realizedPnl"),
        commission=_decimal(row["commission"], "commission"),
        commission_asset=commission_asset,
        traded_at_ms=_integer(row["time"], "time"),
    )


def _decimal(value: object, field: str) -> Decimal:
    if not isinstance(value, str) or not value:
        raise BinanceProtocolError(f"{field} must be a decimal string")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise BinanceProtocolError(f"{field} is not a decimal value") from exc
    if not result.is_finite():
        raise BinanceProtocolError(f"{field} is not finite")
    return result


def _required_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise BinanceProtocolError(f"{field} must be a non-empty string")
    return value


def _integer(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BinanceProtocolError(f"{field} is not an integer")
    if value < 0:
        raise BinanceProtocolError(f"{field} must be non-negative")
    return value
