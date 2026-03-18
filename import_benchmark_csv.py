"""
import_benchmark_csv.py — Import S&P 500 and NASDAQ-100 prices from CSV files
into the portfolio table.

CSV format expected (standard OHLCV, as exported from most data sources):
    Date,Open,High,Low,Close,Volume
    2024-01-17,4739.13,...,4739.21,...

USAGE
-----
    python import_benchmark_csv.py --sp500 sp500_last_2y2m.csv --ndx nasdaq100_last_2y2m.csv
    python import_benchmark_csv.py --sp500 sp500.csv --ndx ndx.csv --dry-run
    python import_benchmark_csv.py --sp500 sp500.csv --ndx ndx.csv --force
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
from database import get_conn, get_setting, set_setting, log_execution

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def load_csv(path: str) -> dict[str, float]:
    """
    Read a Date,Open,High,Low,Close,Volume CSV.
    Returns {iso-date: close_price}.  Raises on missing columns or empty file.
    """
    df = pd.read_csv(path)
    df.columns = [c.strip().title() for c in df.columns]

    if "Date" not in df.columns:
        raise ValueError(f"No 'Date' column in {path}. Found: {list(df.columns)}")
    if "Close" not in df.columns:
        raise ValueError(f"No 'Close' column in {path}. Found: {list(df.columns)}")

    df["Date"]  = pd.to_datetime(df["Date"], errors="coerce")
    df["Close"] = pd.to_numeric(df["Close"], errors="coerce")
    df = df.dropna(subset=["Date", "Close"])
    df = df[df["Close"] > 0]

    result = {
        row["Date"].date().isoformat(): round(float(row["Close"]), 4)
        for _, row in df.iterrows()
    }
    logger.info("  %s: %d rows  (%s → %s)",
                Path(path).name, len(result), min(result), max(result))
    return result


def main(
    sp500_csv: str,
    ndx_csv: str,
    force: bool = False,
    dry_run: bool = False,
) -> None:
    t0 = time.time()

    logger.info("=== Benchmark CSV import ===")
    logger.info("SP500 : %s", sp500_csv)
    logger.info("NDX   : %s", ndx_csv)
    logger.info("Mode  : %s",
                "DRY RUN" if dry_run else ("force-all" if force else "patch-missing"))

    # ── Load CSVs ─────────────────────────────────────────────────────
    sp500_prices = load_csv(sp500_csv)
    ndx_prices   = load_csv(ndx_csv)

    # ── Load portfolio rows ───────────────────────────────────────────
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT date, sp500_price, ndx_price FROM portfolio ORDER BY date"
        ).fetchall()

    if not rows:
        logger.warning("Portfolio table is empty — nothing to update.")
        return

    all_dates = [r["date"] for r in rows]
    logger.info("Portfolio rows: %d  (%s → %s)",
                len(rows), all_dates[0], all_dates[-1])

    # ── Determine which rows need updating ────────────────────────────
    needs_update: set[str] = set()
    for row in rows:
        sp_missing = not row["sp500_price"] or float(row["sp500_price"]) <= 0
        nd_missing = not row["ndx_price"]   or float(row["ndx_price"])   <= 0
        if force or sp_missing or nd_missing:
            needs_update.add(row["date"])

    logger.info("Rows to update: %d / %d", len(needs_update), len(rows))
    if not needs_update:
        logger.info("All rows already have benchmark prices. Use --force to overwrite.")
        return

    # ── Report CSV coverage before writing ────────────────────────────
    no_sp500 = [d for d in needs_update if d not in sp500_prices]
    no_ndx   = [d for d in needs_update if d not in ndx_prices]
    if no_sp500:
        logger.warning("%d portfolio date(s) not found in SP500 CSV — will be skipped: %s%s",
                       len(no_sp500),
                       ", ".join(sorted(no_sp500)[:10]),
                       " …" if len(no_sp500) > 10 else "")
    if no_ndx:
        logger.warning("%d portfolio date(s) not found in NDX CSV — will be skipped: %s%s",
                       len(no_ndx),
                       ", ".join(sorted(no_ndx)[:10]),
                       " …" if len(no_ndx) > 10 else "")

    # ── Baselines: ALWAYS use the price on the first portfolio row ────
    # The baseline must be the price on all_dates[0] (the portfolio's
    # configured baseline_date, where ROI = 0%).  Never reuse a value
    # previously stored in settings — a stale or wrong baseline is
    # exactly what causes the benchmark line to start far from 0%.
    baseline_date = all_dates[0]
    sp500_base = sp500_prices.get(baseline_date, 0.0)
    ndx_base   = ndx_prices.get(baseline_date,   0.0)

    if sp500_base:
        logger.info("Baseline SP500 = %.4f  (portfolio start date %s)", sp500_base, baseline_date)
    else:
        logger.warning("SP500 price not found for baseline date %s — roi_sp500 will be wrong",
                       baseline_date)
    if ndx_base:
        logger.info("Baseline NDX   = %.4f  (portfolio start date %s)", ndx_base, baseline_date)
    else:
        logger.warning("NDX price not found for baseline date %s — roi_ndx will be wrong",
                       baseline_date)

    if not dry_run:
        if sp500_base:
            set_setting("sp500_baseline", str(sp500_base))
            logger.info("Saved sp500_baseline = %.4f", sp500_base)
        if ndx_base:
            set_setting("ndx_baseline", str(ndx_base))
            logger.info("Saved ndx_baseline   = %.4f", ndx_base)

    # ── Write ─────────────────────────────────────────────────────────
    updated = skipped = 0

    with (get_conn() if not dry_run else _NullConn()) as conn:
        for d in sorted(needs_update):
            sp_price = sp500_prices.get(d)
            nd_price = ndx_prices.get(d)

            if not sp_price or not nd_price:
                skipped += 1
                continue

            roi_sp500 = round(sp_price / sp500_base, 9) if sp500_base else 1.0
            roi_ndx   = round(nd_price  / ndx_base,   9) if ndx_base   else 1.0

            if not dry_run:
                conn.execute(
                    """UPDATE portfolio
                       SET sp500_price = ?,
                           roi_sp500   = ?,
                           ndx_price   = ?,
                           roi_ndx     = ?
                       WHERE date = ?""",
                    (sp_price, roi_sp500, nd_price, roi_ndx, d),
                )
            updated += 1

    elapsed = time.time() - t0
    logger.info("Done in %.1f s — %d rows updated, %d skipped (date not in CSV).",
                elapsed, updated, skipped)

    if dry_run:
        logger.info("DRY RUN — nothing was written.")
    elif updated > 0:
        logger.info("✅  Restart the dashboard to see the updated benchmark lines.")

    if not dry_run:
        log_execution(
            "import_benchmark_csv",
            elapsed * 1000,
            True,
            f"{updated} rows updated, {skipped} skipped",
        )


# ─── Null context manager for dry-run ─────────────────────────────────────────

class _NullConn:
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def execute(self, *a, **k): pass


# ─── CLI ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Import SP500 and NASDAQ-100 prices from CSV into the portfolio table.",
    )
    parser.add_argument("--sp500",   required=True, help="Path to S&P 500 CSV file")
    parser.add_argument("--ndx",     required=True, help="Path to NASDAQ-100 CSV file")
    parser.add_argument("--force",   action="store_true",
                        help="Overwrite ALL rows, not just those with 0/NULL prices.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would change without writing anything.")
    args = parser.parse_args()
    main(
        sp500_csv=args.sp500,
        ndx_csv=args.ndx,
        force=args.force,
        dry_run=args.dry_run,
    )
