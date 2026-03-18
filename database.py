"""
database.py — SQLite schema, connection helper, and query utilities.
Replaces all Google Sheets tabs: Stocks, Portafolio, Metrics, Holidays, Config, Signals.
"""

import sqlite3
import logging
from pathlib import Path
from contextlib import contextmanager
from datetime import date, datetime
from typing import Optional

logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).parent / "portfolio.db"

# Valid operation types — enforced at the Python layer (SQLite CHECK cannot be
# added retroactively with ALTER TABLE without recreating the table).
VALID_OP_TYPES = {"COMPRA", "VENTA", "DIVIDENDO", "DEPÓSITO", "RETIRO"}


@contextmanager
def get_conn():
    """Context manager for SQLite connections with row_factory.

    WAL mode is set once in init_db() and persists on the DB file;
    there is no need to re-issue the PRAGMA on every connection.
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """Return True if *column* exists in *table*."""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row["name"] == column for row in rows)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    """Return True if *table* exists in the database."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _run_migrations(conn: sqlite3.Connection) -> None:
    """
    Additive schema migrations for databases created before a new column or
    table was added.  CREATE TABLE IF NOT EXISTS in the main executescript
    handles new tables; ALTER TABLE is needed for new columns in existing tables.

    Add one block here for every backward-incompatible schema change so that
    upgrading users do not get 'no such column' / 'no such table' errors.

    NOTE: the 'operations' table is created by the main executescript above
    with IF NOT EXISTS — no separate migration block is needed for it.
    """
    # ── portfolio.notes column (added after initial schema) ─────────
    if not _column_exists(conn, "portfolio", "notes"):
        conn.execute("ALTER TABLE portfolio ADD COLUMN notes TEXT")
        logger.info("Migration: added 'notes' column to 'portfolio'")

    # ── stocks.threshold2 column ────────────────────────────────────
    if not _column_exists(conn, "stocks", "threshold2"):
        conn.execute("ALTER TABLE stocks ADD COLUMN threshold2 REAL")
        logger.info("Migration: added 'threshold2' column to 'stocks'")


