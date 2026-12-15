from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from pnl_trader.adapters.sqlite import SQLiteStateStore
from pnl_trader.application.models import (
    ExchangeInstrument,
    ExchangePosition,
    IntentStatus,
    OrderIntent,
    PersistedOrderIntent,
    ReviewCandidate,
    ReviewPriority,
    ReviewSignal,
)
from pnl_trader.application.review_batch import ReconciledReviewBatchSource
from pnl_trader.application.universe import UniverseCatalog
from pnl_trader.domain import Action, ExecutionReceipt, Lifecycle, TradeFillRecord
from tests.helpers import seed_buy_execution


D = Decimal


class ReconciledReviewBatchDelistingTests(unittest.IsolatedAsyncioTestCase):
    async def test_delisted_closing_position_is_cleared_only_after_exchange_settlement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStateStore(Path(directory) / "state.sqlite3")
            try:
                idle = store.ensure_idle_symbol_states(("BTCUSDT",), created_at_ms=100)["BTCUSDT"]
                opened = seed_buy_execution(
                    store, idle, action=Action.OPEN_T1, quantity=D("1"),
                    price=D("10"), intent_id="open-btc", timestamp_ms=200,
                )
                intent = OrderIntent(
                    intent_id="partial-close", symbol="BTCUSDT", action=Action.CLOSE_T1,
                    created_at_ms=250, target_cumulative_sold_qty=opened.tier_entry_qty,
                )
                store.create_order_intent(intent)
                store.create_order_attempt(intent.intent_id, requested_qty=opened.qty)
                fill = TradeFillRecord(
                    symbol="BTCUSDT", exchange_trade_id="partial-fill", side="SELL",
                    price=D("11"), qty=D("0.4"), realized_pnl=D("0.4"),
                    commission=D("0"), commission_asset="USDT", traded_at_ms=260,
                )
                store.commit_confirmed_execution(
                    intent_id=intent.intent_id,
                    receipt=ExecutionReceipt(Action.CLOSE_T1, D("0.4"), D("4.4"), D("1")),
                    fills=(fill,), expected_intent_status=IntentStatus.PENDING,
                    terminal_status=IntentStatus.EXPIRED, updated_at_ms=260,
                )
                self.assertEqual(store.load_symbol_state("BTCUSDT").lifecycle, Lifecycle.CLOSING)

                source = ReconciledReviewBatchSource(
                    store=store,
                    positions=_PositionSource(D("0.6")),
                    signals=_DelistedSignalSource(),
                    trades=_TradeHistorySource(),
                    clock_ms=lambda: 300,
                )
                batch = await source.load_review_batch(0)
                self.assertEqual(
                    batch.candidates,
                    (
                        ReviewCandidate(
                            "BTCUSDT", admitted=False, priority=ReviewPriority.POSITION
                        ),
                    ),
                )
                self.assertEqual(store.load_symbol_state("BTCUSDT").lifecycle, Lifecycle.CLOSING)

                settlement_fill = TradeFillRecord(
                    symbol="BTCUSDT",
                    exchange_trade_id="delist-settle-1",
                    side="SELL",
                    price=D("8"),
                    qty=D("0.6"),
                    realized_pnl=D("-1.2"),
                    commission=D("0.01"),
                    commission_asset="USDT",
                    traded_at_ms=350,
                )
                source = ReconciledReviewBatchSource(
                    store=store,
                    positions=_PositionSource(D("0")),
                    signals=_DelistedSignalSource(),
                    trades=_TradeHistorySource((settlement_fill,)),
                    clock_ms=lambda: 400,
                )
                self.assertEqual((await source.load_review_batch(0)).candidates, ())
                self.assertEqual(store.load_symbol_state("BTCUSDT").lifecycle, Lifecycle.IDLE)
                recorded_ids, _ = store.get_symbol_fill_watermark("BTCUSDT")
                self.assertIn("delist-settle-1", recorded_ids)
            finally:
                store.close()

    async def test_settled_delisted_position_is_cleared_and_not_reviewed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStateStore(Path(directory) / "state.sqlite3")
            try:
                idle = store.ensure_idle_symbol_states(("BTCUSDT",), created_at_ms=100)["BTCUSDT"]
                seed_buy_execution(
                    store,
                    idle,
                    action=Action.OPEN_T1,
                    quantity=D("1"),
                    price=D("10"),
                    intent_id="open-btc",
                    timestamp_ms=200,
                )
                settlement_fill = TradeFillRecord(
                    symbol="BTCUSDT",
                    exchange_trade_id="delist-settle-1",
                    side="SELL",
                    price=D("7"),
                    qty=D("1"),
                    realized_pnl=D("-3"),
                    commission=D("0.01"),
                    commission_asset="USDT",
                    traded_at_ms=280,
                )
                source = ReconciledReviewBatchSource(
                    store=store,
                    positions=_PositionSource(D("0")),
                    signals=_DelistedSignalSource(),
                    trades=_TradeHistorySource((settlement_fill,)),
                    clock_ms=lambda: 300,
                )

                batch = await source.load_review_batch(0)

                state = store.load_symbol_state("BTCUSDT")
                self.assertEqual(state.lifecycle, Lifecycle.IDLE)
                self.assertEqual(state.qty, D("0"))
                self.assertEqual(batch.candidates, ())
                rows = store._connection.execute(
                    "SELECT exchange_trade_id, realized_pnl, commission FROM trade_fills WHERE symbol = 'BTCUSDT' AND side = 'SELL'"
                ).fetchall()
                self.assertEqual(
                    [(r["exchange_trade_id"], r["realized_pnl"], r["commission"]) for r in rows],
                    [("delist-settle-1", "-3", "0.01")],
                )
            finally:
                store.close()

    async def test_exchange_status_marks_delisting_and_removed_contracts(self) -> None:
        catalog = UniverseCatalog(
            exchange_info=_InstrumentCatalog(
                (
                    ExchangeInstrument(
                        symbol="BTCUSDT",
                        quote_asset="USDT",
                        margin_asset="USDT",
                        contract_type="PERPETUAL",
                        status="DELIVERING",
                        underlying_type="COIN",
                        underlying_sub_types=(),
                        rules=None,
                    ),
                )
            ),
        )
        signals = await catalog.load_review_signals(managed_symbols=("BTCUSDT", "ETHUSDT"))
        signals_by_symbol = {signal.symbol: signal for signal in signals}

        self.assertTrue(signals_by_symbol["BTCUSDT"].delisted)
        self.assertFalse(signals_by_symbol["BTCUSDT"].admitted)
        self.assertTrue(signals_by_symbol["ETHUSDT"].delisted)

    async def test_delisted_position_is_kept_until_exchange_quantity_is_zero(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStateStore(Path(directory) / "state.sqlite3")
            try:
                idle = store.ensure_idle_symbol_states(("BTCUSDT",), created_at_ms=100)["BTCUSDT"]
                opened = seed_buy_execution(
                    store,
                    idle,
                    action=Action.OPEN_T1,
                    quantity=D("1"),
                    price=D("10"),
                    intent_id="open-btc",
                    timestamp_ms=200,
                )
                source = ReconciledReviewBatchSource(
                    store=store,
                    positions=_PositionSource(D("1")),
                    signals=_DelistedSignalSource(),
                    trades=_TradeHistorySource(),
                    clock_ms=lambda: 300,
                )

                batch = await source.load_review_batch(0)

                self.assertEqual(store.load_symbol_state("BTCUSDT"), opened)
                self.assertEqual(
                    batch.candidates,
                    (
                        ReviewCandidate(
                            "BTCUSDT", admitted=False, priority=ReviewPriority.POSITION
                        ),
                    ),
                )
            finally:
                store.close()

    async def test_cleared_unadmitted_position_is_excluded_and_clears_dashboard_issue(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStateStore(Path(directory) / "state.sqlite3")
            try:
                idle = store.ensure_idle_symbol_states(("BTCUSDT",), created_at_ms=100)["BTCUSDT"]
                seed_buy_execution(
                    store,
                    idle,
                    action=Action.OPEN_T1,
                    quantity=D("1"),
                    price=D("10"),
                    intent_id="open-btc",
                    timestamp_ms=200,
                )
                store.sync_dashboard_issues(
                    upserts={"BTCUSDT": ("REVIEW_ERROR", "old error", 250)}
                )
                external_close = TradeFillRecord(
                    symbol="BTCUSDT",
                    exchange_trade_id="manual-close-1",
                    side="SELL",
                    price=D("9"),
                    qty=D("1"),
                    realized_pnl=D("-1"),
                    commission=D("0.005"),
                    commission_asset="USDT",
                    traded_at_ms=280,
                )
                source = ReconciledReviewBatchSource(
                    store=store,
                    positions=_PositionSource(D("0")),
                    signals=_StaticSignalSource((ReviewSignal("BTCUSDT", admitted=False, delisted=False),)),
                    trades=_TradeHistorySource((external_close,)),
                    clock_ms=lambda: 300,
                )

                batch = await source.load_review_batch(0)

                self.assertEqual(store.load_symbol_state("BTCUSDT").lifecycle, Lifecycle.IDLE)
                self.assertEqual(batch.candidates, ())
                issues = store._connection.execute("SELECT * FROM dashboard_issues").fetchall()
                self.assertEqual(issues, [])
            finally:
                store.close()

    async def test_unadmitted_reopen_pending_resets_to_idle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStateStore(Path(directory) / "state.sqlite3")
            try:
                idle = store.ensure_idle_symbol_states(("BTCUSDT",), created_at_ms=100)["BTCUSDT"]
                opened = seed_buy_execution(
                    store,
                    idle,
                    action=Action.OPEN_T1,
                    quantity=D("1"),
                    price=D("10"),
                    intent_id="open-btc",
                    timestamp_ms=200,
                )
                close_intent = OrderIntent(
                    intent_id="close-btc",
                    symbol="BTCUSDT",
                    action=Action.CLOSE_T1,
                    created_at_ms=250,
                    target_cumulative_sold_qty=opened.tier_entry_qty,
                )
                store.create_order_intent(close_intent)
                store.create_order_attempt(close_intent.intent_id, requested_qty=opened.qty)
                store.confirm_full_close(
                    close_intent.intent_id,
                    expected=IntentStatus.PENDING,
                    filled_qty=opened.qty,
                    exchange_order_id="close-order-1",
                    cumulative_quote=D("12"),
                    updated_at_ms=260,
                )
                self.assertEqual(store.load_symbol_state("BTCUSDT").lifecycle, Lifecycle.REOPEN_PENDING)

                source = ReconciledReviewBatchSource(
                    store=store,
                    positions=_PositionSource(D("0")),
                    signals=_StaticSignalSource((ReviewSignal("BTCUSDT", admitted=False, delisted=False),)),
                    trades=_TradeHistorySource(),
                    clock_ms=lambda: 300,
                )
                batch = await source.load_review_batch(0)

                self.assertEqual(store.load_symbol_state("BTCUSDT").lifecycle, Lifecycle.IDLE)
                self.assertEqual(batch.candidates, ())
            finally:
                store.close()

    async def test_delisted_symbol_with_open_position_keeps_dashboard_issue_until_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStateStore(Path(directory) / "state.sqlite3")
            try:
                idle = store.ensure_idle_symbol_states(("BTCUSDT",), created_at_ms=100)["BTCUSDT"]
                seed_buy_execution(
                    store,
                    idle,
                    action=Action.OPEN_T1,
                    quantity=D("1"),
                    price=D("10"),
                    intent_id="open-btc",
                    timestamp_ms=200,
                )
                store.sync_dashboard_issues(
                    upserts={"BTCUSDT": ("REVIEW_ERROR", "awaiting delivery", 250)}
                )
                source = ReconciledReviewBatchSource(
                    store=store,
                    positions=_PositionSource(D("1")),
                    signals=_DelistedSignalSource(),
                    trades=_TradeHistorySource(),
                    clock_ms=lambda: 300,
                )

                await source.load_review_batch(0)

                issues = store._connection.execute("SELECT symbol FROM dashboard_issues").fetchall()
                self.assertEqual([row["symbol"] for row in issues], ["BTCUSDT"])
            finally:
                store.close()

    def test_reconcile_rejects_active_sell_intent_exceeding_local_position(self) -> None:
        from pnl_trader.domain import SymbolState, Tier

        state = SymbolState(
            symbol="BTCUSDT",
            tier=Tier.T1,
            lifecycle=Lifecycle.OPEN,
            qty=D("1"),
            avg_entry_price=D("10"),
            tier_entry_qty=D("1"),
            tier_anchor_price=D("10"),
        )
        intent = PersistedOrderIntent(
            intent=OrderIntent(
                intent_id="oversized-sell",
                symbol="BTCUSDT",
                action=Action.CLOSE_T1,
                created_at_ms=200,
                target_cumulative_sold_qty=D("1"),
            ),
            status=IntentStatus.PENDING,
            requested_qty=D("2"),
        )
        with self.assertRaisesRegex(RuntimeError, "exceeds local position"):
            ReconciledReviewBatchSource._reconcile_positions(
                {"BTCUSDT": state},
                {"BTCUSDT": ExchangePosition("BTCUSDT", "BOTH", D("0"))},
                {"BTCUSDT": intent},
            )

    async def test_external_flat_close_filters_old_and_recorded_fills_and_fails_on_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStateStore(Path(directory) / "state.sqlite3")
            try:
                idle = store.ensure_idle_symbol_states(("BTCUSDT",), created_at_ms=100)["BTCUSDT"]
                seed_buy_execution(
                    store,
                    idle,
                    action=Action.OPEN_T1,
                    quantity=D("2"),
                    price=D("10"),
                    intent_id="open-btc",
                    timestamp_ms=200,
                )
                old_or_duplicate_fills = (
                    TradeFillRecord(
                        symbol="BTCUSDT",
                        exchange_trade_id="prior-cycle-sell",
                        side="SELL",
                        price=D("12"),
                        qty=D("1"),
                        realized_pnl=D("1"),
                        commission=D("0"),
                        commission_asset="USDT",
                        traded_at_ms=150,
                    ),
                    TradeFillRecord(
                        symbol="BTCUSDT",
                        exchange_trade_id="open-btc-fill",
                        side="BUY",
                        price=D("10"),
                        qty=D("2"),
                        realized_pnl=D("0"),
                        commission=D("0"),
                        commission_asset="USDT",
                        traded_at_ms=200,
                    ),
                    TradeFillRecord(
                        symbol="BTCUSDT",
                        exchange_trade_id="settle-part-1",
                        side="SELL",
                        price=D("8"),
                        qty=D("1.2"),
                        realized_pnl=D("-2.4"),
                        commission=D("0.01"),
                        commission_asset="USDT",
                        traded_at_ms=250,
                    ),
                )
                missing_part_source = ReconciledReviewBatchSource(
                    store=store,
                    positions=_PositionSource(D("0")),
                    signals=_DelistedSignalSource(),
                    trades=_TradeHistorySource(old_or_duplicate_fills),
                    clock_ms=lambda: 300,
                )
                with self.assertRaisesRegex(RuntimeError, "cannot reconcile flat exchange position"):
                    await missing_part_source.load_review_batch(0)
                self.assertEqual(store.load_symbol_state("BTCUSDT").qty, D("2"))

                complete_source = ReconciledReviewBatchSource(
                    store=store,
                    positions=_PositionSource(D("0")),
                    signals=_DelistedSignalSource(),
                    trades=_TradeHistorySource(
                        (
                            *old_or_duplicate_fills,
                            TradeFillRecord(
                                symbol="BTCUSDT",
                                exchange_trade_id="settle-part-2",
                                side="SELL",
                                price=D("8"),
                                qty=D("0.8"),
                                realized_pnl=D("-1.6"),
                                commission=D("0.005"),
                                commission_asset="USDT",
                                traded_at_ms=251,
                            ),
                        )
                    ),
                    clock_ms=lambda: 300,
                )
                await complete_source.load_review_batch(0)
                self.assertEqual(store.load_symbol_state("BTCUSDT").lifecycle, Lifecycle.IDLE)
                recorded_ids, _ = store.get_symbol_fill_watermark("BTCUSDT")
                self.assertIn("settle-part-1", recorded_ids)
                self.assertIn("settle-part-2", recorded_ids)
                self.assertNotIn("prior-cycle-sell", recorded_ids)
            finally:
                store.close()


class _StaticSignalSource:
    def __init__(self, signals: tuple[ReviewSignal, ...]) -> None:
        self._signals = signals

    async def load_review_signals(
        self,
        *,
        managed_symbols: tuple[str, ...],
    ) -> tuple[ReviewSignal, ...]:
        return self._signals


class _PositionSource:
    def __init__(self, quantity: Decimal) -> None:
        self._quantity = quantity

    async def get_position_snapshot(self) -> tuple[ExchangePosition, ...]:
        return (
            ExchangePosition(
                symbol="BTCUSDT",
                position_side="BOTH",
                position_amt=self._quantity,
            ),
        )


class _DelistedSignalSource:
    async def load_review_signals(
        self,
        *,
        managed_symbols: tuple[str, ...],
    ) -> tuple[ReviewSignal, ...]:
        return (ReviewSignal(symbol="BTCUSDT", admitted=False, delisted=True),)


class _InstrumentCatalog:
    def __init__(self, instruments: tuple[ExchangeInstrument, ...]) -> None:
        self._instruments = instruments

    async def get_exchange_info_snapshot(self) -> tuple[ExchangeInstrument, ...]:
        return self._instruments


class _TradeHistorySource:
    def __init__(self, fills: tuple[TradeFillRecord, ...] = ()) -> None:
        self._fills = fills

    async def list_symbol_fills(
        self,
        symbol: str,
        *,
        limit: int = 1000,
    ) -> tuple[TradeFillRecord, ...]:
        del limit
        return tuple(fill for fill in self._fills if fill.symbol == symbol)


if __name__ == "__main__":
    unittest.main()
