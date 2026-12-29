import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

import data.database as db
import engine.autopilot as ap
import worker
from analytics.strategy_bot import AutoTradingDaemon


def _trend_df(n: int = 260, start: float = 100.0, end: float = 180.0, vol: float = 1.0, volume: float = 50000.0) -> pd.DataFrame:
    dates = pd.date_range("2025-12-01", periods=n, freq="B")
    base = np.linspace(start, end, n)
    wave = vol * np.sin(np.arange(n) * 0.35)
    close = np.maximum(1.0, base + wave)
    return pd.DataFrame({
        "Date": dates,
        "Open": close - 0.5,
        "High": close + 2.0,
        "Low": close - 2.0,
        "Close": close,
        "Volume": np.full(n, volume),
    })


def _flat_vix(val: float) -> pd.DataFrame:
    dates = pd.date_range("2026-09-01", periods=30, freq="B")
    return pd.DataFrame({"Date": dates, "Close": np.full(30, val)})


class TestMarketRegimeAndMetals(unittest.TestCase):
    def test_detect_market_regime_states(self):
        bull = _trend_df(260, 100, 180)
        bear = _trend_df(260, 180, 100)

        r_on = ap.detect_market_regime("IN", bench_df=bull, vix_df=_flat_vix(13.0))
        self.assertEqual(r_on["regime"], "RISK_ON")
        self.assertEqual(r_on["sizing_multiplier"], 1.0)

        r_caut = ap.detect_market_regime("IN", bench_df=bull, vix_df=_flat_vix(19.5))
        self.assertEqual(r_caut["regime"], "CAUTION")
        self.assertEqual(r_caut["sizing_multiplier"], 0.5)

        r_off = ap.detect_market_regime("IN", bench_df=bear, vix_df=_flat_vix(24.0))
        self.assertEqual(r_off["regime"], "RISK_OFF")
        self.assertEqual(r_off["sizing_multiplier"], 0.0)
        self.assertEqual(r_off["allocation"]["metals_pct"], 0.30)

    def test_metals_sleeve_gold_silver_ratio_tilts(self):
        regime = ap.detect_market_regime("IN", bench_df=_trend_df(260, 100, 180), vix_df=_flat_vix(13.0))
        data_high_ratio = {
            "GOLDBEES.NS": _trend_df(260, 60, 85),
            "SILVERBEES.NS": _trend_df(260, 75, 110),
            "GC=F": _trend_df(260, 2600, 2700),  # ratio ~90 (>80 -> tilt silver)
            "SI=F": _trend_df(260, 29, 30),
        }
        res_hi = ap.evaluate_metals_sleeve("IN", capital=100000.0, regime=regime, data_map=data_high_ratio)
        self.assertGreater(res_hi["gold_silver_ratio"], 80.0)
        by_metal = {a["metal"]: a for a in res_hi["assets"]}
        self.assertGreater(by_metal["SILVER"]["share_of_metals_pct"], by_metal["GOLD"]["share_of_metals_pct"])
        self.assertEqual(by_metal["GOLD"]["ticker"], "GOLDBEES.NS")
        self.assertEqual(by_metal["SILVER"]["ticker"], "SILVERBEES.NS")

        data_low_ratio = {
            "GLD": _trend_df(260, 200, 250),
            "SLV": _trend_df(260, 25, 35),
            "GC=F": _trend_df(260, 2300, 2400),  # ratio ~60 (<=65 -> tilt gold)
            "SI=F": _trend_df(260, 38, 40),
        }
        res_lo = ap.evaluate_metals_sleeve("US", capital=10000.0, regime=regime, data_map=data_low_ratio)
        by_metal_us = {a["metal"]: a for a in res_lo["assets"]}
        self.assertLessEqual(res_lo["gold_silver_ratio"], 65.0)
        self.assertGreater(by_metal_us["GOLD"]["share_of_metals_pct"], by_metal_us["SILVER"]["share_of_metals_pct"])
        self.assertEqual(by_metal_us["GOLD"]["ticker"], "GLD")