def init_db():
    """Create all tables if they don't exist, then run additive migrations."""
    with get_conn() as conn:
        # WAL mode is set once here and persists on the DB file across connections.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
        -- ── Stocks configuration ─────────────────────────────────────
        CREATE TABLE IF NOT EXISTS stocks (
            ticker          TEXT PRIMARY KEY,
            type            TEXT NOT NULL DEFAULT 'signal',
            threshold       REAL,
            threshold2      REAL,
            color           TEXT,
            last_op_price   REAL,
            last_op_date    DATE,
            updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        -- ── Live price snapshots ──────────────────────────────────────
        CREATE TABLE IF NOT EXISTS prices (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker      TEXT NOT NULL,
            price       REAL NOT NULL,
            bottom      REAL,
            upper       REAL,
            fetched_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (ticker) REFERENCES stocks(ticker)
        );
        CREATE INDEX IF NOT EXISTS idx_prices_ticker_time
            ON prices(ticker, fetched_at DESC);

        -- ── Portfolio daily history ───────────────────────────────────
        -- NOTE: avg_price stores the projected total portfolio value for that
        -- day (not a per-share average). The column name is inherited from the
        -- original workbook; see portfolio_engine.py for computation details.
        CREATE TABLE IF NOT EXISTS portfolio (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            date            DATE NOT NULL UNIQUE,
            avg_price       REAL,
            roi_portfolio   REAL,
            sp500_price     REAL,
            roi_sp500       REAL,
            ndx_price       REAL,
            roi_ndx         REAL,
            notes           TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_portfolio_date ON portfolio(date DESC);

        -- ── BUY/SELL signals log ──────────────────────────────────────
        CREATE TABLE IF NOT EXISTS signals (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker      TEXT NOT NULL,
            signal_type TEXT NOT NULL,
            price       REAL NOT NULL,
            threshold   REAL,
            notified    INTEGER DEFAULT 0,
            detected_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_signals_time ON signals(detected_at DESC);

        -- ── Execution log ─────────────────────────────────────────────
        CREATE TABLE IF NOT EXISTS execution_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            function    TEXT NOT NULL,
            duration_ms REAL,
            success     INTEGER NOT NULL DEFAULT 1,
            message     TEXT,
            executed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_log_time ON execution_log(executed_at DESC);

        -- ── US Market holidays (retained for DB compatibility) ────────
        -- Not actively consulted at runtime; market-open detection uses
        -- pandas_market_calendars instead.
        CREATE TABLE IF NOT EXISTS holidays (
            date DATE PRIMARY KEY
        );

        -- ── App settings ──────────────────────────────────────────────
        CREATE TABLE IF NOT EXISTS settings (
            key     TEXT PRIMARY KEY,
            value   TEXT NOT NULL
        );

        -- ── Operations log ────────────────────────────────────────────
        -- op_type must be one of: COMPRA, VENTA, DIVIDENDO, DEPÓSITO, RETIRO
        -- (enforced at the Python layer via VALID_OP_TYPES).
        CREATE TABLE IF NOT EXISTS operations (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            date        DATE NOT NULL,
            ticker      TEXT,
            op_type     TEXT NOT NULL,
            shares      REAL,
            price       REAL,
            amount      REAL,
            notes       TEXT,
            created_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (ticker) REFERENCES stocks(ticker)
        );
        CREATE INDEX IF NOT EXISTS idx_operations_date ON operations(date DESC);
        CREATE INDEX IF NOT EXISTS idx_operations_ticker ON operations(ticker);
        """)
        # Run additive migrations for databases created before new columns
        # or tables were added.
        _run_migrations(conn)
    logger.info("Database initialized at %s", DB_PATH)


# ─── Stock helpers ────────────────────────────────────────────────────────────

def upsert_stock(ticker: str, type_: str, threshold: Optional[float],
                 threshold2: Optional[float], color: Optional[str],
                 last_op_price: Optional[float] = None,
                 last_op_date: Optional[date] = None):
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO stocks (ticker, type, threshold, threshold2, color,
                                last_op_price, last_op_date)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker) DO UPDATE SET
                type          = excluded.type,
                threshold     = excluded.threshold,
                threshold2    = excluded.threshold2,
                color         = excluded.color,
                last_op_price = COALESCE(excluded.last_op_price, last_op_price),
                last_op_date  = COALESCE(excluded.last_op_date,  last_op_date),
                updated_at    = CURRENT_TIMESTAMP
        """, (ticker, type_, threshold, threshold2, color,
              last_op_price, str(last_op_date) if last_op_date else None))


def get_all_stocks() -> list:
    with get_conn() as conn:
        return conn.execute("SELECT * FROM stocks ORDER BY ticker").fetchall()


def update_last_op_price(ticker: str, price: float, op_date: Optional[date] = None):
    """Update last operation price for a ticker.

    WARNING: This is a standalone write that is NOT atomic with any other
    operation. Prefer save_operation_and_update_price() when saving a
    COMPRA/VENTA so that the operation row and the price update share a
    single transaction.
    """
    d = str(op_date) if op_date else str(date.today())
    with get_conn() as conn:
        conn.execute(
            "UPDATE stocks SET last_op_price=?, last_op_date=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE ticker=?",
            (round(price, 2), d, ticker)
        )


def update_threshold(ticker: str, threshold: float):
    """Update the signal-band threshold multiplier for a ticker."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE stocks SET threshold=?, updated_at=CURRENT_TIMESTAMP WHERE ticker=?",
            (round(threshold, 6), ticker)
        )


# ─── Price helpers ────────────────────────────────────────────────────────────

def save_price(ticker: str, price: float,
               bottom: Optional[float] = None, upper: Optional[float] = None,
               fetched_at: Optional[datetime] = None):
    with get_conn() as conn:
        if fetched_at:
            conn.execute(
                "INSERT INTO prices (ticker, price, bottom, upper, fetched_at) VALUES (?,?,?,?,?)",
                (ticker, price, bottom, upper,
                 fetched_at.isoformat(sep=" ", timespec="seconds"))
            )
        else:
            conn.execute(
                "INSERT INTO prices (ticker, price, bottom, upper) VALUES (?,?,?,?)",
                (ticker, price, bottom, upper)
            )


def get_latest_price(ticker: str) -> Optional[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM prices WHERE ticker=? ORDER BY fetched_at DESC LIMIT 1",
            (ticker,)
        ).fetchone()


def price_snapshot_exists(ticker: str, fetched_at: datetime) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM prices WHERE ticker=? AND fetched_at=? LIMIT 1",
            (ticker, fetched_at.isoformat(sep=" ", timespec="seconds"))
        ).fetchone()
        return row is not None


def get_latest_prices_all() -> list:
    with get_conn() as conn:
        return conn.execute("""
            SELECT p.*, s.threshold, s.color, s.type, s.last_op_price, s.last_op_date
            FROM prices p
            JOIN stocks s ON p.ticker = s.ticker
            WHERE p.fetched_at = (
                SELECT MAX(p2.fetched_at) FROM prices p2 WHERE p2.ticker = p.ticker
            )
            ORDER BY p.ticker
        """).fetchall()


# ─── Portfolio helpers ────────────────────────────────────────────────────────

def upsert_portfolio_row(date_: date, avg_price: float, roi_portfolio: float,
                         sp500_price: float, roi_sp500: float,
                         ndx_price: float, roi_ndx: float,
                         notes: Optional[str] = None):
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO portfolio
                (date, avg_price, roi_portfolio, sp500_price, roi_sp500, ndx_price, roi_ndx, notes)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(date) DO UPDATE SET
                avg_price       = excluded.avg_price,
                roi_portfolio   = excluded.roi_portfolio,
                sp500_price     = excluded.sp500_price,
                roi_sp500       = excluded.roi_sp500,
                ndx_price       = excluded.ndx_price,
                roi_ndx         = excluded.roi_ndx,
                notes           = COALESCE(excluded.notes, notes)
        """, (str(date_), round(avg_price, 4), round(roi_portfolio, 9),
              round(sp500_price, 4), round(roi_sp500, 9),
              round(ndx_price, 4), round(roi_ndx, 9), notes))


def get_portfolio_history(limit: int = 5000) -> list:
    """Return portfolio history rows ordered by date ascending.

    Default limit raised to 5000 (~19 years at 1 row/trading day) to prevent
    the ROI chart from silently truncating at ~23 months (the old default of 500).
    """
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM portfolio ORDER BY date DESC LIMIT ?", (limit,)
        ).fetchall()


