"""Binance REST contract tests using an in-memory HTTP transport."""

from __future__ import annotations

import hashlib
import hmac
from decimal import Decimal
from urllib.parse import parse_qsl
import unittest
from unittest.mock import AsyncMock, call, patch

import httpx

from pnl_trader.adapters.binance.gateway import BinanceFuturesGateway, BinanceProtocolError
from pnl_trader.application.models import (
    ExchangeOrderStatus,
    MarketOrderRequest,
    SubmissionCertainty,
)


class BinanceGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_submit_result_without_cumulative_quote_queries_confirmed_order(self) -> None:
        requests = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request.method)
            payload = {"symbol": "BTCUSDT", "clientOrderId": "test-close",
                       "orderId": 123, "status": "FILLED", "executedQty": "0.01"}
            if request.method == "GET":
                payload["cumQuote"] = "600"
            return httpx.Response(200, json=payload)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="key", api_secret="secret")
            result = await gateway.submit_market_order(MarketOrderRequest(
                symbol="BTCUSDT", side="SELL", quantity=Decimal("0.01"),
                client_order_id="test-close",
            ))
        self.assertEqual(requests, ["POST", "GET"])
        self.assertEqual(result.certainty, SubmissionCertainty.ACCEPTED)
        self.assertEqual(result.order.cumulative_quote, Decimal("600"))

    async def test_missing_submit_quote_and_unavailable_lookup_stays_unknown(self) -> None:
        requests: list[str] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request.method)
            if request.method == "POST":
                return httpx.Response(200, json={"orderId": 123, "status": "FILLED", "executedQty": "0.01"})
            return httpx.Response(400, json={"code": -2013, "msg": "Order does not exist."})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="key", api_secret="secret")
            with patch(
                "pnl_trader.adapters.binance.gateway.asyncio.sleep",
                new_callable=AsyncMock,
            ) as sleep:
                result = await gateway.submit_market_order(MarketOrderRequest(
                    symbol="BTCUSDT", side="SELL", quantity=Decimal("0.01"),
                    client_order_id="test-close",
                ))
        self.assertEqual(result.certainty, SubmissionCertainty.UNKNOWN)
        self.assertEqual(requests, ["POST", "GET", "GET", "GET", "GET"])
        self.assertEqual(sleep.await_args_list, [call(0.25), call(0.5), call(1.0)])

    async def test_missing_submit_quote_retries_transient_not_found_and_new_status(self) -> None:
        requests: list[str] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request.method)
            if request.method == "POST":
                return httpx.Response(200, json={"orderId": 123, "status": "NEW", "executedQty": "0"})
            if len(requests) == 2:
                return httpx.Response(400, json={"code": -2013, "msg": "Order does not exist."})
            if len(requests) == 3:
                return httpx.Response(200, json={
                    "symbol": "BTCUSDT", "clientOrderId": "test-open",
                    "orderId": 123, "status": "NEW", "executedQty": "0", "cumQuote": "0",
                })
            return httpx.Response(200, json={
                "symbol": "BTCUSDT", "clientOrderId": "test-open",
                "orderId": 123, "status": "FILLED", "executedQty": "0.01", "cumQuote": "600",
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="key", api_secret="secret")
            with patch(
                "pnl_trader.adapters.binance.gateway.asyncio.sleep",
                new_callable=AsyncMock,
            ) as sleep:
                result = await gateway.submit_market_order(MarketOrderRequest(
                    symbol="BTCUSDT", side="BUY", quantity=Decimal("0.01"),
                    client_order_id="test-open",
                ))
        self.assertEqual(result.certainty, SubmissionCertainty.ACCEPTED)
        self.assertEqual(result.order.status, ExchangeOrderStatus.FILLED)
        self.assertEqual(result.order.cumulative_quote, Decimal("600"))
        self.assertEqual(requests, ["POST", "GET", "GET", "GET"])
        self.assertEqual(sleep.await_args_list, [call(0.25), call(0.5)])

    async def test_submit_with_new_status_polls_briefly_and_preserves_new_state(self) -> None:
        requests: list[str] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request.method)
            return httpx.Response(200, json={
                "symbol": "BTCUSDT", "clientOrderId": "test-open",
                "orderId": 123, "status": "NEW", "executedQty": "0", "cumQuote": "0",
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="key", api_secret="secret")
            with patch(
                "pnl_trader.adapters.binance.gateway.asyncio.sleep",
                new_callable=AsyncMock,
            ) as sleep:
                result = await gateway.submit_market_order(MarketOrderRequest(
                    symbol="BTCUSDT", side="BUY", quantity=Decimal("0.01"),
                    client_order_id="test-open",
                ))
        self.assertEqual(result.certainty, SubmissionCertainty.ACCEPTED)
        self.assertEqual(result.order.status, ExchangeOrderStatus.NEW)
        self.assertEqual(requests, ["POST", "GET", "GET", "GET", "GET"])
        self.assertEqual(sleep.await_args_list, [call(0.25), call(0.5), call(1.0)])

    async def test_missing_submit_quote_retries_transient_inconsistent_snapshot(self) -> None:
        requests: list[str] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request.method)
            if request.method == "POST":
                return httpx.Response(200, json={"orderId": 123, "status": "NEW", "executedQty": "0"})
            if len(requests) == 2:
                return httpx.Response(200, json={
                    "symbol": "VELVETUSDT", "clientOrderId": "test-reopen",
                    "orderId": 123, "status": "FILLED", "executedQty": "98", "cumQuote": "0",
                })
            return httpx.Response(200, json={
                "symbol": "VELVETUSDT", "clientOrderId": "test-reopen",
                "orderId": 123, "status": "FILLED", "executedQty": "98", "cumQuote": "9.92",
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="key", api_secret="secret")
            with patch(
                "pnl_trader.adapters.binance.gateway.asyncio.sleep",
                new_callable=AsyncMock,
            ) as sleep:
                result = await gateway.submit_market_order(MarketOrderRequest(
                    symbol="VELVETUSDT", side="BUY", quantity=Decimal("98"),
                    client_order_id="test-reopen",
                ))
        self.assertEqual(result.certainty, SubmissionCertainty.ACCEPTED)
        self.assertEqual(result.order.status, ExchangeOrderStatus.FILLED)
        self.assertEqual(result.order.cumulative_quote, Decimal("9.92"))
        self.assertEqual(requests, ["POST", "GET", "GET"])
        self.assertEqual(sleep.await_args_list, [call(0.25)])

    async def test_lookup_order_wraps_inconsistent_snapshot_as_protocol_error(self) -> None:
        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "symbol": "VELVETUSDT", "clientOrderId": "test-reopen",
                "orderId": 123, "status": "FILLED", "executedQty": "98", "cumQuote": "0",
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="key", api_secret="secret")
            with self.assertRaises(BinanceProtocolError):
                await gateway.lookup_order("VELVETUSDT", "test-reopen")

    async def test_account_snapshot_uses_position_notionals_from_one_account_request(self) -> None:
        requests = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={
                "totalMarginBalance": "1000", "totalUnrealizedProfit": "-25",
                "availableBalance": "600", "positions": [
                    {"notional": "1500"}, {"notional": "-500"},
                ],
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="test-key", api_secret="test-secret")
            snapshot = await gateway.get_account_snapshot()
        self.assertEqual(snapshot.equity, Decimal("1000"))
        self.assertEqual(snapshot.unrealized_pnl, Decimal("-25"))
        self.assertEqual(snapshot.available_balance, Decimal("600"))
        self.assertEqual(snapshot.position_notional, Decimal("2000"))
        self.assertEqual([request.url.path for request in requests], ["/fapi/v3/account"])

    async def test_account_snapshot_requires_positions(self) -> None:
        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "totalMarginBalance": "1000", "totalUnrealizedProfit": "0", "availableBalance": "600"
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="test-key", api_secret="test-secret")
            with self.assertRaises(KeyError):
                await gateway.get_account_snapshot()

    async def test_market_order_is_signed_and_uses_reduce_only_market_request(self) -> None:
        requests: list[httpx.Request] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "symbol": "BTCUSDT",
                    "orderId": 123,
                    "status": "FILLED",
                    "executedQty": "0.01",
                    "cumQuote": "600.00",
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(
                client=client,
                api_key="test-api-key",
                api_secret="test-api-secret",
                clock_ms=lambda: 1_700_000_000_000,
            )
            with self.assertLogs("pnl_trader.adapters.binance.gateway", level="INFO") as captured:
                result = await gateway.submit_market_order(
                    MarketOrderRequest(
                        symbol="BTCUSDT",
                        side="SELL",
                        quantity=Decimal("0.01"),
                        client_order_id="test-close-1",
                    )
                )

        self.assertEqual(result.certainty, SubmissionCertainty.ACCEPTED)
        self.assertEqual(result.order.status, ExchangeOrderStatus.FILLED)
        self.assertIn("symbol=BTCUSDT side=SELL quantity=0.01", captured.output[0])
        self.assertNotIn("test-api-key", captured.output[0])
        self.assertNotIn("test-api-secret", captured.output[0])
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.path, "/fapi/v1/order")
        self.assertEqual(request.headers["X-MBX-APIKEY"], "test-api-key")

        raw_query = request.url.query.decode("ascii")
        unsigned_query, signature = raw_query.rsplit("&signature=", 1)
        expected_signature = hmac.new(
            b"test-api-secret",
            unsigned_query.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(signature, expected_signature)
        parameters = dict(parse_qsl(unsigned_query))
        self.assertEqual(parameters["symbol"], "BTCUSDT")
        self.assertEqual(parameters["side"], "SELL")
        self.assertEqual(parameters["type"], "MARKET")
        self.assertEqual(parameters["quantity"], "0.01")
        self.assertEqual(parameters["reduceOnly"], "true")
        self.assertEqual(parameters["newClientOrderId"], "test-close-1")

    async def test_market_order_timeout_is_unknown_and_is_never_retried(self) -> None:
        requests: list[httpx.Request] = []

        async def timeout(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            raise httpx.ReadTimeout("response timed out", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
            gateway = BinanceFuturesGateway(
                client=client,
                api_key="test-api-key",
                api_secret="test-api-secret",
                clock_ms=lambda: 1_700_000_000_000,
            )
            result = await gateway.submit_market_order(
                MarketOrderRequest(
                    symbol="BTCUSDT",
                    side="BUY",
                    quantity=Decimal("0.01"),
                    client_order_id="test-open-1",
                )
            )

        self.assertEqual(result.certainty, SubmissionCertainty.UNKNOWN)
        self.assertEqual(len(requests), 1)

    async def test_read_retries_transport_server_and_rate_limit_failures(self) -> None:
        requests: list[httpx.Request] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                raise httpx.ReadTimeout("temporary timeout", request=request)
            if len(requests) == 2:
                return httpx.Response(503, json={"code": -1000, "msg": "temporary"})
            if len(requests) == 3:
                return httpx.Response(
                    429,
                    json={"code": -1003, "msg": "rate limited"},
                    headers={"Retry-After": "9"},
                )
            return httpx.Response(
                200,
                json=[{"symbol": "BTCUSDT", "price": "60000", "time": 1_700_000_000_000}],
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(
                client=client,
                api_key="test-api-key",
                api_secret="test-api-secret",
            )
            with patch(
                "pnl_trader.adapters.binance.gateway.asyncio.sleep",
                new_callable=AsyncMock,
            ) as sleep:
                prices = await gateway.get_latest_prices()

        self.assertEqual(prices, {"BTCUSDT": Decimal("60000")})
        self.assertEqual(len(requests), 4)
        self.assertEqual(sleep.await_args_list[:2], [call(1), call(2)])
        self.assertGreater(sleep.await_args_list[2].args[0], 8.9)
        self.assertLessEqual(sleep.await_args_list[2].args[0], 9.0)

    async def test_latest_price_returns_all_symbols_in_one_request(self) -> None:
        requests: list[httpx.Request] = []

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                json=[
                    {"symbol": "BTCUSDT", "price": "60500.5", "time": 1_700_000_000_000},
                    {"symbol": "ETHUSDT", "price": "3000.25", "time": 1_700_000_000_000},
                ],
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(
                client=client,
                api_key="test-api-key",
                api_secret="test-api-secret",
            )
            prices = await gateway.get_latest_prices()

        self.assertEqual(
            prices,
            {"BTCUSDT": Decimal("60500.5"), "ETHUSDT": Decimal("3000.25")},
        )
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.path, "/fapi/v2/ticker/price")
        self.assertEqual(dict(requests[0].url.params), {})

    async def test_exchange_info_cache_refreshes_on_next_quarter_hour_boundary(self) -> None:
        requests: list[httpx.Request] = []
        now_ms = 0

        async def respond(request: httpx.Request) -> httpx.Response:
            nonlocal now_ms
            requests.append(request)
            now_ms += 400
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "BTCUSDT",
                            "quoteAsset": "USDT",
                            "marginAsset": "USDT",
                            "contractType": "PERPETUAL",
                            "status": "TRADING",
                            "underlyingType": "COIN",
                            "underlyingSubType": [],
                            "filters": [
                                {
                                    "filterType": "MARKET_LOT_SIZE",
                                    "minQty": "0.001",
                                    "maxQty": "1000",
                                    "stepSize": "0.001",
                                },
                                {
                                    "filterType": "MIN_NOTIONAL",
                                    "notional": "5",
                                },
                            ],
                        }
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(
                client=client,
                api_key="test-api-key",
                api_secret="test-api-secret",
                clock_ms=lambda: now_ms,
            )
            await gateway.get_exchange_info_snapshot()
            now_ms = 60_000
            await gateway.get_instrument_rules("BTCUSDT")
            self.assertEqual(len(requests), 1)

            now_ms = 900_000
            await gateway.get_exchange_info_snapshot()
            self.assertEqual(len(requests), 2)

    async def test_exchange_info_fails_fast_when_trading_perpetual_lacks_filters(self) -> None:
        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "BTCUSDT",
                            "quoteAsset": "USDT",
                            "marginAsset": "USDT",
                            "contractType": "PERPETUAL",
                            "status": "TRADING",
                            "underlyingType": "COIN",
                            "underlyingSubType": [],
                            "filters": [],
                        }
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(
                client=client,
                api_key="test-api-key",
                api_secret="test-api-secret",
            )
            with self.assertRaises(BinanceProtocolError):
                await gateway.get_exchange_info_snapshot()

    async def test_exchange_info_skips_rules_for_delivering_contract(self) -> None:
        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "OLDUSDT",
                            "quoteAsset": "USDT",
                            "marginAsset": "USDT",
                            "contractType": "PERPETUAL",
                            "status": "DELIVERING",
                            "underlyingType": "COIN",
                            "underlyingSubType": [],
                            "filters": [],
                        }
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(
                client=client,
                api_key="test-api-key",
                api_secret="test-api-secret",
            )
            instruments = await gateway.get_exchange_info_snapshot()
            self.assertEqual(len(instruments), 1)
            self.assertIsNone(instruments[0].rules)

    async def test_post_submit_lookup_access_error_does_not_report_rejected(self) -> None:
        async def respond(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(200, json={"orderId": 123, "status": "FILLED", "executedQty": "0.01"})
            return httpx.Response(418, json={"code": -1003, "msg": "banned"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="key", api_secret="secret")
            result = await gateway.submit_market_order(MarketOrderRequest(
                symbol="BTCUSDT", side="BUY", quantity=Decimal("0.01"),
                client_order_id="test-ban-after-post",
            ))
        self.assertEqual(result.certainty, SubmissionCertainty.UNKNOWN)
        self.assertIn("ExchangeAccessError", result.detail)

    async def test_exchange_info_ignores_missing_rules_and_empty_underlying_on_non_target_contracts(self) -> None:
        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "AAPLUSDT",
                            "quoteAsset": "USDT",
                            "marginAsset": "USDT",
                            "contractType": "PERPETUAL",
                            "status": "TRADING",
                            "underlyingType": "EQUITY",
                            "underlyingSubType": [],
                            "filters": [],
                        },
                        {
                            "symbol": "PRELAUNCHUSDT",
                            "quoteAsset": "USDT",
                            "marginAsset": "USDT",
                            "contractType": "PERPETUAL",
                            "status": "PENDING_TRADING",
                            "underlyingType": "",
                            "underlyingSubType": [],
                            "filters": [],
                        },
                        {
                            "symbol": "BTCUSDT",
                            "quoteAsset": "USDT",
                            "marginAsset": "USDT",
                            "contractType": "PERPETUAL",
                            "status": "TRADING",
                            "underlyingType": "COIN",
                            "underlyingSubType": [],
                            "filters": [
                                {"filterType": "MARKET_LOT_SIZE", "minQty": "0.001", "maxQty": "1000", "stepSize": "0.001"},
                                {"filterType": "MIN_NOTIONAL", "notional": "5"},
                            ],
                        },
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="key", api_secret="secret")
            instruments = await gateway.get_exchange_info_snapshot()
        by_symbol = {item.symbol: item for item in instruments}
        self.assertIsNone(by_symbol["AAPLUSDT"].rules)
        self.assertEqual(by_symbol["PRELAUNCHUSDT"].underlying_type, "")
        self.assertIsNotNone(by_symbol["BTCUSDT"].rules)

    async def test_list_symbol_fills_parses_mixed_sides_for_symbol(self) -> None:
        async def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/fapi/v1/userTrades")
            params = dict(parse_qsl(request.url.query.decode("ascii")))
            self.assertEqual(params["symbol"], "HEIUSDT")
            self.assertEqual(params["limit"], "1000")
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "HEIUSDT",
                        "id": 210128056,
                        "orderId": 2196000001,
                        "side": "BUY",
                        "price": "0.046400",
                        "qty": "430.6",
                        "realizedPnl": "0",
                        "commission": "0.00998991",
                        "commissionAsset": "USDT",
                        "time": 1797144301022,
                    },
                    {
                        "symbol": "HEIUSDT",
                        "id": 210597290,
                        "orderId": 2196782685,
                        "side": "SELL",
                        "price": "0.028654",
                        "qty": "554.2",
                        "realizedPnl": "-9.30335319",
                        "commission": "0.00794002",
                        "commissionAsset": "USDT",
                        "time": 1797238822106,
                    },
                ],
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="key", api_secret="secret")
            fills = await gateway.list_symbol_fills("HEIUSDT")

        self.assertEqual(len(fills), 2)
        self.assertEqual(fills[0].side, "BUY")
        self.assertEqual(fills[1].side, "SELL")
        self.assertEqual(fills[1].exchange_trade_id, "210597290")
        self.assertEqual(fills[1].realized_pnl, Decimal("-9.30335319"))

        async def respond_bad_side(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": "HEIUSDT",
                        "id": 1,
                        "orderId": 2,
                        "side": "OTHER",
                        "price": "1",
                        "qty": "1",
                        "realizedPnl": "0",
                        "commission": "0",
                        "commissionAsset": "USDT",
                        "time": 100,
                    }
                ],
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond_bad_side)) as client:
            gateway = BinanceFuturesGateway(client=client, api_key="key", api_secret="secret")
            with self.assertRaises(BinanceProtocolError):
                await gateway.list_symbol_fills("HEIUSDT")


if __name__ == "__main__":
    unittest.main()
