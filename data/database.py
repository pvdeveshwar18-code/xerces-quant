"""
SQLite Local Database Storage Engine for Xerces.
Persists broker credentials, notification webhooks, watchlists, alerts,
trade journal records, and migration metadata permanently.
"""

import sqlite3
import os
import json
import datetime
from pathlib import Path
from typing import Optional
import pandas as pd

JOURNAL_COLS = [
    "Date", "Ticker", "Side", "Qty", "Entry", "Exit",
    "P&L (₹)", "P&L %", "Strategy", "Notes"
]

def _resolve_data_dir() -> Path:
    """Pick a writable data directory without tying the app to one machine."""
    env_dir = os.environ.get("XERCES_DATA_DIR")
    candidates = [
        Path(env_dir) if env_dir else None,
        Path(__file__).resolve().parent,
        Path.cwd() / "data",
    ]
    for candidate in candidates:
        if candidate is None:
            continue
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate
        except Exception:
            continue

    import tempfile
    fallback = Path(tempfile.gettempdir()) / "xerces_data"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback

DB_PATH = _resolve_data_dir() / "xerces.db"

def _connect(db_path: Optional[Path | str] = None, ensure_schema: bool = True) -> sqlite3.Connection:
    target = Path(db_path) if db_path is not None else DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    need_init = ensure_schema and not target.exists()
    conn = sqlite3.connect(target)
    if need_init:
        conn.close()
        init_db(db_path=target)
        return sqlite3.connect(target)
    return conn

def init_db(db_path: Optional[Path | str] = None):
    """Initialize SQLite database schema (idempotent & non-destructive)."""
    conn = _connect(db_path, ensure_schema=False)
    try:
        cursor = conn.cursor()

        # 1. Credentials Table
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS broker_credentials (
            broker_name TEXT PRIMARY KEY,
            credentials_json TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        # 2. Watchlist Table
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS watchlist (
            ticker TEXT PRIMARY KEY,
            name TEXT,
            market TEXT,
            target_entry REAL,
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        # 3. Trade Journal Table
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS trade_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT,
            ticker TEXT,
            action TEXT,
            quantity INTEGER,
            entry_price REAL,
            exit_price REAL,
            pnl REAL,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        # Non-destructive schema evolution for full UI journal fidelity
        cursor.execute("PRAGMA table_info(trade_journal)")
        existing_cols = {row[1] for row in cursor.fetchall()}
        if "pnl_pct" not in existing_cols:
            cursor.execute("ALTER TABLE trade_journal ADD COLUMN pnl_pct REAL DEFAULT 0.0")
        if "strategy" not in existing_cols:
            cursor.execute("ALTER TABLE trade_journal ADD COLUMN strategy TEXT DEFAULT ''")

        # 4. Alerts Table
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS alerts (
            id TEXT PRIMARY KEY,
            ticker TEXT,
            name TEXT,
            kind TEXT,
            op TEXT,
            value REAL,
            created TEXT,
            triggered INTEGER DEFAULT 0,
            triggered_at TEXT,
            last_val REAL
        )
        """)

        # 5. App Metadata / Migration flags
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        # 6. Autonomous Signal Ledger (self-grading forward track record)
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS signal_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            signal_key TEXT UNIQUE,
            created_date TEXT NOT NULL,
            ticker TEXT NOT NULL,
            name TEXT,
            sleeve TEXT NOT NULL,
            strategy TEXT NOT NULL,
            action TEXT NOT NULL,
            entry_price REAL NOT NULL,
            stop_loss REAL DEFAULT 0.0,
            target_1 REAL DEFAULT 0.0,
            target_2 REAL DEFAULT 0.0,
            qty INTEGER DEFAULT 1,
            risk_amount REAL DEFAULT 0.0,
            conviction REAL DEFAULT 0.0,
            regime TEXT DEFAULT 'UNKNOWN',
            status TEXT DEFAULT 'OPEN',
            exit_price REAL,
            exit_date TEXT,
            pnl_pct REAL DEFAULT 0.0,
            benchmark_entry REAL,
            benchmark_exit REAL,
            alpha_pct REAL DEFAULT 0.0,
            rationale TEXT DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """)

        conn.commit()
    finally:
        conn.close()

# Initialize DB schema on import
init_db()

# ── Migration Meta Helpers ──────────────────────────────────────────────────
def _get_meta(key: str, db_path: Optional[Path | str] = None) -> Optional[str]:
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("SELECT value FROM app_meta WHERE key = ?", (key,))
        row = cur.fetchone()
        return row[0] if row else None
    finally:
        conn.close()

def _set_meta(key: str, value: str, db_path: Optional[Path | str] = None):
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT OR REPLACE INTO app_meta (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP)",
            (key, str(value)),
        )
        conn.commit()
    finally:
        conn.close()

