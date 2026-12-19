import datetime
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

import data.loader as loader
import data.database as db
import data.storage as storage
import xerces_plus as xp
from analytics.strategy_bot import AutoTradingDaemon, get_auto_trader, is_indian_market_open
from engine.portfolio_exit import generate_exit_strategy
from engine.screener import scan_stock_suggestions


def _sample_ohlcv(n: int = 60) -> pd.DataFrame:
    dates = pd.date_range("2026-01-01", periods=n, freq="B")
    close = np.linspace(100.0, 200.0, n)
    return pd.DataFrame({
        "Date": dates,
        "Open": close - 1.0,
        "High": close + 2.0,
        "Low": close - 2.0,
        "Close": close,
        "Volume": np.full(n, 50000.0),
    })


def _sample_bullish_indicator_df(n: int = 50) -> pd.DataFrame:
    dates = pd.date_range("2026-01-01", periods=n, freq="D")
    closes = np.linspace(100.0, 200.0, n)
    return pd.DataFrame({
        "Date": dates,
        "Open": closes - 0.5,
        "High": closes + 2.0,
        "Low": closes - 2.0,
        "Close": closes,
        "Volume": np.full(n, 10000.0),
        "SMA_20": closes - 5.0,
        "SMA_50": closes - 15.0,
        "ATR_14": np.full(n, 3.0),
        "RSI_14": np.full(n, 55.0),
    })


class TestUnifiedLoaderAndSWR(unittest.TestCase):
    def test_currency_symbol_and_presets(self):
        self.assertEqual(loader.get_currency_symbol("RELIANCE.NS"), "₹")
        self.assertEqual(loader.get_currency_symbol("^NSEI"), "₹")
        self.assertEqual(loader.get_currency_symbol("AAPL"), "$")
        self.assertTrue(len(loader.INDIAN_WATCHLIST) > 0)
        self.assertTrue(len(loader.US_WATCHLIST) > 0)

    def test_portfolio_exit_uses_unified_loader(self):
        res = generate_exit_strategy(
            ticker="INFY.NS",
            entry_price=1500.0,
            quantity=10,
            current_price=1600.0,
        )
        self.assertEqual(res["currency_symbol"], "₹")

    def test_screener_uses_unified_loader_mocked(self):
        n = 80
        dates = pd.date_range("2026-01-01", periods=n, freq="B")
        t = np.arange(n)
        close = 100.0 + t * 0.8 + 4.0 * np.sin(t * 0.7)
        sample_df = pd.DataFrame({
            "Date": dates,
            "Open": close - 0.5,
            "High": close + 2.0,
            "Low": close - 2.0,
            "Close": close,
            "Volume": np.full(n, 50000.0) + np.where(t == n - 1, 80000.0, 0.0),
        })
        with patch("engine.screener.load_ohlcv", return_value=sample_df), \
             patch("engine.screener.get_stock_info", return_value={"name": "TestCo", "sector": "IT"}):
            out = scan_stock_suggestions(custom_tickers=["TCS.NS"])
        self.assertIsInstance(out, list)
        self.assertTrue(len(out) >= 1)
        self.assertEqual(out[0]["ticker"], "TCS.NS")

    def test_deprecated_engine_data_loader_shim(self):
        import engine.data_loader as legacy
        sample_df = _sample_ohlcv(40)
        with patch("data.loader.load_ohlcv", return_value=sample_df):
            df_low = legacy.fetch_stock_data("TCS.NS", period="6mo", interval="1d")
        self.assertIn("close", df_low.columns)
        ind_df = legacy.calculate_indicators(df_low)
        self.assertIn("rsi_14", ind_df.columns)
        self.assertIn("macd_line", ind_df.columns)

    def test_swr_cache_fresh_hit_and_stale_fallback_df(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"XERCES_CACHE_DIR": tmpdir}):
                loader.clear_swr_cache(remove_disk=True)
                calls = {"n": 0}
                df = _sample_ohlcv(25)

                def ok_fetch():
                    calls["n"] += 1
                    return df

                # 1. Live fetch populates cache
                out1 = loader._swr_fetch("test:df", ttl_seconds=60, fetch_fn=ok_fetch, is_df=True, max_retries=0)
                self.assertEqual(calls["n"], 1)
                self.assertEqual(len(out1), 25)
                self.assertEqual(loader.get_swr_cache_status("test:df")["source"], "live")

                # 2. Fresh cache hit does not invoke fetch_fn
                out2 = loader._swr_fetch("test:df", ttl_seconds=60, fetch_fn=ok_fetch, is_df=True, max_retries=0)
                self.assertEqual(calls["n"], 1)
                self.assertEqual(len(out2), 25)
                self.assertEqual(loader.get_swr_cache_status("test:df")["source"], "fresh_cache")

                # 3. Clear in-memory cache; force TTL expiry + network failure -> disk stale fallback
                loader.clear_swr_cache(remove_disk=False)

                def fail_fetch():
                    raise RuntimeError("429 Too Many Requests")

                out3 = loader._swr_fetch("test:df", ttl_seconds=-1, fetch_fn=fail_fetch, is_df=True, max_retries=0)
                self.assertIsNotNone(out3)
                self.assertEqual(len(out3), 25)
                st_meta = loader.get_swr_cache_status("test:df")
                self.assertEqual(st_meta["source"], "stale_cache")
                self.assertTrue(st_meta["stale"])
                loader.clear_swr_cache(remove_disk=True)


