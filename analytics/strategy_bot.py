"""
Automated Strategy Runner, Live Signal Evaluator & Background Auto-Trading Daemon.
Evaluates strategy conditions on the latest available market data,
calculates dynamic bracket orders (Entry, Stop Loss, Take Profit),
and routes automated paper/live orders to connected brokers.
"""

from typing import Dict, Any, Optional, List, Callable
import datetime
import logging
import threading
import time
import numpy as np
import pandas as pd
from brokers.executor import execute_order

logger = logging.getLogger(__name__)


def evaluate_live_strategy_signal(
    df: pd.DataFrame,
    strategy_name: str = "Pullback EMA",
    atr_multiple_sl: float = 1.5,
    risk_reward: float = 2.0,
    ticker: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Evaluates current bar strategy signals and generates execution parameters.
    """
    if df is None or len(df) < 20:
        return {
            "status": "INSUFFICIENT_DATA",
            "action": "HOLD",
            "strength": 0,
            "rationale": "Insufficient historical candles to evaluate strategy.",
            "entry_price": 0.0,
            "stop_loss": 0.0,
            "take_profit": 0.0,
            "risk_reward": risk_reward,
        }

    from data.loader import get_currency_symbol
    csym = get_currency_symbol(ticker) if ticker else "₹"

    last = df.iloc[-1]
    close = float(last["Close"])
    atr = float(last["ATR_14"]) if "ATR_14" in last and pd.notna(last["ATR_14"]) else (close * 0.02)
    rsi = float(last["RSI_14"]) if "RSI_14" in last and pd.notna(last["RSI_14"]) else 50.0

    action = "HOLD"
    strength = 50
    rationale = "No strong trigger on current bar. Monitoring price action."

    strat_lower = strategy_name.lower()

    if "pullback" in strat_lower or "ema" in strat_lower:
        # Pullback EMA Strategy
        sma20 = float(last.get("SMA_20", close))
        sma50 = float(last.get("SMA_50", close))

        # Bullish pullback: Trend is up (SMA20 > SMA50), price touches/tests SMA20 or bounces
        if close >= sma20 and sma20 > sma50 and rsi < 65 and rsi > 40:
            action = "BUY"
            strength = int(min(95, 60 + (65 - rsi) * 1.2))
            rationale = f"Bullish EMA pullback confirmed: Price ({csym}{close:,.2f}) holding above SMA20 with RSI at {rsi:.1f}."
        elif close < sma20 and sma20 < sma50 and rsi > 35 and rsi < 60:
            action = "SELL"
            strength = int(min(95, 60 + (rsi - 35) * 1.2))
            rationale = f"Bearish EMA rejection: Price below SMA20 in downward trend alignment with RSI at {rsi:.1f}."

    elif "whale" in strat_lower or "flow" in strat_lower or "inflow" in strat_lower:
        # Whale Order Flow Breakout
        from analytics.capital_flow import compute_capital_flow
        c_res = compute_capital_flow(df)
        if c_res:
            c_sum = c_res.get("summary", {})
            c_div = c_res.get("divergence", {})
            if c_sum.get("smart_money_net", 0) > 0 and "BULLISH" in c_div.get("type", ""):
                action = "BUY"
                strength = 85
                rationale = f"Whale Accumulation Breakout: Strong institutional net inflow with {c_div.get('type')} detected."
            elif c_sum.get("smart_money_net", 0) < 0 and "BEARISH" in c_div.get("type", ""):
                action = "SELL"
                strength = 80
                rationale = f"Whale Distribution Breakdown: Institutional selling into highs ({c_div.get('type')})."

    else:
        # General Momentum / Breakout
        macd = float(last.get("MACD", 0))
        macd_sig = float(last.get("MACD_Signal", 0))
        if macd > macd_sig and rsi > 50:
            action = "BUY"
            strength = 70
            rationale = f"MACD Bullish Crossover (MACD: {macd:.2f} > Signal: {macd_sig:.2f}) with RSI > 50."
        elif macd < macd_sig and rsi < 50:
            action = "SELL"
            strength = 68
            rationale = f"MACD Bearish Crossover (MACD: {macd:.2f} < Signal: {macd_sig:.2f}) with RSI < 50."

    # Bracket Order Calculation
    is_buy = action == "BUY"
    sl_dist = atr * atr_multiple_sl
    tp_dist = sl_dist * risk_reward

    stop_loss = round(close - sl_dist if is_buy else close + sl_dist, 2)
    take_profit = round(close + tp_dist if is_buy else close - tp_dist, 2)
    risk_per_share = max(round(abs(close - stop_loss), 2), 0.1)

    return {
        "status": "EVALUATED",
        "action": action,
        "strength": strength,
        "rationale": rationale,
        "entry_price": round(close, 2),
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "risk_per_share": risk_per_share,
        "risk_reward": risk_reward,
        "atr": round(atr, 2),
        "rsi": round(rsi, 1),
    }


def deploy_strategy_signal(
    broker_name: str,
    symbol: str,
    action: str,
    quantity: int,
    price: float,
    stop_loss: Optional[float] = None,
    take_profit: Optional[float] = None,
    paper_mode: bool = True,
) -> Dict[str, Any]:
    """
    Executes a strategy signal order via broker adapters with bracket metadata.
    """
    res = execute_order(
        broker_name=broker_name,
        symbol=symbol,
        transaction_type=action,
        quantity=quantity,
        price=price,
        paper_mode=paper_mode,
    )

    # Enrich response with strategy bracket metadata
    res["stop_loss"] = stop_loss
    res["take_profit"] = take_profit
    res["paper_mode"] = paper_mode
    return res


def is_indian_market_open(now_dt: Optional[datetime.datetime] = None) -> bool:
    """Return True if NSE/BSE cash session is open (Mon-Fri 09:15-15:30 IST)."""
    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now_ist = (now_dt or datetime.datetime.now(ist)).astimezone(ist)
    if now_ist.weekday() >= 5:
        return False
    cur_t = now_ist.time()
    return datetime.time(9, 15) <= cur_t <= datetime.time(15, 30)


def is_us_market_open(now_dt: Optional[datetime.datetime] = None) -> bool:
    """Return True if US cash equities session is approximately open (Mon-Fri 09:30-16:00 ET)."""
    try:
        from zoneinfo import ZoneInfo
        et_tz = ZoneInfo("America/New_York")
    except Exception:
        et_tz = datetime.timezone(datetime.timedelta(hours=-5))
    now_et = (now_dt or datetime.datetime.now(datetime.timezone.utc)).astimezone(et_tz)
    if now_et.weekday() >= 5:
        return False
    cur_t = now_et.time()
    return datetime.time(9, 30) <= cur_t <= datetime.time(16, 0)


def is_market_open_for_ticker(ticker: str, now_dt: Optional[datetime.datetime] = None) -> bool:
    """Check whether the primary exchange for a ticker is currently open."""
    t = str(ticker or "").strip().upper()
    if t.endswith("=F"):
        # Global futures trade nearly 24x5 (closed Sat/Sun)
        ref = (now_dt or datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)
        return ref.weekday() < 5
    if t.endswith(".NS") or t.endswith(".BO") or t in ("^NSEI", "^BSESN", "^NSEBANK", "^INDIAVIX"):
        return is_indian_market_open(now_dt=now_dt)
    return is_us_market_open(now_dt=now_dt)


def _default_signal_notifier(event: Dict[str, Any]) -> None:
    """Best-effort Telegram/Discord notification hook for executed daemon signals."""
    try:
        from notifications.alert_dispatcher import AlertDispatcher
        AlertDispatcher().dispatch_strategy_signal(event)
    except Exception as exc:
        logger.debug("AutoTradingDaemon webhook dispatch skipped: %s", exc)


def _lookup_ticker_sector(ticker: str) -> str:
    """Best-effort sector lookup from data.loader.SECTORS for concentration caps."""
    sym = str(ticker or "").upper().replace(".NS", "").replace(".BO", "").strip()
    if sym in ("GOLDBEES", "GOLDCASE", "SILVERBEES", "GLD", "SLV", "GC=F", "SI=F"):
        return "Precious Metals"
    try:
        from data.loader import SECTORS
        for sector_name, stocks in SECTORS.items():
            for _, s in stocks:
                if str(s).upper() == sym:
                    return str(sector_name)
    except Exception:
        pass
    return "Other"


def _default_data_fetcher(ticker: str, period: str = "6mo") -> Optional[pd.DataFrame]:
    from data.loader import resolve_ticker, load_ohlcv
    from analytics.indicators import add_indicators
    resolved = resolve_ticker(ticker)
    raw = load_ohlcv(resolved, period=period)
    if raw is None or raw.empty or len(raw) < 20:
        return None
    return add_indicators(raw)


class AutoTradingDaemon:
    """
    Thread-safe background daemon for continuous strategy signal evaluation
    and automated bracket order routing (paper mode by default).
    """

    def __init__(
        self,
        watchlist: Optional[List[str]] = None,
        strategy_name: str = "Pullback EMA",
        broker_name: str = "Paper Simulator",
        quantity: int = 10,
        interval_seconds: float = 300.0,
        paper_mode: bool = True,
        max_orders_per_cycle: int = 5,
        cooldown_seconds: float = 3600.0,
        market_hours_only: bool = False,
        min_strength: int = 60,
        data_fetcher: Optional[Callable[[str], Optional[pd.DataFrame]]] = None,
        order_executor: Optional[Callable[..., Dict[str, Any]]] = None,
        on_signal: Optional[Callable[[Dict[str, Any]], None]] = None,
        persist: bool = False,
        db_path: Optional[str] = None,
        max_open_positions: int = 8,
        max_per_sector: Optional[int] = None,
        max_daily_loss_pct: float = 3.0,
        daily_pnl_pct_provider: Optional[Callable[[], float]] = None,
        paused_strategies_provider: Optional[Callable[[], List[str]]] = None,
    ):
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self.watchlist: List[str] = list(watchlist or [])
        self.strategy_name = strategy_name
        self.broker_name = broker_name
        self.quantity = int(quantity)
        self.interval_seconds = float(max(0.05, interval_seconds))
        self.paper_mode = bool(paper_mode)
        self.max_orders_per_cycle = int(max(1, max_orders_per_cycle))
        self.cooldown_seconds = float(max(0.0, cooldown_seconds))
        self.market_hours_only = bool(market_hours_only)
        self.min_strength = int(min_strength)
        self.max_open_positions = int(max(1, max_open_positions))
        self.max_per_sector = int(max(1, max_per_sector)) if max_per_sector is not None else None
        self.max_daily_loss_pct = float(max(0.1, max_daily_loss_pct))

        self._data_fetcher = data_fetcher or _default_data_fetcher
        self._order_executor = order_executor or deploy_strategy_signal
        self._on_signal = on_signal
        self._persist = bool(persist)
        self._db_path = db_path
        self._daily_pnl_pct_provider = daily_pnl_pct_provider
        self._paused_strategies_provider = paused_strategies_provider

        self._cycles_run = 0
        self._total_orders = 0
        self._last_run_at: Optional[str] = None
        self._last_error: Optional[str] = None
        self._last_order_ts: Dict[str, float] = {}
        self._open_positions: Dict[str, str] = {}  # ticker -> sector
        self._events: List[Dict[str, Any]] = []

        if self._persist:
            self._load_persisted_state()

    def _load_persisted_state(self):
        try:
            from data.database import load_daemon_state
            state = load_daemon_state(db_path=self._db_path)
            cfg = state.get("config") or {}
            if isinstance(cfg, dict) and cfg:
                if "watchlist" in cfg and isinstance(cfg["watchlist"], list):
                    self.watchlist = [str(t).strip() for t in cfg["watchlist"] if str(t).strip()]
                if cfg.get("strategy_name"):
                    self.strategy_name = str(cfg["strategy_name"])
                if cfg.get("broker_name"):
                    self.broker_name = str(cfg["broker_name"])
                if cfg.get("quantity") is not None:
                    self.quantity = int(max(1, cfg["quantity"]))
                if cfg.get("interval_seconds") is not None:
                    self.interval_seconds = float(max(0.05, cfg["interval_seconds"]))
                if "paper_mode" in cfg:
                    self.paper_mode = bool(cfg["paper_mode"])
                if "market_hours_only" in cfg:
                    self.market_hours_only = bool(cfg["market_hours_only"])
                if cfg.get("min_strength") is not None:
                    self.min_strength = int(cfg["min_strength"])
                if cfg.get("cooldown_seconds") is not None:
                    self.cooldown_seconds = float(max(0.0, cfg["cooldown_seconds"]))
                if cfg.get("max_orders_per_cycle") is not None:
                    self.max_orders_per_cycle = int(max(1, cfg["max_orders_per_cycle"]))
            evs = state.get("events") or []
            if isinstance(evs, list):
                self._events = evs[-100:]
        except Exception as exc:
            logger.debug("Could not load persisted daemon state: %s", exc)

    def _save_persisted_state(self, save_config: bool = False, save_events: bool = False):
        if not self._persist:
            return
        try:
            from data.database import save_daemon_state
            with self._lock:
                cfg = {
                    "watchlist": list(self.watchlist),
                    "strategy_name": self.strategy_name,
                    "broker_name": self.broker_name,
                    "quantity": self.quantity,
                    "interval_seconds": self.interval_seconds,
                    "paper_mode": self.paper_mode,
                    "market_hours_only": self.market_hours_only,
                    "min_strength": self.min_strength,
                    "cooldown_seconds": self.cooldown_seconds,
                    "max_orders_per_cycle": self.max_orders_per_cycle,
                } if save_config else None
                evs = list(self._events[-100:]) if save_events else None
            save_daemon_state(config_dict=cfg, events_list=evs, db_path=self._db_path)
        except Exception as exc:
            logger.debug("Could not persist daemon state: %s", exc)

    def configure(
        self,
        watchlist: Optional[List[str]] = None,
        strategy_name: Optional[str] = None,
        broker_name: Optional[str] = None,
        quantity: Optional[int] = None,
        interval_seconds: Optional[float] = None,
        paper_mode: Optional[bool] = None,
        market_hours_only: Optional[bool] = None,
        min_strength: Optional[int] = None,
        cooldown_seconds: Optional[float] = None,
        max_orders_per_cycle: Optional[int] = None,
    ):
        """Update daemon parameters atomically without leaking threads."""
        with self._lock:
            if watchlist is not None:
                self.watchlist = [str(t).strip() for t in watchlist if str(t).strip()]
            if strategy_name is not None:
                self.strategy_name = strategy_name
            if broker_name is not None:
                self.broker_name = broker_name
            if quantity is not None:
                self.quantity = int(max(1, quantity))
            if interval_seconds is not None:
                self.interval_seconds = float(max(0.05, interval_seconds))
            if paper_mode is not None:
                self.paper_mode = bool(paper_mode)
            if market_hours_only is not None:
                self.market_hours_only = bool(market_hours_only)
            if min_strength is not None:
                self.min_strength = int(min_strength)
            if cooldown_seconds is not None:
                self.cooldown_seconds = float(max(0.0, cooldown_seconds))
            if max_orders_per_cycle is not None:
                self.max_orders_per_cycle = int(max(1, max_orders_per_cycle))
        self._save_persisted_state(save_config=True)

    def clear_events(self):
        """Clear recorded event log in memory (and SQLite when persistence is enabled)."""
        with self._lock:
            self._events.clear()
            self._last_error = None
        self._save_persisted_state(save_events=True)

    def _record_event(self, event: Dict[str, Any]):
        with self._lock:
            self._events.append(event)
            if len(self._events) > 100:
                self._events = self._events[-100:]
        self._save_persisted_state(save_events=True)

    def run_once(self) -> List[Dict[str, Any]]:
        """Execute a single evaluation cycle across the configured watchlist."""
        with self._lock:
            tickers = list(self.watchlist)
            strategy = self.strategy_name
            broker = self.broker_name
            qty = self.quantity
            paper = self.paper_mode
            max_orders = self.max_orders_per_cycle
            cooldown = self.cooldown_seconds
            min_str = self.min_strength
            mkt_only = self.market_hours_only

        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._cycles_run += 1
            self._last_run_at = now_iso
            self._last_error = None

        results: List[Dict[str, Any]] = []
        orders_placed = 0

        # Portfolio-level daily drawdown circuit breaker
        if self._daily_pnl_pct_provider is not None:
            try:
                cur_pnl_pct = float(self._daily_pnl_pct_provider())
                if cur_pnl_pct <= -abs(self.max_daily_loss_pct):
                    ev = {
                        "timestamp": now_iso,
                        "ticker": "-",
                        "action": "HALTED",
                        "strength": 0,
                        "price": 0.0,
                        "status": "CIRCUIT_BREAKER",
                        "order_id": "-",
                        "paper_mode": paper,
                        "rationale": f"Daily P&L {cur_pnl_pct:.2f}% breached -{self.max_daily_loss_pct:.2f}% limit.",
                    }
                    self._record_event(ev)
                    return [ev]
            except Exception as cb_exc:
                logger.warning("Daily PnL provider failed: %s", cb_exc)

        # Auto-pause guard from Signal Ledger trust scorecard
        if self._paused_strategies_provider is not None:
            try:
                paused = set(self._paused_strategies_provider() or [])
                if strategy in paused:
                    ev = {
                        "timestamp": now_iso,
                        "ticker": "-",
                        "action": "PAUSED",
                        "strength": 0,
                        "price": 0.0,
                        "status": "STRATEGY_PAUSED",
                        "order_id": "-",
                        "paper_mode": paper,
                        "rationale": f"Strategy '{strategy}' paused due to negative forward expectancy.",
                    }
                    self._record_event(ev)
                    return [ev]
            except Exception:
                pass

        for ticker in tickers:
            if self._stop_event.is_set():
                break
            if mkt_only and not is_market_open_for_ticker(ticker):
                results.append({
                    "timestamp": now_iso,
                    "ticker": ticker,
                    "action": "SKIPPED",
                    "strength": 0,
                    "price": 0.0,
                    "status": "MARKET_CLOSED",
                    "order_id": "-",
                    "paper_mode": paper,
                })
                continue
            try:
                df = self._data_fetcher(ticker)
                if df is None or df.empty:
                    continue
                sig = evaluate_live_strategy_signal(df, strategy_name=strategy, ticker=ticker)
                action = sig.get("action", "HOLD")
                strength = int(sig.get("strength", 0))

                if action not in ("BUY", "SELL") or strength < min_str:
                    results.append({
                        "timestamp": now_iso,
                        "ticker": ticker,
                        "action": action,
                        "strength": strength,
                        "price": float(sig.get("entry_price", 0.0)),
                        "status": "NO_TRIGGER",
                        "order_id": "-",
                        "paper_mode": paper,
                    })
                    continue

                if orders_placed >= max_orders:
                    results.append({
                        "timestamp": now_iso,
                        "ticker": ticker,
                        "action": action,
                        "strength": strength,
                        "price": float(sig.get("entry_price", 0.0)),
                        "status": "CYCLE_LIMIT",
                        "order_id": "-",
                        "paper_mode": paper,
                    })
                    continue

                # Portfolio-level position & sector concentration guardrails (for new BUY entries)
                t_key = ticker.upper()
                if action == "BUY":
                    t_sector = _lookup_ticker_sector(t_key)
                    with self._lock:
                        open_count = len(self._open_positions)
                        sector_count = sum(1 for tk, sc in self._open_positions.items() if sc == t_sector and tk != t_key)
                        already_open = t_key in self._open_positions
                    if not already_open and open_count >= self.max_open_positions:
                        results.append({
                            "timestamp": now_iso,
                            "ticker": ticker,
                            "action": action,
                            "strength": strength,
                            "price": float(sig.get("entry_price", 0.0)),
                            "status": "MAX_POSITIONS",
                            "order_id": "-",
                            "paper_mode": paper,
                        })
                        continue
                    if not already_open and self.max_per_sector is not None and sector_count >= self.max_per_sector:
                        results.append({
                            "timestamp": now_iso,
                            "ticker": ticker,
                            "action": action,
                            "strength": strength,
                            "price": float(sig.get("entry_price", 0.0)),
                            "status": "SECTOR_CAP",
                            "order_id": "-",
                            "paper_mode": paper,
                        })
                        continue

                cd_key = f"{ticker.upper()}:{action}"
                now_ts = time.time()
                with self._lock:
                    last_ts = self._last_order_ts.get(cd_key, 0.0)
                if cooldown > 0 and (now_ts - last_ts) < cooldown:
                    results.append({
                        "timestamp": now_iso,
                        "ticker": ticker,
                        "action": action,
                        "strength": strength,
                        "price": float(sig.get("entry_price", 0.0)),
                        "status": "COOLDOWN",
                        "order_id": "-",
                        "paper_mode": paper,
                    })
                    continue

                exec_res = self._order_executor(
                    broker_name=broker,
                    symbol=ticker,
                    action=action,
                    quantity=qty,
                    price=float(sig.get("entry_price", 0.0)),
                    stop_loss=sig.get("stop_loss"),
                    take_profit=sig.get("take_profit"),
                    paper_mode=paper,
                )

                exec_status = str(exec_res.get("status", "COMPLETE")).upper()
                is_failed = exec_status in ("ERROR", "REJECTED", "FAILED", "CANCELLED")
                if not is_failed:
                    with self._lock:
                        self._last_order_ts[cd_key] = now_ts
                        self._total_orders += 1
                        if action == "BUY":
                            self._open_positions[ticker.upper()] = _lookup_ticker_sector(ticker)
                        elif action == "SELL":
                            self._open_positions.pop(ticker.upper(), None)
                    orders_placed += 1
                else:
                    with self._lock:
                        self._last_error = f"{ticker}: Order {exec_status} ({exec_res.get('message', '')})"

                ev = {
                    "timestamp": now_iso,
                    "ticker": ticker,
                    "action": action,
                    "strength": strength,
                    "price": float(sig.get("entry_price", 0.0)),
                    "stop_loss": sig.get("stop_loss"),
                    "take_profit": sig.get("take_profit"),
                    "status": exec_status,
                    "order_id": exec_res.get("order_id", "-"),
                    "paper_mode": paper,
                    "rationale": sig.get("rationale", ""),
                }
                self._record_event(ev)
                results.append(ev)

                if not is_failed and self._on_signal is not None:
                    try:
                        self._on_signal(ev)
                    except Exception as cb_exc:
                        logger.warning("Daemon on_signal callback failed: %s", cb_exc)
            except Exception as exc:
                err_msg = f"{ticker}: {exc}"
                logger.warning("AutoTradingDaemon error on %s", err_msg)
                with self._lock:
                    self._last_error = err_msg
                ev = {
                    "timestamp": now_iso,
                    "ticker": ticker,
                    "action": "ERROR",
                    "strength": 0,
                    "price": 0.0,
                    "status": str(exc)[:80],
                    "order_id": "-",
                    "paper_mode": paper,
                }
                self._record_event(ev)
                results.append(ev)

        return results

    def _loop(self):
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                logger.exception("AutoTradingDaemon cycle failed")
            with self._lock:
                wait_s = self.interval_seconds
            self._stop_event.wait(wait_s)

    def start(self) -> bool:
        """Start the background daemon thread. Returns False if already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop,
                name="XercesAutoTradingDaemon",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self, timeout: float = 5.0) -> bool:
        """Stop the background daemon thread cleanly."""
        self._stop_event.set()
        with self._lock:
            t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            alive = self._thread is not None and self._thread.is_alive()
            if not alive:
                self._thread = None
        return not alive

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            return {
                "running": running,
                "cycles_run": self._cycles_run,
                "total_orders": self._total_orders,
                "last_run_at": self._last_run_at,
                "last_error": self._last_error,
                "recent_events": list(reversed(self._events[-20:])),
                "config": {
                    "watchlist": list(self.watchlist),
                    "strategy_name": self.strategy_name,
                    "broker_name": self.broker_name,
                    "quantity": self.quantity,
                    "interval_seconds": self.interval_seconds,
                    "paper_mode": self.paper_mode,
                    "market_hours_only": self.market_hours_only,
                    "min_strength": self.min_strength,
                    "cooldown_seconds": self.cooldown_seconds,
                    "max_orders_per_cycle": self.max_orders_per_cycle,
                },
            }


_SINGLETON_LOCK = threading.Lock()
_GLOBAL_DAEMON: Optional[AutoTradingDaemon] = None


def _default_paused_strategies() -> List[str]:
    try:
        from data.database import compute_trust_scorecard_db
        return list(compute_trust_scorecard_db().get("paused_strategies", []))
    except Exception:
        return []


def get_auto_trader() -> AutoTradingDaemon:
    """Return process-wide singleton AutoTradingDaemon (safe across Streamlit reruns)."""
    global _GLOBAL_DAEMON
    with _SINGLETON_LOCK:
        if _GLOBAL_DAEMON is None:
            _GLOBAL_DAEMON = AutoTradingDaemon(
                on_signal=_default_signal_notifier,
                persist=True,
                max_open_positions=8,
                max_per_sector=2,
                max_daily_loss_pct=3.0,
                paused_strategies_provider=_default_paused_strategies,
            )
        return _GLOBAL_DAEMON