# ── Credentials & Notifications (Fernet-encrypted at rest when available) ───
def save_broker_credentials(broker_name: str, creds_dict: dict | str, db_path: Optional[Path | str] = None):
    """Save or update broker credentials in SQLite (encrypted at rest)."""
    from utils.security import encrypt_secret
    target = Path(db_path) if db_path is not None else DB_PATH
    conn = _connect(db_path)
    try:
        cursor = conn.cursor()
        if isinstance(creds_dict, dict):
            payload = json.dumps(creds_dict)
        elif isinstance(creds_dict, str):
            payload = creds_dict
        else:
            payload = "{}"
        encrypted_payload = encrypt_secret(payload, key_dir=target.parent)
        cursor.execute(
            "INSERT OR REPLACE INTO broker_credentials (broker_name, credentials_json) VALUES (?, ?)",
            (broker_name, encrypted_payload)
        )
        conn.commit()
    finally:
        conn.close()

def load_broker_credentials(broker_name: str, db_path: Optional[Path | str] = None) -> dict:
    """Load broker credentials from SQLite as a dictionary (decrypts transparently)."""
    from utils.security import decrypt_secret
    target = Path(db_path) if db_path is not None else DB_PATH
    conn = _connect(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT credentials_json FROM broker_credentials WHERE broker_name = ?", (broker_name,))
        row = cursor.fetchone()
    finally:
        conn.close()
    if row and row[0]:
        try:
            val = row[0]
            if isinstance(val, dict):
                return val
            plain = decrypt_secret(str(val), key_dir=target.parent)
            if not plain:
                return {}
            parsed = json.loads(plain)
            if isinstance(parsed, str):
                parsed = json.loads(parsed)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}

def save_notification_config(config_dict: dict, db_path: Optional[Path | str] = None):
    """Save Telegram/Discord webhook notification settings in SQLite."""
    save_broker_credentials("notification_webhooks", config_dict, db_path=db_path)

def load_notification_config(db_path: Optional[Path | str] = None) -> dict:
    """Load saved notification configuration from SQLite."""
    return load_broker_credentials("notification_webhooks", db_path=db_path)

# ── Auto-Trading Daemon State Persistence ───────────────────────────────────
def save_daemon_state(
    config_dict: Optional[dict] = None,
    events_list: Optional[list] = None,
    db_path: Optional[Path | str] = None,
):
    """Persist auto-trading daemon config and recent event log in SQLite app_meta."""
    if config_dict is not None:
        _set_meta("daemon_config", json.dumps(config_dict), db_path=db_path)
    if events_list is not None:
        _set_meta("daemon_events", json.dumps(events_list[-100:]), db_path=db_path)

def load_daemon_state(db_path: Optional[Path | str] = None) -> dict:
    """Load persisted auto-trading daemon config and recent events from SQLite."""
    cfg_raw = _get_meta("daemon_config", db_path=db_path)
    ev_raw = _get_meta("daemon_events", db_path=db_path)
    cfg = {}
    events = []
    if cfg_raw:
        try:
            parsed = json.loads(cfg_raw)
            if isinstance(parsed, dict):
                cfg = parsed
        except Exception:
            cfg = {}
    if ev_raw:
        try:
            parsed = json.loads(ev_raw)
            if isinstance(parsed, list):
                events = parsed
        except Exception:
            events = []
    return {"config": cfg, "events": events}

# ── Watchlist CRUD ──────────────────────────────────────────────────────────
def load_watchlist_db(db_path: Optional[Path | str] = None) -> list[dict]:
    """Load all watchlist rows as list of dicts matching legacy JSON format."""
    conn = _connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT ticker, name, market, target_entry, added_at FROM watchlist ORDER BY added_at ASC")
        rows = cur.fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        item = {
            "ticker": r["ticker"],
            "name": r["name"] or r["ticker"],
            "added": r["added_at"] or "",
        }
        if r["market"]:
            item["market"] = r["market"]
        if r["target_entry"] is not None:
            item["target_entry"] = r["target_entry"]
        out.append(item)
    return out

