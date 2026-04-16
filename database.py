"""
database.py — SQLite persistence for FundingFarmer
===================================================
Tables:
  funding_polls    — raw funding rate snapshots from each hourly API call
  positions        — simulated paper trading positions (open / closed)
  funding_events   — per-interval funding payments credited to each position
  bot_state        — key/value store for tracking digest timestamps, etc.
"""

import sqlite3
import logging
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

DB_PATH = "hl_paper.db"


# ── Connection helper ──────────────────────────────────────────────────────────

def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # Enable WAL mode for better concurrent read performance
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


# ── Schema setup ──────────────────────────────────────────────────────────────

def init_db() -> None:
    """Create all tables and indexes on first run. Safe to call on every start."""
    conn = get_connection()
    try:
        conn.executescript("""
            -- Raw funding rate snapshots from each hourly poll
            CREATE TABLE IF NOT EXISTS funding_polls (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                coin            TEXT    NOT NULL,
                funding_rate    REAL    NOT NULL,   -- hourly rate as decimal (0.0001 = 0.01%)
                mark_price      REAL,               -- mark price at poll time
                open_interest   REAL,               -- OI in coin units
                day_volume      REAL,               -- 24h notional volume USD
                polled_at       TEXT    NOT NULL    -- UTC ISO timestamp
            );

            -- Simulated paper trading positions
            CREATE TABLE IF NOT EXISTS positions (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                coin                    TEXT    NOT NULL,
                direction               TEXT    NOT NULL DEFAULT 'short',
                entry_price             REAL    NOT NULL,   -- mark price at simulated entry
                size_usd                REAL    NOT NULL,   -- simulated position size in USD
                entry_fee               REAL    NOT NULL,   -- simulated taker fee on open
                entry_rate              REAL    NOT NULL,   -- funding rate that triggered entry
                exit_price              REAL,               -- mark price at simulated exit
                exit_fee                REAL,               -- simulated taker fee on close
                exit_reason             TEXT,               -- why the position was closed
                status                  TEXT    NOT NULL DEFAULT 'open',
                open_time               TEXT    NOT NULL,   -- UTC ISO timestamp
                close_time              TEXT,               -- UTC ISO timestamp
                total_funding_collected REAL    NOT NULL DEFAULT 0.0,
                funding_payments        INTEGER NOT NULL DEFAULT 0,
                pnl_usd                 REAL                -- net P&L after fees (set on close)
            );

            -- Individual funding payments applied to each position each hour
            CREATE TABLE IF NOT EXISTS funding_events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                position_id     INTEGER NOT NULL,
                coin            TEXT    NOT NULL,
                funding_rate    REAL    NOT NULL,   -- rate applied for this interval
                payment_usd     REAL    NOT NULL,   -- USD amount received (positive = income)
                mark_price      REAL,               -- mark price at payment time
                event_time      TEXT    NOT NULL,   -- UTC ISO timestamp
                FOREIGN KEY (position_id) REFERENCES positions(id)
            );

            -- Key/value store for bot runtime state
            CREATE TABLE IF NOT EXISTS bot_state (
                key     TEXT PRIMARY KEY,
                value   TEXT NOT NULL
            );

            -- Indexes for common query patterns
            CREATE INDEX IF NOT EXISTS idx_funding_polls_coin    ON funding_polls(coin);
            CREATE INDEX IF NOT EXISTS idx_funding_polls_time    ON funding_polls(polled_at);
            CREATE INDEX IF NOT EXISTS idx_positions_status      ON positions(status);
            CREATE INDEX IF NOT EXISTS idx_positions_coin        ON positions(coin);
            CREATE INDEX IF NOT EXISTS idx_funding_events_pos    ON funding_events(position_id);
        """)
        conn.commit()
        logger.info("Database initialised at %s", DB_PATH)
    finally:
        conn.close()


# ── funding_polls ──────────────────────────────────────────────────────────────