class TestCoreAndSwingEngines(unittest.TestCase):
    def test_core_compounders_ranking_and_weights(self):
        universe = [("Strong", "STRONG.NS"), ("Weak", "WEAK.NS"), ("Steady", "STEADY.NS")]
        data_map = {
            "STRONG.NS": _trend_df(260, 100, 200, vol=1.0),
            "STEADY.NS": _trend_df(260, 100, 145, vol=0.5),
            "WEAK.NS": _trend_df(260, 200, 95, vol=3.0),
        }
        top = ap.evaluate_core_compounders(universe, capital=100000.0, sleeve_pct=0.65, market="IN", top_n=3, data_map=data_map)
        self.assertEqual(top[0]["ticker"], "STRONG.NS")
        self.assertEqual(top[-1]["ticker"], "WEAK.NS")
        self.assertEqual(top[-1]["action"], "TRIM")
        self.assertEqual(top[-1]["weight_pct"], 0.0)
        self.assertAlmostEqual(sum(x["weight_pct"] for x in top), 65.0, places=0)

    def test_swing_cards_respect_risk_off_and_pause(self):
        bull = _trend_df(260, 100, 180)
        risk_off = {"regime": "RISK_OFF", "sizing_multiplier": 0.0, "allocation": ap.REGIME_ALLOCATIONS["RISK_OFF"]}
        self.assertEqual(
            ap.evaluate_swing_action_cards([("TCS", "TCS.NS")], regime=risk_off, data_map={"TCS.NS": bull}),
            [],
        )
        risk_on = {"regime": "RISK_ON", "sizing_multiplier": 1.0, "allocation": ap.REGIME_ALLOCATIONS["RISK_ON"]}
        self.assertEqual(
            ap.evaluate_swing_action_cards(
                [("TCS", "TCS.NS")],
                regime=risk_on,
                paused_strategies=["Swing Confluence + Flow"],
                data_map={"TCS.NS": bull},
            ),
            [],
        )

    def test_full_autopilot_cycle_and_brief_format(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "ap.db")
            db.init_db(db_path=db_path)
            bull = _trend_df(260, 100, 180)
            mock_batch = {
                t: bull for t in [
                    "^NSEI", "GOLDBEES.NS", "SILVERBEES.NS", "GC=F", "SI=F",
                    "RELIANCE.NS", "TCS.NS", "INFY.NS", "HDFCBANK.NS",
                ]
            }
            mock_batch["^INDIAVIX"] = _flat_vix(13.0)
            mock_batch["GC=F"] = _trend_df(260, 2600, 2700)
            mock_batch["SI=F"] = _trend_df(260, 29, 31)

            with patch("engine.autopilot.load_batch_ohlcv", return_value=mock_batch), \
                 patch("engine.autopilot._build_universe", return_value=[("Reliance", "RELIANCE.NS"), ("TCS", "TCS.NS")]):
                report = ap.run_autopilot_cycle(market="IN", capital=100000.0, log_signals=True, notify=False, db_path=db_path)

            self.assertEqual(report["regime"]["regime"], "RISK_ON")
            self.assertIn("GOLD & SILVER HEDGE SLEEVE", report["brief_markdown"])
            self.assertIn("GOLDBEES.NS", report["brief_markdown"])
            self.assertIn("SILVERBEES.NS", report["brief_markdown"])
            self.assertGreaterEqual(report["logged_new"], 1)


