"""
Unified Storage Facade for Xerces.

Watchlist, Alerts, and Trade Journal persistence are consolidated onto SQLite
via ``data.database``. One-time non-destructive migration imports any pre-existing
``watchlist.json``, ``alerts.json``, or ``journal.csv`` records on first access.
"""

import os
import datetime
from pathlib import Path
import pandas as pd

from data.database import (
    JOURNAL_COLS,
    _resolve_data_dir,
    load_watchlist_db,
    save_watchlist_db,
    add_watchlist_db,
    remove_watchlist_db,
    load_alerts_db,
    save_alerts_db,
    add_alert_db,
    delete_alert_db,
    load_journal_df_db,
    save_journal_df_db,
    migrate_legacy_files,
)

DATA_DIR = _resolve_data_dir()
WATCHLIST_FILE = DATA_DIR / "watchlist.json"
JOURNAL_FILE   = DATA_DIR / "journal.csv"
ALERTS_FILE    = DATA_DIR / "alerts.json"
CHAT_HISTORY_FILE = DATA_DIR / "chat_history.json"

# Ensure any legacy JSON/CSV data is migrated once non-destructively
try:
    migrate_legacy_files(data_dir=DATA_DIR)
except Exception:
    pass


# 1. WATCHLIST — SQLite backed
def load_watchlist() -> list:
    return load_watchlist_db()

def save_watchlist(items: list):
    save_watchlist_db(items)

def add_to_watchlist(ticker: str, name: str) -> bool:
    return add_watchlist_db(ticker, name)

def remove_from_watchlist(ticker: str):
    remove_watchlist_db(ticker)


# 2. ALERTS — SQLite backed
def load_alerts() -> list:
    return load_alerts_db()

def save_alerts(items: list):
    save_alerts_db(items)

def add_alert(ticker: str, name: str, kind: str, op: str, value: float):
    add_alert_db(ticker, name, kind, op, value)

def delete_alert(alert_id: str):
    delete_alert_db(alert_id)

def evaluate_alerts(price_lookup) -> list:
    alerts = load_alerts()
    newly_triggered = []
    changed = False
    for a in alerts:
        if a.get("triggered"):
            continue
        data = price_lookup(a["ticker"])
        if not data:
            continue
        current = data.get("price") if a["kind"] == "price" else data.get("rsi")
        if current is None:
            continue
        a["last_val"] = float(current)
        changed = True
        trig = (a["op"] == ">" and current > a["value"]) or \
               (a["op"] == "<" and current < a["value"])
        if trig:
            a["triggered"] = True
            a["triggered_at"] = datetime.datetime.now().isoformat()
            newly_triggered.append(a)
    if changed:
        save_alerts(alerts)
    return newly_triggered


# 3. TRADE JOURNAL — SQLite backed
def load_journal() -> pd.DataFrame:
    return load_journal_df_db()

def save_journal(df: pd.DataFrame):
    save_journal_df_db(df)
