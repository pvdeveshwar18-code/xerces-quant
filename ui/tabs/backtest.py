import streamlit as st
import pandas as pd
import numpy as np
import plotly.graph_objects as go

def render_backtest_tab(
    df: pd.DataFrame,
    selected_name: str,
    backtest_strategy: str,
    ensure_backtest_func,
    selected_ticker: str | None = None,
):
    """Render Backtest engine tab with Indian regulatory friction & institutional diagnostics."""
    active_ticker = selected_ticker or selected_name
    bt_df, trades, buy_x, buy_y, sell_x, sell_y = ensure_backtest_func()
    st.markdown(f'<p class="section-header">[ BACKTEST: {backtest_strategy.upper()} — {selected_name} ]</p>', unsafe_allow_html=True)
    st.caption("Next-day open execution · Full Indian market taxes (STT, GST, Stamp Duty, Brokerage) & execution slippage modeled.")

    if trades:
        tdf = pd.DataFrame(trades)
        pnl_col = "Net P&L %" if "Net P&L %" in tdf.columns else "P&L %"
        wins = (tdf[pnl_col] > 0).sum()
        total = len(tdf)
        win_rate = (wins / total * 100) if total > 0 else 0.0

        gp = tdf[tdf[pnl_col] > 0][pnl_col].sum()
        gl = abs(tdf[tdf[pnl_col] < 0][pnl_col].sum())
        pf = gp / gl if gl > 0 else (999.0 if gp > 0 else 0.0)
        pf_str = f"{pf:.2f}" if gl > 0 else ("inf" if gp > 0 else "0.00")

        total_friction = tdf["Friction & Tax ₹"].sum() if "Friction & Tax ₹" in tdf.columns else 0.0

        bt_df["Strat_Ret"] = bt_df["Signal_BT"].shift(1) * bt_df["Close"].astype(float).pct_change()
        bt_df["Equity"] = (1 + bt_df["Strat_Ret"].fillna(0)).cumprod()
        bt_df["BH"] = bt_df["Close"].astype(float) / float(bt_df["Close"].iloc[0])
        bt_df["Peak"] = bt_df["Equity"].cummax()
        bt_df["DD"] = (bt_df["Equity"] - bt_df["Peak"]) / bt_df["Peak"]
        max_dd = abs(float(bt_df["DD"].min()) * 100)
        ret_s = bt_df["Strat_Ret"].fillna(0)
        sharpe = float(ret_s.mean() / ret_s.std() * np.sqrt(252)) if ret_s.std() > 0 else 0.0
        ann_ret = (float(bt_df["Equity"].iloc[-1]) ** (252 / max(len(bt_df), 1)) - 1) * 100
        bh_ret = (float(bt_df["BH"].iloc[-1]) - 1) * 100

        b1, b2, b3, b4, b5, b6 = st.columns(6)
        for col, lbl, val, clr in zip(
            [b1, b2, b3, b4, b5, b6],
            ["Win Rate (Net)", "Profit Factor", "Taxes/Friction", "Max Drawdown", "Ann. Ret / Sharpe", "Alpha vs B&H"],
            [f"{win_rate:.1f}%", pf_str, f"₹{total_friction:,.0f}", f"-{max_dd:.1f}%",
             f"{ann_ret:+.1f}% ({sharpe:.2f})", f"{ann_ret - bh_ret:+.1f}%"],
            ["#00e87a" if win_rate >= 50 else "#ffcc00",
             "#00e87a" if pf >= 1.5 else "#ffcc00" if pf >= 1.0 else "#ff3355",
             "#ffcc00", "#ff3355",
             "#00e87a" if ann_ret > 0 else "#ff3355",
             "#00e87a" if ann_ret > bh_ret else "#ff3355"]
        ):
            col.markdown(
                f'<div class="glass-card"><p class="glass-label">{lbl}</p>'
                f'<div class="glass-value" style="color:{clr};font-size:1rem;">{val}</div></div>',
                unsafe_allow_html=True
            )

        st.markdown("""
        <div style="background:rgba(0,200,255,0.06);border-left:3px solid #00c8ff;padding:8px 12px;border-radius:4px;font-size:11px;color:#a0aec0;margin:6px 0 12px 0;">
        ⚡ <b>Institutional Friction Model:</b> Trade log KPIs deduct STT (0.1% buy + 0.1% sell for delivery), NSE Turnover Fees (0.00345%), GST (18%), Stamp Duty, Brokerage (₹20/order), and 5 bps execution slippage. Equity curve shows gross signal return vs Buy &amp; Hold.
        </div>
        """, unsafe_allow_html=True)

        fig3 = go.Figure()
        fig3.add_trace(go.Scatter(x=bt_df["Date"], y=bt_df["Equity"] * 100, name="Strategy (Gross)",
                                  line=dict(color="#00e87a", width=2)))
        fig3.add_trace(go.Scatter(x=bt_df["Date"], y=bt_df["BH"] * 100, name="Buy & Hold",
                                  line=dict(color="#7c6ef8", width=1.5, dash="dot")))
        fig3.update_layout(
            height=280, paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
            font=dict(color="#ddeeff", family="Space Mono", size=10),
            xaxis=dict(gridcolor="rgba(0,200,255,0.04)"),
            yaxis=dict(gridcolor="rgba(0,200,255,0.04)", ticksuffix="%"),
            margin=dict(l=10, r=10, t=15, b=10),
            legend=dict(bgcolor="rgba(7,18,32,0.5)", bordercolor="rgba(0,200,255,0.15)", borderwidth=1)
        )
        st.plotly_chart(fig3, use_container_width=True)

        st.markdown('<p class="section-header">[ DETAILED TRADE LOG — LAST 30 EXECUTIONS ]</p>', unsafe_allow_html=True)
        st.dataframe(tdf.tail(30), use_container_width=True, hide_index=True)
        st.download_button("Download Trade Log (CSV)", tdf.to_csv(index=False).encode(),
                           f"{active_ticker}_trades_friction_analyzed.csv", "text/csv")
    else:
        st.info("No historical trades generated in this window. You can still inspect live signals or arm the auto-trader below.")

    st.markdown("---")
    st.markdown('<p class="section-header">[ ⚡ STRATEGY AUTO-TRADER & LIVE ROUTING DESK ]</p>', unsafe_allow_html=True)
    st.caption("Arm this strategy to generate bracket orders and route live/paper execution to connected brokers.")

    from analytics.strategy_bot import evaluate_live_strategy_signal, deploy_strategy_signal, get_auto_trader
    from brokers.executor import SUPPORTED_BROKERS
    from data.loader import get_currency_symbol
    from data.storage import load_watchlist

    csym = get_currency_symbol(active_ticker)
    live_eval = evaluate_live_strategy_signal(df, strategy_name=backtest_strategy, ticker=active_ticker)

    col_sig1, col_sig2, col_sig3, col_sig4 = st.columns(4)
    sig_action = live_eval["action"]
    sig_clr = "#00e87a" if sig_action == "BUY" else "#ff3355" if sig_action == "SELL" else "#ffcc00"

    with col_sig1:
        st.markdown(f'<div class="glass-card"><p class="glass-label">Active Signal (Current Bar)</p><div class="glass-value" style="color:{sig_clr};">{sig_action}</div><p style="font-size:10px;color:#6a90aa;margin-top:2px;">Strength: {live_eval["strength"]}/100</p></div>', unsafe_allow_html=True)
    with col_sig2:
        st.markdown(f'<div class="glass-card"><p class="glass-label">Entry Reference</p><div class="glass-value" style="color:#ddeeff;">{csym}{live_eval["entry_price"]:,.2f}</div><p style="font-size:10px;color:#6a90aa;margin-top:2px;">RSI: {live_eval["rsi"]}</p></div>', unsafe_allow_html=True)
    with col_sig3:
        st.markdown(f'<div class="glass-card"><p class="glass-label">Dynamic Stop-Loss</p><div class="glass-value" style="color:#ff3355;">{csym}{live_eval["stop_loss"]:,.2f}</div><p style="font-size:10px;color:#ff3355;margin-top:2px;">Risk: {csym}{live_eval["risk_per_share"]:.2f}/sh</p></div>', unsafe_allow_html=True)
    with col_sig4:
        st.markdown(f'<div class="glass-card"><p class="glass-label">Take-Profit Target</p><div class="glass-value" style="color:#00e87a;">{csym}{live_eval["take_profit"]:,.2f}</div><p style="font-size:10px;color:#00e87a;margin-top:2px;">R:R 1:{live_eval["risk_reward"]:.1f}</p></div>', unsafe_allow_html=True)

    st.markdown(f"""
    <div style="background:rgba(7,18,32,0.5);border-left:3px solid {sig_clr};padding:8px 12px;border-radius:4px;font-size:12px;color:#ddeeff;margin:8px 0 14px 0;">
    <b>Signal Rationale:</b> {live_eval["rationale"]}
    </div>
    """, unsafe_allow_html=True)

    global_paper = bool(st.session_state.get("paper_mode", st.session_state.get("config", {}).get("PAPER_MODE", True)))
    col_dep1, col_dep2, col_dep3, col_dep4 = st.columns([1.2, 0.9, 0.9, 1.3])
    with col_dep1:
        dep_broker = st.selectbox("Execution Broker:", SUPPORTED_BROKERS, key=f"bt_dep_brk_{active_ticker}")
    with col_dep2:
        dep_action = st.selectbox("Action:", ["BUY", "SELL"], index=0 if sig_action == "BUY" else 1, key=f"bt_dep_act_{active_ticker}")
    with col_dep3:
        dep_qty = st.number_input("Deploy Quantity:", min_value=1, value=10, step=1, key=f"bt_dep_qty_{active_ticker}")
    with col_dep4:
        dep_paper = st.checkbox("Paper Mode (Safe)", value=global_paper, key=f"bt_dep_paper_{active_ticker}")
        if st.button("🚀 DEPLOY STRATEGY ORDER", use_container_width=True, key=f"bt_dep_btn_{active_ticker}"):
            with st.spinner(f"Routing {dep_action} strategy signal via {dep_broker}..."):
                try:
                    res = deploy_strategy_signal(
                        broker_name=dep_broker,
                        symbol=active_ticker,
                        action=dep_action,
                        quantity=int(dep_qty),
                        price=live_eval["entry_price"],
                        stop_loss=live_eval["stop_loss"],
                        take_profit=live_eval["take_profit"],
                        paper_mode=bool(dep_paper),
                    )
                    st.success(f"✅ {res.get('message', 'Strategy order deployed successfully!')}")
                    st.info(f"Order ID: `{res.get('order_id')}` | Status: `{res.get('status')}` | Mode: `{'PAPER' if res.get('paper_mode', True) else 'LIVE'}` | SL: {csym}{live_eval['stop_loss']} | TP: {csym}{live_eval['take_profit']}")
                except Exception as e:
                    st.error(f"Execution Error: {e}")

    # Background Auto-Trading Daemon Panel
    with st.expander("🤖 Background Auto-Trading Daemon (Continuous Scanner)", expanded=False):
        daemon = get_auto_trader()
        status = daemon.get_status()
        cfg = status.get("config", {})
        is_running = status["running"]
        d_clr = "#00e87a" if is_running else "#8a99ad"
        d_lbl = "🟢 RUNNING" if is_running else "⚪ STOPPED"

        st.markdown(
            f"<div class='glass-card' style='border-left:4px solid {d_clr};padding:8px 12px;margin-bottom:10px;'>"
            f"<b>Status:</b> <span style='color:{d_clr};'>{d_lbl}</span> &nbsp;·&nbsp; "
            f"<b>Cycles:</b> {status['cycles_run']} &nbsp;·&nbsp; "
            f"<b>Orders Placed:</b> {status['total_orders']} &nbsp;·&nbsp; "
            f"<b>Last Run:</b> {status['last_run_at'] or 'Never'} &nbsp;·&nbsp; "
            f"<b>Webhooks:</b> Auto-enabled"
            f"</div>",
            unsafe_allow_html=True,
        )

        wl_tickers = [w["ticker"] for w in load_watchlist() if w.get("ticker")]
        default_tickers = list(dict.fromkeys([active_ticker] + wl_tickers))
        saved_wl = cfg.get("watchlist") or default_tickers
        col_d1, col_d2, col_d3, col_d4 = st.columns([1.4, 1, 1, 1])
        with col_d1:
            d_tickers_raw = st.text_input(
                "Watchlist Tickers (comma-separated):",
                value=", ".join(saved_wl),
                key=f"daemon_tickers_{active_ticker}",
            )
        with col_d2:
            d_interval_min = st.selectbox(
                "Scan Interval:",
                [1, 5, 15, 30],
                index=1,
                format_func=lambda m: f"Every {m} min",
                key=f"daemon_interval_{active_ticker}",
            )
        with col_d3:
            d_qty = st.number_input("Qty / Signal:", min_value=1, value=int(cfg.get("quantity", 10)), step=1, key=f"daemon_qty_{active_ticker}")
        with col_d4:
            d_paper = st.checkbox("Paper Mode (Safe)", value=bool(cfg.get("paper_mode", True)), key=f"daemon_paper_{active_ticker}")
            d_mkt_only = st.checkbox("Market Hours Only (NSE/US)", value=bool(cfg.get("market_hours_only", True)), key=f"daemon_mkt_{active_ticker}")

        col_r1, col_r2, col_r3 = st.columns(3)
        with col_r1:
            d_min_str = st.slider("Min Signal Strength:", 0, 95, int(cfg.get("min_strength", 60)), step=5, key=f"daemon_minstr_{active_ticker}")
        with col_r2:
            d_max_orders = st.number_input("Max Orders / Cycle:", min_value=1, max_value=25, value=int(cfg.get("max_orders_per_cycle", 5)), step=1, key=f"daemon_maxord_{active_ticker}")
        with col_r3:
            d_cooldown_min = st.number_input("Cooldown / Ticker (min):", min_value=0, max_value=1440, value=int(round(float(cfg.get("cooldown_seconds", 3600)) / 60)), step=5, key=f"daemon_cd_{active_ticker}")

        d_tickers = [t.strip() for t in d_tickers_raw.split(",") if t.strip()]
        b_d1, b_d2, b_d3, b_d4 = st.columns(4)
        daemon_kwargs = dict(
            watchlist=d_tickers,
            strategy_name=backtest_strategy,
            broker_name=dep_broker,
            quantity=int(d_qty),
            interval_seconds=float(d_interval_min * 60),
            paper_mode=bool(d_paper),
            market_hours_only=bool(d_mkt_only),
            min_strength=int(d_min_str),
            max_orders_per_cycle=int(d_max_orders),
            cooldown_seconds=float(d_cooldown_min * 60),
        )
        with b_d1:
            if st.button("▶ Start Daemon", use_container_width=True, disabled=is_running, key=f"daemon_start_{active_ticker}"):
                daemon.configure(**daemon_kwargs)
                daemon.start()
                st.success("Background auto-trading daemon started (persisted to SQLite).")
                st.rerun()
        with b_d2:
            if st.button("⏹ Stop Daemon", use_container_width=True, disabled=not is_running, key=f"daemon_stop_{active_ticker}"):
                daemon.stop()
                st.info("Background auto-trading daemon stopped.")
                st.rerun()
        with b_d3:
            if st.button("🔍 Run 1 Cycle Now", use_container_width=True, key=f"daemon_once_{active_ticker}"):
                daemon.configure(**daemon_kwargs)
                with st.spinner("Running single strategy evaluation cycle..."):
                    cycle_res = daemon.run_once()
                st.success(f"Cycle complete ({len(cycle_res)} items evaluated).")
                st.rerun()
        with b_d4:
            if st.button("🧹 Clear Log", use_container_width=True, key=f"daemon_clear_{active_ticker}"):
                daemon.clear_events()
                st.rerun()

        if status["last_error"]:
            st.warning(f"Last daemon error: {status['last_error']}")
        if status["recent_events"]:
            st.dataframe(pd.DataFrame(status["recent_events"]), use_container_width=True, hide_index=True)