class TestSignalLedgerAndGuardrails(unittest.TestCase):
    def test_ledger_grading_and_auto_pause(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "ledger.db")
            db.init_db(db_path=db_path)
            today_iso = datetime.date.today().isoformat()

            # Insert idempotently
            inserted = db.log_signal_db({
                "created_date": today_iso,
                "ticker": "TCS.NS",
                "name": "TCS",
                "sleeve": "SWING",
                "strategy": "StratA",
                "action": "BUY",
                "entry_price": 100.0,
                "stop_loss": 95.0,
                "target_1": 110.0,
                "benchmark_entry": 20000.0,
            }, db_path=db_path)
            self.assertTrue(inserted)
            # Duplicate ignored
            self.assertFalse(db.log_signal_db({
                "created_date": today_iso,
                "ticker": "TCS.NS",
                "sleeve": "SWING",
                "strategy": "StratA",
                "entry_price": 100.0,
            }, db_path=db_path))

            # Price hits target_1
            hit_df = pd.DataFrame({
                "Date": [pd.Timestamp(today_iso)],
                "Open": [101.0], "High": [112.0], "Low": [99.0], "Close": [111.0], "Volume": [10000.0],
            })
            bench_df = pd.DataFrame({
                "Date": [pd.Timestamp(today_iso)],
                "Open": [20000.0], "High": [20400.0], "Low": [19900.0], "Close": [20400.0], "Volume": [10000.0],
            })
            g = ap.grade_open_signals(data_map={"TCS.NS": hit_df, "^NSEI": bench_df}, db_path=db_path)
            self.assertEqual(g["closed"], 1)
            row = db.load_signals_db(db_path=db_path)[0]
            self.assertEqual(row["status"], "TARGET_HIT")
            self.assertAlmostEqual(row["pnl_pct"], 10.0, places=2)
            self.assertAlmostEqual(row["alpha_pct"], 8.0, places=2)  # 10% - 2%

            # Log 10 losing closed signals -> auto-pause BadStrat
            for i in range(10):
                db.log_signal_db({
                    "signal_key": f"bad:{i}",
                    "created_date": today_iso,
                    "ticker": f"BAD{i}.NS",
                    "sleeve": "SWING",
                    "strategy": "BadStrat",
                    "action": "BUY",
                    "entry_price": 100.0,
                    "status": "STOP_HIT",
                    "pnl_pct": -4.0,
                }, db_path=db_path)
            sc = db.compute_trust_scorecard_db(db_path=db_path)
            self.assertIn("BadStrat", sc["paused_strategies"])

    def test_daemon_guardrails(self):
        bull = _trend_df(60, 100, 180)
        from analytics.indicators import add_indicators
        bull_ind = add_indicators(bull)
        # Override last bar so Pullback EMA triggers BUY deterministically
        bull_ind.loc[bull_ind.index[-1], "Close"] = 180.0
        bull_ind.loc[bull_ind.index[-1], "SMA_20"] = 175.0
        bull_ind.loc[bull_ind.index[-1], "SMA_50"] = 165.0
        bull_ind.loc[bull_ind.index[-1], "RSI_14"] = 55.0

        # 1. Daily loss circuit breaker
        d_cb = AutoTradingDaemon(
            watchlist=["TCS.NS"],
            market_hours_only=False,
            data_fetcher=lambda t: bull_ind,
            order_executor=lambda **kw: {"status": "COMPLETE", "order_id": "X"},
            max_daily_loss_pct=2.0,
            daily_pnl_pct_provider=lambda: -2.5,
        )
        self.assertEqual(d_cb.run_once()[0]["status"], "CIRCUIT_BREAKER")

        # 2. Strategy paused guard
        d_pause = AutoTradingDaemon(
            watchlist=["TCS.NS"],
            strategy_name="BadStrat",
            market_hours_only=False,
            data_fetcher=lambda t: bull_ind,
            order_executor=lambda **kw: {"status": "COMPLETE", "order_id": "X"},
            paused_strategies_provider=lambda: ["BadStrat"],
        )
        self.assertEqual(d_pause.run_once()[0]["status"], "STRATEGY_PAUSED")

        # 3. Sector cap (3 bank stocks, max_per_sector=2)
        d_sec = AutoTradingDaemon(
            watchlist=["HDFCBANK.NS", "ICICIBANK.NS", "SBIN.NS"],
            market_hours_only=False,
            cooldown_seconds=0.0,
            max_per_sector=2,
            data_fetcher=lambda t: bull_ind,
            order_executor=lambda **kw: {"status": "COMPLETE", "order_id": "OK"},
        )
        res = d_sec.run_once()
        self.assertEqual(res[0]["status"], "COMPLETE")
        self.assertEqual(res[1]["status"], "COMPLETE")
        self.assertEqual(res[2]["status"], "SECTOR_CAP")

    def test_worker_cli_modes(self):
        fake_report = {
            "generated_at": "2026-12-29T09:00:00",
            "market": "IN",
            "regime": {"regime": "RISK_ON"},
            "metals": {"assets": [{"ticker": "GOLDBEES.NS"}]},
            "swings": [],
            "core": [{"ticker": "TCS.NS"}],
            "logged_new": 1,
            "graded": 0,
            "closed": 0,
            "scorecard": {"overall": {"open": 1, "closed": 0, "win_rate": 0.0}},
            "brief_markdown": "BRIEF OK",
        }
        with patch("worker.run_autopilot_cycle", return_value=fake_report):
            self.assertEqual(worker.main(["--mode", "morning", "--dry-run", "--json"]), 0)
        with patch("worker.grade_open_signals", return_value={"graded": 2, "closed": 1, "scorecard": {"overall": {}}}):
            self.assertEqual(worker.main(["--mode", "eod", "--dry-run"]), 0)


if __name__ == "__main__":
    unittest.main()
