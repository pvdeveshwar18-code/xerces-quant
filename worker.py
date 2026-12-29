"""
Standalone Headless Autopilot Worker for XERCES.

Runs completely independently of Streamlit so XERCES can scan markets,
grade open signals in SQLite, and send Telegram/Discord Action Plans on a schedule
(Windows Task Scheduler, cron, VPS, or GitHub Actions).

Examples:
    python worker.py --mode morning --market IN --capital 200000 --notify
    python worker.py --mode eod --market IN --notify
    python worker.py --mode full --market US --capital 10000 --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.autopilot import grade_open_signals, run_autopilot_cycle
from notifications.alert_dispatcher import AlertDispatcher


def _build_eod_message(grade_res: dict, market: str) -> str:
    sc = grade_res.get("scorecard", {})
    ov = sc.get("overall", {})
    paused = sc.get("paused_strategies", [])
    lines = [
        f"📊 *XERCES EOD SCORECARD — {market}*",
        f"• Graded: {grade_res.get('graded', 0)} open · Closed today: {grade_res.get('closed', 0)}",
        f"• Forward Record: {ov.get('open', 0)} open · {ov.get('closed', 0)} closed",
        f"• Win Rate: {ov.get('win_rate', 0.0)}% | PF: {ov.get('profit_factor', 0.0)} | Expectancy: {ov.get('expectancy_pct', 0.0):+.2f}%",
        f"• Avg Alpha vs Benchmark: {ov.get('avg_alpha_pct', 0.0):+.2f}% | Status: `{ov.get('status', 'COLLECTING_DATA')}`",
    ]
    if paused:
        lines.append(f"⚠️ Auto-paused strategies: {', '.join(paused)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="XERCES Autonomous Wealth Engine Worker")
    parser.add_argument("--mode", choices=["morning", "eod", "full"], default="full")
    parser.add_argument("--market", choices=["IN", "US"], default="IN")
    parser.add_argument("--capital", type=float, default=100000.0)
    parser.add_argument("--risk-pct", type=float, default=1.0)
    parser.add_argument("--style", choices=["simple", "pro"], default="simple", help="Message style (simple for family/plain English)")
    parser.add_argument("--notify", action="store_true", help="Send Telegram/Discord digest")
    parser.add_argument("--dry-run", action="store_true", help="Do not write to SQLite or notify")
    parser.add_argument("--json", action="store_true", help="Print JSON summary instead of brief text")
    args = parser.parse_args(argv)

    notify_flag = bool(args.notify and not args.dry_run)
    log_flag = bool(not args.dry_run)

    if args.mode == "eod":
        res = grade_open_signals()
        msg = _build_eod_message(res, market=args.market)
        if notify_flag:
            res["notify_result"] = AlertDispatcher().dispatch_opportunity_brief(
                msg, title=f"📊 XERCES EOD Scorecard ({args.market})"
            )
        print(json.dumps(res, indent=2, default=str) if args.json else msg)
        return 0

    report = run_autopilot_cycle(
        market=args.market,
        capital=args.capital,
        risk_pct=args.risk_pct,
        log_signals=log_flag,
        notify=False,
    )
    brief_text = report.get("simple_brief_markdown") if args.style == "simple" else report.get("brief_markdown")
    if notify_flag and brief_text:
        report["notify_result"] = AlertDispatcher().dispatch_opportunity_brief(
            brief_text,
            title=f"XERCES Daily Guide ({args.market})" if args.style == "simple" else f"🎯 XERCES Action Plan ({args.market})",
        )
    if args.json:
        summary = {
            "generated_at": report["generated_at"],
            "market": report["market"],
            "style": args.style,
            "regime": report["regime"]["regime"],
            "metals": [m["ticker"] for m in report["metals"]["assets"]],
            "swings": [s["ticker"] for s in report["swings"]],
            "core_top": [c["ticker"] for c in report["core"][:5]],
            "watch_actions": len(report.get("watch_actions", [])),
            "logged_new": report["logged_new"],
            "graded": report["graded"],
            "closed": report["closed"],
            "scorecard": report["scorecard"]["overall"],
        }
        print(json.dumps(summary, indent=2))
    else:
        print(brief_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
