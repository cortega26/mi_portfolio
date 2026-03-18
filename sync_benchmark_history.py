"""
sync_benchmark_history.py — Manually refresh benchmark history in the portfolio table.

This patches the chart series used by the dashboard:
  - "S&P 500" line uses SPY history to stay consistent with the original workbook
  - "NASDAQ-100" line uses ^NDX history

Usage:
  ./venv/bin/python sync_benchmark_history.py
"""

from __future__ import annotations

import logging
import time
from io import StringIO

import pandas as pd

from database import get_conn, get_setting, log_execution
from scheduler import load_config

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(message)s")
logger = logging.getLogger(__name__)


def fetch_stooq_history(symbol: str) -> dict[str, float]:
    """
    Download full daily close-price history for *symbol* from Stooq.

    Returns a dict keyed by ISO date strings (e.g. "2024-04-09") matching
    the format stored in the portfolio.date column by SQLite, so lookups
    using row["date"] directly work without conversion.

    URL-encoding fix: `requests.get()` percent-encodes `^` → `%5E`, which
    causes Stooq to return an HTML error page.  We use `urllib.request` so
    the caret is transmitted literally — the same as a browser request.
    """
    import urllib.request as _urllib

    sym_lower = symbol.lower()
    url = f"https://stooq.com/q/d/l/?s={sym_lower}&i=d"
    req = _urllib.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with _urllib.urlopen(req, timeout=30) as resp:
        text = resp.read().decode("utf-8").strip()

    if not text or "No data" in text[:50]:
        raise ValueError(f"No data returned for {symbol}")

    try:
        df = pd.read_csv(StringIO(text), engine="python")
    except Exception as exc:
        raise ValueError(f"Could not parse Stooq CSV for {symbol}: {exc}") from exc

    # Normalise column names (Stooq occasionally varies capitalisation)
    df.columns = [c.strip().title() for c in df.columns]

    if "Close" not in df.columns:
        raise ValueError(f"Unexpected CSV format for {symbol}: columns={list(df.columns)}")

    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    df = df.dropna(subset=["Date", "Close"])
    df = df[pd.to_numeric(df["Close"], errors="coerce").fillna(0) > 0]

    return {
        row["Date"].date().isoformat(): round(float(row["Close"]), 4)
        for _, row in df.iterrows()
    }


def main():
    t0 = time.time()

    cfg = load_config()
    hist_cfg = cfg.get("benchmarks", {}).get("history_download", {})
    sp500_symbol = hist_cfg.get("sp500_symbol", "spy.us")
    ndx_symbol = hist_cfg.get("nasdaq100_symbol", "^ndx")

    logger.info("Downloading benchmark history: %s and %s", sp500_symbol, ndx_symbol)
    sp500_history = fetch_stooq_history(sp500_symbol)
    ndx_history = fetch_stooq_history(ndx_symbol)

    sp500_base = float(get_setting("sp500_baseline", "0") or 0)
    ndx_base = float(get_setting("ndx_baseline", "0") or 0)

    updated = skipped = 0
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT date, avg_price, roi_portfolio, sp500_price, ndx_price FROM portfolio ORDER BY date"
        ).fetchall()

        for row in rows:
            day = row["date"]
            sp500_price = sp500_history.get(day)
            ndx_price = ndx_history.get(day)

            if sp500_price is None and ndx_price is None:
                skipped += 1
                continue

            if sp500_price is None:
                sp500_price = float(row["sp500_price"] or 0.0)
            if ndx_price is None:
                ndx_price = float(row["ndx_price"] or 0.0)

            roi_sp500 = round(sp500_price / sp500_base, 9) if sp500_base and sp500_price else 1.0
            roi_ndx   = round(ndx_price   / ndx_base,   9) if ndx_base   and ndx_price   else 1.0

            conn.execute(
                """
                UPDATE portfolio
                SET sp500_price = ?, roi_sp500 = ?, ndx_price = ?, roi_ndx = ?
                WHERE date = ?
                """,
                (sp500_price, roi_sp500, ndx_price, roi_ndx, day),
            )
            updated += 1

    total_ms = (time.time() - t0) * 1000
    log_execution(
        "sync_benchmark_history",
        total_ms,
        True,
        f"{updated} portfolio row(s) updated, {skipped} skipped",
    )
    logger.info("Updated %d portfolio row(s); skipped %d (%.0f ms)", updated, skipped, total_ms)


if __name__ == "__main__":
    main()
