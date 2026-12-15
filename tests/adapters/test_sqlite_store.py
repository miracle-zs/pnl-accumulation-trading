from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from pnl_trader.adapters.sqlite import SQLiteStateStore
from pnl_trader.application.errors import ActiveIntentConflict
from pnl_trader.application.models import IntentStatus, OrderIntent
from pnl_trader.domain import (
    Action,
    ExecutionReceipt,
    TradeFillRecord,
)
from tests.helpers import seed_buy_execution


D = Decimal


class SQLiteStateStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "state.sqlite3"
        self.store = SQLiteStateStore(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self.temp_dir.cleanup()

    def test_old_versions_are_rejected_without_changing_the_database(self) -> None:
        for version in (19, 20, 21, 22, 23, 24):
            with self.subTest(version=version):
                old_path = Path(self.temp_dir.name) / f"v{version}.sqlite3"
                with closing(sqlite3.connect(old_path)) as connection, connection:
                    connection.execute("CREATE TABLE existing_data (value TEXT)")
                    connection.execute("INSERT INTO existing_data VALUES ('preserved')")
                    connection.execute(f"PRAGMA user_version = {version}")
                with self.assertRaisesRegex(RuntimeError, f"unsupported database schema version: {version}"):
                    SQLiteStateStore(old_path)
                with closing(sqlite3.connect(old_path)) as connection:
                    self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], version)
                    self.assertEqual(connection.execute("SELECT value FROM existing_data").fetchone()[0], "preserved")

    def test_upgrade_v25_preserves_state_and_uses_durable_commits(self) -> None:
        original = self.store.ensure_idle_symbol_states(("BTCUSDT",), created_at_ms=100)["BTCUSDT"]
        self.store.close()
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            connection.execute("DROP INDEX trade_fills_by_side_time")
            connection.execute("ALTER TABLE order_intents DROP COLUMN exchange_order_id")
            connection.execute("ALTER TABLE order_intents DROP COLUMN full_close_cumulative_quote")
            connection.execute("PRAGMA user_version = 25")
        self.store = SQLiteStateStore(self.db_path)
        self.assertEqual(self.store.load_symbol_state("BTCUSDT"), original)
        self.assertEqual(self.store._connection.execute("PRAGMA user_version").fetchone()[0], 26)
        self.assertEqual(self.store._connection.execute("PRAGMA synchronous").fetchone()[0], 2)

    def test_uses_wal_and_round_trips_decimal_position_state(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")

        idle = self.store.ensure_idle_symbol_states(("BTCUSDT",), created_at_ms=100)["BTCUSDT"]
        opened = seed_buy_execution(
            self.store,
            idle,
            action=Action.OPEN_T1,
            quantity=D("0.1"),
            price=D("10"),
            intent_id="round-trip-open",
            timestamp_ms=200,
        )

        self.assertEqual(self.store.load_symbol_state("BTCUSDT"), opened)

    def test_only_one_active_intent_can_reserve_a_symbol(self) -> None:
        first = self.buy_intent("intent-1")
        second = self.buy_intent("intent-2")
        self.seed_idle_symbol()

        self.store.create_order_intent(first)
        self.store.create_order_intent(first)
        self.assertEqual(
            len(self.store.list_active_order_intents("BTCUSDT")),
            1,
        )
        with self.assertRaises(ActiveIntentConflict):
            self.store.create_order_intent(second)

    def test_unknown_order_blocks_its_symbol_but_not_other_symbols(self) -> None:
        self.seed_idle_symbol("BTCUSDT")
        self.seed_idle_symbol("ETHUSDT")
        first = self.buy_intent(
            "intent-btc",
            symbol="BTCUSDT",
        )
        next_symbol = self.buy_intent(
            "intent-eth",
            symbol="ETHUSDT",
        )
        self.store.create_order_intent(first)
        self.store.create_order_attempt(first.intent_id, requested_qty=D("0.1"))
        self.store.transition_intent(
            first.intent_id,
            expected=IntentStatus.PENDING,
            target=IntentStatus.UNKNOWN,
        )

        self.store.close()
        self.store = SQLiteStateStore(self.db_path)
        recovered = self.store.list_active_order_intents()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0].status, IntentStatus.UNKNOWN)
        self.assertEqual(recovered[0].requested_qty, D("0.1"))

        self.store.create_order_intent(next_symbol)

        self.store.resolve_no_fill(
            first.intent_id,
            expected=IntentStatus.UNKNOWN,
            terminal_status=IntentStatus.CANCELED,
        )

        active = self.store.list_active_order_intents()
        self.assertEqual([record.intent.symbol for record in active], ["ETHUSDT"])

    def test_partial_fill_keeps_its_symbol_active_until_terminal_execution_is_applied(self) -> None:
        self.seed_idle_symbol("BTCUSDT")
        self.seed_idle_symbol("ETHUSDT")
        first = self.buy_intent("intent-btc", symbol="BTCUSDT")
        next_symbol = self.buy_intent("intent-eth", symbol="ETHUSDT")
        self.store.create_order_intent(first)
        self.store.create_order_attempt(first.intent_id, requested_qty=D("0.1"))
        self.store.transition_intent(
            first.intent_id,
            expected=IntentStatus.PENDING,
            target=IntentStatus.PARTIALLY_FILLED,
        )

        self.store.create_order_intent(next_symbol)

        receipt = ExecutionReceipt(Action.OPEN_T1, D("0.04"), D("4"))
        fill = TradeFillRecord(
            symbol="BTCUSDT",
            exchange_trade_id="trade-btc-1",
            side="BUY",
            price=D("100"),
            qty=D("0.04"),
            realized_pnl=D("0"),
            commission=D("0.002"),
            commission_asset="USDT",
            traded_at_ms=1_002,
        )
        self.store.commit_confirmed_execution(
            intent_id=first.intent_id,
            receipt=receipt,
            fills=(fill,),
            expected_intent_status=IntentStatus.PARTIALLY_FILLED,
            terminal_status=IntentStatus.CANCELED,
            updated_at_ms=1_003,
        )

        self.assertEqual(self.store.get_intent_status(first.intent_id), IntentStatus.CANCELED)
        self.assertEqual(
            self.store.load_symbol_state("BTCUSDT").qty,
            D("0.04"),
        )
        active = self.store.list_active_order_intents()
        self.assertEqual([record.intent.symbol for record in active], ["ETHUSDT"])

    def test_intent_status_requires_an_allowed_compare_and_swap(self) -> None:
        intent = self.buy_intent("intent-1")
        self.seed_idle_symbol()
        self.store.create_order_intent(intent)
        self.store.create_order_attempt(intent.intent_id, requested_qty=D("0.1"))
        self.store.transition_intent(
            intent.intent_id,
            expected=IntentStatus.PENDING,
            target=IntentStatus.UNKNOWN,
        )

        self.assertEqual(self.store.get_intent_status(intent.intent_id), IntentStatus.UNKNOWN)
        active = self.store.list_active_order_intents()
        self.assertEqual(active[0].status, IntentStatus.UNKNOWN)
        with self.assertRaises(RuntimeError):
            self.store.transition_intent(
                intent.intent_id,
                expected=IntentStatus.PENDING,
                target=IntentStatus.FILLED,
            )

    def test_reopening_database_keeps_symbol_state(self) -> None:
        state = self.store.ensure_idle_symbol_states(("BTCUSDT",), created_at_ms=100)["BTCUSDT"]
        self.store.close()

        self.store = SQLiteStateStore(self.db_path)

        self.assertEqual(self.store.load_symbol_state("BTCUSDT"), state)

    def test_batch_idle_init_and_dashboard_issue_sync(self) -> None:
        states = self.store.ensure_idle_symbol_states(("BTCUSDT", "ETHUSDT"), created_at_ms=100)
        self.assertEqual(set(states), {"BTCUSDT", "ETHUSDT"})

        self.store.sync_dashboard_issues(
            upserts={
                "BTCUSDT": ("PRICE_MISSING", "missing", 200),
                "ETHUSDT": ("REVIEW_ERROR", "err", 200),
            },
            clear_symbols=(),
        )
        self.store.sync_dashboard_issues(
            upserts={"BTCUSDT": ("ORDER_REJECTED", "rejected", 300)},
            clear_symbols=("ETHUSDT",),
        )
        rows = self.store._connection.execute(
            "SELECT symbol, category, detail FROM dashboard_issues ORDER BY symbol"
        ).fetchall()
        self.assertEqual(
            [(row["symbol"], row["category"], row["detail"]) for row in rows],
            [("BTCUSDT", "ORDER_REJECTED", "rejected")],
        )

    def test_record_external_flat_close_persists_intent_and_fills_and_resets_state(self) -> None:
        from pnl_trader.application.errors import IntentConflict
        from pnl_trader.domain import ExecutionReceipt, Lifecycle
        from tests.helpers import seed_buy_execution

        idle = self.store.ensure_idle_symbol_states(("HEIUSDT",), created_at_ms=100)["HEIUSDT"]
        t1 = seed_buy_execution(
            self.store, idle, action=Action.OPEN_T1, quantity=D("123.6"),
            price=D("0.0421"), intent_id="open-hei", timestamp_ms=200,
        )
        t2 = seed_buy_execution(
            self.store, t1, action=Action.ADD_T2, quantity=D("430.6"),
            price=D("0.0464"), intent_id="add-hei", timestamp_ms=300,
        )
        recorded_ids, last_time = self.store.get_symbol_fill_watermark("HEIUSDT")
        self.assertEqual(len(recorded_ids), 2)
        self.assertEqual(last_time, 300)

        wrong_qty_fill = TradeFillRecord(
            symbol="HEIUSDT", exchange_trade_id="210597290", side="SELL",
            price=D("0.028654"), qty=D("500"), realized_pnl=D("-9.0"),
            commission=D("0.007"), commission_asset="USDT", traded_at_ms=400,
        )
        with self.assertRaises(IntentConflict):
            self.store.record_external_flat_close(
                "HEIUSDT", fills=(wrong_qty_fill,), updated_at_ms=500,
            )

        settle_fill = TradeFillRecord(
            symbol="HEIUSDT", exchange_trade_id="210597290", side="SELL",
            price=D("0.028654"), qty=t2.qty, realized_pnl=D("-9.30335319"),
            commission=D("0.00794002"), commission_asset="USDT", traded_at_ms=400,
        )
        cleared = self.store.record_external_flat_close(
            "HEIUSDT", fills=(settle_fill,), updated_at_ms=500,
        )
        self.assertEqual(cleared.lifecycle, Lifecycle.IDLE)
        self.assertEqual(cleared.qty, D("0"))

        intent_row = self.store._connection.execute(
            "SELECT action, status, requested_qty, full_close_confirmed_at_ms, full_close_cumulative_quote "
            "FROM order_intents WHERE symbol = 'HEIUSDT' AND action = 'CLOSE_T2_FULL'"
        ).fetchone()
        self.assertEqual(intent_row["status"], "FILLED")
        self.assertEqual(intent_row["requested_qty"], "554.2")
        self.assertEqual(intent_row["full_close_confirmed_at_ms"], 400)
        fill_row = self.store._connection.execute(
            "SELECT realized_pnl, commission FROM trade_fills WHERE exchange_trade_id = '210597290'"
        ).fetchone()
        self.assertEqual(fill_row["realized_pnl"], "-9.30335319")
        self.assertEqual(fill_row["commission"], "0.00794002")

    def seed_idle_symbol(self, symbol: str = "BTCUSDT") -> None:
        self.store.ensure_idle_symbol_states((symbol,), created_at_ms=100)

    @staticmethod
    def buy_intent(
        intent_id: str,
        *,
        symbol: str = "BTCUSDT",
    ) -> OrderIntent:
        return OrderIntent(
            intent_id=intent_id,
            symbol=symbol,
            action=Action.OPEN_T1,
            created_at_ms=1_000,
        )


if __name__ == "__main__":
    unittest.main()
