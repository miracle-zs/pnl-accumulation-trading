"""Tests for the Web Dashboard FastAPI app and Query Service."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from pnl_trader.web import DashboardQueryService, create_app
import pnl_trader.web.app as web_app


class DashboardWebTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self._data_dir = Path(self._temp_dir.name)
        self._db_path = self._data_dir / "state.sqlite3"

    def tearDown(self) -> None:
        self._temp_dir.cleanup()

    def _init_sample_db(self) -> None:
        conn = sqlite3.connect(self._db_path)
        cur = conn.cursor()
        cur.executescript("""
            CREATE TABLE symbol_states (
                symbol TEXT NOT NULL,
                tier INTEGER NOT NULL,
                lifecycle TEXT NOT NULL,
                qty TEXT NOT NULL,
                avg_entry_price TEXT NOT NULL,
                tier_entry_qty TEXT NOT NULL,
                tier_anchor_price TEXT NOT NULL,
                completed_batches INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL,
                PRIMARY KEY (symbol)
            );

            CREATE TABLE trade_fills (
                symbol TEXT NOT NULL,
                exchange_trade_id TEXT NOT NULL,
                side TEXT NOT NULL,
                price TEXT NOT NULL,
                qty TEXT NOT NULL,
                realized_pnl TEXT NOT NULL,
                commission TEXT NOT NULL,
                commission_asset TEXT NOT NULL,
                traded_at_ms INTEGER NOT NULL,
                intent_id TEXT NOT NULL,
                PRIMARY KEY (symbol, exchange_trade_id)
            );

            CREATE INDEX trade_fills_by_time ON trade_fills(traded_at_ms);
            CREATE INDEX trade_fills_by_side_time ON trade_fills(side, traded_at_ms);

            CREATE TABLE order_intents (
                intent_id TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                status TEXT NOT NULL,
                full_close_confirmed_at_ms INTEGER
            );

            CREATE TABLE account_equity_snapshots (
                captured_at_ms INTEGER PRIMARY KEY,
                total_margin_balance TEXT NOT NULL,
                unrealized_pnl TEXT,
                available_balance TEXT,
                position_notional TEXT
            );

            CREATE TABLE latest_symbol_prices (
                symbol TEXT PRIMARY KEY,
                price TEXT NOT NULL,
                captured_at_ms INTEGER NOT NULL
            );

            CREATE TABLE dashboard_issues (
                symbol TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                detail TEXT NOT NULL,
                occurred_at_ms INTEGER NOT NULL
            );

            INSERT INTO account_equity_snapshots VALUES
            (1700000000000, '1000', '-25', '600', '2000');

            INSERT INTO symbol_states VALUES
            ('BTCUSDT', 1, 'OPEN', '0.001', '60000.0', '0.001', '60000.0', 0, 1700000000000),
            ('ETHUSDT', 2, 'OPEN', '0.05', '3000.0', '0.05', '3000.0', 0, 1700000000000),
            ('SOLUSDT', 2, 'OPEN', '0.2', '150.0', '0.4', '150.0', 1, 1700000000000),
            ('DOGEUSDT', 0, 'IDLE', '0', '0', '0', '0', 0, 1700000000000);

            INSERT INTO trade_fills VALUES
            ('BTCUSDT', 't-1', 'SELL', '66000.0', '0.001', '6.0', '0.033', 'USDT', 1700000000000, 'intent-1');

        """)
        conn.commit()
        conn.close()

    async def test_dashboard_routes_return_valid_data(self) -> None:
        self._init_sample_db()
        app = create_app(data_dir=self._data_dir)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # 1. Test root dashboard HTML
            resp = await client.get("/")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("PNL Periodic Review Trader", resp.text)

            # 2. Test overview API
            resp = await client.get("/api/overview")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["status"], "LOCAL_LEDGER_ONLY")
            self.assertAlmostEqual(data["realized_cash"], 5.97)
            self.assertEqual(data["realized_gross"], 6.0)
            self.assertEqual(data["fill_count"], 1)
            self.assertAlmostEqual(data["total_commission"], 0.03)
            self.assertEqual(data["active_positions_count"], 3)
            self.assertEqual(data["pending_close_fill_count"], 0)

            with patch("pnl_trader.clock.time.time_ns", return_value=1700000000000 * 1_000_000):
                resp = await client.get("/api/equity?period=24h")
                latest = resp.json()["latest"]
                self.assertEqual(latest["leverage"], 2.0)
                self.assertEqual(latest["unrealized_pnl"], -25.0)
                self.assertEqual(latest["available_balance"], 600.0)
                resp = await client.get("/api/analytics")
                analytics = resp.json()
                self.assertEqual(analytics["today"]["fill_count"], 1)
                self.assertAlmostEqual(analytics["today"]["realized_net"], 5.97)
                self.assertEqual(analytics["symbols"][0]["symbol"], "BTCUSDT")

                with closing(sqlite3.connect(self._db_path)) as connection, connection:
                    connection.execute(
                        "INSERT INTO account_equity_snapshots VALUES (?, ?, ?, ?, ?)",
                        (1700000000001, "0", "-1", "0", "200"),
                    )
                resp = await client.get("/api/equity?period=24h")
                self.assertIsNone(resp.json()["latest"]["leverage"])

            # 3. Test tier distribution API
            resp = await client.get("/api/tier-distribution")
            self.assertEqual(resp.status_code, 200)
            td = resp.json()
            self.assertEqual(td["t1"], 1)
            self.assertEqual(td["t2"], 1)
            self.assertEqual(td["t21"], 1)
            self.assertEqual(td["total"], 3)

            # 4. Test positions API
            resp = await client.get("/api/positions")
            self.assertEqual(resp.status_code, 200)
            positions = resp.json()
            self.assertEqual(len(positions), 3)
            syms = [p["symbol"] for p in positions]
            self.assertIn("BTCUSDT", syms)
            self.assertIn("ETHUSDT", syms)
            self.assertIn("SOLUSDT", syms)
            btc_pos = next(p for p in positions if p["symbol"] == "BTCUSDT")
            self.assertEqual(btc_pos["tier_anchor_price"], 60000.0)
            self.assertEqual(btc_pos["updated_at_ms"], 1700000000000)

            # 5. Test fills API
            resp = await client.get("/api/fills")
            self.assertEqual(resp.status_code, 200)
            fills = resp.json()
            self.assertEqual(len(fills), 1)
            self.assertEqual(fills[0]["symbol"], "BTCUSDT")
            self.assertEqual(fills[0]["realized_pnl"], 6.0)

    async def test_today_net_is_unavailable_when_fees_are_not_usdt(self) -> None:
        self._init_sample_db()
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.execute(
                "INSERT INTO trade_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("ETHUSDT", "t-2", "BUY", "100", "1", "0", "0.01", "BNB", 1700000000000, "intent-2"),
            )
        app = create_app(data_dir=self._data_dir)
        with patch("pnl_trader.clock.time.time_ns", return_value=1700000000000 * 1_000_000):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                resp = await client.get("/api/analytics")
        self.assertIsNone(resp.json()["today"]["realized_net"])
        self.assertEqual(resp.json()["today"]["other_fee_count"], 1)

    async def test_missing_ledger_does_not_report_zero_metrics(self) -> None:
        app = create_app(data_dir=self._data_dir)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            overview = (await client.get("/api/overview")).json()
            analytics = (await client.get("/api/analytics")).json()
            tiers = (await client.get("/api/tier-distribution")).json()
        self.assertIsNone(analytics["today"]["realized_net"])
        self.assertIsNone(analytics["costs"]["commission_usdt"])
        self.assertEqual(overview["status"], "WAITING_DATA")
        self.assertIsNone(overview["realized_cash"])
        self.assertIsNone(overview["fill_count"])
        self.assertIsNone(overview["active_positions_count"])
        self.assertIsNone(tiers["total"])
        self.assertIsNone(tiers["t1"])
        self.assertIsNone(tiers["exposure"]["total"])
        self.assertIsNone(tiers["exposure"]["total_positions"])

    def test_corrupt_tier_batch_state_raises_instead_of_bucketing(self) -> None:
        self._init_sample_db()
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.execute(
                "INSERT INTO symbol_states VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("BADUSDT", 2, "OPEN", "1", "10", "1", "10", 2, 1700000000001),
            )
        service = DashboardQueryService(self._db_path)
        with self.assertRaises(ValueError):
            service.get_tier_distribution()
        with self.assertRaises(ValueError):
            service.get_positions()

    async def test_recent_fills_are_limited_separately_by_side(self) -> None:
        self._init_sample_db()
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.executemany(
                "INSERT INTO trade_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("ETHUSDT", f"buy-{i}", "BUY", "100", "1", "0", "0", "USDT", 1700000000001 + i, f"buy-{i}")
                    for i in range(13)
                ],
            )
        app = create_app(data_dir=self._data_dir)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            buys = (await client.get("/api/fills?limit=12&side=BUY")).json()
            sells = (await client.get("/api/fills?limit=12&side=SELL")).json()
            invalid = await client.get("/api/fills?side=INVALID")
        self.assertEqual(len(buys), 12)
        self.assertEqual(buys[0]["traded_at_ms"], 1700000000013)
        self.assertTrue(all(fill["side"] == "BUY" for fill in buys))
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["symbol"], "BTCUSDT")
        self.assertEqual(invalid.status_code, 422)

    async def test_split_fills_are_grouped_by_order_and_keep_fee_totals(self) -> None:
        self._init_sample_db()
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.executemany(
                "INSERT INTO trade_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("BTCUSDT", "split-1", "SELL", "68000", "0.002", "2", "0.01", "USDT", 1700000000001, "intent-1"),
                    ("BTCUSDT", "split-2", "SELL", "70000", "0.001", "3", "0.02", "USDT", 1700000000002, "intent-1"),
                    ("BTCUSDT", "another", "SELL", "65000", "0.001", "1", "0.01", "USDT", 1700000000003, "intent-2"),
                ],
            )
        app = create_app(data_dir=self._data_dir)
        with patch("pnl_trader.clock.time.time_ns", return_value=1700000000010 * 1_000_000):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                snapshot = (await client.get("/api/dashboard?fills_limit=2")).json()
        self.assertEqual(snapshot["overview"]["fill_count"], 2)
        self.assertEqual(snapshot["analytics"]["costs"]["fill_count"], 2)
        self.assertEqual(snapshot["analytics"]["costs"]["days"][-1]["fill_count"], 2)
        self.assertEqual(len(snapshot["sell_fills"]), 2)
        order = snapshot["sell_fills"][1]
        self.assertAlmostEqual(order["qty"], 0.004)
        self.assertAlmostEqual(order["price"], 68000)
        self.assertAlmostEqual(order["realized_pnl"], 11)
        self.assertAlmostEqual(order["commission"], 0.063)
        self.assertAlmostEqual(snapshot["overview"]["total_commission"], 0.07)

    async def test_large_dashboard_responses_support_gzip(self) -> None:
        self._init_sample_db()
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.executemany(
                "INSERT INTO symbol_states VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(f"TEST{i}USDT", 1, "OPEN", "1", "10", "1", "10", 0, 1700000000000) for i in range(100)],
            )
        app = create_app(data_dir=self._data_dir)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            compressed = await client.get("/api/positions", headers={"Accept-Encoding": "gzip"})
            plain = await client.get("/api/positions", headers={"Accept-Encoding": "identity"})
        self.assertEqual(compressed.headers["content-encoding"], "gzip")
        self.assertNotIn("content-encoding", plain.headers)
        self.assertEqual(compressed.json(), plain.json())
        self.assertLess(int(compressed.headers["content-length"]), int(plain.headers["content-length"]))

    async def test_net_profit_waits_for_close_fills(self) -> None:
        self._init_sample_db()
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.execute(
                "INSERT INTO order_intents VALUES (?, ?, ?, ?)",
                ("close-2", "CLOSE_T1", "FILLED", None),
            )
        app = create_app(data_dir=self._data_dir)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            pending = (await client.get("/api/overview")).json()
            pending_analytics = (await client.get("/api/analytics")).json()
            self.assertEqual(pending["pending_close_fill_count"], 1)
            self.assertIsNone(pending["realized_cash"])
            self.assertEqual(pending_analytics["today"]["pending_close_fill_count"], 1)
            self.assertIsNone(pending_analytics["today"]["realized_net"])
            self.assertEqual(pending_analytics["costs"]["pending_close_fill_count"], 1)
            with closing(sqlite3.connect(self._db_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO trade_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("ETHUSDT", "t-2", "SELL", "100", "1", "2", "0", "USDT", 1700000000001, "close-2"),
                )
            complete = (await client.get("/api/overview")).json()
        self.assertEqual(complete["pending_close_fill_count"], 0)
        self.assertAlmostEqual(complete["realized_cash"], 7.97)

    async def test_equity_snapshot_marks_the_current_review_slot(self) -> None:
        self._init_sample_db()
        snapshot_ms = 1700000000000
        next_slot_ms = snapshot_ms - snapshot_ms % 900_000 + 900_000
        app = create_app(data_dir=self._data_dir)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            with patch("pnl_trader.clock.time.time_ns", return_value=(next_slot_ms - 1) * 1_000_000):
                current = (await client.get("/api/equity?period=24h")).json()
            with patch("pnl_trader.clock.time.time_ns", return_value=next_slot_ms * 1_000_000):
                stale = (await client.get("/api/equity?period=24h")).json()
        self.assertTrue(current["latest"]["is_current_slot"])
        self.assertFalse(stale["latest"]["is_current_slot"])

    async def test_pending_full_close_is_shown_as_an_active_position(self) -> None:
        self._init_sample_db()
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.execute(
                "INSERT INTO symbol_states VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("ADAUSDT", 3, "CLOSING", "0.6", "10", "1", "10", 0, 1700000000001),
            )
        app = create_app(data_dir=self._data_dir)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            overview = (await client.get("/api/overview")).json()
            distribution = (await client.get("/api/tier-distribution")).json()
            positions = (await client.get("/api/positions")).json()

        self.assertEqual(overview["active_positions_count"], 4)
        self.assertEqual(distribution["total"], 4)
        self.assertEqual(distribution["t3"], 1)
        closing_position = next(position for position in positions if position["symbol"] == "ADAUSDT")
        self.assertEqual(closing_position["lifecycle"], "CLOSING")
        self.assertIn("待全平", closing_position["tier_label"])
        self.assertIsNone(closing_position["tp_price"])
        self.assertIsNone(closing_position["dca_price"])
        self.assertIsNone(closing_position["writeoff_price"])

    async def test_today_uses_beijing_midnight(self) -> None:
        self._init_sample_db()
        beijing_midnight_ms = 1699977600000
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.executemany(
                "INSERT INTO trade_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("ETHUSDT", "before", "SELL", "100", "1", "3", "0", "USDT", beijing_midnight_ms - 1, "before"),
                    ("ETHUSDT", "after", "SELL", "100", "1", "2", "0", "USDT", beijing_midnight_ms, "after"),
                ],
            )
        app = create_app(data_dir=self._data_dir)
        with patch("pnl_trader.clock.time.time_ns", return_value=1700000000000 * 1_000_000):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/api/analytics")
        self.assertEqual(response.json()["today"]["fill_count"], 2)
        self.assertEqual(response.json()["today"]["realized_net"], 7.97)

    async def test_dashboard_static_assets_are_served(self) -> None:
        self._init_sample_db()
        app = create_app(data_dir=self._data_dir)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            html = await client.get("/")
            css = await client.get("/tailwind.css")
            js = await client.get("/js/app.js")
        self.assertEqual(html.status_code, 200)
        self.assertIn("js/app.js", html.text)
        self.assertEqual(css.status_code, 200)
        self.assertEqual(js.status_code, 200)
        self.assertIn("javascript", js.headers.get("content-type", ""))

    async def test_security_and_cache_headers_across_routes(self) -> None:
        self._init_sample_db()
        app = create_app(data_dir=self._data_dir)
        expected_csp = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
        route_expectations = [
            ("/", "no-cache"),
            ("/api/overview", "no-store"),
            ("/api/dashboard?period=7d&fills_limit=12", "no-store"),
            ("/api/equity?period=7d", "no-store"),
            ("/api/analytics", "no-store"),
            ("/api/tier-distribution", "no-store"),
            ("/api/positions", "no-store"),
            ("/api/fills", "no-store"),
            ("/tailwind.css?v=20261126", "public, max-age=3600"),
            ("/js/app.js?v=20261126-2", "public, max-age=3600"),
            ("/js/api.js", "public, max-age=3600"),
            ("/js/chart.js", "public, max-age=3600"),
            ("/js/renderers.js", "public, max-age=3600"),
            ("/js/state.js", "public, max-age=3600"),
            ("/js/panels.js", "public, max-age=3600"),
            ("/js/workbench.js", "public, max-age=3600"),
            ("/fonts/barlow-latin-500.woff2", "public, max-age=604800"),
        ]

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for path, expected_cache_control in route_expectations:
                with self.subTest(path=path):
                    resp = await client.get(path)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff")
                    self.assertEqual(resp.headers.get("x-frame-options"), "DENY")
                    self.assertEqual(resp.headers.get("referrer-policy"), "strict-origin-when-cross-origin")
                    self.assertEqual(resp.headers.get("content-security-policy"), expected_csp)
                    self.assertEqual(resp.headers.get("cache-control"), expected_cache_control)

            missing = await client.get("/js/does-not-exist.js")
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(missing.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(missing.headers.get("x-frame-options"), "DENY")
            self.assertEqual(missing.headers.get("referrer-policy"), "strict-origin-when-cross-origin")
            self.assertEqual(missing.headers.get("content-security-policy"), expected_csp)
            self.assertNotEqual(missing.headers.get("cache-control"), "public, max-age=3600")

    async def test_dashboard_snapshot_endpoint_returns_consistent_bundle_and_refreshes_cache(self) -> None:
        self._init_sample_db()
        app = create_app(data_dir=self._data_dir)
        with patch("pnl_trader.clock.time.time_ns", return_value=1700000000000 * 1_000_000):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                snap1 = (await client.get("/api/dashboard?period=24h&fills_limit=12")).json()
                self.assertEqual(snap1["overview"]["active_positions_count"], len(snap1["positions"]))
                self.assertEqual(snap1["tier_distribution"]["total"], len(snap1["positions"]))
                self.assertAlmostEqual(snap1["overview"]["realized_cash"], 5.97)
                self.assertEqual(len(snap1["sell_fills"]), 1)
                self.assertEqual(snap1["buy_fills"], [])

                with closing(sqlite3.connect(self._db_path)) as connection, connection:
                    connection.execute(
                        "INSERT INTO trade_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("ETHUSDT", "t-9", "SELL", "3000.0", "0.01", "4.0", "0.0", "USDT", 1700000000010, "intent-9"),
                    )

                snap2 = (await client.get("/api/dashboard?period=24h&fills_limit=12")).json()
                self.assertEqual(snap2["overview"]["fill_count"], 2)
                self.assertAlmostEqual(snap2["overview"]["realized_cash"], 9.97)
                self.assertEqual(len(snap2["sell_fills"]), 2)

    async def test_uptime_telemetry_handles_systemctl_failures_and_invalid_output(self) -> None:
        self._init_sample_db()
        app = create_app(data_dir=self._data_dir)
        self.addCleanup(setattr, web_app, "_uptime_cache", None)

        future_us = int((time.monotonic() + 3600) * 1_000_000)
        failure_cases: list[tuple[str, object]] = [
            ("called_process_error", subprocess.CalledProcessError(1, ("systemctl", "show"))),
            ("timeout_expired", subprocess.TimeoutExpired(("systemctl", "show"), 1)),
            ("os_error", PermissionError("systemctl permission denied")),
            ("missing_active_state", subprocess.CompletedProcess(("systemctl",), 0, stdout="ExecMainStartTimestampMonotonic=1000000\n")),
            ("missing_timestamp", subprocess.CompletedProcess(("systemctl",), 0, stdout="ActiveState=active\n")),
            ("non_numeric_timestamp", subprocess.CompletedProcess(("systemctl",), 0, stdout="ActiveState=active\nExecMainStartTimestampMonotonic=not_a_number\n")),
            ("zero_timestamp", subprocess.CompletedProcess(("systemctl",), 0, stdout="ActiveState=active\nExecMainStartTimestampMonotonic=0\n")),
            ("negative_timestamp", subprocess.CompletedProcess(("systemctl",), 0, stdout="ActiveState=active\nExecMainStartTimestampMonotonic=-5\n")),
            ("future_timestamp", subprocess.CompletedProcess(("systemctl",), 0, stdout=f"ActiveState=active\nExecMainStartTimestampMonotonic={future_us}\n")),
        ]

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for name, outcome in failure_cases:
                with self.subTest(case=name):
                    web_app._uptime_cache = None
                    run_kwargs = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                    with patch("pnl_trader.web.app.subprocess.run", **run_kwargs):
                        overview_resp = await client.get("/api/overview")
                        dashboard_resp = await client.get("/api/dashboard?period=24h&fills_limit=12")
                    self.assertEqual(overview_resp.status_code, 200)
                    self.assertIsNone(overview_resp.json()["trading_uptime_seconds"])
                    self.assertEqual(dashboard_resp.status_code, 200)
                    self.assertIsNone(dashboard_resp.json()["overview"]["trading_uptime_seconds"])

            web_app._uptime_cache = None
            active_start_us = max(1, int((time.monotonic() - 60) * 1_000_000))
            active_result = subprocess.CompletedProcess(
                ("systemctl",),
                0,
                stdout=f"ActiveState=active\nExecMainStartTimestampMonotonic={active_start_us}\n",
            )
            with patch("pnl_trader.web.app.subprocess.run", return_value=active_result):
                overview_resp = await client.get("/api/overview")
                dashboard_resp = await client.get("/api/dashboard?period=24h&fills_limit=12")
            self.assertEqual(overview_resp.status_code, 200)
            self.assertGreaterEqual(overview_resp.json()["trading_uptime_seconds"], 59)
            self.assertEqual(dashboard_resp.status_code, 200)
            self.assertGreaterEqual(dashboard_resp.json()["overview"]["trading_uptime_seconds"], 59)

    async def test_equity_change_pct_uses_abs_start_equity_and_critical_issues_sort_first(self) -> None:
        self._init_sample_db()
        with closing(sqlite3.connect(self._db_path)) as connection, connection:
            connection.execute("DELETE FROM account_equity_snapshots")
            connection.executemany(
                "INSERT INTO account_equity_snapshots VALUES (?, ?, ?, ?, ?)",
                [
                    (1700000000000, "-100", "0", "0", "0"),
                    (1700000001000, "-50", "0", "0", "0"),
                ],
            )
            connection.executemany(
                "INSERT INTO dashboard_issues VALUES (?, ?, ?, ?)",
                [
                    ("DOGEUSDT", "PRICE_MISSING", "newer info", 1700000002000),
                    ("ORDIUSDT", "ORDER_REJECTED", "older critical", 1700000001000),
                ],
            )
        app = create_app(data_dir=self._data_dir)
        with patch("pnl_trader.clock.time.time_ns", return_value=1700000003000 * 1_000_000):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                snap = (await client.get("/api/dashboard?period=24h&fills_limit=12")).json()
        self.assertEqual(snap["equity"]["change"], 50.0)
        self.assertEqual(snap["equity"]["change_pct"], 50.0)
        self.assertEqual(
            [issue["symbol"] for issue in snap["analytics"]["execution_issues"]],
            ["ORDIUSDT", "DOGEUSDT"],
        )

    async def test_root_supports_etag_conditional_304_and_consistent_asset_versions(self) -> None:
        self._init_sample_db()
        app = create_app(data_dir=self._data_dir)
        static_dir = Path(web_app.__file__).parent / "static"

        # Source files on disk must not carry manual ?v= tags (versioning is injected at serve time).
        source_versions: set[str] = set()
        for file_path in [static_dir / "index.html", *(static_dir / "js").glob("*.js")]:
            source_versions.update(re.findall(r"\?v=([A-Za-z0-9_-]+)", file_path.read_text(encoding="utf-8")))
        self.assertEqual(source_versions, set())

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            first = await client.get("/")
            self.assertEqual(first.status_code, 200)
            self.assertIn("etag", first.headers)
            self.assertIn('rel="icon"', first.text)
            second = await client.get("/", headers={"If-None-Match": first.headers["etag"]})
            self.assertEqual(second.status_code, 304)

            served_versions: set[str] = set(re.findall(r"\?v=([A-Za-z0-9_-]+)", first.text))
            for js_file in sorted((static_dir / "js").glob("*.js")):
                js_resp = await client.get(f"/js/{js_file.name}")
                self.assertEqual(js_resp.status_code, 200)
                served_versions.update(re.findall(r"\?v=([A-Za-z0-9_-]+)", js_resp.text))
            self.assertEqual(len(served_versions), 1)

            traversal = await client.get("/js/%2e%2e/index.html")
            self.assertEqual(traversal.status_code, 404)


if __name__ == "__main__":
    unittest.main()