def save_watchlist_db(items: list[dict], db_path: Optional[Path | str] = None):
    """Atomically replace watchlist rows in SQLite."""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM watchlist")
        for w in (items or []):
            ticker = str(w.get("ticker", "")).strip()
            if not ticker:
                continue
            cur.execute(
                "INSERT OR REPLACE INTO watchlist (ticker, name, market, target_entry, added_at) VALUES (?, ?, ?, ?, ?)",
                (
                    ticker,
                    str(w.get("name", ticker)),
                    w.get("market"),
                    w.get("target_entry"),
                    w.get("added") or w.get("added_at") or datetime.datetime.now().isoformat(),
                ),
            )
        conn.commit()
    finally:
        conn.close()

def add_watchlist_db(ticker: str, name: str, db_path: Optional[Path | str] = None) -> bool:
    """Insert ticker into watchlist if absent; return True if added."""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM watchlist WHERE ticker = ?", (ticker,))
        if cur.fetchone():
            return False
        cur.execute(
            "INSERT INTO watchlist (ticker, name, added_at) VALUES (?, ?, ?)",
            (ticker, name, datetime.datetime.now().isoformat()),
        )
        conn.commit()
        return True
    finally:
        conn.close()

def remove_watchlist_db(ticker: str, db_path: Optional[Path | str] = None):
    """Remove ticker from watchlist."""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM watchlist WHERE ticker = ?", (ticker,))
        conn.commit()
    finally:
        conn.close()

# ── Alerts CRUD ─────────────────────────────────────────────────────────────
def load_alerts_db(db_path: Optional[Path | str] = None) -> list[dict]:
    """Load all alerts from SQLite as list of dicts matching legacy JSON format."""
    conn = _connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("SELECT id, ticker, name, kind, op, value, created, triggered, triggered_at, last_val FROM alerts ORDER BY rowid ASC")
        rows = cur.fetchall()
    finally:
        conn.close()
    return [
        {
            "id": r["id"],
            "ticker": r["ticker"],
            "name": r["name"],
            "kind": r["kind"],
            "op": r["op"],
            "value": float(r["value"]) if r["value"] is not None else 0.0,
            "created": r["created"],
            "triggered": bool(r["triggered"]),
            "triggered_at": r["triggered_at"],
            "last_val": float(r["last_val"]) if r["last_val"] is not None else None,
        }
        for r in rows
    ]

