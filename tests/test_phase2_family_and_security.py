import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

import data.database as db
import engine.autopilot as ap
import utils.security as sec
import worker


def _series_df(closes, dates=None) -> pd.DataFrame:
    c = np.asarray(closes, dtype=float)
    if dates is None:
        dates = pd.date_range("2022-01-03", periods=len(c), freq="B")
    return pd.DataFrame({
        "Date": dates,
        "Open": c * 0.995,
        "High": c * 1.01,
        "Low": c * 0.99,
        "Close": c,
        "Volume": np.full(len(c), 50000.0),
    })


class TestEncryptedCredentials(unittest.TestCase):
    def test_encrypt_decrypt_roundtrip_and_plaintext_compat(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = json.dumps({"api_key": "k_123", "secret": "s_456"})
            enc = sec.encrypt_secret(plain, key_dir=tmp)
            self.assertTrue(sec.is_encrypted(enc))
            self.assertNotIn("k_123", enc)
            self.assertEqual(sec.decrypt_secret(enc, key_dir=tmp), plain)
            # Legacy plaintext passes through cleanly
            self.assertEqual(sec.decrypt_secret(plain, key_dir=tmp), plain)

    def test_database_stores_credentials_encrypted_at_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sec.db"
            db.init_db(db_path=db_path)
            creds = {"api_key": "MY_SUPER_SECRET_KEY", "api_secret": "MY_SECRET"}
            db.save_broker_credentials("Zerodha Kite Connect", creds, db_path=db_path)

            # Inspect raw SQLite row — plaintext must NOT appear
            conn = sqlite3.connect(db_path)
            raw_val = conn.execute(
                "SELECT credentials_json FROM broker_credentials WHERE broker_name = ?",
                ("Zerodha Kite Connect",),
            ).fetchone()[0]
            conn.close()
            self.assertTrue(raw_val.startswith("enc:v1:"))
            self.assertNotIn("MY_SUPER_SECRET_KEY", raw_val)

            # Transparently decrypted on load
            loaded = db.load_broker_credentials("Zerodha Kite Connect", db_path=db_path)
            self.assertEqual(loaded["api_key"], "MY_SUPER_SECRET_KEY")


class TestWatchdogStressAndSimpleBrief(unittest.TestCase):
    def test_open_position_watchdog_classifications(self):
        positions = [
            {"source": "Ledger", "ticker": "STOP.NS", "name": "StopCo", "sleeve": "SWING", "entry_price": 100.0, "stop_loss": 95.0, "target_1": 115.0, "qty": 10},
            {"source": "Ledger", "ticker": "GAIN.NS", "name": "GainCo", "sleeve": "SWING", "entry_price": 100.0, "stop_loss": 95.0, "target_1": 110.0, "qty": 10},
            {"source": "Ledger", "ticker": "TRAIL.NS", "name": "TrailCo", "sleeve": "SWING", "entry_price": 100.0, "stop_loss": 95.0, "target_1": 120.0, "qty": 10},
            {"source": "Ledger", "ticker": "HOLD.NS", "name": "HoldCo", "sleeve": "CORE", "entry_price": 100.0, "stop_loss": 85.0, "target_1": 130.0, "qty": 10},
        ]
        data_map = {
            "STOP.NS": _series_df(np.linspace(102, 92, 60)),
            "GAIN.NS": _series_df(np.linspace(98, 113, 60)),
            "TRAIL.NS": _series_df(np.linspace(98, 107, 60)),
            "HOLD.NS": _series_df(np.linspace(99, 102, 60)),
        }
        acts = {a["ticker"]: a for a in ap.check_open_position_actions(open_positions=positions, data_map=data_map)}
        self.assertEqual(acts["STOP.NS"]["code"], "EXIT_STOP_HIT")
        self.assertEqual(acts["GAIN.NS"]["code"], "TAKE_HALF_PROFIT")
        self.assertEqual(acts["TRAIL.NS"]["code"], "MOVE_STOP_UP")
        self.assertEqual(acts["TRAIL.NS"]["suggested_new_stop"], 100.0)
        self.assertEqual(acts["HOLD.NS"]["code"], "HOLD_STEADY")

    def test_portfolio_stress_backtest_gold_cushion(self):
        n = 260
        eq = np.concatenate([np.linspace(100, 140, 130), np.linspace(140, 98, 65), np.linspace(98, 130, 65)])
        gold = np.concatenate([np.linspace(100, 115, 130), np.linspace(115, 135, 65), np.linspace(135, 142, 65)])
        silver = np.concatenate([np.linspace(100, 112, 130), np.linspace(112, 128, 65), np.linspace(128, 140, 65)])
        res = ap.run_portfolio_stress_backtest(
            market="IN",
            capital=100000.0,
            data_map={
                "^NSEI": _series_df(eq),
                "GOLDBEES.NS": _series_df(gold),
                "SILVERBEES.NS": _series_df(silver),
            },
        )
        self.assertTrue(res["available"])
        self.assertLess(res["max_dd_blend"], res["max_dd_bench"])
        self.assertGreater(res["end_value_blend"], res["end_value_bench"])
        self.assertIn("worst temporary drop", res["plain_summary"])

    def test_format_simple_brief_is_jargon_free(self):
        report = {
            "market": "IN",
            "currency": "₹",
            "regime": {
                "regime": "CAUTION",
                "emoji": "🟡",
                "sizing_multiplier": 0.5,
                "allocation": ap.REGIME_ALLOCATIONS["CAUTION"],
            },
            "metals": {
                "assets": [
                    {"metal": "GOLD", "ticker": "GOLDBEES.NS", "action": "ACCUMULATE", "price": 80.0, "portfolio_weight_pct": 13.0, "target_amount": 13000.0, "qty": 162},
                ]
            },
            "core": [{"name": "TCS", "ticker": "TCS.NS", "action": "ACCUMULATE", "ret_1y": 18.5, "weight_pct": 20.0}],
            "swings": [{"name": "Infosys", "ticker": "INFY.NS", "price": 1800.0, "target_1": 1950.0, "stop_loss": 1720.0, "qty": 10, "risk_amount": 800.0}],
            "watch_actions": [{"name": "HDFC", "pnl_pct": 6.2, "badge": "🟡", "code": "MOVE_STOP_UP", "plain_title": "Move Safety Exit to Cost"}],
            "stress_test": {"available": True, "plain_summary": "Balanced plan cushioned drops by 8%."},
        }
        txt = ap.format_simple_brief(report)
        self.assertIn("Market Mood", txt)
        self.assertIn("Safety Exit", txt)
        self.assertIn("worst-case loss", txt)
        self.assertIn("Gold", txt)
        # No intimidating quant jargon
        for jargon in ("Sharpe", "Profit Factor", "ATR_14", "MACD", "CVaR", "RISK_OFF"):
            self.assertNotIn(jargon, txt)

    def test_worker_simple_style_flag(self):
        fake = {
            "generated_at": "2026-12-29T09:00:00",
            "market": "IN",
            "regime": {"regime": "RISK_ON"},
            "metals": {"assets": [{"ticker": "GOLDBEES.NS"}]},
            "swings": [],
            "core": [{"ticker": "TCS.NS"}],
            "watch_actions": [],
            "logged_new": 0,
            "graded": 0,
            "closed": 0,
            "scorecard": {"overall": {"open": 0, "closed": 0, "win_rate": 0.0}},
            "brief_markdown": "PRO BRIEF",
            "simple_brief_markdown": "SIMPLE BRIEF",
        }
        with patch("worker.run_autopilot_cycle", return_value=fake):
            self.assertEqual(worker.main(["--mode", "morning", "--style", "simple", "--dry-run", "--json"]), 0)

    def test_build_simple_family_pdf_valid_bytes(self):
        report = {
            "generated_at": "2026-12-29T09:00:00",
            "market": "IN",
            "capital": 250000.0,
            "currency": "₹",
            "regime": {
                "regime": "RISK_ON",
                "allocation": ap.REGIME_ALLOCATIONS["RISK_ON"],
            },
            "watch_actions": [
                {"name": "HDFC Bank", "ticker": "HDFCBANK.NS", "pnl_pct": 6.4, "plain_title": "Move Safety Exit to Cost"},
            ],
            "metals": {
                "assets": [
                    {"metal": "GOLD", "name": "Nippon Gold BeES", "ticker": "GOLDBEES.NS", "action": "ACCUMULATE", "price": 80.0, "portfolio_weight_pct": 6.5, "qty": 203},
                    {"metal": "SILVER", "name": "Nippon Silver BeES", "ticker": "SILVERBEES.NS", "action": "HOLD", "price": 95.0, "portfolio_weight_pct": 3.5, "qty": 92},
                ]
            },
            "core": [{"name": "TCS", "ticker": "TCS.NS", "action": "ACCUMULATE", "price": 4100.0, "weight_pct": 25.0, "ret_1y": 18.2}],
            "swings": [{"name": "Infosys", "ticker": "INFY.NS", "price": 1850.0, "target_1": 2010.0, "stop_loss": 1765.0, "qty": 12, "risk_amount": 1020.0}],
            "stress_test": {"available": True, "plain_summary": "Over the last 5.0 years, ₹250,000 grew steadily with lower drops."},
        }
        pdf_bytes = ap.build_simple_family_pdf(report)
        self.assertIsInstance(pdf_bytes, bytes)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        self.assertGreater(len(pdf_bytes), 1500)


if __name__ == "__main__":
    unittest.main()