# ─── Signal helpers ───────────────────────────────────────────────────────────

def _save_signal_row(ticker: str, signal_type: str, price: float, threshold: float) -> int:
    """Insert a new signal row and return its ID.

    INTERNAL USE ONLY — does not update last_op_price.
    Use save_signal_and_update_price() for all production signal paths so that
    the operation is atomic and last_op_price is always kept in sync.
    """
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO signals (ticker, signal_type, price, threshold) VALUES (?,?,?,?)",
            (ticker, signal_type, price, threshold)
        )
        return cur.lastrowid


# Keep the old public name as an alias so existing tests that call save_signal()
# directly continue to work without changes.
save_signal = _save_signal_row


def save_signal_and_update_price(
    ticker: str,
    signal_type: str,
    price: float,
    threshold: float,
    op_date: Optional[date] = None,
) -> int:
    """
    Atomically insert a signal row AND update last_op_price in one transaction.

    Using separate connections for these two writes (the previous pattern) meant
    a crash between them left last_op_price stale, causing the same signal to
    re-fire on every subsequent cycle.  A single connection + commit guarantees
    either both writes succeed or neither does.

    Returns the new signal row ID.
    """
    d = str(op_date) if op_date else str(date.today())
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO signals (ticker, signal_type, price, threshold) VALUES (?,?,?,?)",
            (ticker, signal_type, price, threshold),
        )
        signal_id = cur.lastrowid
        conn.execute(
            "UPDATE stocks SET last_op_price=?, last_op_date=?, updated_at=CURRENT_TIMESTAMP "
            "WHERE ticker=?",
            (round(price, 2), d, ticker),
        )
        return signal_id


