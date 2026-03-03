"""
storage.py — SQLite persistence layer.
All writes go through a single threading.Lock to prevent concurrent write conflicts.
"""

import sqlite3
import threading
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

DB_PATH = "trades.db"
_db_lock = threading.Lock()


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _db_lock:
        conn = _get_conn()
        try:
            c = conn.cursor()
            c.executescript("""
                CREATE TABLE IF NOT EXISTS trades (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp       TEXT    NOT NULL,
                    coin            TEXT    NOT NULL,
                    ticker          TEXT    NOT NULL,
                    series_ticker   TEXT    NOT NULL,
                    strategy        TEXT    NOT NULL,
                    direction       TEXT    NOT NULL,
                    entry_price     REAL,
                    bet_size        REAL,
                    fee             REAL,
                    opening_ref     REAL,
                    final_spot      REAL,
                    outcome         TEXT,
                    pnl             REAL,
                    balance_after   REAL,
                    confidence      INTEGER,
                    net_edge        REAL
                );

                CREATE TABLE IF NOT EXISTS price_snapshots (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp   TEXT    NOT NULL,
                    coin        TEXT    NOT NULL,
                    price       REAL    NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pnl_history (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp   TEXT    NOT NULL,
                    balance     REAL    NOT NULL
                );
            """)
            conn.commit()
            logger.info("Database initialised at %s", DB_PATH)
        finally:
            conn.close()


def insert_trade(trade: dict) -> None:
    sql = """
        INSERT INTO trades (
            timestamp, coin, ticker, series_ticker, strategy, direction,
            entry_price, bet_size, fee, opening_ref, final_spot, outcome,
            pnl, balance_after, confidence, net_edge
        ) VALUES (
            :timestamp, :coin, :ticker, :series_ticker, :strategy, :direction,
            :entry_price, :bet_size, :fee, :opening_ref, :final_spot, :outcome,
            :pnl, :balance_after, :confidence, :net_edge
        )
    """
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute(sql, trade)
            conn.commit()
        finally:
            conn.close()


def insert_price_snapshot(coin: str, price: float) -> None:
    ts = datetime.utcnow().isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute(
                "INSERT INTO price_snapshots (timestamp, coin, price) VALUES (?, ?, ?)",
                (ts, coin, price),
            )
            conn.commit()
        finally:
            conn.close()


def insert_pnl_history(balance: float) -> None:
    ts = datetime.utcnow().isoformat()
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute(
                "INSERT INTO pnl_history (timestamp, balance) VALUES (?, ?)",
                (ts, balance),
            )
            conn.commit()
        finally:
            conn.close()


def fetch_recent_trades(limit: int = 30) -> list[dict]:
    with _db_lock:
        conn = _get_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def fetch_pnl_history(limit: int = 500) -> list[dict]:
    with _db_lock:
        conn = _get_conn()
        try:
            rows = conn.execute(
                "SELECT timestamp, balance FROM pnl_history ORDER BY id ASC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def get_snapshot_price(coin: str, target_ts: str) -> float | None:
    """Return the price snapshot closest in time to target_ts (ISO8601 string)."""
    with _db_lock:
        conn = _get_conn()
        try:
            row = conn.execute(
                """
                SELECT price FROM price_snapshots
                WHERE coin = ?
                ORDER BY ABS(strftime('%s', timestamp) - strftime('%s', ?))
                LIMIT 1
                """,
                (coin, target_ts),
            ).fetchone()
            return row["price"] if row else None
        finally:
            conn.close()


def fetch_trade_stats() -> dict:
    """Return total trades, win rate, net P&L."""
    with _db_lock:
        conn = _get_conn()
        try:
            row = conn.execute(
                """
                SELECT
                    COUNT(*)                        AS total,
                    SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                    SUM(pnl)                        AS net_pnl
                FROM trades
                WHERE outcome IS NOT NULL
                """
            ).fetchone()
            total = row["total"] or 0
            wins = row["wins"] or 0
            net_pnl = row["net_pnl"] or 0.0
            win_rate = (wins / total * 100) if total > 0 else 0.0
            return {"total": total, "win_rate": win_rate, "net_pnl": net_pnl}
        finally:
            conn.close()