class TestSQLiteStorageConsolidation(unittest.TestCase):
    def test_xerces_plus_delegates_to_data_storage(self):
        self.assertIs(xp.load_watchlist, storage.load_watchlist)
        self.assertIs(xp.save_watchlist, storage.save_watchlist)
        self.assertIs(xp.load_alerts, storage.load_alerts)
        self.assertIs(xp.save_alerts, storage.save_alerts)
        self.assertIs(xp.load_journal, storage.load_journal)
        self.assertIs(xp.save_journal, storage.save_journal)

    def test_sqlite_crud_watchlist_alerts_journal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_xerces.db"
            db.init_db(db_path=db_path)

            # Watchlist
            self.assertTrue(db.add_watchlist_db("RELIANCE.NS", "Reliance", db_path=db_path))
            self.assertFalse(db.add_watchlist_db("RELIANCE.NS", "Reliance", db_path=db_path))
            wl = db.load_watchlist_db(db_path=db_path)
            self.assertEqual(len(wl), 1)
            self.assertEqual(wl[0]["ticker"], "RELIANCE.NS")
            db.remove_watchlist_db("RELIANCE.NS", db_path=db_path)
            self.assertEqual(db.load_watchlist_db(db_path=db_path), [])

            # Alerts
            al = db.add_alert_db("TCS.NS", "TCS", "price", ">", 4000.0, db_path=db_path)
            loaded_al = db.load_alerts_db(db_path=db_path)
            self.assertEqual(len(loaded_al), 1)
            self.assertEqual(loaded_al[0]["value"], 4000.0)
            self.assertFalse(loaded_al[0]["triggered"])
            db.delete_alert_db(al["id"], db_path=db_path)
            self.assertEqual(db.load_alerts_db(db_path=db_path), [])

            # Journal DataFrame
            df = pd.DataFrame([{
                "Date": "2026-12-19",
                "Ticker": "INFY",
                "Side": "LONG",
                "Qty": 5,
                "Entry": 1800.0,
                "Exit": 1900.0,
                "P&L (₹)": 500.0,
                "P&L %": 5.56,
                "Strategy": "Pullback EMA",
                "Notes": "Test note",
            }])
            db.save_journal_df_db(df, db_path=db_path)
            loaded_j = db.load_journal_df_db(db_path=db_path)
            self.assertEqual(list(loaded_j.columns), db.JOURNAL_COLS)
            self.assertEqual(len(loaded_j), 1)
            self.assertEqual(float(loaded_j.iloc[0]["P&L (₹)"]), 500.0)
            self.assertEqual(loaded_j.iloc[0]["Strategy"], "Pullback EMA")

    def test_one_time_legacy_migration(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "migrated.db"
            (tmp / "watchlist.json").write_text(
                json.dumps([{"ticker": "HDFCBANK.NS", "name": "HDFC Bank", "added": "2026-01-01"}]),
                encoding="utf-8",
            )
            (tmp / "alerts.json").write_text(
                json.dumps([{
                    "id": "a1", "ticker": "HDFCBANK.NS", "name": "HDFC Bank",
                    "kind": "price", "op": ">", "value": 1700.0,
                    "created": "2026-01-01", "triggered": False, "triggered_at": None, "last_val": None,
                }]),
                encoding="utf-8",
            )
            pd.DataFrame([{
                "Date": "2026-01-01", "Ticker": "HDFCBANK", "Side": "LONG",
                "Qty": 10, "Entry": 1600.0, "Exit": 1650.0, "P&L (₹)": 500.0,
                "P&L %": 3.12, "Strategy": "Swing", "Notes": "Legacy",
            }]).to_csv(tmp / "journal.csv", index=False)

            res1 = db.migrate_legacy_files(data_dir=tmp, db_path=db_path)
            self.assertEqual(res1, {"watchlist": 1, "alerts": 1, "journal": 1})
            # Legacy files must remain untouched
            self.assertTrue((tmp / "watchlist.json").exists())

            # Deleting migrated rows + rerunning migration must NOT re-import
            db.remove_watchlist_db("HDFCBANK.NS", db_path=db_path)
            res2 = db.migrate_legacy_files(data_dir=tmp, db_path=db_path)
            self.assertEqual(res2, {"watchlist": 0, "alerts": 0, "journal": 0})
            self.assertEqual(db.load_watchlist_db(db_path=db_path), [])


class TestAutoTradingDaemon(unittest.TestCase):
    def test_is_indian_market_open(self):
        ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        # Monday 10:30 IST -> open
        self.assertTrue(is_indian_market_open(datetime.datetime(2026, 12, 21, 10, 30, tzinfo=ist)))
        # Monday 16:00 IST -> closed
        self.assertFalse(is_indian_market_open(datetime.datetime(2026, 12, 21, 16, 0, tzinfo=ist)))
        # Saturday 11:00 IST -> closed
        self.assertFalse(is_indian_market_open(datetime.datetime(2026, 12, 19, 11, 0, tzinfo=ist)))

    def test_daemon_run_once_cooldown_and_limits(self):
        executed = []
        signaled = []
        bull_df = _sample_bullish_indicator_df()

        def fake_exec(**kwargs):
            executed.append(kwargs)
            return {"status": "COMPLETE", "order_id": f"ORD_{len(executed)}"}

        daemon = AutoTradingDaemon(
            watchlist=["TCS.NS", "INFY.NS", "WIPRO.NS"],
            strategy_name="Pullback EMA",
            broker_name="Paper Simulator",
            quantity=5,
            paper_mode=True,
            max_orders_per_cycle=2,
            cooldown_seconds=3600,
            market_hours_only=False,
            data_fetcher=lambda t: bull_df,
            order_executor=fake_exec,
            on_signal=signaled.append,
        )

        # Cycle 1: triggers 2 orders, 3rd hits CYCLE_LIMIT
        r1 = daemon.run_once()
        self.assertEqual(len(executed), 2)
        self.assertEqual(len(signaled), 2)
        self.assertEqual(r1[2]["status"], "CYCLE_LIMIT")

        # Cycle 2: first two hit COOLDOWN, 3rd places an order!
        r2 = daemon.run_once()
        self.assertEqual(r2[0]["status"], "COOLDOWN")
        self.assertEqual(r2[1]["status"], "COOLDOWN")
        self.assertEqual(len(executed), 3)

    def test_daemon_start_stop_lifecycle(self):
        bull_df = _sample_bullish_indicator_df()
        calls = {"n": 0}

        def fake_exec(**kwargs):
            calls["n"] += 1
            return {"status": "COMPLETE", "order_id": f"T_{calls['n']}"}

        daemon = AutoTradingDaemon(
            watchlist=["RELIANCE.NS"],
            interval_seconds=0.05,
            cooldown_seconds=0.0,
            market_hours_only=False,
            data_fetcher=lambda t: bull_df,
            order_executor=fake_exec,
        )
        self.assertTrue(daemon.start())
        self.assertTrue(daemon.is_running())
        time.sleep(0.18)
        self.assertTrue(daemon.stop(timeout=2.0))
        self.assertFalse(daemon.is_running())
        st_info = daemon.get_status()
        self.assertGreaterEqual(st_info["cycles_run"], 1)
        self.assertGreaterEqual(st_info["total_orders"], 1)

    def test_get_auto_trader_singleton(self):
        self.assertIs(get_auto_trader(), get_auto_trader())


if __name__ == "__main__":
    unittest.main()