def get_pending_signals() -> list:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM signals WHERE notified=0 ORDER BY detected_at DESC"
        ).fetchall()


def mark_signals_notified(ids: list):
    """
    Mark signal rows as notified.  Guards against empty list — `WHERE id IN ()`
    is invalid SQL in SQLite and raises OperationalError.
    """
    if not ids:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE signals SET notified=1 WHERE id IN ({','.join('?' * len(ids))})",
            tuple(ids)
        )


def get_recent_signals(limit: int = 50) -> list:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM signals ORDER BY detected_at DESC LIMIT ?", (limit,)
        ).fetchall()


# ─── Log helpers ─────────────────────────────────────────────────────────────

def log_execution(function: str, duration_ms: float,
                  success: bool = True, message: str = ""):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO execution_log (function, duration_ms, success, message) VALUES (?,?,?,?)",
            (function, round(duration_ms, 1), int(success), message)
        )


def get_recent_logs(limit: int = 100) -> list:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM execution_log ORDER BY executed_at DESC LIMIT ?", (limit,)
        ).fetchall()


# ─── Prune helpers ────────────────────────────────────────────────────────────

def prune_old_prices(days_to_keep: int = 90) -> int:
    """Delete price snapshots older than *days_to_keep* days. Returns row count deleted."""
    from datetime import timedelta
    cutoff = (datetime.utcnow() - timedelta(days=days_to_keep)).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM prices WHERE fetched_at < ?", (cutoff,))
        return cur.rowcount


def prune_execution_log(days_to_keep: int = 30) -> int:
    """Delete execution log entries older than *days_to_keep* days. Returns row count deleted."""
    from datetime import timedelta
    cutoff = (datetime.utcnow() - timedelta(days=days_to_keep)).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM execution_log WHERE executed_at < ?", (cutoff,))
        return cur.rowcount


# ─── Settings helpers ─────────────────────────────────────────────────────────

def get_setting(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value)
        )


# ─── Operations helpers ──────────────────────────────────────────────────────

def save_operation(
    op_date: date,
    op_type: str,
    ticker: Optional[str] = None,
    shares: Optional[float] = None,
    price: Optional[float] = None,
    amount: Optional[float] = None,
    notes: Optional[str] = None,
) -> int:
    """Insert a new operation row and return its ID.

    WARNING: Does NOT update last_op_price. For COMPRA/VENTA operations,
    use save_operation_and_update_price() instead to keep last_op_price
    in sync with the operation in a single atomic transaction.
    """
    if op_type not in VALID_OP_TYPES:
        raise ValueError(f"Invalid op_type '{op_type}'. Must be one of: {VALID_OP_TYPES}")
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO operations (date, ticker, op_type, shares, price, amount, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(op_date),
                ticker,
                op_type,
                round(shares, 6) if shares is not None else None,
                round(price, 2)  if price  is not None else None,
                round(amount, 2) if amount is not None else None,
                notes,
            ),
        )
        return cur.lastrowid


def save_operation_and_update_price(
    op_date: date,
    op_type: str,
    ticker: Optional[str] = None,
    shares: Optional[float] = None,
    price: Optional[float] = None,
    amount: Optional[float] = None,
    notes: Optional[str] = None,
) -> int:
    """
    Atomically insert an operation row and, for COMPRA/VENTA, update
    last_op_price — both in a single SQLite transaction.

    This mirrors save_signal_and_update_price() for the manual operations path.
    A crash between saving the operation and updating the price cannot leave
    last_op_price stale.

    Returns the new operation row ID.
    """
    if op_type not in VALID_OP_TYPES:
        raise ValueError(f"Invalid op_type '{op_type}'. Must be one of: {VALID_OP_TYPES}")
    d = str(op_date)
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO operations (date, ticker, op_type, shares, price, amount, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                d,
                ticker,
                op_type,
                round(shares, 6) if shares is not None else None,
                round(price, 2)  if price  is not None else None,
                round(amount, 2) if amount is not None else None,
                notes,
            ),
        )
        op_id = cur.lastrowid
        if op_type in ("COMPRA", "VENTA") and ticker and price is not None:
            conn.execute(
                "UPDATE stocks SET last_op_price=?, last_op_date=?, "
                "updated_at=CURRENT_TIMESTAMP WHERE ticker=?",
                (round(price, 2), d, ticker),
            )
        return op_id


