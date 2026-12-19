import pandas as pd
from data.loader import (
    resolve_ticker,
    load_ohlcv,
    get_stock_info,
    get_currency_symbol,
    INDIAN_WATCHLIST,
    US_WATCHLIST,
)
from analytics.indicators import add_indicators
from engine.decision_engine import evaluate_stock


def scan_stock_suggestions(
    market: str = "Indian Market (NSE/BSE)",
    timeframe: str = "Swing Trading (1-4 Weeks)",
    custom_tickers: list = None,
) -> list:
    """
    Scans the selected market (Indian vs US) for high-probability BUY trade setups based on timeframe.
    Uses unified data.loader (with SWR caching) and analytics.indicators.
    """
    if custom_tickers:
        tickers = custom_tickers
    elif "Indian" in market:
        tickers = INDIAN_WATCHLIST
    else:
        tickers = US_WATCHLIST

    suggestions = []

    for ticker in tickers:
        try:
            if "Swing" in timeframe:
                period = "6mo"
            elif "Short-Term" in timeframe:
                period = "1y"
            else:
                period = "2y"

            resolved = resolve_ticker(ticker, market_mode=market)
            raw_df = load_ohlcv(resolved, period=period)
            if raw_df is None or raw_df.empty or len(raw_df) < 25:
                continue

            df = add_indicators(raw_df)
            eval_df = df.copy()
            eval_df.columns = [str(c).lower() for c in eval_df.columns]
            if "ema_9" not in eval_df.columns and "close" in eval_df.columns:
                eval_df["ema_9"] = eval_df["close"].ewm(span=9, adjust=False).mean()
            if "ema_21" not in eval_df.columns and "close" in eval_df.columns:
                eval_df["ema_21"] = eval_df["close"].ewm(span=21, adjust=False).mean()
            if "macd_line" not in eval_df.columns and "macd" in eval_df.columns:
                eval_df["macd_line"] = eval_df["macd"]
            eval_res = evaluate_stock(eval_df, timeframe=timeframe)
            info = get_stock_info(resolved)
            curr_sym = get_currency_symbol(resolved)

            if eval_res["decision"] == "BUY" or eval_res["score_pct"] >= 55:
                suggestions.append({
                    "ticker": ticker,
                    "name": info["name"],
                    "sector": info["sector"],
                    "decision": eval_res["decision"],
                    "confidence": f"{eval_res['confidence']}%",
                    "score_pct": eval_res["score_pct"],
                    "current_price": f"{curr_sym}{eval_res['current_price']:,.2f}",
                    "entry_range": f"{curr_sym}{eval_res['entry_min']:,.2f} - {curr_sym}{eval_res['entry_max']:,.2f}",
                    "target_1": f"{curr_sym}{eval_res['target_1']:,.2f}",
                    "target_2": f"{curr_sym}{eval_res['target_2']:,.2f}",
                    "stop_loss": f"{curr_sym}{eval_res['stop_loss']:,.2f}",
                    "rr_ratio": f"{eval_res['rr_ratio']}x",
                    "key_rationale": eval_res["bullish_factors"][0] if eval_res["bullish_factors"] else "Favorable technical setup.",
                })
        except Exception as e:
            print(f"Error scanning {ticker}: {e}")
            continue

    suggestions = sorted(suggestions, key=lambda x: x["score_pct"], reverse=True)
    return suggestions
