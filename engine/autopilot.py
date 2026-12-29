"""
Autonomous Dual-Sleeve & Precious Metals Opportunity Engine for XERCES.

Turns XERCES from a manual research dashboard into a push-based wealth engine:
  1. Market Regime Switch (Risk-On / Caution / Risk-Off) using Benchmark + VIX
  2. Long-Term Core Compounders Sleeve (1–10 Year Horizon, low turnover)
  3. Gold & Silver Hedge / Metals Sleeve (tradable ETFs + Gold/Silver Ratio tilt)
  4. Tactical Swing Sleeve (1–4 Week Horizon, net-of-tax expectancy gate + whale flow)
  5. Self-Grading Signal Ledger & Trust Scorecard (tracks forward P&L and Alpha)
"""

from __future__ import annotations

import datetime
import logging
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from analytics.capital_flow import compute_capital_flow
from analytics.friction import calculate_indian_equity_friction
from analytics.indicators import add_indicators
from data.database import (
    compute_trust_scorecard_db,
    load_signals_db,
    load_watchlist_db,
    log_signal_db,
    update_signal_outcome_db,
)
from data.loader import get_currency_symbol, load_batch_ohlcv, load_ohlcv
from engine.decision_engine import evaluate_stock

logger = logging.getLogger(__name__)

# Curated high-liquidity default universes for fast, reliable autonomous scans
DEFAULT_CORE_UNIVERSE_IN: List[Tuple[str, str]] = [
    ("Reliance Industries", "RELIANCE.NS"),
    ("HDFC Bank", "HDFCBANK.NS"),
    ("ICICI Bank", "ICICIBANK.NS"),
    ("TCS", "TCS.NS"),
    ("Infosys", "INFY.NS"),
    ("SBI", "SBIN.NS"),
    ("Bharti Airtel", "BHARTIARTL.NS"),
    ("Larsen & Toubro", "LT.NS"),
    ("ITC", "ITC.NS"),
    ("Sun Pharma", "SUNPHARMA.NS"),
    ("HCL Tech", "HCLTECH.NS"),
    ("Kotak Bank", "KOTAKBANK.NS"),
    ("Axis Bank", "AXISBANK.NS"),
    ("NTPC", "NTPC.NS"),
    ("M&M", "M&M.NS"),
    ("Titan Company", "TITAN.NS"),
    ("Bajaj Finance", "BAJFINANCE.NS"),
    ("UltraTech Cement", "ULTRACEMCO.NS"),
    ("HUL", "HINDUNILVR.NS"),
    ("HAL", "HAL.NS"),
]

DEFAULT_CORE_UNIVERSE_US: List[Tuple[str, str]] = [
    ("Apple", "AAPL"),
    ("Microsoft", "MSFT"),
    ("NVIDIA", "NVDA"),
    ("Alphabet", "GOOGL"),
    ("Amazon", "AMZN"),
    ("Meta", "META"),
    ("Broadcom", "AVGO"),
    ("Berkshire Hathaway", "BRK-B"),
    ("S&P 500 ETF", "SPY"),
    ("NASDAQ 100 ETF", "QQQ"),
]

METALS_CONFIG: Dict[str, Dict] = {
    "IN": {
        "gold": {"name": "Nippon Gold BeES ETF", "ticker": "GOLDBEES.NS", "metal": "GOLD"},
        "silver": {"name": "Nippon Silver BeES ETF", "ticker": "SILVERBEES.NS", "metal": "SILVER"},
        "gold_bench": "GC=F",
        "silver_bench": "SI=F",
        "benchmark": "^NSEI",
        "benchmark_name": "NIFTY 50",
        "vix": "^INDIAVIX",
        "currency": "₹",
    },
    "US": {
        "gold": {"name": "SPDR Gold Shares ETF", "ticker": "GLD", "metal": "GOLD"},
        "silver": {"name": "iShares Silver Trust ETF", "ticker": "SLV", "metal": "SILVER"},
        "gold_bench": "GC=F",
        "silver_bench": "SI=F",
        "benchmark": "^GSPC",
        "benchmark_name": "S&P 500",
        "vix": "^VIX",
        "currency": "$",
    },
}

REGIME_ALLOCATIONS: Dict[str, Dict[str, float]] = {
    "RISK_ON": {"core_pct": 0.65, "swing_pct": 0.20, "metals_pct": 0.10, "cash_pct": 0.05},
    "CAUTION": {"core_pct": 0.50, "swing_pct": 0.10, "metals_pct": 0.20, "cash_pct": 0.20},
    "RISK_OFF": {"core_pct": 0.30, "swing_pct": 0.00, "metals_pct": 0.30, "cash_pct": 0.40},
}


def _normalize_market(market: str) -> str:
    m = str(market or "IN").strip().upper()
    if m.startswith("US") or "NASDAQ" in m or "NYSE" in m:
        return "US"
    return "IN"


