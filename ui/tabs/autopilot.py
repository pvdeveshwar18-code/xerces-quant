"""
Zero-Chart Autonomous Action Plan Tab for XERCES.

Brings together:
  - Market Regime Light & Target Asset Allocation (Core / Swing / Gold & Silver / Cash)
  - Gold & Silver Hedge / Metals Sleeve with Gold/Silver Ratio Tilt
  - Today's Top 3–5 Expectancy-Gated Swing Action Cards
  - Long-Term Core Compounders (1–10 Year Horizon)
  - Self-Grading Signal Ledger & Strategy Trust Meter
"""

import pandas as pd
import streamlit as st

from brokers.executor import execute_order
from data.database import compute_trust_scorecard_db, load_signals_db
from data.storage import add_to_watchlist
from engine.autopilot import grade_open_signals, run_autopilot_cycle
from notifications.alert_dispatcher import AlertDispatcher


def render_autopilot_tab(allocated_capital: float, risk_per_trade: float, market_mode: str = "IN"):
    """Render the autonomous Action Plan command center."""
    mk = "US" if ("US" in str(market_mode).upper() or str(market_mode).upper() == "US") else "IN"
    csym = "₹" if mk == "IN" else "$"

    st.markdown(
        '<p class="section-header">[ 🎯 AUTONOMOUS ACTION PLAN — CORE (1–10Y) · GOLD & SILVER · SWING (1–4W) ]</p>',
        unsafe_allow_html=True,
    )
    st.caption(
        "XERCES scans the market, checks the macro regime, sizes positions automatically, "
        "filters out negative-expectancy setups, and grades its own track record in SQLite."
    )

    c_top1, c_top2, c_top3, c_top4 = st.columns([1.2, 1.2, 1.2, 1])
    with c_top1:
        run_clicked = st.button("🚀 Run Autopilot Scan", use_container_width=True, key="ap_run_btn")
    with c_top2:
        grade_clicked = st.button("📏 Grade Open Signals", use_container_width=True, key="ap_grade_btn")
    with c_top3:
        notify_clicked = st.button("📲 Send Brief to Phone", use_container_width=True, key="ap_notify_btn")
    with c_top4:
        log_chk = st.checkbox("Auto-Log Ledger", value=True, key="ap_log_chk")

    cache_key = f"autopilot_report__{mk}"
    if run_clicked:
        with st.spinner("Scanning benchmark regime, Gold/Silver ETFs, Core compounders & Swing setups..."):
            report = run_autopilot_cycle(
                market=mk,
                capital=float(allocated_capital),
                risk_pct=float(risk_per_trade),
                log_signals=bool(log_chk),
                notify=False,
            )
            st.session_state[cache_key] = report
        st.success(
            f"Scan complete! Logged {report['logged_new']} new signals · "
            f"Graded {report['graded']} open ({report['closed']} closed)."
        )

    if grade_clicked:
        with st.spinner("Marking open signal ledger calls to market..."):
            g_res = grade_open_signals()
        st.success(f"Graded {g_res['graded']} open signals ({g_res['closed']} newly closed).")
        if cache_key in st.session_state:
            st.session_state[cache_key]["scorecard"] = g_res["scorecard"]

    report = st.session_state.get(cache_key)
    if notify_clicked:
        if not report:
            st.warning("Run an Autopilot Scan first to generate today's brief.")
        else:
            res = AlertDispatcher().dispatch_opportunity_brief(
                report["brief_markdown"],
                title=f"🎯 XERCES Action Plan ({mk}) — {report['regime']['emoji']} {report['regime']['regime']}",
            )
            if res.get("telegram") or res.get("discord"):
                st.success("✅ Action Plan brief dispatched to your configured webhook(s)!")
            else:
                st.info("No Telegram/Discord webhooks configured yet (set them in the sidebar under Webhooks).")

    if not report:
        st.info("Click **🚀 Run Autopilot Scan** above to generate today's hands-off allocation, Gold & Silver hedge tilt, Swing Action Cards, and Core Compounders.")
    else:
        reg = report["regime"]
        alloc = reg["allocation"]
        reg_clr = "#00e87a" if reg["regime"] == "RISK_ON" else "#ffcc00" if reg["regime"] == "CAUTION" else "#ff3355"
        vix_txt = f" · VIX {reg['vix']}" if reg.get("vix") is not None else ""

        st.markdown(
            f"<div class='glass-card' style='border-left:5px solid {reg_clr};padding:12px 16px;margin:10px 0;'>"
            f"<div style='display:flex;justify-content:space-between;align-items:center;'>"
            f"<b style='color:{reg_clr};font-size:1.05rem;'>{reg['emoji']} MARKET REGIME: {reg['regime']} ({reg['sizing_multiplier']}x Sizing)</b>"
            f"<span style='font-size:11px;color:#8a99ad;'>{reg['benchmark_name']}: {reg['benchmark_price']:,.2f}{vix_txt}</span>"
            f"</div>"
            f"<div style='font-size:12px;color:#ddeeff;margin-top:4px;'>{reg['summary']}</div>"
            f"</div>",
            unsafe_allow_html=True,
        )

        # Target Allocation Strip
        a1, a2, a3, a4 = st.columns(4)
        for col, lbl, pct, clr in [
            (a1, "Core Compounders (1–10Y)", alloc["core_pct"] * 100, "#00c8ff"),
            (a2, "Gold & Silver Hedge", alloc["metals_pct"] * 100, "#ffd166"),
            (a3, "Tactical Swings (1–4W)", alloc["swing_pct"] * 100, "#00e87a"),
            (a4, "Defensive Cash", alloc["cash_pct"] * 100, "#8a99ad"),
        ]:
            amt = float(allocated_capital) * (pct / 100.0)
            col.markdown(
                f"<div class='glass-card'><p class='glass-label'>{lbl}</p>"
                f"<div class='glass-value' style='color:{clr};font-size:1.2rem;'>{pct:.0f}%</div>"
                f"<p style='font-size:10px;color:#8a99ad;margin:0;'>{csym}{amt:,.0f}</p></div>",
                unsafe_allow_html=True,
            )

        # ── GOLD & SILVER HEDGE / METALS SLEEVE ─────────────────────────────
        metals = report["metals"]
        st.markdown("---")
        st.markdown('<p class="section-header">[ 🥇 GOLD & SILVER INVESTMENT SLEEVE ]</p>', unsafe_allow_html=True)
        st.caption(metals.get("ratio_note", ""))
        m_assets = metals.get("assets", [])
        if m_assets:
            m_cols = st.columns(len(m_assets))
            for idx, (col, m) in enumerate(zip(m_cols, m_assets)):
                m_clr = "#ffd166" if m["metal"] == "GOLD" else "#c0d6e4"
                act_clr = "#00e87a" if m["action"] == "ACCUMULATE" else "#ffcc00"
                with col:
                    st.markdown(
                        f"<div class='glass-card' style='border-left:4px solid {m_clr};padding:10px 14px;'>"
                        f"<div style='display:flex;justify-content:space-between;'>"
                        f"<b>{m['metal']} · {m['name']}</b>"
                        f"<span style='color:{act_clr};font-weight:700;'>{m['action']}</span></div>"
                        f"<div style='font-size:12px;color:#ddeeff;margin-top:4px;'>"
                        f"Ticker: <code>{m['ticker']}</code> · Price: <b>{csym}{m['price']:,.2f}</b> · 1Y: <b>{m['ret_1y']:+.1f}%</b> · MaxDD: -{m['max_dd']:.1f}%</div>"
                        f"<div style='font-size:11px;color:#8a99ad;margin-top:4px;'>"
                        f"Target Weight: <b>{m['portfolio_weight_pct']}%</b> ({csym}{m['target_amount']:,.0f} ≈ {m['qty']} sh) · RSI {m['rsi']}</div>"
                        f"<div style='font-size:11px;color:#a0aec0;margin-top:4px;'>{m['rationale']}</div>"
                        f"</div>",
                        unsafe_allow_html=True,
                    )
                    if st.button(f"⚡ Paper Buy {m['qty'] or 1}x {m['ticker']}", key=f"ap_metal_buy_{idx}_{m['ticker']}", use_container_width=True):
                        res = execute_order(
                            broker_name="Paper Simulator",
                            symbol=m["ticker"],
                            transaction_type="BUY",
                            quantity=max(1, int(m["qty"] or 1)),
                            price=float(m["price"]),
                            order_type="MKT",
                            paper_mode=True,
                        )
                        st.success(f"Paper order placed! ID: `{res.get('order_id')}`")

        # ── SWING ACTION CARDS (1–4W) ───────────────────────────────────────
        st.markdown("---")
        st.markdown('<p class="section-header">[ ⚡ TODAY\'S SWING ACTION CARDS (1–4 WEEKS) ]</p>', unsafe_allow_html=True)
        swings = report.get("swings", [])
        if not swings:
            st.info("No swing setups passed both the market regime filter and net-of-tax expectancy gate today. Holding cash is an active position.")
        else:
            for i, s in enumerate(swings):
                st.markdown(
                    f"<div class='glass-card' style='border-left:4px solid #00e87a;padding:10px 14px;margin-bottom:8px;'>"
                    f"<div style='display:flex;justify-content:space-between;align-items:center;'>"
                    f"<b>BUY {s['name']} (<code>{s['ticker']}</code>)</b>"
                    f"<span style='color:#00e87a;font-family:Space Mono,monospace;'>Conviction {s['conviction']}/100 · R:R 1:{s['rr_ratio']:.1f}</span></div>"
                    f"<div style='font-size:12px;color:#ddeeff;margin-top:4px;'>"
                    f"Entry: <b>{s['currency']}{s['entry_min']:,.2f}–{s['entry_max']:,.2f}</b> · "
                    f"SL: <span style='color:#ff3355;'><b>{s['currency']}{s['stop_loss']:,.2f}</b></span> · "
                    f"T1: <span style='color:#00e87a;'><b>{s['currency']}{s['target_1']:,.2f}</b></span> · "
                    f"T2: {s['currency']}{s['target_2']:,.2f}</div>"
                    f"<div style='font-size:11px;color:#8a99ad;margin-top:4px;'>"
                    f"Auto-Size: <b>{s['qty']} sh</b> (Max Risk {s['currency']}{s['risk_amount']:,.0f}) · "
                    f"Net Backtest PF: <b>{s['backtest_pf']}</b> (WR {s['backtest_wr']}%, {s['backtest_trades']} tr) · Whale Flow: {s['whale_flow']}</div>"
                    f"<div style='font-size:11px;color:#a0aec0;margin-top:3px;'>{s['rationale']}</div>"
                    f"</div>",
                    unsafe_allow_html=True,
                )
                bc1, bc2, bc3 = st.columns(3)
                with bc1:
                    if st.button(f"⚡ Paper Buy {s['qty']}x", key=f"ap_sw_paper_{i}_{s['ticker']}", use_container_width=True):
                        res = execute_order(
                            broker_name="Paper Simulator",
                            symbol=s["ticker"],
                            transaction_type="BUY",
                            quantity=int(s["qty"]),
                            price=float(s["price"]),
                            order_type="MKT",
                            paper_mode=True,
                        )
                        st.success(f"Paper order placed! ID: `{res.get('order_id')}`")
                with bc2:
                    if st.button("🛒 Send to Order Desk", key=f"ap_sw_desk_{i}_{s['ticker']}", use_container_width=True):
                        st.session_state["prefill_order"] = {
                            "ticker": s["ticker"],
                            "name": s["name"],
                            "price": s["price"],
                            "action": "BUY",
                            "quantity": s["qty"],
                            "source": "Autopilot Swing Card",
                        }
                        st.session_state["xerces_active_tab"] = "🛒 ORDER"
                        st.rerun()
                with bc3:
                    if st.button("⭐ Add to Watchlist", key=f"ap_sw_wl_{i}_{s['ticker']}", use_container_width=True):
                        added = add_to_watchlist(s["ticker"], s["name"])
                        st.success("Added!" if added else "Already in watchlist.")

        # ── LONG-TERM CORE COMPOUNDERS (1–10Y) ──────────────────────────────
        st.markdown("---")
        st.markdown('<p class="section-header">[ 🏛️ LONG-TERM CORE COMPOUNDERS (1–10 YEARS) ]</p>', unsafe_allow_html=True)
        core = report.get("core", [])
        if core:
            cdf = pd.DataFrame([
                {
                    "Name": c["name"],
                    "Ticker": c["ticker"],
                    "Action": c["action"],
                    "Score": c["score"],
                    f"Price ({csym})": c["price"],
                    "Target Wt %": c["weight_pct"],
                    f"Target ({csym})": c["target_amount"],
                    "Est. Qty": c["qty"],
                    "1Y %": c["ret_1y"],
                    "Sharpe": c["sharpe"],
                    "Max DD %": -c["max_dd"],
                }
                for c in core
            ])
            st.dataframe(cdf, use_container_width=True, hide_index=True)

    # ── SELF-GRADING SIGNAL LEDGER & TRUST METER ────────────────────────────
    st.markdown("---")
    st.markdown('<p class="section-header">[ 📏 SELF-GRADING SIGNAL LEDGER & TRUST METER ]</p>', unsafe_allow_html=True)
    scorecard = compute_trust_scorecard_db()
    ov = scorecard["overall"]
    t_clr = "#00e87a" if ov["status"] == "PROVEN" else "#ff3355" if ov["status"] == "PAUSED" else "#00c8ff"
    s1, s2, s3, s4, s5 = st.columns(5)
    for col, lbl, val, clr in [
        (s1, "Trust Status", ov["status"], t_clr),
        (s2, "Open / Closed", f"{ov['open']} / {ov['closed']}", "#ddeeff"),
        (s3, "Win Rate", f"{ov['win_rate']}%", "#00e87a" if ov["win_rate"] >= 50 else "#ffcc00"),
        (s4, "Expectancy / Trade", f"{ov['expectancy_pct']:+.2f}%", "#00e87a" if ov["expectancy_pct"] > 0 else "#ff3355"),
        (s5, "Avg Alpha vs Index", f"{ov['avg_alpha_pct']:+.2f}%", "#00e87a" if ov["avg_alpha_pct"] >= 0 else "#ff3355"),
    ]:
        col.markdown(
            f"<div class='glass-card'><p class='glass-label'>{lbl}</p>"
            f"<div class='glass-value' style='color:{clr};font-size:1rem;'>{val}</div></div>",
            unsafe_allow_html=True,
        )

    if scorecard.get("paused_strategies"):
        st.warning(f"Auto-paused strategies (negative forward expectancy): {', '.join(scorecard['paused_strategies'])}")

    ledger_rows = load_signals_db(limit=50)
    if ledger_rows:
        st.dataframe(
            pd.DataFrame(ledger_rows)[
                ["created_date", "sleeve", "ticker", "action", "entry_price", "stop_loss", "target_1", "status", "pnl_pct", "alpha_pct", "regime"]
            ],
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.caption("No ledger entries yet — run your first Autopilot Scan above to start building a verified track record.")
