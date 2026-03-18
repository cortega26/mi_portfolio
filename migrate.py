"""
migrate.py — Initial data loader from Excel to SQLite.
Corrected for 8-column Portafolio sheet and Datos mapping.
"""

import argparse
import logging
from pathlib import Path
from datetime import date, datetime   # FIX F-01: datetime was missing; caused NameError
                                      # on the first date cell in the Portafolio sheet
import openpyxl
import sqlite3
from database import (
    init_db, upsert_stock, upsert_portfolio_row, set_setting, DB_PATH
)

logging.basicConfig(level=logging.INFO, format="%(levelname)-5s %(message)s")
logger = logging.getLogger(__name__)


def migrate_datos(ws, last_op_prices: dict, dry_run=False):
    """
    Migrate ticker metadata and thresholds from sheet 'Datos'.

    Expected columns (by position):
      A (0): Stock ticker
      B (1): Reference/last price (Google Finance)
      C (2): Scrape flag — used here only as a heuristic fallback for type
      D (3): (unused)
      E (4): Threshold multiplier
      F (5): (unused)
      G (6): (unused)
      H (7): Color hex

    FIX B-06: Type determination now reads a 'Tipo' column (case-insensitive)
    if present, falling back to the Scrape-column heuristic only when that
    column is absent.  This prevents incorrectly classifying 'watch' stocks
    as 'signal' stocks based on a non-empty Scrape cell.
    """
    # Build a header → column-index map from row 1
    headers = {
        str(cell).strip().lower(): idx
        for idx, cell in enumerate(
            next(ws.iter_rows(min_row=1, max_row=1, values_only=True))
        )
        if cell is not None
    }
    tipo_col = headers.get("tipo") or headers.get("type")

    count = 0
    for row in ws.iter_rows(min_row=2, values_only=True):
        ticker = row[0]
        if not ticker or ticker == "Stock":
            continue

        last_p = row[1]  # Google Finance price as initial reference
        t1     = row[4]  # Threshold multiplier
        color  = row[7] if len(row) > 7 else None

        # FIX B-06: prefer an explicit Tipo/Type column; fall back to Scrape heuristic
        if tipo_col is not None:
            raw_type = str(row[tipo_col]).strip().lower() if row[tipo_col] else ""
            type_ = "signal" if raw_type == "signal" else "watch"
        else:
            # Heuristic fallback: any truthy non-"false" Scrape value → signal
            scrape = row[2] if len(row) > 2 else None
            type_ = "signal" if scrape and str(scrape).strip().lower() not in ("false", "0", "no", "") else "watch"

        logger.info("  %-8s  type=%-6s  threshold=%-6s  last_op_price=%s",
                    ticker, type_, t1, last_p)

        if not dry_run:
            upsert_stock(
                ticker=ticker,
                type_=type_,
                threshold=t1,
                threshold2=None,
                color=color,
                last_op_price=last_p,
                last_op_date=None,
            )
        count += 1
    logger.info("  → %d stocks migrated", count)
    if count > 0:
        logger.info(
            "  NOTE: last_op_price was populated from the Google Finance column. "
            "Verify these values in the dashboard Config tab before relying on signals."
        )


def migrate_portfolio(ws, dry_run=False):
    """Historical ROI daily data from Portafolio sheet."""
    count = 0
    # Cols: Date(A), Avg.Día(B), ROI Portafolio(C), S&P 500(D), ROI S&P 500(E), None(F), NASDAQ100(G), ROI NASDAQ100(H)
    for row in ws.iter_rows(min_row=2, values_only=True):
        if len(row) < 8:
            continue
        dt, avg, roi_p, sp5, roi_s, _, ndx, roi_n = row[:8]
        if not isinstance(dt, (datetime, date)):
            continue

        d = dt.date() if isinstance(dt, datetime) else dt
        if not dry_run:
            upsert_portfolio_row(
                date_=d,
                avg_price=avg or 0.0,
                roi_portfolio=roi_p or 1.0,
                sp500_price=sp5 or 0.0,
                roi_sp500=roi_s or 1.0,
                ndx_price=ndx or 0.0,
                roi_ndx=roi_n or 1.0,
            )
        count += 1
    logger.info("  → %d rows migrated", count)


def migrate_config(ws, dry_run=False):
    """Key-value settings from Config sheet."""
    for row in ws.iter_rows(min_row=2, values_only=True):
        if len(row) < 2:
            continue
        key, val = row[0], row[1]
        if key and val is not None:
            logger.info("    %-12s = %s", key, val)
            if not dry_run:
                set_setting(str(key), str(val))


def run_migration(xlsx_path: Path, dry_run=False):
    """Main migration entry point."""
    logger.info("Loading %s …", xlsx_path.name)
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    sheets = wb.sheetnames
    logger.info("Sheets found: %s", sheets)

    if not dry_run:
        init_db()
    else:
        logger.info("DRY RUN — no data will be written\n")

    if "Datos" in sheets:
        logger.info("── Datos sheet ──────────────────────────────")
        migrate_datos(wb["Datos"], {}, dry_run)

    if "Holidays" in sheets:
        logger.info("── Holidays sheet — SKIPPED ─────────────────")
        logger.info("   Market-open detection now uses pandas_market_calendars.")
        logger.info("   The holidays table is retained in the DB for compatibility")
        logger.info("   but is no longer populated during migration.")

    if "Portafolio" in sheets:
        logger.info("── Portafolio sheet ─────────────────────────")
        migrate_portfolio(wb["Portafolio"], dry_run)

    if "Config" in sheets:
        logger.info("── Config sheet ─────────────────────────────")
        migrate_config(wb["Config"], dry_run)

    logger.info("\n── Summary ──────────────────────────────────")
    if not dry_run:
        with sqlite3.connect(DB_PATH) as conn:
            for table in ["stocks", "holidays", "portfolio"]:
                cursor = conn.execute(f"SELECT COUNT(*) FROM {table}")
                cnt = cursor.fetchone()[0]
                logger.info("    %-13s %d rows", table, cnt)
        logger.info("\n✅  Migration complete.")
        logger.info(
            "\n⚠️  NEXT STEP: Set last_op_price for each signal stock via the "
            "dashboard Operaciones tab (or directly in SQLite) before signals will fire."
        )
    else:
        logger.info("    (dry run — nothing written)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--xlsx", required=True, help="Path to portfolio Excel file")
    parser.add_argument("--dry-run", action="store_true", help="Don't write to DB")
    args = parser.parse_args()

    run_migration(Path(args.xlsx), dry_run=args.dry_run)