def log_funding_poll(
    coin: str,
    funding_rate: float,
    mark_price: Optional[float],
    open_interest: Optional[float],
    day_volume: Optional[float],
) -> int:
    """Insert a funding rate snapshot row. Returns the new row id."""
    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO funding_polls
              (coin, funding_rate, mark_price, open_interest, day_volume, polled_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (coin, funding_rate, mark_price, open_interest, day_volume,
             datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_latest_rates(coins: list[str]) -> dict[str, float]:
    """Return the most recently polled funding rate for each coin."""
    conn = get_connection()
    try:
        result = {}
        for coin in coins:
            row = conn.execute(
                """
                SELECT funding_rate FROM funding_polls
                WHERE coin = ?
                ORDER BY polled_at DESC LIMIT 1
                """,
                (coin,),
            ).fetchone()
            if row:
                result[coin] = row["funding_rate"]
        return result
    finally:
        conn.close()


# ── positions ──────────────────────────────────────────────────────────────────

def open_position(
    coin: str,
    entry_price: float,
    size_usd: float,
    entry_fee: float,
    entry_rate: float,
) -> int:
    """Insert a new open position. Returns the new position id."""
    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO positions
              (coin, direction, entry_price, size_usd, entry_fee, entry_rate,
               status, open_time)
            VALUES (?, 'short', ?, ?, ?, ?, 'open', ?)
            """,
            (coin, entry_price, size_usd, entry_fee, entry_rate,
             datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def close_position(
    position_id: int,
    exit_price: float,
    exit_fee: float,
    exit_reason: str,
) -> dict:
    """Close an open position, calculate net P&L, and return the updated row."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM positions WHERE id = ?", (position_id,)
        ).fetchone()
        if not row:
            return {}
        row = dict(row)

        # Net P&L = funding collected − entry fee − exit fee
        pnl = row["total_funding_collected"] - row["entry_fee"] - exit_fee

        conn.execute(
            """
            UPDATE positions SET
              exit_price   = ?,
              exit_fee     = ?,
              exit_reason  = ?,
              status       = 'closed',
              close_time   = ?,
              pnl_usd      = ?
            WHERE id = ?
            """,
            (exit_price, exit_fee, exit_reason,
             datetime.now(timezone.utc).isoformat(),
             pnl, position_id),
        )
        conn.commit()
        row.update({
            "exit_price": exit_price, "exit_fee": exit_fee,
            "exit_reason": exit_reason, "pnl_usd": pnl,
        })
        return row
    finally:
        conn.close()


def apply_funding_payment(
    position_id: int,
    coin: str,
    funding_rate: float,
    payment_usd: float,
    mark_price: Optional[float],
) -> None:
    """Record a funding payment event and update the position's running total."""
    conn = get_connection()
    try:
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT INTO funding_events
              (position_id, coin, funding_rate, payment_usd, mark_price, event_time)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (position_id, coin, funding_rate, payment_usd, mark_price, now),
        )
        conn.execute(
            """
            UPDATE positions SET
              total_funding_collected = total_funding_collected + ?,
              funding_payments        = funding_payments + 1
            WHERE id = ?
            """,
            (payment_usd, position_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_open_positions() -> list[dict]:
    """Return all currently open positions."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM positions WHERE status = 'open' ORDER BY open_time"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_open_position_for_coin(coin: str) -> Optional[dict]:
    """Return the open position for a specific coin, or None if not open."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM positions WHERE coin = ? AND status = 'open' LIMIT 1",
            (coin,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# ── Aggregate stats for stats.py and Telegram digests ─────────────────────────

def get_overall_stats() -> dict:
    """Return aggregate P&L stats across all closed positions."""
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT
              COUNT(*)                                              AS total_closed,
              SUM(CASE WHEN pnl_usd > 0  THEN 1 ELSE 0 END)       AS wins,
              SUM(CASE WHEN pnl_usd <= 0 THEN 1 ELSE 0 END)       AS losses,
              COALESCE(SUM(pnl_usd), 0)                            AS total_pnl,
              COALESCE(AVG(total_funding_collected), 0)            AS avg_funding,
              COALESCE(SUM(total_funding_collected), 0)            AS total_funding,
              COALESCE(SUM(entry_fee + COALESCE(exit_fee, 0)), 0)  AS total_fees
            FROM positions
            WHERE status = 'closed'
            """
        ).fetchone()
        open_count = conn.execute(
            "SELECT COUNT(*) AS n FROM positions WHERE status = 'open'"
        ).fetchone()["n"]
        return {**dict(row), "open_count": open_count}
    finally:
        conn.close()


def get_per_coin_stats() -> list[dict]:
    """Return per-coin aggregate stats across all closed positions."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT
              coin,
              COUNT(*)                                              AS total_closed,
              SUM(CASE WHEN pnl_usd > 0  THEN 1 ELSE 0 END)       AS wins,
              SUM(CASE WHEN pnl_usd <= 0 THEN 1 ELSE 0 END)       AS losses,
              COALESCE(SUM(pnl_usd), 0)                            AS total_pnl,
              COALESCE(AVG(entry_rate) * 100, 0)                   AS avg_entry_rate_pct,
              COALESCE(AVG(total_funding_collected), 0)            AS avg_funding_per_pos
            FROM positions
            WHERE status = 'closed'
            GROUP BY coin
            ORDER BY total_pnl DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_open_positions_summary() -> list[dict]:
    """Return open positions with their current unrealised funding income."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT
              p.id,
              p.coin,
              p.size_usd,
              p.entry_rate,
              p.entry_price,
              p.open_time,
              p.total_funding_collected,
              p.funding_payments,
              p.entry_fee
            FROM positions p
            WHERE p.status = 'open'
            ORDER BY p.open_time
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_recent_funding_rates(coins: list[str], limit: int = 1) -> dict[str, float]:
    """Return the most recent funding rate for each coin (for digest snapshots)."""
    conn = get_connection()
    try:
        result = {}
        for coin in coins:
            row = conn.execute(
                """
                SELECT funding_rate FROM funding_polls
                WHERE coin = ?
                ORDER BY polled_at DESC LIMIT 1
                """,
                (coin,),
            ).fetchone()
            if row:
                result[coin] = row["funding_rate"]
        return result
    finally:
        conn.close()


# ── bot_state ──────────────────────────────────────────────────────────────────

def set_state(key: str, value: str) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO bot_state (key, value) VALUES (?, ?)",
            (key, value),
        )
        conn.commit()
    finally:
        conn.close()


def get_state(key: str, default: Optional[str] = None) -> Optional[str]:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT value FROM bot_state WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default
    finally:
        conn.close()