def _prepare_indicator_df(raw_df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    if raw_df is None or raw_df.empty or len(raw_df) < 30:
        return None
    work = raw_df.copy()
    for col in ["Open", "High", "Low", "Close", "Volume"]:
        if col in work.columns:
            work[col] = pd.to_numeric(work[col], errors="coerce")
    work = work.dropna(subset=["Close"])
    if len(work) < 30:
        return None
    if "SMA_200" not in work.columns or "RSI_14" not in work.columns or "ATR_14" not in work.columns:
        work = add_indicators(work)
    return work


def _to_decision_engine_df(df: pd.DataFrame) -> pd.DataFrame:
    """Build lowercase DataFrame with EMA_9, EMA_21, and volume_ratio required by evaluate_stock."""
    ev = df.copy()
    ev.columns = [str(c).lower() for c in ev.columns]
    close_s = ev["close"].astype(float)
    if "ema_9" not in ev.columns:
        ev["ema_9"] = close_s.ewm(span=9, adjust=False).mean()
    if "ema_21" not in ev.columns:
        ev["ema_21"] = close_s.ewm(span=21, adjust=False).mean()
    if "volume_ratio" not in ev.columns:
        if "volume" in ev.columns:
            v_avg = ev["volume"].astype(float).rolling(20).mean().replace(0, np.nan)
            ev["volume_ratio"] = (ev["volume"].astype(float) / v_avg).fillna(1.0)
        else:
            ev["volume_ratio"] = 1.0
    return ev


def _compute_perf_metrics(df: pd.DataFrame) -> Dict[str, float]:
    c = df["Close"].astype(float).dropna()
    if len(c) < 2:
        return {"price": 0.0, "ret_3m": 0.0, "ret_6m": 0.0, "ret_1y": 0.0, "sharpe": 0.0, "max_dd": 0.0}
    price = float(c.iloc[-1])

    def _ret(bars: int) -> float:
        if len(c) <= bars:
            return ((price / float(c.iloc[0])) - 1.0) * 100.0
        return ((price / float(c.iloc[-(bars + 1)])) - 1.0) * 100.0

    rets = c.pct_change().dropna()
    std = float(rets.std()) if len(rets) > 1 else 0.0
    sharpe = (float(rets.mean()) / std * np.sqrt(252.0)) if std > 1e-9 else 0.0
    dd = ((c / c.cummax()) - 1.0).min() * 100.0
    return {
        "price": round(price, 2),
        "ret_3m": round(_ret(63), 2),
        "ret_6m": round(_ret(126), 2),
        "ret_1y": round(_ret(252), 2),
        "sharpe": round(float(sharpe), 2),
        "max_dd": round(abs(float(dd)), 2),
    }


def detect_market_regime(
    market: str = "IN",
    bench_df: Optional[pd.DataFrame] = None,
    vix_df: Optional[pd.DataFrame] = None,
) -> Dict:
    """Classify macro market regime as RISK_ON, CAUTION, or RISK_OFF."""
    mk = _normalize_market(market)
    cfg = METALS_CONFIG[mk]
    if bench_df is None:
        bench_df = load_ohlcv(cfg["benchmark"], period="2y")
    if vix_df is None:
        vix_df = load_ohlcv(cfg["vix"], period="6mo")

    b_df = _prepare_indicator_df(bench_df)
    vix_val = None
    if vix_df is not None and not vix_df.empty and "Close" in vix_df.columns:
        v_clean = pd.to_numeric(vix_df["Close"], errors="coerce").dropna()
        if not v_clean.empty:
            vix_val = round(float(v_clean.iloc[-1]), 2)

    if b_df is None or len(b_df) < 50:
        alloc = REGIME_ALLOCATIONS["CAUTION"]
        return {
            "market": mk,
            "benchmark": cfg["benchmark"],
            "benchmark_name": cfg["benchmark_name"],
            "benchmark_price": 0.0,
            "regime": "CAUTION",
            "emoji": "🟡",
            "sizing_multiplier": 0.5,
            "vix": vix_val,
            "allocation": dict(alloc),
            "summary": "Benchmark data unavailable — defaulting to defensive CAUTION sizing (0.5x).",
        }

    last = b_df.iloc[-1]
    close = float(last["Close"])
    sma50 = float(last["SMA_50"]) if pd.notna(last.get("SMA_50")) else close
    sma200 = float(last["SMA_200"]) if pd.notna(last.get("SMA_200")) else sma50
    vix_high = vix_val is not None and vix_val >= (22.0 if mk == "IN" else 25.0)
    vix_elevated = vix_val is not None and vix_val >= (18.0 if mk == "IN" else 20.0)

    if close > sma50 and close > sma200 and not vix_high:
        if vix_elevated:
            regime, emoji, mult = "CAUTION", "🟡", 0.5
            summary = f"{cfg['benchmark_name']} in uptrend but volatility elevated (VIX {vix_val}). Half sizing active."
        else:
            regime, emoji, mult = "RISK_ON", "🟢", 1.0
            summary = f"{cfg['benchmark_name']} above 50 & 200 DMA with calm volatility. Full sizing allowed."
    elif close < sma200 and (close < sma50 or vix_high):
        regime, emoji, mult = "RISK_OFF", "🔴", 0.0
        summary = f"{cfg['benchmark_name']} below 200 DMA (bearish regime). New swing longs paused; rotate toward Gold/Silver & Cash."
    else:
        regime, emoji, mult = "CAUTION", "🟡", 0.5
        summary = f"{cfg['benchmark_name']} mixed between 50 & 200 DMA. Selective half-size entries + higher Gold/Silver hedge."

    return {
        "market": mk,
        "benchmark": cfg["benchmark"],
        "benchmark_name": cfg["benchmark_name"],
        "benchmark_price": round(close, 2),
        "sma50": round(sma50, 2),
        "sma200": round(sma200, 2),
        "vix": vix_val,
        "regime": regime,
        "emoji": emoji,
        "sizing_multiplier": mult,
        "allocation": dict(REGIME_ALLOCATIONS[regime]),
        "summary": summary,
    }


def evaluate_metals_sleeve(
    market: str = "IN",
    capital: float = 100000.0,
    regime: Optional[Dict] = None,
    data_map: Optional[Dict[str, pd.DataFrame]] = None,
) -> Dict:
    """
    Evaluate Gold & Silver investment sleeve using tradable ETFs (GOLDBEES/SILVERBEES or GLD/SLV)
    and the Gold/Silver Ratio to tilt weights dynamically.
    """
    mk = _normalize_market(market)
    cfg = METALS_CONFIG[mk]
    reg = regime or detect_market_regime(market=mk)
    metals_pct = float(reg["allocation"]["metals_pct"])
    metals_budget = float(capital) * metals_pct
    csym = cfg["currency"]

    tickers_needed = [cfg["gold"]["ticker"], cfg["silver"]["ticker"], cfg["gold_bench"], cfg["silver_bench"]]
    fetched = dict(data_map or {})
    missing = [t for t in tickers_needed if t not in fetched]
    if missing:
        fetched.update(load_batch_ohlcv(missing, period="2y", interval="1d", ttl_seconds=1800))

    # Compute Gold/Silver Ratio from global futures (fallback to neutral ratio)
    gs_ratio = None
    g_bench = _prepare_indicator_df(fetched.get(cfg["gold_bench"]))
    s_bench = _prepare_indicator_df(fetched.get(cfg["silver_bench"]))
    if g_bench is not None and s_bench is not None:
        g_px = float(g_bench["Close"].iloc[-1])
        s_px = float(s_bench["Close"].iloc[-1])
        if s_px > 0:
            gs_ratio = round(g_px / s_px, 2)

    if gs_ratio is not None and gs_ratio >= 80.0:
        gold_share, silver_share = 0.45, 0.55
        ratio_note = f"Gold/Silver ratio is {gs_ratio:.1f} (high) — Silver is historically cheap relative to Gold; tilting 55% Silver / 45% Gold."
    elif gs_ratio is not None and gs_ratio <= 65.0:
        gold_share, silver_share = 0.75, 0.25
        ratio_note = f"Gold/Silver ratio is {gs_ratio:.1f} (low) — Gold is relatively cheaper/safer; tilting 75% Gold / 25% Silver."
    else:
        gold_share, silver_share = 0.65, 0.35
        r_txt = f"{gs_ratio:.1f}" if gs_ratio is not None else "N/A"
        ratio_note = f"Gold/Silver ratio is {r_txt} (neutral band 65–80) — standard 65% Gold / 35% Silver hedge split."

    items: List[Dict] = []
    for key, share in (("gold", gold_share), ("silver", silver_share)):
        meta = cfg[key]
        tkr = meta["ticker"]
        df = _prepare_indicator_df(fetched.get(tkr))
        if df is None:
            continue
        metrics = _compute_perf_metrics(df)
        last = df.iloc[-1]
        px = metrics["price"]
        sma50 = float(last["SMA_50"]) if pd.notna(last.get("SMA_50")) else px
        sma200 = float(last["SMA_200"]) if pd.notna(last.get("SMA_200")) else sma50
        rsi = float(last["RSI_14"]) if pd.notna(last.get("RSI_14")) else 50.0
        atr = float(last["ATR_14"]) if pd.notna(last.get("ATR_14")) else px * 0.015

        if px > sma200 and px >= sma50 * 0.98 and rsi < 72:
            action = "ACCUMULATE"
            rationale = f"Healthy uptrend above 200 DMA (RSI {rsi:.1f}). Ideal core {meta['metal'].lower()} hedge SIP/buy."
        elif px > sma200 and rsi >= 72:
            action = "HOLD"
            rationale = f"Uptrend intact but short-term stretched (RSI {rsi:.1f}). Hold existing; add on dips."
        elif px < sma200 and rsi < 38:
            action = "ACCUMULATE"
            rationale = f"Oversold pullback below 200 DMA (RSI {rsi:.1f}). Long-term contrarian {meta['metal'].lower()} accumulation zone."
        else:
            action = "HOLD"
            rationale = f"Consolidating near trend support (RSI {rsi:.1f}). Keep hedge allocation steady."

        target_amt = round(metals_budget * share, 2)
        qty = max(1, int(target_amt // px)) if px > 0 and target_amt >= px else 0

        items.append({
            "metal": meta["metal"],
            "name": meta["name"],
            "ticker": tkr,
            "sleeve": "METALS",
            "strategy": "Metals Hedge + G/S Ratio",
            "action": action,
            "price": px,
            "currency": csym,
            "share_of_metals_pct": round(share * 100.0, 1),
            "portfolio_weight_pct": round(metals_pct * share * 100.0, 1),
            "target_amount": target_amt,
            "qty": qty,
            "rsi": round(rsi, 1),
            "ret_3m": metrics["ret_3m"],
            "ret_1y": metrics["ret_1y"],
            "max_dd": metrics["max_dd"],
            "sharpe": metrics["sharpe"],
            "stop_loss": round(max(0.01, px - 2.5 * atr), 2),
            "target_1": round(px * 1.15, 2),
            "target_2": round(px * 1.30, 2),
            "rationale": rationale,
        })

    return {
        "market": mk,
        "metals_pct": round(metals_pct * 100.0, 1),
        "metals_budget": round(metals_budget, 2),
        "gold_silver_ratio": gs_ratio,
        "ratio_note": ratio_note,
        "currency": csym,
        "assets": items,
    }


def verify_strategy_expectancy(
    df: pd.DataFrame,
    market: str = "IN",
    slippage_bps: float = 5.0,
) -> Dict:
    """
    Fast net-of-friction SMA 20/50 trend-swing backtest gate.
    Ensures autonomous swing cards have positive net edge after taxes/slippage.
    """
    if df is None or len(df) < 80 or "SMA_20" not in df.columns or "SMA_50" not in df.columns:
        return {"trades": 0, "win_rate": 0.0, "profit_factor": 1.0, "net_expectancy_pct": 0.0, "passed": True, "unproven": True}

    sig = (df["SMA_20"].fillna(0) > df["SMA_50"].fillna(0)).astype(int)
    pos_diff = sig.diff().fillna(0).values
    opens = df["Open"].astype(float).values if "Open" in df.columns else df["Close"].astype(float).values
    mk = _normalize_market(market)

    in_trade = False
    entry_p = 0.0
    net_rets: List[float] = []

    for i in range(len(df) - 1):
        if pos_diff[i] == 1 and not in_trade:
            in_trade = True
            entry_p = float(opens[i + 1])
        elif pos_diff[i] == -1 and in_trade:
            in_trade = False
            exit_p = float(opens[i + 1])
            if entry_p <= 0 or exit_p <= 0:
                continue
            if mk == "IN":
                fric = calculate_indian_equity_friction(entry_p, exit_p, quantity=100, slippage_bps=slippage_bps)
                net_rets.append(float(fric["net_pnl_pct"]))
            else:
                gross = ((exit_p - entry_p) / entry_p) * 100.0
                net_rets.append(gross - (slippage_bps * 2.0 / 100.0))

    if not net_rets:
        return {"trades": 0, "win_rate": 0.0, "profit_factor": 1.0, "net_expectancy_pct": 0.0, "passed": True, "unproven": True}

    wins = [r for r in net_rets if r > 0]
    losses = [abs(r) for r in net_rets if r < 0]
    win_rate = (len(wins) / len(net_rets)) * 100.0
    pf = (sum(wins) / sum(losses)) if losses and sum(losses) > 0 else (10.0 if wins else 0.0)
    expectancy = sum(net_rets) / len(net_rets)
    passed = (len(net_rets) < 3) or (pf >= 1.15 and expectancy > 0)

    return {
        "trades": len(net_rets),
        "win_rate": round(win_rate, 1),
        "profit_factor": round(pf, 2),
        "net_expectancy_pct": round(expectancy, 2),
        "passed": passed,
        "unproven": len(net_rets) < 3,
    }


def evaluate_core_compounders(
    universe: List[Tuple[str, str]],
    capital: float = 100000.0,
    sleeve_pct: float = 0.65,
    market: str = "IN",
    top_n: int = 8,
    data_map: Optional[Dict[str, pd.DataFrame]] = None,
) -> List[Dict]:
    """
    Rank long-term compounding candidates (1–10Y horizon) on trend persistence,
    Sharpe ratio, drawdown resilience, and multi-quarter momentum.
    """
    mk = _normalize_market(market)
    csym = "₹" if mk == "IN" else "$"
    tickers = [t for _, t in universe]
    fetched = dict(data_map or {})
    missing = [t for t in tickers if t not in fetched]
    if missing:
        fetched.update(load_batch_ohlcv(missing, period="2y", interval="1d", ttl_seconds=1800))

    scored: List[Dict] = []
    for name, tkr in universe:
        df = _prepare_indicator_df(fetched.get(tkr))
        if df is None or len(df) < 100:
            continue
        m = _compute_perf_metrics(df)
        last = df.iloc[-1]
        px = m["price"]
        sma50 = float(last["SMA_50"]) if pd.notna(last.get("SMA_50")) else px
        sma200 = float(last["SMA_200"]) if pd.notna(last.get("SMA_200")) else sma50
        rsi = float(last["RSI_14"]) if pd.notna(last.get("RSI_14")) else 50.0

        score = 50.0
        # Trend persistence
        if px > sma200:
            score += 18
        else:
            score -= 18
        if sma50 > sma200:
            score += 12
        else:
            score -= 8
        # Risk-adjusted return (Sharpe)
        score += float(np.clip(m["sharpe"] * 12.0, -15.0, 20.0))
        # Drawdown penalty
        score -= float(np.clip((m["max_dd"] - 15.0) * 0.5, 0.0, 20.0))
        # Momentum bonus
        score += float(np.clip(m["ret_6m"] * 0.2, -8.0, 10.0))
        score = round(float(np.clip(score, 0.0, 100.0)), 1)

        if score >= 68 and rsi < 75:
            action = "ACCUMULATE"
            note = "Strong multi-year trend & risk-adjusted compounding profile."
        elif score >= 48:
            action = "HOLD"
            note = "Constructive core holding; accumulate selectively on pullbacks."
        else:
            action = "TRIM"
            note = "Weak long-term trend or elevated drawdown; avoid fresh capital."

        scored.append({
            "name": name,
            "ticker": tkr,
            "sleeve": "CORE",
            "strategy": "Core Compounder 1-10Y",
            "action": action,
            "score": score,
            "price": px,
            "currency": csym,
            "rsi": round(rsi, 1),
            "ret_6m": m["ret_6m"],
            "ret_1y": m["ret_1y"],
            "sharpe": m["sharpe"],
            "max_dd": m["max_dd"],
            "stop_loss": round(min(sma200 * 0.92, px * 0.85), 2),
            "target_1": round(px * 1.20, 2),
            "target_2": round(px * 1.50, 2),
            "rationale": f"{note} (1Y: {m['ret_1y']:+.1f}%, Sharpe: {m['sharpe']:.2f}, MaxDD: -{m['max_dd']:.1f}%)",
        })

    scored.sort(key=lambda x: x["score"], reverse=True)
    top = scored[:top_n]
    investable = [x for x in top if x["action"] != "TRIM"]
    total_score = sum(max(x["score"], 1.0) for x in investable) or 1.0
    core_budget = float(capital) * float(sleeve_pct)

    for item in top:
        if item["action"] == "TRIM":
            item["weight_pct"] = 0.0
            item["target_amount"] = 0.0
            item["qty"] = 0
        else:
            w = max(item["score"], 1.0) / total_score
            item["weight_pct"] = round(w * float(sleeve_pct) * 100.0, 1)
            item["target_amount"] = round(core_budget * w, 2)
            item["qty"] = max(1, int(item["target_amount"] // item["price"])) if item["price"] > 0 and item["target_amount"] >= item["price"] else 0

    return top


def evaluate_swing_action_cards(
    universe: List[Tuple[str, str]],
    capital: float = 100000.0,
    risk_pct: float = 1.0,
    regime: Optional[Dict] = None,
    market: str = "IN",
    max_cards: int = 5,
    paused_strategies: Optional[List[str]] = None,
    data_map: Optional[Dict[str, pd.DataFrame]] = None,
) -> List[Dict]:
    """
    Generate max 3–5 high-conviction swing Action Cards gated by:
      - Market regime sizing multiplier (0x in RISK_OFF pauses new longs)
      - Net-of-friction historical expectancy gate (Profit Factor >= 1.15)
      - Auto-paused strategy guard from the Signal Ledger
    """
    mk = _normalize_market(market)
    reg = regime or detect_market_regime(market=mk)
    mult = float(reg.get("sizing_multiplier", 0.5))
    if mult <= 0.0:
        return []

    paused = set(paused_strategies or [])
    strat_name = "Swing Confluence + Flow"
    if strat_name in paused:
        logger.info("Strategy '%s' is auto-paused by Signal Ledger.", strat_name)
        return []

    tickers = [t for _, t in universe]
    fetched = dict(data_map or {})
    missing = [t for t in tickers if t not in fetched]
    if missing:
        fetched.update(load_batch_ohlcv(missing, period="2y", interval="1d", ttl_seconds=900))

    max_risk_budget = float(capital) * (float(risk_pct) / 100.0) * mult
    candidates: List[Dict] = []

    for name, tkr in universe:
        df = _prepare_indicator_df(fetched.get(tkr))
        if df is None or len(df) < 60:
            continue

        # Expectancy gate (net of taxes/slippage)
        exp = verify_strategy_expectancy(df, market=mk)
        if not exp["passed"]:
            continue

        eval_res = evaluate_stock(_to_decision_engine_df(df), timeframe="Swing Trading (1-4 Weeks)")
        if eval_res.get("decision") != "BUY":
            continue

        px = float(eval_res["current_price"])
        sl = float(eval_res["stop_loss"])
        risk_per_share = max(px - sl, px * 0.005)
        qty = max(1, int(max_risk_budget // risk_per_share))
        actual_risk = round(qty * risk_per_share, 2)

        # Cap single swing position to 20% of capital
        max_pos_val = float(capital) * 0.20 * mult
        if qty * px > max_pos_val and px > 0:
            qty = max(1, int(max_pos_val // px))
            actual_risk = round(qty * risk_per_share, 2)

        whale_sentiment = "NEUTRAL"
        whale_bonus = 0.0
        try:
            cf = compute_capital_flow(df)
            if cf and cf.get("summary"):
                whale_sentiment = str(cf["summary"].get("flow_sentiment", "NEUTRAL"))
                if "ACCUM" in whale_sentiment.upper() or "BULL" in whale_sentiment.upper():
                    whale_bonus = 6.0
                elif "DIST" in whale_sentiment.upper() or "BEAR" in whale_sentiment.upper():
                    whale_bonus = -6.0
        except Exception:
            pass

        conviction = round(float(np.clip(float(eval_res.get("confidence", 50)) + whale_bonus, 0.0, 99.0)), 1)
        csym = get_currency_symbol(tkr)
        bull_reason = (eval_res.get("bullish_factors") or ["Positive short-term trend alignment."])[0]
        risk_note = (eval_res.get("risk_warnings") or eval_res.get("bearish_factors") or [f"Invalidate below {csym}{sl:,.2f}"])[0]

        candidates.append({
            "name": name,
            "ticker": tkr,
            "sleeve": "SWING",
            "strategy": strat_name,
            "action": "BUY",
            "currency": csym,
            "price": px,
            "entry_min": float(eval_res["entry_min"]),
            "entry_max": float(eval_res["entry_max"]),
            "stop_loss": sl,
            "target_1": float(eval_res["target_1"]),
            "target_2": float(eval_res["target_2"]),
            "rr_ratio": float(eval_res["rr_ratio"]),
            "qty": qty,
            "risk_amount": actual_risk,
            "conviction": conviction,
            "whale_flow": whale_sentiment,
            "backtest_pf": exp["profit_factor"],
            "backtest_wr": exp["win_rate"],
            "backtest_trades": exp["trades"],
            "rationale": f"{bull_reason} Whale Flow: {whale_sentiment}. Risk: {risk_note}",
            "risk_note": risk_note,
        })

    candidates.sort(key=lambda c: (c["conviction"], c["backtest_pf"]), reverse=True)
    return candidates[:max_cards]


def grade_open_signals(
    data_map: Optional[Dict[str, pd.DataFrame]] = None,
    db_path: Optional[str] = None,
    max_hold_days_swing: int = 30,
    max_hold_days_core: int = 365,
) -> Dict:
    """
    Mark-to-market all OPEN rows in signal_ledger against latest OHLCV data,
    closing any that hit Stop-Loss, Target 1, or max holding horizon.
    """
    open_rows = load_signals_db(status="OPEN", limit=1000, db_path=db_path)
    if not open_rows:
        return {"graded": 0, "closed": 0, "scorecard": compute_trust_scorecard_db(db_path=db_path)}

    needed = list({r["ticker"] for r in open_rows if r.get("ticker")})
    has_in = any(t.endswith(".NS") or t.endswith(".BO") for t in needed)
    has_us = any(not (t.endswith(".NS") or t.endswith(".BO")) for t in needed)
    if has_in:
        needed.append("^NSEI")
    if has_us:
        needed.append("^GSPC")
    fetched = dict(data_map or {})
    missing = [t for t in needed if t not in fetched]
    if missing:
        fetched.update(load_batch_ohlcv(missing, period="1y", interval="1d", ttl_seconds=900))

    today = datetime.date.today()
    graded = 0
    closed_cnt = 0

    for row in open_rows:
        tkr = row["ticker"]
        raw = fetched.get(tkr)
        if raw is None or raw.empty or "Close" not in raw.columns:
            continue
        df = raw.copy()
        for col in ["Open", "High", "Low", "Close"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["Close"])
        if df.empty:
            continue

        entry_px = float(row.get("entry_price", 0.0) or 0.0)
        if entry_px <= 0:
            continue
        sl = float(row.get("stop_loss", 0.0) or 0.0)
        t1 = float(row.get("target_1", 0.0) or 0.0)
        sleeve = str(row.get("sleeve", "SWING")).upper()
        is_buy = str(row.get("action", "BUY")).upper() in ("BUY", "ACCUMULATE", "LONG")

        created_str = str(row.get("created_date", today.isoformat()))[:10]
        try:
            created_dt = datetime.date.fromisoformat(created_str)
        except ValueError:
            created_dt = today
        age_days = (today - created_dt).days

        # Filter candles since entry date if Date column exists
        post_df = df
        if "Date" in df.columns:
            dates_s = pd.to_datetime(df["Date"], errors="coerce").dt.date
            mask = dates_s >= created_dt
            if mask.any():
                post_df = df[mask]

        high_max = float(post_df["High"].astype(float).max()) if "High" in post_df.columns else float(post_df["Close"].astype(float).max())
        low_min = float(post_df["Low"].astype(float).min()) if "Low" in post_df.columns else float(post_df["Close"].astype(float).min())
        last_close = float(post_df["Close"].astype(float).iloc[-1])

        status = "OPEN"
        exit_px = last_close
        exit_date = None

        if is_buy:
            if sl > 0 and low_min <= sl:
                status, exit_px, exit_date = "STOP_HIT", sl, today.isoformat()
            elif t1 > 0 and high_max >= t1:
                status, exit_px, exit_date = "TARGET_HIT", t1, today.isoformat()
        else:
            if sl > 0 and high_max >= sl:
                status, exit_px, exit_date = "STOP_HIT", sl, today.isoformat()
            elif t1 > 0 and low_min <= t1:
                status, exit_px, exit_date = "TARGET_HIT", t1, today.isoformat()

        max_hold = max_hold_days_core if sleeve in ("CORE", "METALS") else max_hold_days_swing
        if status == "OPEN" and age_days >= max_hold:
            status, exit_px, exit_date = "EXPIRED", last_close, today.isoformat()

        sign = 1.0 if is_buy else -1.0
        pnl_pct = ((exit_px - entry_px) / entry_px) * 100.0 * sign

        bench_tkr = "^NSEI" if (tkr.endswith(".NS") or tkr.endswith(".BO")) else "^GSPC"
        bench_raw = fetched.get(bench_tkr)
        bench_exit = None
        if bench_raw is not None and not bench_raw.empty and "Close" in bench_raw.columns:
            b_clean = pd.to_numeric(bench_raw["Close"], errors="coerce").dropna()
            if not b_clean.empty:
                bench_exit = float(b_clean.iloc[-1])
        bench_entry = row.get("benchmark_entry")
        alpha_pct = pnl_pct
        if bench_entry and bench_exit and float(bench_entry) > 0:
            bench_ret = ((bench_exit - float(bench_entry)) / float(bench_entry)) * 100.0
            alpha_pct = pnl_pct - bench_ret

        update_signal_outcome_db(
            signal_id=row["id"],
            status=status,
            exit_price=exit_px if status != "OPEN" else last_close,
            exit_date=exit_date,
            pnl_pct=pnl_pct,
            benchmark_exit=bench_exit,
            alpha_pct=alpha_pct,
            db_path=db_path,
        )
        graded += 1
        if status != "OPEN":
            closed_cnt += 1

    return {
        "graded": graded,
        "closed": closed_cnt,
        "scorecard": compute_trust_scorecard_db(db_path=db_path),
    }


def _build_universe(market: str) -> List[Tuple[str, str]]:
    mk = _normalize_market(market)
    base = list(DEFAULT_CORE_UNIVERSE_IN if mk == "IN" else DEFAULT_CORE_UNIVERSE_US)
    seen = {t.upper() for _, t in base}
    try:
        for w in load_watchlist_db():
            t = str(w.get("ticker", "")).strip()
            if not t or t.upper() in seen:
                continue
            is_in = t.upper().endswith(".NS") or t.upper().endswith(".BO")
            if (mk == "IN" and is_in) or (mk == "US" and not is_in and not t.startswith("^")):
                seen.add(t.upper())
                base.append((str(w.get("name", t)), t))
    except Exception:
        pass
    return base


def run_autopilot_cycle(
    market: str = "IN",
    capital: float = 100000.0,
    risk_pct: float = 1.0,
    log_signals: bool = True,
    notify: bool = False,
    db_path: Optional[str] = None,
) -> Dict:
    """Execute full dual-sleeve + metals autonomous cycle, log & grade signals, optionally notify."""
    mk = _normalize_market(market)
    cfg = METALS_CONFIG[mk]
    universe = _build_universe(mk)

    # One unified batch fetch for benchmark, VIX, metals ETFs, futures, and equity universe
    all_tickers = list(dict.fromkeys(
        [cfg["benchmark"], cfg["vix"], cfg["gold"]["ticker"], cfg["silver"]["ticker"],
         cfg["gold_bench"], cfg["silver_bench"]] + [t for _, t in universe]
    ))
    data_map = load_batch_ohlcv(all_tickers, period="2y", interval="1d", ttl_seconds=900)

    regime = detect_market_regime(market=mk, bench_df=data_map.get(cfg["benchmark"]), vix_df=data_map.get(cfg["vix"]))
    metals = evaluate_metals_sleeve(market=mk, capital=capital, regime=regime, data_map=data_map)
    core = evaluate_core_compounders(
        universe=universe,
        capital=capital,
        sleeve_pct=regime["allocation"]["core_pct"],
        market=mk,
        top_n=8,
        data_map=data_map,
    )

    scorecard_before = compute_trust_scorecard_db(db_path=db_path)
    # Include Gold & Silver ETFs as eligible tactical swing instruments too
    swing_universe = list(universe) + [
        (cfg["gold"]["name"], cfg["gold"]["ticker"]),
        (cfg["silver"]["name"], cfg["silver"]["ticker"]),
    ]
    swings = evaluate_swing_action_cards(
        universe=swing_universe,
        capital=capital,
        risk_pct=risk_pct,
        regime=regime,
        market=mk,
        max_cards=5,
        paused_strategies=scorecard_before.get("paused_strategies", []),
        data_map=data_map,
    )

    logged_count = 0
    if log_signals:
        today_iso = datetime.date.today().isoformat()
        bench_entry = regime.get("benchmark_price") or None
        for s in swings:
            if log_signal_db({
                "created_date": today_iso,
                "ticker": s["ticker"],
                "name": s["name"],
                "sleeve": "SWING",
                "strategy": s["strategy"],
                "action": s["action"],
                "entry_price": s["price"],
                "stop_loss": s["stop_loss"],
                "target_1": s["target_1"],
                "target_2": s["target_2"],
                "qty": s["qty"],
                "risk_amount": s["risk_amount"],
                "conviction": s["conviction"],
                "regime": regime["regime"],
                "benchmark_entry": bench_entry,
                "rationale": s["rationale"],
            }, db_path=db_path):
                logged_count += 1
        for m_item in metals.get("assets", []):
            if m_item.get("action") == "ACCUMULATE":
                if log_signal_db({
                    "created_date": today_iso,
                    "ticker": m_item["ticker"],
                    "name": m_item["name"],
                    "sleeve": "METALS",
                    "strategy": m_item["strategy"],
                    "action": "ACCUMULATE",
                    "entry_price": m_item["price"],
                    "stop_loss": m_item["stop_loss"],
                    "target_1": m_item["target_1"],
                    "target_2": m_item["target_2"],
                    "qty": m_item["qty"],
                    "risk_amount": 0.0,
                    "conviction": 75.0,
                    "regime": regime["regime"],
                    "benchmark_entry": bench_entry,
                    "rationale": m_item["rationale"],
                }, db_path=db_path):
                    logged_count += 1

    grade_res = grade_open_signals(data_map=data_map, db_path=db_path)

    report = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "market": mk,
        "capital": float(capital),
        "currency": cfg["currency"],
        "regime": regime,
        "metals": metals,
        "core": core,
        "swings": swings,
        "logged_new": logged_count,
        "graded": grade_res["graded"],
        "closed": grade_res["closed"],
        "scorecard": grade_res["scorecard"],
    }
    report["brief_markdown"] = format_opportunity_brief(report)
    report["watch_actions"] = check_open_position_actions(data_map=data_map, db_path=db_path)
    report["stress_test"] = run_portfolio_stress_backtest(
        market=mk,
        capital=capital,
        data_map={
            cfg["benchmark"]: data_map.get(cfg["benchmark"]),
            cfg["gold"]["ticker"]: data_map.get(cfg["gold"]["ticker"]),
            cfg["silver"]["ticker"]: data_map.get(cfg["silver"]["ticker"]),
        },
    )
    report["simple_brief_markdown"] = format_simple_brief(report)

    if notify:
        try:
            from notifications.alert_dispatcher import AlertDispatcher
            mood_lbl = _plain_regime_label(regime["regime"])
            report["notify_result"] = AlertDispatcher().dispatch_opportunity_brief(
                report["simple_brief_markdown"],
                title=f"XERCES Daily Guide ({mk}) — {regime['emoji']} {mood_lbl}",
            )
        except Exception as exc:
            logger.warning("Failed to dispatch opportunity brief: %s", exc)
            report["notify_result"] = {"error": str(exc)}

    return report


def _plain_regime_label(regime: str) -> str:
    r = str(regime or "CAUTION").upper()
    if r == "RISK_ON":
        return "Healthy & Steady"
    if r == "RISK_OFF":
        return "Rough Patch — Play Safe"
    return "Cautious — Go Slow"


def _plain_regime_advice(regime: str) -> str:
    r = str(regime or "CAUTION").upper()
    if r == "RISK_ON":
        return "The overall market is trending nicely upward. You can invest normally across long-term stocks, Gold/Silver, and select short-term ideas."
    if r == "RISK_OFF":
        return "The overall market is weak right now. Pause new short-term trades and keep extra money safe in Cash, Gold, and Silver until things calm down."
    return "The overall market is mixed right now. Stick to half your usual size on new buys and keep a healthy cushion in Gold, Silver, and Cash."


def check_open_position_actions(
    open_positions: Optional[List[Dict]] = None,
    data_map: Optional[Dict[str, pd.DataFrame]] = None,
    db_path: Optional[str] = None,
) -> List[Dict]:
    """
    Open-Position Exit & Trailing-Stop Watchdog.
    Checks open Signal Ledger calls (and any open Trade Journal entries with Exit == 0)
    and returns calm, plain-English hold/protect/profit-taking nudges.
    """
    positions: List[Dict] = []
    if open_positions is not None:
        positions = list(open_positions)
    else:
        for r in load_signals_db(status="OPEN", limit=200, db_path=db_path):
            positions.append({
                "source": "Signal Ledger",
                "ticker": r.get("ticker", ""),
                "name": r.get("name") or r.get("ticker", ""),
                "sleeve": r.get("sleeve", "SWING"),
                "action": r.get("action", "BUY"),
                "entry_price": float(r.get("entry_price", 0.0) or 0.0),
                "stop_loss": float(r.get("stop_loss", 0.0) or 0.0),
                "target_1": float(r.get("target_1", 0.0) or 0.0),
                "qty": int(r.get("qty", 1) or 1),
            })
        try:
            from data.database import load_journal_df_db
            jdf = load_journal_df_db(db_path=db_path)
            if jdf is not None and not jdf.empty:
                open_j = jdf[pd.to_numeric(jdf["Exit"], errors="coerce").fillna(0.0) <= 0.0]
                seen = {p["ticker"].upper() for p in positions}
                for _, jr in open_j.iterrows():
                    raw_t = str(jr.get("Ticker", "")).strip().upper()
                    if not raw_t:
                        continue
                    tkr = raw_t if ("." in raw_t or raw_t.startswith("^") or raw_t.endswith("=F")) else f"{raw_t}.NS"
                    if tkr in seen:
                        continue
                    seen.add(tkr)
                    positions.append({
                        "source": "My Journal",
                        "ticker": tkr,
                        "name": raw_t,
                        "sleeve": "CORE",
                        "action": "BUY" if str(jr.get("Side", "LONG")).upper() == "LONG" else "SELL",
                        "entry_price": float(jr.get("Entry", 0.0) or 0.0),
                        "stop_loss": 0.0,
                        "target_1": 0.0,
                        "qty": int(float(jr.get("Qty", 1) or 1)),
                    })
        except Exception:
            pass

    if not positions:
        return []

    needed = list({str(p.get("ticker", "")).strip() for p in positions if p.get("ticker")})
    fetched = dict(data_map or {})
    missing = [t for t in needed if t not in fetched]
    if missing:
        fetched.update(load_batch_ohlcv(missing, period="1y", interval="1d", ttl_seconds=900))

    actions: List[Dict] = []
    for p in positions:
        tkr = str(p.get("ticker", "")).strip()
        raw = fetched.get(tkr)
        if raw is None or raw.empty or "Close" not in raw.columns:
            continue
        df = raw.copy()
        df["Close"] = pd.to_numeric(df["Close"], errors="coerce")
        df = df.dropna(subset=["Close"])
        if df.empty:
            continue
        close_s = df["Close"].astype(float)
        cur_px = float(close_s.iloc[-1])
        entry_px = float(p.get("entry_price", 0.0) or 0.0)
        if entry_px <= 0:
            continue
        sl = float(p.get("stop_loss", 0.0) or 0.0)
        t1 = float(p.get("target_1", 0.0) or 0.0)
        sleeve = str(p.get("sleeve", "SWING")).upper()
        sma50 = float(close_s.rolling(50).mean().iloc[-1]) if len(close_s) >= 50 else None
        sma200 = float(close_s.rolling(200).mean().iloc[-1]) if len(close_s) >= 200 else None
        pnl_pct = ((cur_px - entry_px) / entry_px) * 100.0
        csym = get_currency_symbol(tkr)
        new_stop = None

        if sl > 0 and cur_px <= sl:
            code, badge = "EXIT_STOP_HIT", "🔴"
            title = "Sell — Safety Price Reached"
            advice = f"Price fell to {csym}{cur_px:,.2f} (below your safety exit of {csym}{sl:,.2f}). Sell to protect your capital and avoid a bigger loss."
        elif (t1 > 0 and cur_px >= t1) or pnl_pct >= (25.0 if sleeve in ("CORE", "METALS") else 12.0):
            code, badge = "TAKE_HALF_PROFIT", "🟢"
            new_stop = round(entry_px * 1.02, 2)
            title = "Book Half Profit & Lock Safety"
            advice = f"Nice gain of {pnl_pct:+.1f}%! Consider selling half to lock in real profit, and raise your safety exit to {csym}{new_stop:,.2f}."
        elif pnl_pct >= 5.0 and sl < entry_px:
            code, badge = "MOVE_STOP_UP", "🟡"
            new_stop = round(entry_px, 2)
            title = "Move Safety Exit to Cost"
            advice = f"You are up {pnl_pct:+.1f}%. Raise your safety exit to your buy price ({csym}{entry_px:,.2f}) so this trade can no longer lose money."
        elif sleeve == "SWING" and sma50 is not None and cur_px < sma50 * 0.97 and pnl_pct < -2.0:
            code, badge = "EXIT_TREND_BROKEN", "🟠"
            title = "Consider Exiting — Momentum Weak"
            advice = f"Down {pnl_pct:.1f}% and trading below its 50-day average ({csym}{sma50:,.2f}). Better to free up money for stronger ideas."
        elif sleeve in ("CORE", "METALS") and sma200 is not None and cur_px < sma200 * 0.94 and pnl_pct < -8.0:
            code, badge = "EXIT_TREND_BROKEN", "🟠"
            title = "Review Holding — Long-Term Trend Weak"
            advice = f"Down {pnl_pct:.1f}% and well below its 200-day average ({csym}{sma200:,.2f}). Review whether you still want to hold this long-term."
        else:
            code, badge = "HOLD_STEADY", "⚪"
            title = "Hold Steady — No Action Needed"
            advice = f"Currently {pnl_pct:+.1f}% ({csym}{cur_px:,.2f}). Everything looks normal — no need to touch anything today."

        actions.append({
            "source": p.get("source", "Ledger"),
            "ticker": tkr,
            "name": p.get("name") or tkr,
            "sleeve": sleeve,
            "currency": csym,
            "code": code,
            "badge": badge,
            "plain_title": title,
            "plain_advice": advice,
            "entry_price": round(entry_px, 2),
            "current_price": round(cur_px, 2),
            "pnl_pct": round(pnl_pct, 2),
            "stop_loss": round(sl, 2) if sl > 0 else None,
            "suggested_new_stop": new_stop,
            "qty": int(p.get("qty", 1) or 1),
        })

    priority = {"EXIT_STOP_HIT": 0, "TAKE_HALF_PROFIT": 1, "EXIT_TREND_BROKEN": 2, "MOVE_STOP_UP": 3, "HOLD_STEADY": 4}
    actions.sort(key=lambda x: priority.get(x["code"], 9))
    return actions


def run_portfolio_stress_backtest(
    market: str = "IN",
    capital: float = 100000.0,
    period: str = "5y",
    eq_weight: float = 0.65,
    gold_weight: float = 0.22,
    silver_weight: float = 0.13,
    data_map: Optional[Dict[str, pd.DataFrame]] = None,
) -> Dict:
    """
    Compare a simple Balanced Blend (Equity Index + Gold ETF + Silver ETF, monthly rebalanced)
    against 100% Equity Benchmark to show long-term growth and worst temporary drop in plain English.
    """
    mk = _normalize_market(market)
    cfg = METALS_CONFIG[mk]
    csym = cfg["currency"]
    tickers = [cfg["benchmark"], cfg["gold"]["ticker"], cfg["silver"]["ticker"]]
    fetched = dict(data_map or {})
    missing = [t for t in tickers if t not in fetched or fetched.get(t) is None]
    if missing:
        fetched.update(load_batch_ohlcv(missing, period=period, interval="1d", ttl_seconds=3600))

    series_map = {}
    for label, tkr in [("eq", cfg["benchmark"]), ("gold", cfg["gold"]["ticker"]), ("silver", cfg["silver"]["ticker"])]:
        raw = fetched.get(tkr)
        if raw is None or raw.empty or "Close" not in raw.columns:
            continue
        s = raw.copy()
        if "Date" in s.columns:
            s["Date"] = pd.to_datetime(s["Date"], errors="coerce")
            s = s.dropna(subset=["Date"]).set_index("Date")
        c = pd.to_numeric(s["Close"], errors="coerce").dropna()
        if not c.empty:
            series_map[label] = c

    if "eq" not in series_map or ("gold" not in series_map and "silver" not in series_map):
        return {
            "available": False,
            "plain_summary": "Historical comparison data is temporarily unavailable. Check back once market data loads.",
        }

    # Align available series cleanly
    df = pd.DataFrame(series_map).sort_index().ffill().dropna()
    if len(df) < 30:
        return {
            "available": False,
            "plain_summary": "Not enough overlapping price history yet to run a multi-year comparison.",
        }

    rets = df.pct_change().fillna(0.0)
    w_eq = eq_weight
    w_g = gold_weight if "gold" in rets.columns else 0.0
    w_s = silver_weight if "silver" in rets.columns else 0.0
    w_sum = w_eq + w_g + w_s
    w_eq, w_g, w_s = w_eq / w_sum, w_g / w_sum, w_s / w_sum

    blend_rets = w_eq * rets["eq"]
    if "gold" in rets.columns:
        blend_rets = blend_rets + w_g * rets["gold"]
    if "silver" in rets.columns:
        blend_rets = blend_rets + w_s * rets["silver"]

    eq_curve = float(capital) * (1.0 + rets["eq"]).cumprod()
    blend_curve = float(capital) * (1.0 + blend_rets).cumprod()
    years = max((df.index[-1] - df.index[0]).days / 365.25, 0.25)

    end_blend = float(blend_curve.iloc[-1])
    end_bench = float(eq_curve.iloc[-1])
    cagr_blend = ((end_blend / float(capital)) ** (1.0 / years) - 1.0) * 100.0
    cagr_bench = ((end_bench / float(capital)) ** (1.0 / years) - 1.0) * 100.0
    dd_blend = abs(float(((blend_curve / blend_curve.cummax()) - 1.0).min()) * 100.0)
    dd_bench = abs(float(((eq_curve / eq_curve.cummax()) - 1.0).min()) * 100.0)
    cushion = dd_bench - dd_blend

    drop_note = (
        f"cushioning the worst drop by {cushion:.1f}%"
        if cushion > 0.5
        else "moving closely with the market"
    )
    plain_summary = (
        f"Over the last {years:.1f} years, {csym}{capital:,.0f} in the Balanced Plan "
        f"({int(round(w_eq*100))}% {cfg['benchmark_name']} + {int(round(w_g*100))}% Gold + {int(round(w_s*100))}% Silver) "
        f"grew to {csym}{end_blend:,.0f} ({cagr_blend:.1f}%/yr) with a worst temporary drop of -{dd_blend:.1f}% — "
        f"compared to {csym}{end_bench:,.0f} ({cagr_bench:.1f}%/yr) and -{dd_bench:.1f}% in 100% {cfg['benchmark_name']} "
        f"({drop_note})."
    )

    curve_df = pd.DataFrame({
        "Date": df.index,
        f"Balanced Plan ({cfg['benchmark_name']} + Gold/Silver)": blend_curve.values,
        f"100% {cfg['benchmark_name']}": eq_curve.values,
    })

    return {
        "available": True,
        "market": mk,
        "currency": csym,
        "years": round(years, 1),
        "start_capital": float(capital),
        "end_value_blend": round(end_blend, 2),
        "end_value_bench": round(end_bench, 2),
        "cagr_blend": round(cagr_blend, 1),
        "cagr_bench": round(cagr_bench, 1),
        "max_dd_blend": round(dd_blend, 1),
        "max_dd_bench": round(dd_bench, 1),
        "weights": {"equity_pct": round(w_eq * 100), "gold_pct": round(w_g * 100), "silver_pct": round(w_s * 100)},
        "plain_summary": plain_summary,
        "curve_df": curve_df,
    }


def format_simple_brief(report: Dict, max_swing: int = 4) -> str:
    """
    Plain-English, jargon-free daily summary suitable for anyone in the family
    (no ATR, MACD, Sharpe, or Profit Factor jargon — just calm, clear decisions).
    """
    reg = report["regime"]
    alloc = reg["allocation"]
    csym = report.get("currency", "₹")
    mood = _plain_regime_label(reg["regime"])
    advice = _plain_regime_advice(reg["regime"])
    metals = report["metals"]
    swings = report.get("swings", [])[:max_swing]
    core = [c for c in report.get("core", []) if c.get("action") == "ACCUMULATE"][:4]
    watch = [w for w in report.get("watch_actions", []) if w.get("code") != "HOLD_STEADY"][:5]

    lines = [
        f"📋 *XERCES DAILY INVESTING GUIDE ({report['market']})*",
        f"{reg['emoji']} *Market Mood:* {mood}",
        f"{advice}",
        "",
        f"💰 *Recommended Split:* {int(alloc['core_pct']*100)}% Long-Term Stocks · "
        f"{int(alloc['metals_pct']*100)}% Gold & Silver · "
        f"{int(alloc['swing_pct']*100)}% Short-Term Ideas · "
        f"{int(alloc['cash_pct']*100)}% Safe Cash",
        "",
    ]

    if watch:
        lines.append("🔔 *CHECK YOUR CURRENT HOLDINGS*")
        for w in watch:
            lines.append(f"• {w['badge']} *{w['name']}* ({w['pnl_pct']:+.1f}%): {w['plain_title']}")
        lines.append("")

    lines.append("🥇 *GOLD & SILVER (SAFETY & VALUE)*")
    for m in metals.get("assets", []):
        verb = "Buy / Add gradually" if m["action"] == "ACCUMULATE" else "Hold what you have"
        lines.append(
            f"• *{m['metal'].title()}* (`{m['ticker']}`): {verb} — {csym}{m['price']:,.2f}/share "
            f"(put ~{m['portfolio_weight_pct']}% ≈ {csym}{m['target_amount']:,.0f}, ~{m['qty']} sh)"
        )
    lines.append("")

    lines.append("🏛️ *LONG-TERM PICKS (HOLD 1–10 YEARS)*")
    if not core:
        lines.append("• Keep holding your quality leaders; wait for calmer prices before adding.")
    else:
        for c in core:
            lines.append(
                f"• *{c['name']}* (`{c['ticker']}`): Strong steady performer (+{c['ret_1y']:.1f}% last 1Y) "
                f"— suggested share {c['weight_pct']}%"
            )
    lines.append("")

    lines.append("⚡ *SHORT-TERM IDEAS (1–4 WEEKS)*")
    if not swings:
        lines.append("• Nothing worth rushing into today — keeping your money safe is a smart move.")
    else:
        for s in swings:
            lines.append(
                f"• *BUY {s['name']}* (`{s['ticker']}`) around {csym}{s['price']:,.2f} | "
                f"Aim for {csym}{s['target_1']:,.2f} | Safety Exit {csym}{s['stop_loss']:,.2f} | "
                f"Buy ~{s['qty']} sh (worst-case loss {csym}{s['risk_amount']:,.0f})"
            )

    stress = report.get("stress_test") or {}
    if stress.get("available"):
        lines.append("")
        lines.append(f"🛡️ *Why Gold & Silver Help:* {stress['plain_summary']}")

    lines.append("")
    lines.append("_Tip: This is research assistance, not SEBI-registered advice. Never risk money you need in the next 6 months._")
    return "\n".join(lines)


def _pdf_safe(text: str) -> str:
    """Replace glyphs not supported by built-in ReportLab Helvetica fonts."""
    s = str(text or "")
    for src, dst in [
        ("₹", "Rs. "),
        ("—", "-"),
        ("–", "-"),
        ("≈", "~"),
        ("·", "|"),
        ("•", "-"),
        ("’", "'"),
        ("“", '"'),
        ("”", '"'),
    ]:
        s = s.replace(src, dst)
    return s.encode("latin-1", "ignore").decode("latin-1").strip()


def build_simple_family_pdf(report: Dict) -> bytes:
    """
    Generate a clean, light-theme, printable A4 PDF summary of today's Investing Guide
    designed for effortless reading, printing, or sharing with family.
    """
    import io
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=1.5 * cm,
        rightMargin=1.5 * cm,
        topMargin=1.4 * cm,
        bottomMargin=1.4 * cm,
    )
    styles = getSampleStyleSheet()
    s_title = ParagraphStyle("XT", parent=styles["Heading1"], fontName="Helvetica-Bold", fontSize=18, textColor=colors.HexColor("#0f2942"), spaceAfter=4)
    s_sub = ParagraphStyle("XS", parent=styles["Normal"], fontName="Helvetica", fontSize=9.5, textColor=colors.HexColor("#4a607a"), spaceAfter=10)
    s_h2 = ParagraphStyle("XH", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=12, textColor=colors.HexColor("#0a5ea6"), spaceBefore=10, spaceAfter=5)
    s_body = ParagraphStyle("XB", parent=styles["Normal"], fontName="Helvetica", fontSize=9.5, leading=13, textColor=colors.HexColor("#1a2b3c"))
    s_disc = ParagraphStyle("XD", parent=styles["Normal"], fontName="Helvetica-Oblique", fontSize=8, leading=11, textColor=colors.HexColor("#64748b"), spaceBefore=14)

    def _tbl(rows, col_widths, header_bg="#0f2942"):
        t = Table(rows, colWidths=col_widths, repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(header_bg)),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 8.5),
            ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
            ("FONTSIZE", (0, 1), (-1, -1), 8.5),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f3f6fa")]),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        return t

    reg = report.get("regime", {})
    alloc = reg.get("allocation", {})
    cap = float(report.get("capital", 100000.0) or 100000.0)
    csym = _pdf_safe(report.get("currency", "₹"))
    mk = _pdf_safe(report.get("market", "IN"))
    mood = _pdf_safe(_plain_regime_label(reg.get("regime", "CAUTION")))
    advice = _pdf_safe(_plain_regime_advice(reg.get("regime", "CAUTION")))
    gen_at = _pdf_safe(str(report.get("generated_at", datetime.date.today().isoformat()))[:10])

    mood_bg = (
        "#dcfce7" if reg.get("regime") == "RISK_ON"
        else "#fef9c3" if reg.get("regime") == "CAUTION"
        else "#fee2e2"
    )
    mood_fg = (
        "#166534" if reg.get("regime") == "RISK_ON"
        else "#854d0e" if reg.get("regime") == "CAUTION"
        else "#991b1b"
    )

    story = [
        Paragraph("XERCES - Daily Investing Guide", s_title),
        Paragraph(f"Market: {mk}  |  Date: {gen_at}  |  Planning Amount: {csym}{cap:,.0f}", s_sub),
    ]

    banner = Table([[Paragraph(f"<b>Market Mood: {mood}</b><br/>{advice}", ParagraphStyle("MB", parent=s_body, textColor=colors.HexColor(mood_fg)))]], colWidths=[18 * cm])
    banner.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(mood_bg)),
        ("BOX", (0, 0), (-1, -1), 1.0, colors.HexColor(mood_fg)),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(banner)

    # 1. Recommended Money Split
    story.append(Paragraph("1. Recommended Money Split", s_h2))
    split_rows = [
        ["Bucket", "Share", "Approx. Amount", "Purpose"],
        ["Long-Term Stocks (1-10 Yrs)", f"{alloc.get('core_pct', 0)*100:.0f}%", f"{csym}{cap*alloc.get('core_pct', 0):,.0f}", "Steady compounding leaders"],
        ["Gold & Silver Safety", f"{alloc.get('metals_pct', 0)*100:.0f}%", f"{csym}{cap*alloc.get('metals_pct', 0):,.0f}", "Inflation & crash cushion"],
        ["Short-Term Ideas (1-4 Wks)", f"{alloc.get('swing_pct', 0)*100:.0f}%", f"{csym}{cap*alloc.get('swing_pct', 0):,.0f}", "Optional quick opportunities"],
        ["Safe Cash Reserve", f"{alloc.get('cash_pct', 0)*100:.0f}%", f"{csym}{cap*alloc.get('cash_pct', 0):,.0f}", "Safety & buying dips"],
    ]
    story.append(_tbl(split_rows, [5.5 * cm, 2.0 * cm, 3.8 * cm, 6.7 * cm]))

    # 2. Holdings Checkup
    watch = report.get("watch_actions") or []
    if watch:
        story.append(Paragraph("2. Check Your Current Holdings", s_h2))
        w_rows = [["Holding", "P&L %", "What To Do"]]
        for w in watch[:8]:
            w_rows.append([
                _pdf_safe(f"{w.get('name', '')} ({w.get('ticker', '')})"),
                f"{float(w.get('pnl_pct', 0.0)):+.1f}%",
                _pdf_safe(w.get("plain_title", "Hold Steady")),
            ])
        story.append(_tbl(w_rows, [7.0 * cm, 2.5 * cm, 8.5 * cm], header_bg="#334155"))

    # 3. Gold & Silver Sleeve
    metals = (report.get("metals") or {}).get("assets") or []
    if metals:
        story.append(Paragraph("3. Gold & Silver Guide", s_h2))
        m_rows = [["Metal / ETF", "Buy Code", "Action", "Price", "Share", "Est. Qty"]]
        for m in metals:
            act = "Add Gradually" if m.get("action") == "ACCUMULATE" else "Hold Steady"
            m_rows.append([
                _pdf_safe(f"{str(m.get('metal', '')).title()} - {m.get('name', '')}"),
                _pdf_safe(m.get("ticker", "")),
                act,
                f"{csym}{float(m.get('price', 0)):,.2f}",
                f"{float(m.get('portfolio_weight_pct', 0)):.1f}%",
                str(m.get("qty", 0)),
            ])
        story.append(_tbl(m_rows, [6.2 * cm, 3.0 * cm, 2.8 * cm, 2.5 * cm, 1.8 * cm, 1.7 * cm], header_bg="#854d0e"))

    # 4. Long-Term Winners (1-10 Years)
    core = report.get("core") or []
    if core:
        story.append(Paragraph("4. Long-Term Picks (Hold 1-10 Years)", s_h2))
        c_rows = [["Company", "Code", "What To Do", "Price", "Share", "1-Yr %"]]
        for c in core[:8]:
            act = "Add Gradually" if c.get("action") == "ACCUMULATE" else ("Hold Steady" if c.get("action") == "HOLD" else "Avoid Fresh Buy")
            c_rows.append([
                _pdf_safe(c.get("name", "")),
                _pdf_safe(c.get("ticker", "")),
                act,
                f"{csym}{float(c.get('price', 0)):,.2f}",
                f"{float(c.get('weight_pct', 0)):.1f}%",
                f"{float(c.get('ret_1y', 0)):+.1f}%",
            ])
        story.append(_tbl(c_rows, [5.2 * cm, 3.0 * cm, 3.1 * cm, 2.7 * cm, 1.8 * cm, 2.2 * cm]))

    # 5. Optional Short-Term Ideas (1-4 Weeks)
    swings = report.get("swings") or []
    story.append(Paragraph("5. Optional Short-Term Ideas (1-4 Weeks)", s_h2))
    if not swings:
        story.append(Paragraph("No high-confidence short-term ideas today. Keeping cash and Gold/Silver safe is the smart choice.", s_body))
    else:
        s_rows = [["Stock", "Buy Around", "Profit Goal", "Safety Exit", "Qty", "Worst Loss"]]
        for s in swings[:5]:
            s_rows.append([
                _pdf_safe(f"{s.get('name', '')} ({s.get('ticker', '')})"),
                f"{csym}{float(s.get('price', 0)):,.2f}",
                f"{csym}{float(s.get('target_1', 0)):,.2f}",
                f"{csym}{float(s.get('stop_loss', 0)):,.2f}",
                str(s.get("qty", 0)),
                f"{csym}{float(s.get('risk_amount', 0)):,.0f}",
            ])
        story.append(_tbl(s_rows, [5.5 * cm, 2.7 * cm, 2.7 * cm, 2.7 * cm, 1.5 * cm, 2.9 * cm], header_bg="#166534"))

    # 6. Historical Proof
    stress = report.get("stress_test") or {}
    if stress.get("available") and stress.get("plain_summary"):
        story.append(Paragraph("6. Why Gold & Silver Help Protect Your Money", s_h2))
        story.append(Paragraph(_pdf_safe(stress["plain_summary"]), s_body))

    story.append(Spacer(1, 0.3 * cm))
    story.append(Paragraph(
        "Important Note: XERCES is a personal research and decision-support tool. It is not SEBI-registered "
        "financial advice. Always invest money you can afford to leave untouched and review before placing real orders.",
        s_disc,
    ))

    doc.build(story)
    return buf.getvalue()


def format_opportunity_brief(report: Dict, max_swing: int = 5) -> str:
    """Format a crisp phone-friendly Telegram/Discord Action Plan digest."""
    reg = report["regime"]
    alloc = reg["allocation"]
    csym = report.get("currency", "₹")
    metals = report["metals"]
    swings = report.get("swings", [])[:max_swing]
    core = [c for c in report.get("core", []) if c.get("action") == "ACCUMULATE"][:4]
    overall = report.get("scorecard", {}).get("overall", {})

    lines = [
        f"🎯 *XERCES ACTION PLAN — {report['market']}*",
        f"{reg['emoji']} *Regime:* {reg['regime']} ({reg['sizing_multiplier']}x sizing) | {reg['summary']}",
        f"📊 *Target Mix:* Core {int(alloc['core_pct']*100)}% · Swing {int(alloc['swing_pct']*100)}% · *Gold/Silver {int(alloc['metals_pct']*100)}%* · Cash {int(alloc['cash_pct']*100)}%",
        "",
        "🥇 *GOLD & SILVER HEDGE SLEEVE*",
    ]
    if metals.get("ratio_note"):
        lines.append(f"_{metals['ratio_note']}_")
    for m in metals.get("assets", []):
        lines.append(
            f"• *{m['metal']}* (`{m['ticker']}`): {m['action']} | {csym}{m['price']:,.2f} | "
            f"Wt {m['portfolio_weight_pct']}% ({csym}{m['target_amount']:,.0f}, ~{m['qty']} sh) | 1Y {m['ret_1y']:+.1f}%"
        )

    lines.append("")
    lines.append("⚡ *SWING ACTION CARDS (1–4W)*")
    if not swings:
        lines.append("• No high-conviction swing setups passed regime & expectancy gates today. Protect cash.")
    else:
        for s in swings:
            lines.append(
                f"• *BUY {s['name']}* (`{s['ticker']}`) — Conv {s['conviction']}/100 | "
                f"Entry {csym}{s['entry_min']:,.2f}–{s['entry_max']:,.2f} | SL {csym}{s['stop_loss']:,.2f} | "
                f"T1 {csym}{s['target_1']:,.2f} | Qty {s['qty']} (Risk {csym}{s['risk_amount']:,.0f}) | PF {s['backtest_pf']}"
            )

    lines.append("")
    lines.append("🏛️ *LONG-TERM CORE COMPOUNDERS (1–10Y)*")
    if not core:
        lines.append("• Defensive posture — hold existing core quality leaders.")
    else:
        for c in core:
            lines.append(
                f"• *{c['name']}* (`{c['ticker']}`): Score {c['score']} | 1Y {c['ret_1y']:+.1f}% | "
                f"Sharpe {c['sharpe']:.2f} | Target {c['weight_pct']}%"
            )

    lines.append("")
    lines.append(
        f"📈 *Signal Ledger:* {overall.get('open', 0)} open · {overall.get('closed', 0)} closed | "
        f"Win {overall.get('win_rate', 0.0)}% | Exp {overall.get('expectancy_pct', 0.0):+.2f}% | "
        f"Alpha {overall.get('avg_alpha_pct', 0.0):+.2f}%"
    )
    return "\n".join(lines)