def get_recent_operations(limit: int = 100) -> list:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM operations ORDER BY date DESC, created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()


def get_operations_by_ticker(ticker: str, limit: int = 50) -> list:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM operations WHERE ticker=? ORDER BY date DESC LIMIT ?",
            (ticker, limit),
        ).fetchall()


# ─── Portfolio composition helpers ───────────────────────────────────────────

def get_cash_balance() -> float:
    """
    Compute the current cash balance from all recorded operations.

    Cash inflows:  DEPÓSITO, DIVIDENDO, VENTA
    Cash outflows: COMPRA, RETIRO

    Returns a rounded float (2 decimal places). Returns 0.0 if there are no
    operations or if all amounts are NULL.
    """
    with get_conn() as conn:
        row = conn.execute("""
            SELECT COALESCE(SUM(
                CASE op_type
                    WHEN 'DEPÓSITO'  THEN  COALESCE(amount, 0.0)
                    WHEN 'DIVIDENDO' THEN  COALESCE(amount, 0.0)
                    WHEN 'VENTA'     THEN  COALESCE(amount, 0.0)
                    WHEN 'COMPRA'    THEN -COALESCE(amount, 0.0)
                    WHEN 'RETIRO'    THEN -COALESCE(amount, 0.0)
                    ELSE 0.0
                END
            ), 0.0) AS cash_balance
            FROM operations
        """).fetchone()
        return round(float(row["cash_balance"]), 2)


def get_share_positions() -> dict:
    """
    Compute the net share count per ticker from all COMPRA and VENTA operations.

    Returns a dict {ticker: net_shares} containing only tickers with a
    positive net position (i.e. more shares bought than sold).
    Tickers with zero or negative net shares are excluded.
    """
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT ticker, net_shares FROM (
                SELECT
                    ticker,
                    SUM(CASE WHEN op_type = 'COMPRA' THEN COALESCE(shares, 0.0) ELSE 0.0 END) -
                    SUM(CASE WHEN op_type = 'VENTA'  THEN COALESCE(shares, 0.0) ELSE 0.0 END)
                    AS net_shares
                FROM operations
                WHERE ticker IS NOT NULL
                GROUP BY ticker
            )
            WHERE net_shares > 0.000001
            ORDER BY ticker
        """).fetchall()
        return {row["ticker"]: round(float(row["net_shares"]), 6) for row in rows}


def get_avg_cost_basis() -> dict:
    """
    Compute the weighted average cost per share for each ticker, based on all
    COMPRA operations (gross cost, not adjusted for subsequent sales).

    Returns {ticker: avg_cost_per_share}.  Tickers with no purchases or with
    zero total shares bought are excluded.

    Note: this is the 'average cost method', not FIFO. It slightly overstates
    the cost basis for tickers where shares were sold at a loss. For a personal
    tracker this is an acceptable trade-off over the complexity of FIFO.
    """
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT
                ticker,
                SUM(COALESCE(amount, 0.0))  AS total_amount,
                SUM(COALESCE(shares, 0.0))  AS total_shares
            FROM operations
            WHERE op_type = 'COMPRA'
              AND ticker IS NOT NULL
              AND shares > 0
            GROUP BY ticker
        """).fetchall()
        result = {}
        for row in rows:
            total_shares = float(row["total_shares"])
            if total_shares > 0:
                result[row["ticker"]] = round(float(row["total_amount"]) / total_shares, 4)
        return result
