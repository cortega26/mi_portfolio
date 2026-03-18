"""
backfill_benchmarks.py — Backfill S&P 500 and NASDAQ-100 daily prices
for every row in the portfolio table using ACTUAL market data only.

SOURCE PRIORITY (first source that returns data for a given date wins)
----------------------------------------------------------------------
1. Parquet cache  — Your existing prices_2y_*.parquet file contains SPY
                    (and possibly QQQ / ^NDX) for the full 2-year window.
                    This needs no internet connection and provides exact
                    real close prices.  Uses the same loader as scraper.py.

2. yf.download()  — yfinance's bulk download endpoint (different from
                    Ticker().history() which is currently broken).  Used
                    for any dates not covered by the parquet, e.g. the most
                    recent days if the parquet hasn't been regenerated.

3. Stooq          — HTTP fallback via urllib (no ^ encoding issue).  Used
                    only if yfinance also fails.

If a date has no actual data from any source, that row is left unchanged
and reported in the summary.  NO interpolation is performed.

USAGE
-----
    python backfill_benchmarks.py               # patch rows with 0/NULL prices
    python backfill_benchmarks.py --force       # re-write ALL rows
    python backfill_benchmarks.py --dry-run     # report without writing
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from typing import Optional

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
from database import get_conn, get_setting, set_setting, log_execution

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


# ─── Source 1: Parquet cache ──────────────────────────────────────────────────

def load_from_parquet(
    parquet_path: str,
    sp500_candidates: list[str],
    ndx_candidates: list[str],
    start_date: date,
    end_date: date,
) -> tuple[dict[str, float], dict[str, float]]:
    """
    Load daily closes from the existing parquet cache.

    Tries each ticker in sp500_candidates / ndx_candidates in order and uses
    the first one that has data.  Typical candidates:
        S&P 500:   ["SPY", "^GSPC", "GSPC"]
        NASDAQ:    ["QQQ", "^NDX",  "NDX"]

    Returns ({iso-date: price}, {iso-date: price}).
    """
    path = Path(parquet_path).expanduser()
    if not path.exists():
        logger.warning("Parquet not found: %s", path)
        return {}, {}

    logger.info("Loading prices from parquet: %s", path.name)
    try:
        df = pd.read_parquet(path)
    except Exception as exc:
        logger.error("Could not read parquet: %s", exc)
        return {}, {}

    if not isinstance(df.index, pd.DatetimeIndex):
        logger.warning("Parquet index is not DatetimeIndex — skipping")
        return {}, {}

    window = df.loc[
        (df.index >= pd.Timestamp(start_date)) &
        (df.index <= pd.Timestamp(end_date))
    ]
    if window.empty:
        logger.warning("Parquet has no rows for %s – %s", start_date, end_date)
        return {}, {}

    def _extract(candidates: list[str], label: str) -> dict[str, float]:
        for ticker in candidates:
            column = None
            for field in ("Close", "Adj Close"):
                key = (field, ticker)
                if key in window.columns:
                    column = key
                    break
            if column is None:
                # Also try flat column names (non-MultiIndex parquet)
                for field in ("Close", "Adj Close"):
                    flat = f"{field}_{ticker}" if f"{field}_{ticker}" in window.columns else ticker
                    if flat in window.columns:
                        column = flat
                        break
            if column is None:
                continue

            series = pd.to_numeric(window[column], errors="coerce").dropna()
            series = series[series > 0]
            if series.empty:
                continue

            result = {
                idx.date().isoformat(): round(float(v), 4)
                for idx, v in series.items()
            }
            logger.info("  Parquet: %d %s prices via column %s", len(result), label, column)
            return result

        logger.warning("  Parquet: no column found for %s (tried: %s)", label, candidates)
        return {}

    sp500 = _extract(sp500_candidates, "SP500")
    ndx   = _extract(ndx_candidates,   "NDX")
    return sp500, ndx


# ─── Source 2: yf.download() ─────────────────────────────────────────────────

def fetch_yfinance_download(
    symbol: str,
    start_date: str,
    end_date: str,
) -> dict[str, float]:
    """
    Use yf.download() — more reliable than Ticker().history() in recent
    yfinance versions.  Maps index symbols to ETFs where needed.

    Returns {iso-date: price} or {} on any error.
    """
    _MAP = {
        "^gspc": "SPY", "spy.us": "SPY",
        "^ndx":  "QQQ", "ndx.us": "QQQ",
    }
    etf = _MAP.get(symbol.lower(), symbol)
    if etf != symbol:
        logger.info("yfinance: mapping %s → %s", symbol, etf)

    # end_date is exclusive in yfinance download
    end_dt = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()

    try:
        import yfinance as yf
        logger.info("yf.download(%s, %s → %s) …", etf, start_date, end_date)
        df = yf.download(
            etf,
            start=start_date,
            end=end_dt,
            interval="1d",
            auto_adjust=True,
            progress=False,
        )
        if df.empty:
            logger.warning("  yf.download: empty response for %s", etf)
            return {}

        # Handle both flat columns and MultiIndex (multi-ticker download)
        if isinstance(df.columns, pd.MultiIndex):
            close_col = ("Close", etf)
            if close_col not in df.columns:
                close_col = [c for c in df.columns if c[0] == "Close"]
                close_col = close_col[0] if close_col else None
        else:
            close_col = "Close" if "Close" in df.columns else None

        if close_col is None:
            logger.warning("  yf.download: no Close column for %s", etf)
            return {}

        series = pd.to_numeric(df[close_col], errors="coerce").dropna()
        series = series[series > 0]
        result = {
            idx.date().isoformat(): round(float(v), 4)
            for idx, v in series.items()
        }
        logger.info("  yf.download: %d prices for %s", len(result), etf)
        return result
    except Exception as exc:
        logger.warning("  yf.download failed for %s: %s", etf, exc)
        return {}


# ─── Source 3: Stooq ─────────────────────────────────────────────────────────

def fetch_stooq(
    symbol: str,
    start_date: str,
    end_date: str,
) -> dict[str, float]:
    """
    Download daily closes from Stooq via urllib (avoids ^ URL-encoding).
    Returns {} on rate-limit, network error, or parse failure.
    """
    import urllib.request as _urllib

    sym = symbol.lower()
    d1 = start_date.replace("-", "")
    d2 = end_date.replace("-", "")
    url = f"https://stooq.com/q/d/l/?s={sym}&d1={d1}&d2={d2}&i=d"

    logger.info("Stooq: %s  %s → %s …", symbol, start_date, end_date)
    try:
        req = _urllib.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with _urllib.urlopen(req, timeout=20) as resp:
            text = resp.read().decode("utf-8").strip()
    except Exception as exc:
        logger.warning("  Stooq network error: %s", exc)
        return {}

    first_line = text.split("\n")[0] if text else ""
    if not text or "No data" in first_line or "Exceeded" in first_line:
        logger.warning("  Stooq unavailable: %r", first_line[:100])
        return {}

    try:
        df = pd.read_csv(StringIO(text), engine="python")
        df.columns = [c.strip().title() for c in df.columns]
        if "Date" not in df.columns or "Close" not in df.columns:
            logger.warning("  Stooq unexpected columns: %s", list(df.columns))
            return {}
        df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
        df = df.dropna(subset=["Date", "Close"])
        df = df[pd.to_numeric(df["Close"], errors="coerce").fillna(0) > 0]
        result = {
            row["Date"].date().isoformat(): round(float(row["Close"]), 4)
            for _, row in df.iterrows()
        }
        logger.info("  Stooq: %d prices for %s", len(result), symbol)
        return result
    except Exception as exc:
        logger.warning("  Stooq parse error: %s", exc)
        return {}


# ─── Merge helper ─────────────────────────────────────────────────────────────

def merge_sources(*sources: dict[str, float]) -> dict[str, float]:
    """
    Merge price dicts in order: first source that has a value for a date wins.
    """
    result: dict[str, float] = {}
    for src in reversed(sources):   # iterate reversed so earlier sources overwrite
        result.update(src)
    return result


# ─── Config ───────────────────────────────────────────────────────────────────

def _load_config() -> dict:
    import yaml
    with open(Path(__file__).parent / "config.yaml") as f:
        return yaml.safe_load(f)


# ─── Main ─────────────────────────────────────────────────────────────────────

def main(force: bool = False, dry_run: bool = False) -> None:
    t0 = time.time()

    cfg           = _load_config()
    hist_cfg      = cfg.get("benchmarks", {}).get("history_download", {})
    sp500_sym     = hist_cfg.get("sp500_symbol",    "spy.us")
    ndx_sym       = hist_cfg.get("nasdaq100_symbol", "^ndx")
    parquet_path  = cfg.get("data_sources", {}).get("historical_prices_parquet", "")

    logger.info("=== Benchmark backfill started ===")
    logger.info("Parquet  : %s", parquet_path or "(not configured)")
    logger.info("SP500    : %s", sp500_sym)
    logger.info("NDX      : %s", ndx_sym)
    logger.info("Mode     : %s",
                "DRY RUN" if dry_run else ("force-all" if force else "patch-missing"))

    # ── Load portfolio rows ───────────────────────────────────────────
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT date, sp500_price, ndx_price FROM portfolio ORDER BY date"
        ).fetchall()

    if not rows:
        logger.warning("Portfolio table is empty — nothing to backfill.")
        return

    all_dates  = [r["date"] for r in rows]
    logger.info("Portfolio rows: %d  (%s → %s)",
                len(rows), all_dates[0], all_dates[-1])

    needs_update: set[str] = set()
    for row in rows:
        sp_missing = not row["sp500_price"] or float(row["sp500_price"]) <= 0
        nd_missing = not row["ndx_price"]   or float(row["ndx_price"])   <= 0
        if force or sp_missing or nd_missing:
            needs_update.add(row["date"])

    logger.info("Rows to update: %d / %d", len(needs_update), len(rows))
    if not needs_update:
        logger.info("All rows already have benchmark prices. Use --force to re-fetch.")
        return

    range_start = min(needs_update)
    range_end   = max(needs_update)
    logger.info("Date range to fill: %s → %s", range_start, range_end)

    # ── Source 1: Parquet ─────────────────────────────────────────────
    # SPY is in the stocks list so it's in the parquet.
    # For NASDAQ, try QQQ first (likely in parquet), then ^NDX.
    sp500_parquet: dict[str, float] = {}
    ndx_parquet:   dict[str, float] = {}

    if parquet_path:
        sp500_parquet, ndx_parquet = load_from_parquet(
            parquet_path,
            sp500_candidates=["SPY", "^GSPC", "GSPC"],
            ndx_candidates=  ["QQQ", "^NDX",  "NDX"],
            start_date=date.fromisoformat(range_start),
            end_date=date.fromisoformat(range_end),
        )

    # ── Source 2+3: External for any dates not in parquet ────────────
    missing_sp500 = [d for d in needs_update if d not in sp500_parquet]
    missing_ndx   = [d for d in needs_update if d not in ndx_parquet]

    sp500_external: dict[str, float] = {}
    ndx_external:   dict[str, float] = {}

    if missing_sp500:
        ext_start = min(missing_sp500)
        ext_end   = max(missing_sp500)
        logger.info("SP500: %d dates not in parquet — trying external sources (%s → %s)",
                    len(missing_sp500), ext_start, ext_end)
        sp500_external = fetch_yfinance_download(sp500_sym, ext_start, ext_end)
        if len(sp500_external) < len(missing_sp500):
            gap = [d for d in missing_sp500 if d not in sp500_external]
            logger.info("SP500: %d still missing after yfinance — trying Stooq", len(gap))
            stooq_sp = fetch_stooq(sp500_sym, min(gap), max(gap))
            sp500_external.update(stooq_sp)

    if missing_ndx:
        ext_start = min(missing_ndx)
        ext_end   = max(missing_ndx)
        logger.info("NDX: %d dates not in parquet — trying external sources (%s → %s)",
                    len(missing_ndx), ext_start, ext_end)
        ndx_external = fetch_yfinance_download(ndx_sym, ext_start, ext_end)
        if len(ndx_external) < len(missing_ndx):
            gap = [d for d in missing_ndx if d not in ndx_external]
            logger.info("NDX: %d still missing after yfinance — trying Stooq", len(gap))
            stooq_ndx = fetch_stooq(ndx_sym, min(gap), max(gap))
            ndx_external.update(stooq_ndx)

    # ── Merge: parquet wins over external (more precise) ─────────────
    sp500_prices = merge_sources(sp500_external, sp500_parquet)
    ndx_prices   = merge_sources(ndx_external,   ndx_parquet)

    # ── Report coverage ───────────────────────────────────────────────
    have_sp500 = {d for d in needs_update if d in sp500_prices}
    have_ndx   = {d for d in needs_update if d in ndx_prices}
    have_both  = have_sp500 & have_ndx
    still_missing = needs_update - have_both

    logger.info("Coverage: %d/%d dates have SP500, %d/%d have NDX, %d/%d have BOTH",
                len(have_sp500), len(needs_update),
                len(have_ndx),   len(needs_update),
                len(have_both),  len(needs_update))

    if still_missing:
        logger.warning(
            "%d date(s) have no actual data from any source and will be SKIPPED:\n  %s",
            len(still_missing),
            ", ".join(sorted(still_missing)[:20])
            + (" …" if len(still_missing) > 20 else ""),
        )

    # ── Baselines ─────────────────────────────────────────────────────
    sp500_base = float(get_setting("sp500_baseline", "0") or 0)
    ndx_base   = float(get_setting("ndx_baseline",   "0") or 0)

    if not sp500_base and sp500_prices:
        # Use the price on the earliest portfolio row that has data
        for d in all_dates:
            if sp500_prices.get(d):
                sp500_base = sp500_prices[d]
                logger.info("Baseline SP500 = %.4f  (date %s)", sp500_base, d)
                break
    if not ndx_base and ndx_prices:
        for d in all_dates:
            if ndx_prices.get(d):
                ndx_base = ndx_prices[d]
                logger.info("Baseline NDX   = %.4f  (date %s)", ndx_base, d)
                break

    if not dry_run:
        if sp500_base:
            set_setting("sp500_baseline", str(sp500_base))
        if ndx_base:
            set_setting("ndx_baseline", str(ndx_base))

    if not sp500_base:
        logger.warning("sp500_baseline undetermined — roi_sp500 will default to 1.0")
    if not ndx_base:
        logger.warning("ndx_baseline undetermined — roi_ndx will default to 1.0")

    # ── Write to DB ───────────────────────────────────────────────────
    updated  = 0
    skipped  = 0
    from_parquet = 0
    from_ext     = 0

    with (get_conn() if not dry_run else _NullConn()) as conn:
        for d in sorted(needs_update):
            sp_price = sp500_prices.get(d)
            nd_price = ndx_prices.get(d)

            if not sp_price or not nd_price:
                skipped += 1
                continue

            roi_sp500 = round(sp_price / sp500_base, 9) if sp500_base else 1.0
            roi_ndx   = round(nd_price  / ndx_base,   9) if ndx_base   else 1.0

            if d in sp500_parquet:
                from_parquet += 1
            else:
                from_ext += 1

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
    logger.info(
        "Done in %.1f s — %d rows updated (%d from parquet, %d from external), "
        "%d skipped (no data available from any source).",
        elapsed, updated, from_parquet, from_ext, skipped,
    )
    if skipped > 0:
        logger.warning(
            "To fill the remaining %d rows: regenerate the parquet to cover those dates, "
            "or wait for Stooq's rate limit to reset (usually next day).",
            skipped,
        )
    if dry_run:
        logger.info("DRY RUN — nothing written.")
    elif updated > 0:
        logger.info("✅  Restart the dashboard to see updated benchmark lines.")

    if not dry_run:
        log_execution(
            "backfill_benchmarks",
            elapsed * 1000,
            True,
            f"{updated} updated ({from_parquet} parquet, {from_ext} external), {skipped} skipped",
        )


# ─── Null context manager for dry-run ─────────────────────────────────────────

class _NullConn:
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def execute(self, *a, **k): pass


# ─── CLI ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Backfill SP500/NDX prices in portfolio table using actual market data.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Sources tried in order:
  1. Parquet cache (SPY + QQQ/NDX) — no internet needed, covers 2-year window
  2. yf.download()                 — for dates beyond the parquet
  3. Stooq via urllib              — last resort if yfinance also unavailable

No interpolation is performed. Dates with no actual data are left unchanged.
        """,
    )
    parser.add_argument("--force",   action="store_true",
                        help="Re-write ALL rows, not just those with 0/NULL prices.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Compute and report without writing to the database.")
    args = parser.parse_args()
    main(force=args.force, dry_run=args.dry_run)
