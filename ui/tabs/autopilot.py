"""
Autonomous Action Plan Command Center for XERCES.

Offers two views over the exact same institutional-grade engine:
  - 👨‍👩‍👦 Simple View (default): Calm, jargon-free guidance built for effortless
    decisions (great to share with family / father).
  - 🔧 Pro Quant View: Full technical metrics (Sharpe, Profit Factor, RSI,
    Whale Flow, Gold/Silver ratio, and complete SQLite Signal Ledger).
"""

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from brokers.executor import execute_order
from data.database import compute_trust_scorecard_db, load_signals_db
from data.storage import add_to_watchlist
from engine.autopilot import (
    _plain_regime_advice,
    _plain_regime_label,
    build_simple_family_pdf,
    grade_open_signals,
    run_autopilot_cycle,
)
from notifications.alert_dispatcher import AlertDispatcher


def _render_stress_chart(stress: dict, csym: str):
    if not stress or not stress.get("available"):
        st.caption(stress.get("plain_summary", "Multi-year comparison unavailable right now."))
        return

    st.markdown(
        f"<div class='glass-card' style='border-left:4px solid #ffd166;padding:12px 16px;margin:6px 0 10px 0;'>"
        f"<div style='font-size:13px;color:#ddeeff;'>{stress['plain_summary']}</div>"
        f"</div>",
        unsafe_allow_html=True,
    )
    k1, k2, k3, k4 = st.columns(4)
    for col, lbl, val, clr in [
        (k1, "Balanced Plan Value", f"{csym}{stress['end_value_blend']:,.0f}", "#00e87a"),
        (k2, "100% Market Value", f"{csym}{stress['end_value_bench']:,.0f}", "#7c6ef8"),
        (k3, "Balanced Worst Drop", f"-{stress['max_dd_blend']:.1f}%", "#ffd166"),
        (k4, "Market Worst Drop", f"-{stress['max_dd_bench']:.1f}%", "#ff3355"),
    ]:
        col.markdown(
            f"<div class='glass-card'><p class='glass-label'>{lbl}</p>"
            f"<div class='glass-value' style='color:{clr};font-size:1.05rem;'>{val}</div></div>",
            unsafe_allow_html=True,
        )

    cdf = stress.get("curve_df")
    if cdf is not None and not cdf.empty and len(cdf.columns) >= 3:
        col_blend, col_bench = cdf.columns[1], cdf.columns[2]
        fig = go.Figure()
        fig.add_trace(go.Scatter(
            x=cdf["Date"], y=cdf[col_blend], name=col_blend,
            line=dict(color="#00e87a", width=2.4),
        ))
        fig.add_trace(go.Scatter(
            x=cdf["Date"], y=cdf[col_bench], name=col_bench,
            line=dict(color="#7c6ef8", width=1.6, dash="dot"),
        ))
        fig.update_layout(
            height=260, paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
            font=dict(color="#ddeeff", family="Space Mono", size=10),
            xaxis=dict(gridcolor="rgba(0,200,255,0.04)"),
            yaxis=dict(gridcolor="rgba(0,200,255,0.04)", tickprefix=csym),
            margin=dict(l=10, r=10, t=10, b=10),
            legend=dict(bgcolor="rgba(7,18,32,0.5)", bordercolor="rgba(0,200,255,0.15)", borderwidth=1),
        )
        st.plotly_chart(fig, use_container_width=True)