def save_alerts_db(items: list[dict], db_path: Optional[Path | str] = None):
    """Atomically replace alerts rows in SQLite."""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM alerts")
        for a in (items or []):
            aid = str(a.get("id", "")).strip()
            if not aid:
                continue
            cur.execute(
                """INSERT OR REPLACE INTO alerts
                   (id, ticker, name, kind, op, value, created, triggered, triggered_at, last_val)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    aid,
                    a.get("ticker", ""),
                    a.get("name", ""),
                    a.get("kind", "price"),
                    a.get("op", ">"),
                    float(a.get("value", 0.0) or 0.0),
                    a.get("created") or datetime.datetime.now().isoformat(),
                    1 if a.get("triggered") else 0,
                    a.get("triggered_at"),
                    float(a["last_val"]) if a.get("last_val") is not None else None,
                ),
            )
        conn.commit()
    finally:
        conn.close()

def add_alert_db(ticker: str, name: str, kind: str, op: str, value: float, db_path: Optional[Path | str] = None) -> dict:
    """Create and persist a new price/RSI alert in SQLite."""
    alert = {
        "id": f"{ticker}_{kind}_{op}_{value}_{int(datetime.datetime.now().timestamp() * 1000)}",
        "ticker": ticker,
        "name": name,
        "kind": kind,
        "op": op,
        "value": float(value),
        "created": datetime.datetime.now().isoformat(),
        "triggered": False,
        "triggered_at": None,
        "last_val": None,
    }
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            """INSERT OR REPLACE INTO alerts
               (id, ticker, name, kind, op, value, created, triggered, triggered_at, last_val)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                alert["id"], alert["ticker"], alert["name"], alert["kind"],
                alert["op"], alert["value"], alert["created"], 0, None, None,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return alert

def delete_alert_db(alert_id: str, db_path: Optional[Path | str] = None):
    """Delete an alert by ID from SQLite."""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM alerts WHERE id = ?", (alert_id,))
        conn.commit()
    finally:
        conn.close()

# ── Trade Journal CRUD ──────────────────────────────────────────────────────
def save_journal_entry(date: str, ticker: str, action: str, quantity: int, entry_price: float, exit_price: float = 0.0, notes: str = "", pnl_pct: float = 0.0, strategy: str = "", db_path: Optional[Path | str] = None):
    """Save single trade journal entry."""
    pnl = (exit_price - entry_price) * quantity if exit_price > 0 and str(action).upper() in ("BUY", "LONG") else (entry_price - exit_price) * quantity if exit_price > 0 else 0.0
    conn = _connect(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(
            """INSERT INTO trade_journal
               (date, ticker, action, quantity, entry_price, exit_price, pnl, pnl_pct, strategy, notes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (date, ticker, action, quantity, entry_price, exit_price, pnl, pnl_pct, strategy, notes)
        )
        conn.commit()
    finally:
        conn.close()

def get_journal_entries(db_path: Optional[Path | str] = None) -> list:
    """Get all trade journal entries as list of dicts."""
    conn = _connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM trade_journal ORDER BY id DESC")
        rows = cursor.fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]

def load_journal_df_db(db_path: Optional[Path | str] = None) -> pd.DataFrame:
    """Load trade journal from SQLite as a DataFrame with UI JOURNAL_COLS schema."""
    conn = _connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            """SELECT date, ticker, action, quantity, entry_price, exit_price, pnl, pnl_pct, strategy, notes
               FROM trade_journal ORDER BY id ASC"""
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    if not rows:
        return pd.DataFrame(columns=JOURNAL_COLS)
    records = []
    for r in rows:
        records.append({
            "Date": str(r["date"] or ""),
            "Ticker": str(r["ticker"] or ""),
            "Side": str(r["action"] or "LONG"),
            "Qty": int(r["quantity"] or 0),
            "Entry": float(r["entry_price"] or 0.0),
            "Exit": float(r["exit_price"] or 0.0),
            "P&L (₹)": float(r["pnl"] or 0.0),
            "P&L %": float(r["pnl_pct"] or 0.0),
            "Strategy": str(r["strategy"] or ""),
            "Notes": str(r["notes"] or ""),
        })
    return pd.DataFrame(records, columns=JOURNAL_COLS)

def save_journal_df_db(df: pd.DataFrame, db_path: Optional[Path | str] = None):
    """Atomically replace SQLite trade_journal rows from a UI DataFrame."""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM trade_journal")
        if df is not None and not df.empty:
            for _, row in df.iterrows():
                try:
                    qty = int(float(row.get("Qty", 0) or 0))
                except (ValueError, TypeError):
                    qty = 0
                try:
                    ent = float(row.get("Entry", 0.0) or 0.0)
                except (ValueError, TypeError):
                    ent = 0.0
                try:
                    ex = float(row.get("Exit", 0.0) or 0.0)
                except (ValueError, TypeError):
                    ex = 0.0
                try:
                    pnl = float(row.get("P&L (₹)", 0.0) or 0.0)
                except (ValueError, TypeError):
                    pnl = 0.0
                try:
                    pnl_pct = float(row.get("P&L %", 0.0) or 0.0)
                except (ValueError, TypeError):
                    pnl_pct = 0.0
                cur.execute(
                    """INSERT INTO trade_journal
                       (date, ticker, action, quantity, entry_price, exit_price, pnl, pnl_pct, strategy, notes)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(row.get("Date", "") or ""),
                        str(row.get("Ticker", "") or ""),
                        str(row.get("Side", "LONG") or "LONG"),
                        qty, ent, ex, pnl, pnl_pct,
                        str(row.get("Strategy", "") or ""),
                        str(row.get("Notes", "") or ""),
                    ),
                )
        conn.commit()
    finally:
        conn.close()

# ── One-Time Non-Destructive Legacy Migration ───────────────────────────────
def migrate_legacy_files(data_dir: Optional[Path | str] = None, db_path: Optional[Path | str] = None) -> dict:
    """
    One-time non-destructive import of legacy watchlist.json, alerts.json,
    and journal.csv into SQLite. Legacy files are preserved on disk.
    """
    base = Path(data_dir) if data_dir is not None else _resolve_data_dir()
    init_db(db_path=db_path)
    migrated = {"watchlist": 0, "alerts": 0, "journal": 0}

    # Watchlist
    if _get_meta("migrated_watchlist", db_path=db_path) != "1":
        wl_file = base / "watchlist.json"
        if wl_file.exists() and not load_watchlist_db(db_path=db_path):
            try:
                items = json.loads(wl_file.read_text(encoding="utf-8"))
                if isinstance(items, list) and items:
                    save_watchlist_db(items, db_path=db_path)
                    migrated["watchlist"] = len(items)
            except Exception:
                pass
        _set_meta("migrated_watchlist", "1", db_path=db_path)

    # Alerts
    if _get_meta("migrated_alerts", db_path=db_path) != "1":
        al_file = base / "alerts.json"
        if al_file.exists() and not load_alerts_db(db_path=db_path):
            try:
                items = json.loads(al_file.read_text(encoding="utf-8"))
                if isinstance(items, list) and items:
                    save_alerts_db(items, db_path=db_path)
                    migrated["alerts"] = len(items)
            except Exception:
                pass
        _set_meta("migrated_alerts", "1", db_path=db_path)

    # Journal
    if _get_meta("migrated_journal", db_path=db_path) != "1":
        j_file = base / "journal.csv"
        if j_file.exists() and load_journal_df_db(db_path=db_path).empty:
            try:
                df = pd.read_csv(j_file, encoding="utf-8")
                if not df.empty:
                    for c in JOURNAL_COLS:
                        if c not in df.columns:
                            df[c] = ""
                    save_journal_df_db(df[JOURNAL_COLS], db_path=db_path)
                    migrated["journal"] = len(df)
            except Exception:
                pass
        _set_meta("migrated_journal", "1", db_path=db_path)

    return migrated

# ── Autonomous Signal Ledger & Trust Scorecard ──────────────────────────────
def log_signal_db(signal_dict: dict, db_path: Optional[Path | str] = None) -> bool:
    """
    Insert a recommendation into signal_ledger idempotently (keyed by signal_key).
    Returns True if a new row was inserted, False if it already existed.
    """
    created_date = str(signal_dict.get("created_date") or datetime.date.today().isoformat())
    ticker = str(signal_dict.get("ticker", "")).strip().upper()
    sleeve = str(signal_dict.get("sleeve", "SWING")).strip().upper()
    strategy = str(signal_dict.get("strategy", "Composite")).strip()
    if not ticker:
        return False
    signal_key = str(signal_dict.get("signal_key") or f"{created_date}:{ticker}:{sleeve}:{strategy}")
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            """INSERT OR IGNORE INTO signal_ledger (
                signal_key, created_date, ticker, name, sleeve, strategy, action,
                entry_price, stop_loss, target_1, target_2, qty, risk_amount,
                conviction, regime, status, exit_price, exit_date, pnl_pct,
                benchmark_entry, benchmark_exit, alpha_pct, rationale
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                signal_key,
                created_date,
                ticker,
                str(signal_dict.get("name", ticker)),
                sleeve,
                strategy,
                str(signal_dict.get("action", "BUY")).upper(),
                float(signal_dict.get("entry_price", 0.0) or 0.0),
                float(signal_dict.get("stop_loss", 0.0) or 0.0),
                float(signal_dict.get("target_1", 0.0) or 0.0),
                float(signal_dict.get("target_2", 0.0) or 0.0),
                int(signal_dict.get("qty", 1) or 1),
                float(signal_dict.get("risk_amount", 0.0) or 0.0),
                float(signal_dict.get("conviction", 0.0) or 0.0),
                str(signal_dict.get("regime", "UNKNOWN")),
                str(signal_dict.get("status", "OPEN")).upper(),
                signal_dict.get("exit_price"),
                signal_dict.get("exit_date"),
                float(signal_dict.get("pnl_pct", 0.0) or 0.0),
                signal_dict.get("benchmark_entry"),
                signal_dict.get("benchmark_exit"),
                float(signal_dict.get("alpha_pct", 0.0) or 0.0),
                str(signal_dict.get("rationale", "") or ""),
            ),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()

def load_signals_db(
    status: Optional[str] = None,
    sleeve: Optional[str] = None,
    limit: int = 500,
    db_path: Optional[Path | str] = None,
) -> list[dict]:
    """Load signal ledger rows ordered newest first."""
    clauses = []
    params = []
    if status:
        clauses.append("status = ?")
        params.append(str(status).upper())
    if sleeve:
        clauses.append("sleeve = ?")
        params.append(str(sleeve).upper())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))
    conn = _connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(f"SELECT * FROM signal_ledger {where} ORDER BY created_date DESC, id DESC LIMIT ?", params)
        rows = cur.fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]

def update_signal_outcome_db(
    signal_id: int,
    status: str,
    exit_price: Optional[float],
    exit_date: Optional[str],
    pnl_pct: float,
    benchmark_exit: Optional[float] = None,
    alpha_pct: float = 0.0,
    db_path: Optional[Path | str] = None,
):
    """Update outcome and mark-to-market metrics for a single ledger row."""
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute(
            """UPDATE signal_ledger
               SET status = ?, exit_price = ?, exit_date = ?, pnl_pct = ?,
                   benchmark_exit = ?, alpha_pct = ?, updated_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            (
                str(status).upper(),
                float(exit_price) if exit_price is not None else None,
                exit_date,
                round(float(pnl_pct), 3),
                float(benchmark_exit) if benchmark_exit is not None else None,
                round(float(alpha_pct), 3),
                int(signal_id),
            ),
        )
        conn.commit()
    finally:
        conn.close()

