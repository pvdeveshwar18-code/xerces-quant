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
from analytics.strategy_bot import (
    AutoTradingDaemon,
    evaluate_live_strategy_signal,
    get_auto_trader,
    is_indian_market_open,
    is_market_open_for_ticker,
    is_us_market_open,
)
from brokers.executor import execute_order, SUPPORTED_BROKERS
from notifications.alert_dispatcher import AlertDispatcher, _get_currency_symbol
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

    def test_batch_ohlcv_swr_fresh_and_stale_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"XERCES_CACHE_DIR": tmpdir}):
                loader.clear_swr_cache(remove_disk=True)
                sample = _sample_ohlcv(20)
                idx_df = sample.set_index("Date")
                batch_frame = pd.concat({"TCS.NS": idx_df, "INFY.NS": idx_df}, axis=1)

                with patch("data.loader.yf.download", return_value=batch_frame) as mock_dl:
                    res1 = loader.load_batch_ohlcv(["TCS.NS", "INFY.NS"], period="1y", ttl_seconds=60)
                    self.assertEqual(mock_dl.call_count, 1)
                    self.assertIn("TCS.NS", res1)
                    self.assertIn("INFY.NS", res1)

                    # Second call hits fresh SWR cache (no network call)
                    res2 = loader.load_batch_ohlcv(["TCS.NS", "INFY.NS"], period="1y", ttl_seconds=60)
                    self.assertEqual(mock_dl.call_count, 1)
                    self.assertEqual(len(res2["TCS.NS"]), 20)

                # Clear memory cache, expire TTL, fail download -> serves stale disk cache
                loader.clear_swr_cache(remove_disk=False)
                with patch("data.loader.yf.download", side_effect=RuntimeError("429 rate limited")):
                    res3 = loader.load_batch_ohlcv(["TCS.NS"], period="1y", ttl_seconds=-1)
                self.assertIn("TCS.NS", res3)
                self.assertEqual(loader.get_swr_cache_status("batch:TCS.NS:1y:1d")["source"], "stale_cache")
                stats = loader.get_swr_cache_stats()
                self.assertGreaterEqual(stats["stale_cache"], 1)
                loader.clear_swr_cache(remove_disk=True)

    def test_paper_simulator_forces_paper_mode(self):
        self.assertIn("Paper Simulator", SUPPORTED_BROKERS)
        with patch("brokers.executor.db.add_audit_entry"):
            res = execute_order(
                broker_name="Paper Simulator",
                symbol="TCS.NS",
                transaction_type="BUY",
                quantity=5,
                price=3800.0,
                paper_mode=False,
            )
        self.assertTrue(res["paper_mode"])
        self.assertTrue(str(res["order_id"]).startswith("SIM_"))

    def test_failed_order_does_not_trigger_cooldown_or_count(self):
        bull_df = _sample_bullish_indicator_df()
        calls = {"n": 0}
        notified = []

        def flaky_exec(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"status": "REJECTED", "order_id": "-", "message": "Insufficient margin"}
            return {"status": "COMPLETE", "order_id": f"OK_{calls['n']}"}

        daemon = AutoTradingDaemon(
            watchlist=["TCS.NS"],
            cooldown_seconds=3600,
            market_hours_only=False,
            data_fetcher=lambda t: bull_df,
            order_executor=flaky_exec,
            on_signal=notified.append,
        )
        r1 = daemon.run_once()
        self.assertEqual(r1[0]["status"], "REJECTED")
        self.assertEqual(daemon.get_status()["total_orders"], 0)
        self.assertEqual(len(notified), 0)

        # Retry immediately: must NOT be blocked by cooldown
        r2 = daemon.run_once()
        self.assertEqual(r2[0]["status"], "COMPLETE")
        self.assertEqual(daemon.get_status()["total_orders"], 1)
        self.assertEqual(len(notified), 1)

    def test_market_hours_per_ticker_and_currency_formatting(self):
        # Monday 15:00 UTC = 20:30 IST (NSE closed) = 10:00 EST (US open)
        mon_utc = datetime.datetime(2026, 12, 21, 15, 0, tzinfo=datetime.timezone.utc)
        self.assertFalse(is_market_open_for_ticker("RELIANCE.NS", now_dt=mon_utc))
        self.assertTrue(is_market_open_for_ticker("AAPL", now_dt=mon_utc))
        self.assertTrue(is_us_market_open(now_dt=mon_utc))

        bull_df = _sample_bullish_indicator_df()
        sig_us = evaluate_live_strategy_signal(bull_df, ticker="AAPL")
        self.assertIn("$", sig_us["rationale"])
        sig_in = evaluate_live_strategy_signal(bull_df, ticker="RELIANCE.NS")
        self.assertIn("₹", sig_in["rationale"])

    def test_daemon_sqlite_persistence_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "daemon.db")
            db.init_db(db_path=db_path)
            bull_df = _sample_bullish_indicator_df()

            d1 = AutoTradingDaemon(
                watchlist=["INFY.NS"],
                quantity=7,
                market_hours_only=False,
                data_fetcher=lambda t: bull_df,
                order_executor=lambda **kw: {"status": "COMPLETE", "order_id": "P_1"},
                persist=True,
                db_path=db_path,
            )
            d1.configure(watchlist=["INFY.NS", "TCS.NS"], min_strength=65)
            d1.run_once()

            d2 = AutoTradingDaemon(persist=True, db_path=db_path)
            st2 = d2.get_status()
            self.assertEqual(st2["config"]["watchlist"], ["INFY.NS", "TCS.NS"])
            self.assertEqual(st2["config"]["min_strength"], 65)
            self.assertGreaterEqual(len(st2["recent_events"]), 1)

            d2.clear_events()
            d3 = AutoTradingDaemon(persist=True, db_path=db_path)
            self.assertEqual(d3.get_status()["recent_events"], [])

    def test_alert_dispatcher_currency_and_strategy_signal(self):
        self.assertEqual(_get_currency_symbol("AAPL"), "$")
        self.assertEqual(_get_currency_symbol("RELIANCE.NS"), "₹")
        disp = AlertDispatcher(telegram_bot_token="T", telegram_chat_id="C", discord_webhook_url="https://example.com")
        with patch.object(disp, "send_telegram_alert", return_value=True) as m_tg, \
             patch.object(disp, "send_discord_alert", return_value=True) as m_dc:
            ok = disp.dispatch_strategy_signal({
                "ticker": "AAPL", "action": "BUY", "strength": 80,
                "price": 225.0, "stop_loss": 218.0, "take_profit": 239.0,
                "order_id": "SIM_1", "paper_mode": True,
            })
        self.assertTrue(ok)
        self.assertIn("$225.00", m_tg.call_args[0][0])
        self.assertIn("AAPL", m_dc.call_args.kwargs["title"])

    def test_xerces_plus_delegates_batch_and_intraday_to_loader(self):
        sample = _sample_ohlcv(10)
        with patch("xerces_plus.load_batch_ohlcv", return_value={"A.NS": sample, "B.NS": sample}) as m_batch:
            perf = xp.compute_sector_performance.__wrapped__({"IT": [("A", "A"), ("B", "B")]})
            self.assertTrue(m_batch.called)
            self.assertEqual(len(perf), 1)
        with patch("xerces_plus._loader_load_intraday", return_value=sample) as m_intra:
            out = xp.load_intraday("TCS.NS")
            m_intra.assert_called_once()
            self.assertEqual(len(out), 10)


if __name__ == "__main__":
    unittest.main()