def render_autopilot_tab(allocated_capital: float, risk_per_trade: float, market_mode: str = "IN"):
    """Render the autonomous Action Plan command center (Simple Family View default)."""
    mk = "US" if ("US" in str(market_mode).upper() or str(market_mode).upper() == "US") else "IN"
    csym = "₹" if mk == "IN" else "$"

    view_mode = st.radio(
        "Display Mode",
        ["👨‍👩‍👦 Simple View (Easy Decisions)", "🔧 Pro Quant View"],
        horizontal=True,
        key="ap_view_mode",
        label_visibility="collapsed",
    )
    is_simple = view_mode.startswith("👨")

    if is_simple:
        st.markdown('<p class="section-header">[ 🎯 YOUR DAILY INVESTING GUIDE ]</p>', unsafe_allow_html=True)
        st.caption(
            "Simple, calm recommendations across Long-Term Stocks, Gold & Silver, and optional Short-Term Ideas. "
            "No chart reading required."
        )
    else:
        st.markdown(
            '<p class="section-header">[ 🎯 AUTONOMOUS ACTION PLAN — CORE (1–10Y) · GOLD & SILVER · SWING (1–4W) ]</p>',
            unsafe_allow_html=True,
        )
        st.caption(
            "Institutional engine with regime gating, net-of-tax expectancy filter, Gold/Silver ratio tilt, "
            "trailing-stop watchdog, and SQLite self-grading signal ledger."
        )

    c_top1, c_top2, c_top3, c_top4 = st.columns([1.3, 1.1, 1.2, 1])
    with c_top1:
        run_lbl = "🔄 Update Today's Plan" if is_simple else "🚀 Run Autopilot Scan"
        run_clicked = st.button(run_lbl, use_container_width=True, key="ap_run_btn")
    with c_top2:
        grade_lbl = "✅ Check Past Calls" if is_simple else "📏 Grade Open Signals"
        grade_clicked = st.button(grade_lbl, use_container_width=True, key="ap_grade_btn")
    with c_top3:
        notify_clicked = st.button("📲 Send Brief to Phone", use_container_width=True, key="ap_notify_btn")
    with c_top4:
        log_chk = st.checkbox("Track Results", value=True, key="ap_log_chk")

    cache_key = f"autopilot_report__{mk}"
    if run_clicked:
        spin_msg = (
            "Checking today's market, Gold & Silver, and best opportunities..."
            if is_simple
            else "Scanning benchmark regime, Gold/Silver ETFs, Core compounders & Swing setups..."
        )
        with st.spinner(spin_msg):
            report = run_autopilot_cycle(
                market=mk,
                capital=float(allocated_capital),
                risk_pct=float(risk_per_trade),
                log_signals=bool(log_chk),
                notify=False,
            )
            st.session_state[cache_key] = report
        if is_simple:
            st.success("Today's investing guide is ready!")
        else:
            st.success(
                f"Scan complete! Logged {report['logged_new']} new signals · "
                f"Graded {report['graded']} open ({report['closed']} closed)."
            )

    if grade_clicked:
        with st.spinner("Checking how previous calls are performing..."):
            g_res = grade_open_signals()
        st.success(f"Updated {g_res['graded']} open calls ({g_res['closed']} finished).")
        if cache_key in st.session_state:
            st.session_state[cache_key]["scorecard"] = g_res["scorecard"]

    report = st.session_state.get(cache_key)
    if notify_clicked:
        if not report:
            st.warning("Click **Update Today's Plan** first so there is a guide to send.")
        else:
            brief_txt = report.get("simple_brief_markdown") if is_simple else report.get("brief_markdown")
            title_txt = (
                f"XERCES Daily Guide ({mk}) — {report['regime']['emoji']} {_plain_regime_label(report['regime']['regime'])}"
                if is_simple
                else f"🎯 XERCES Action Plan ({mk}) — {report['regime']['emoji']} {report['regime']['regime']}"
            )
            res = AlertDispatcher().dispatch_opportunity_brief(brief_txt or "", title=title_txt)
            if res.get("telegram") or res.get("discord"):
                st.success("✅ Sent to your phone webhook(s)!")
            else:
                st.info("Set up Telegram or Discord under **Webhooks** in the sidebar to receive phone alerts.")

    if not report:
        st.info(
            "Click **🔄 Update Today's Plan** above to get today's easy-to-read Market Mood, "
            "Gold & Silver guidance, Long-Term Winners, and Short-Term Ideas."
        )
    else:
        reg = report["regime"]
        alloc = reg["allocation"]
        reg_clr = "#00e87a" if reg["regime"] == "RISK_ON" else "#ffcc00" if reg["regime"] == "CAUTION" else "#ff3355"
        mood_title = _plain_regime_label(reg["regime"]) if is_simple else f"{reg['regime']} ({reg['sizing_multiplier']}x Sizing)"
        mood_body = _plain_regime_advice(reg["regime"]) if is_simple else reg["summary"]
        vix_txt = f" · VIX {reg['vix']}" if (not is_simple and reg.get("vix") is not None) else ""

        st.markdown(
            f"<div class='glass-card' style='border-left:5px solid {reg_clr};padding:14px 18px;margin:10px 0;'>"
            f"<div style='display:flex;justify-content:space-between;align-items:center;'>"
            f"<b style='color:{reg_clr};font-size:1.1rem;'>{reg['emoji']} {'Market Mood' if is_simple else 'MARKET REGIME'}: {mood_title}</b>"
            f"<span style='font-size:11px;color:#8a99ad;'>{reg['benchmark_name']}: {reg['benchmark_price']:,.2f}{vix_txt}</span>"
            f"</div>"
            f"<div style='font-size:13px;color:#ddeeff;margin-top:6px;line-height:1.45;'>{mood_body}</div>"
            f"</div>",
            unsafe_allow_html=True,
        )

        # Target Allocation Strip
        a1, a2, a3, a4 = st.columns(4)
        labels = (
            [
                ("Long-Term Stocks (1–10Y)", alloc["core_pct"] * 100, "#00c8ff"),
                ("Gold & Silver Safety", alloc["metals_pct"] * 100, "#ffd166"),
                ("Short-Term Ideas", alloc["swing_pct"] * 100, "#00e87a"),
                ("Safe Cash Reserve", alloc["cash_pct"] * 100, "#8a99ad"),
            ]
            if is_simple
            else [
                ("Core Compounders (1–10Y)", alloc["core_pct"] * 100, "#00c8ff"),
                ("Gold & Silver Hedge", alloc["metals_pct"] * 100, "#ffd166"),
                ("Tactical Swings (1–4W)", alloc["swing_pct"] * 100, "#00e87a"),
                ("Defensive Cash", alloc["cash_pct"] * 100, "#8a99ad"),
            ]
        )
        for col, (lbl, pct, clr) in zip([a1, a2, a3, a4], labels):
            amt = float(allocated_capital) * (pct / 100.0)
            col.markdown(
                f"<div class='glass-card'><p class='glass-label'>{lbl}</p>"
                f"<div class='glass-value' style='color:{clr};font-size:1.25rem;'>{pct:.0f}%</div>"
                f"<p style='font-size:11px;color:#8a99ad;margin:0;'>{csym}{amt:,.0f}</p></div>",
                unsafe_allow_html=True,
            )

        # ── OPEN HOLDINGS & TRAILING-STOP WATCHDOG ──────────────────────────
        watch = report.get("watch_actions", [])
        if watch:
            st.markdown("---")
            w_hdr = "[ 🔔 CHECK YOUR CURRENT HOLDINGS ]" if is_simple else "[ 🔔 OPEN-POSITION EXIT & TRAILING-STOP WATCHDOG ]"
            st.markdown(f'<p class="section-header">{w_hdr}</p>', unsafe_allow_html=True)
            for w in watch[:8]:
                w_clr = (
                    "#ff3355" if w["code"] == "EXIT_STOP_HIT"
                    else "#00e87a" if w["code"] == "TAKE_HALF_PROFIT"
                    else "#ffcc00" if w["code"] in ("MOVE_STOP_UP", "EXIT_TREND_BROKEN")
                    else "#6a90aa"
                )
                st.markdown(
                    f"<div class='glass-card' style='border-left:4px solid {w_clr};padding:9px 14px;margin-bottom:6px;'>"
                    f"<b>{w['badge']} {w['name']} (<code>{w['ticker']}</code>) — {w['plain_title']}</b> "
                    f"<span style='font-size:11px;color:#8a99ad;'>[{w['source']} · {w['pnl_pct']:+.1f}%]</span>"
                    f"<div style='font-size:12px;color:#ddeeff;margin-top:3px;'>{w['plain_advice']}</div>"
                    f"</div>",
                    unsafe_allow_html=True,
                )

        # ── GOLD & SILVER INVESTMENT SLEEVE ─────────────────────────────────
        metals = report["metals"]
        st.markdown("---")
        m_hdr = "[ 🥇 GOLD & SILVER (SAFE WEALTH & HEDGE) ]" if is_simple else "[ 🥇 GOLD & SILVER INVESTMENT SLEEVE ]"
        st.markdown(f'<p class="section-header">{m_hdr}</p>', unsafe_allow_html=True)
        if not is_simple:
            st.caption(metals.get("ratio_note", ""))
        else:
            ratio = metals.get("gold_silver_ratio")
            if ratio and ratio >= 80:
                st.caption("Silver looks relatively cheap compared to Gold right now, so we give Silver a slightly bigger share.")
            elif ratio and ratio <= 65:
                st.caption("Gold offers better value and stability right now, so we lean more toward Gold.")
            else:
                st.caption("Keeping a classic balanced split between Gold (stability) and Silver (growth potential).")

        m_assets = metals.get("assets", [])
        if m_assets:
            m_cols = st.columns(len(m_assets))
            for idx, (col, m) in enumerate(zip(m_cols, m_assets)):
                m_clr = "#ffd166" if m["metal"] == "GOLD" else "#c0d6e4"
                act_lbl = ("ADD GRADUALLY" if m["action"] == "ACCUMULATE" else "HOLD STEADY") if is_simple else m["action"]
                act_clr = "#00e87a" if m["action"] == "ACCUMULATE" else "#ffcc00"
                with col:
                    if is_simple:
                        body_html = (
                            f"<div style='font-size:12.5px;color:#ddeeff;margin-top:5px;'>"
                            f"Buy Code: <code>{m['ticker']}</code> · Price: <b>{csym}{m['price']:,.2f}</b><br>"
                            f"Suggested Share: <b>{m['portfolio_weight_pct']}%</b> (about <b>{csym}{m['target_amount']:,.0f}</b> · ~{m['qty']} shares)<br>"
                            f"Last 1 Year Return: <b>{m['ret_1y']:+.1f}%</b></div>"
                            f"<div style='font-size:12px;color:#a0aec0;margin-top:5px;'>{m['rationale']}</div>"
                        )
                    else:
                        body_html = (
                            f"<div style='font-size:12px;color:#ddeeff;margin-top:4px;'>"
                            f"Ticker: <code>{m['ticker']}</code> · Price: <b>{csym}{m['price']:,.2f}</b> · 1Y: <b>{m['ret_1y']:+.1f}%</b> · MaxDD: -{m['max_dd']:.1f}%</div>"
                            f"<div style='font-size:11px;color:#8a99ad;margin-top:4px;'>"
                            f"Target Weight: <b>{m['portfolio_weight_pct']}%</b> ({csym}{m['target_amount']:,.0f} ≈ {m['qty']} sh) · RSI {m['rsi']} · Sharpe {m['sharpe']:.2f}</div>"
                            f"<div style='font-size:11px;color:#a0aec0;margin-top:4px;'>{m['rationale']}</div>"
                        )
                    st.markdown(
                        f"<div class='glass-card' style='border-left:4px solid {m_clr};padding:12px 14px;'>"
                        f"<div style='display:flex;justify-content:space-between;'>"
                        f"<b>{m['metal'].title()} · {m['name']}</b>"
                        f"<span style='color:{act_clr};font-weight:700;'>{act_lbl}</span></div>"
                        f"{body_html}</div>",
                        unsafe_allow_html=True,
                    )
                    btn_lbl = f"Practice Buy (~{m['qty'] or 1} sh)" if is_simple else f"⚡ Paper Buy {m['qty'] or 1}x {m['ticker']}"
                    if st.button(btn_lbl, key=f"ap_metal_buy_{idx}_{m['ticker']}", use_container_width=True):
                        res = execute_order(
                            broker_name="Paper Simulator",
                            symbol=m["ticker"],
                            transaction_type="BUY",
                            quantity=max(1, int(m["qty"] or 1)),
                            price=float(m["price"]),
                            order_type="MKT",
                            paper_mode=True,
                        )
                        st.success(f"Saved as practice trade! Ref: `{res.get('order_id')}`")

        # ── SHORT-TERM / SWING ACTION CARDS ─────────────────────────────────
        st.markdown("---")
        sw_hdr = "[ ⚡ OPTIONAL SHORT-TERM IDEAS (1–4 WEEKS) ]" if is_simple else "[ ⚡ TODAY'S SWING ACTION CARDS (1–4 WEEKS) ]"
        st.markdown(f'<p class="section-header">{sw_hdr}</p>', unsafe_allow_html=True)
        swings = report.get("swings", [])
        if not swings:
            st.info(
                "No high-confidence short-term ideas today. Waiting patiently with Cash & Gold is a smart decision."
                if is_simple
                else "No swing setups passed both the market regime filter and net-of-tax expectancy gate today."
            )
        else:
            for i, s in enumerate(swings):
                if is_simple:
                    st.markdown(
                        f"<div class='glass-card' style='border-left:4px solid #00e87a;padding:12px 16px;margin-bottom:8px;'>"
                        f"<div style='display:flex;justify-content:space-between;align-items:center;'>"
                        f"<b style='font-size:1.0rem;'>BUY {s['name']} (<code>{s['ticker']}</code>)</b>"
                        f"<span style='color:#00e87a;font-weight:700;'>Confidence: {int(round(s['conviction']))}%</span></div>"
                        f"<div style='font-size:13px;color:#ddeeff;margin-top:6px;'>"
                        f"Buy Around: <b>{s['currency']}{s['entry_min']:,.2f} – {s['entry_max']:,.2f}</b> &nbsp;·&nbsp; "
                        f"Profit Goal: <span style='color:#00e87a;'><b>{s['currency']}{s['target_1']:,.2f}</b></span> &nbsp;·&nbsp; "
                        f"Safety Exit: <span style='color:#ff3355;'><b>{s['currency']}{s['stop_loss']:,.2f}</b></span></div>"
                        f"<div style='font-size:12px;color:#8a99ad;margin-top:4px;'>"
                        f"Suggested Qty: <b>{s['qty']} shares</b> · Worst-case loss if wrong: <b>{s['currency']}{s['risk_amount']:,.0f}</b></div>"
                        f"<div style='font-size:12px;color:#a0aec0;margin-top:4px;'>{s['rationale']}</div>"
                        f"</div>",
                        unsafe_allow_html=True,
                    )
                else:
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
                    if st.button(f"{'Practice Buy' if is_simple else '⚡ Paper Buy'} {s['qty']}x", key=f"ap_sw_paper_{i}_{s['ticker']}", use_container_width=True):
                        res = execute_order(
                            broker_name="Paper Simulator",
                            symbol=s["ticker"],
                            transaction_type="BUY",
                            quantity=int(s["qty"]),
                            price=float(s["price"]),
                            order_type="MKT",
                            paper_mode=True,
                        )
                        st.success(f"Saved as practice trade! Ref: `{res.get('order_id')}`")
                with bc2:
                    if st.button("🛒 Open Order Screen" if is_simple else "🛒 Send to Order Desk", key=f"ap_sw_desk_{i}_{s['ticker']}", use_container_width=True):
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
                    if st.button("⭐ Save to Watchlist", key=f"ap_sw_wl_{i}_{s['ticker']}", use_container_width=True):
                        added = add_to_watchlist(s["ticker"], s["name"])
                        st.success("Saved!" if added else "Already in watchlist.")

        # ── LONG-TERM CORE COMPOUNDERS (1–10Y) ──────────────────────────────
        st.markdown("---")
        c_hdr = "[ 🏛️ LONG-TERM WINNERS (HOLD 1–10 YEARS) ]" if is_simple else "[ 🏛️ LONG-TERM CORE COMPOUNDERS (1–10 YEARS) ]"
        st.markdown(f'<p class="section-header">{c_hdr}</p>', unsafe_allow_html=True)
        core = report.get("core", [])
        if core:
            if is_simple:
                cdf = pd.DataFrame([
                    {
                        "Company": c["name"],
                        "Code": c["ticker"],
                        "What To Do": "Add Gradually" if c["action"] == "ACCUMULATE" else ("Hold Steady" if c["action"] == "HOLD" else "Avoid Fresh Buy"),
                        f"Price ({csym})": c["price"],
                        "Suggested Share %": c["weight_pct"],
                        f"Amount ({csym})": f"{c['target_amount']:,.0f}",
                        "Est. Shares": c["qty"],
                        "1-Year Return %": f"{c['ret_1y']:+.1f}%",
                    }
                    for c in core
                ])
            else:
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

        # ── HISTORICAL PROOF: BALANCED PLAN + GOLD/SILVER VS 100% MARKET ───
        st.markdown("---")
        p_hdr = "[ 🛡️ HOW GOLD & SILVER PROTECTED PAST RETURNS ]" if is_simple else "[ 🛡️ MULTI-YEAR STRESS TEST: CORE + GOLD/SILVER VS BENCHMARK ]"
        st.markdown(f'<p class="section-header">{p_hdr}</p>', unsafe_allow_html=True)
        _render_stress_chart(report.get("stress_test") or {}, csym=csym)

        # Downloadable family brief (Printable PDF + Text)
        dl_text = report.get("simple_brief_markdown") if is_simple else report.get("brief_markdown")
        dl_c1, dl_c2 = st.columns(2)
        with dl_c1:
            try:
                pdf_bytes = build_simple_family_pdf(report)
                st.download_button(
                    "🖨️ Download Printable PDF Guide",
                    pdf_bytes,
                    f"xerces_family_guide_{mk.lower()}.pdf",
                    "application/pdf",
                    use_container_width=True,
                )
            except Exception as pdf_exc:
                st.caption(f"PDF export unavailable: {pdf_exc}")
        with dl_c2:
            if dl_text:
                st.download_button(
                    "📄 Download Text Guide" if is_simple else "📄 Download Action Plan (Markdown)",
                    dl_text.encode("utf-8"),
                    f"xerces_guide_{mk.lower()}.md",
                    "text/markdown",
                    use_container_width=True,
                )

    # ── SELF-GRADING TRACK RECORD ───────────────────────────────────────────
    st.markdown("---")
    l_hdr = "[ 📏 HOW OUR PAST CALLS ARE DOING ]" if is_simple else "[ 📏 SELF-GRADING SIGNAL LEDGER & TRUST METER ]"
    st.markdown(f'<p class="section-header">{l_hdr}</p>', unsafe_allow_html=True)
    scorecard = compute_trust_scorecard_db()
    ov = scorecard["overall"]
    t_clr = "#00e87a" if ov["status"] == "PROVEN" else "#ff3355" if ov["status"] == "PAUSED" else "#00c8ff"
    if is_simple:
        plain_status = (
            "Track Record Verified" if ov["status"] == "PROVEN"
            else "Temporarily Paused (Safety)" if ov["status"] == "PAUSED"
            else "Building Track Record"
        )
        s1, s2, s3 = st.columns(3)
        for col, lbl, val, clr in [
            (s1, "System Status", plain_status, t_clr),
            (s2, "Winning Calls", f"{ov['win_rate']}% ({ov['closed']} finished)", "#00e87a" if ov["win_rate"] >= 50 else "#ffcc00"),
            (s3, "Average Gain vs Market", f"{ov['avg_alpha_pct']:+.2f}%", "#00e87a" if ov["avg_alpha_pct"] >= 0 else "#ff3355"),
        ]:
            col.markdown(
                f"<div class='glass-card'><p class='glass-label'>{lbl}</p>"
                f"<div class='glass-value' style='color:{clr};font-size:1rem;'>{val}</div></div>",
                unsafe_allow_html=True,
            )
    else:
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