def compute_trust_scorecard_db(
    db_path: Optional[Path | str] = None,
    min_closed_for_pause: int = 10,
) -> dict:
    """
    Compute live forward-tracked Trust Scorecard across the signal ledger.
    Strategies with >= min_closed_for_pause closed signals and negative expectancy
    are automatically flagged in ``paused_strategies``.
    """
    rows = load_signals_db(limit=2000, db_path=db_path)
    closed_statuses = {"TARGET_HIT", "STOP_HIT", "EXPIRED", "CLOSED"}

    def _summarize(subset: list[dict]) -> dict:
        closed = [r for r in subset if str(r.get("status", "")).upper() in closed_statuses]
        open_cnt = sum(1 for r in subset if str(r.get("status", "")).upper() == "OPEN")
        if not closed:
            return {
                "total": len(subset),
                "open": open_cnt,
                "closed": 0,
                "win_rate": 0.0,
                "profit_factor": 0.0,
                "expectancy_pct": 0.0,
                "avg_alpha_pct": 0.0,
                "status": "COLLECTING_DATA",
            }
        pnls = [float(r.get("pnl_pct", 0.0) or 0.0) for r in closed]
        alphas = [float(r.get("alpha_pct", 0.0) or 0.0) for r in closed]
        wins = [p for p in pnls if p > 0]
        losses = [abs(p) for p in pnls if p < 0]
        win_rate = (len(wins) / len(pnls)) * 100.0
        pf = (sum(wins) / sum(losses)) if losses and sum(losses) > 0 else (99.0 if wins else 0.0)
        expectancy = sum(pnls) / len(pnls)
        avg_alpha = sum(alphas) / len(alphas)
        if len(closed) >= min_closed_for_pause and expectancy < 0:
            trust_status = "PAUSED"
        elif len(closed) >= min_closed_for_pause and expectancy > 0:
            trust_status = "PROVEN"
        else:
            trust_status = "PROVING"
        return {
            "total": len(subset),
            "open": open_cnt,
            "closed": len(closed),
            "win_rate": round(win_rate, 1),
            "profit_factor": round(pf, 2),
            "expectancy_pct": round(expectancy, 2),
            "avg_alpha_pct": round(avg_alpha, 2),
            "status": trust_status,
        }

    by_strategy: dict[str, list[dict]] = {}
    by_sleeve: dict[str, list[dict]] = {}
    for r in rows:
        by_strategy.setdefault(str(r.get("strategy", "Composite")), []).append(r)
        by_sleeve.setdefault(str(r.get("sleeve", "SWING")), []).append(r)

    strat_stats = {k: _summarize(v) for k, v in sorted(by_strategy.items())}
    sleeve_stats = {k: _summarize(v) for k, v in sorted(by_sleeve.items())}
    paused = [k for k, s in strat_stats.items() if s["status"] == "PAUSED"]

    return {
        "overall": _summarize(rows),
        "by_strategy": strat_stats,
        "by_sleeve": sleeve_stats,
        "paused_strategies": paused,
    }
