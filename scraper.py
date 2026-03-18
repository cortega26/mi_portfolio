"""
scraper.py — Fetch live prices from Yahoo Finance via yfinance.
Replaces both GOOGLEFINANCE() and the web scraping column in the Datos sheet.

Fallback chain for live prices:
  1. yfinance (fast_info / 1-day history)
  2. Google Sheets published CSV  (optional; configured via data_sources.google_sheets_prices_url)

Fallback chain for benchmark prices (S&P 500 / NASDAQ-100):
  1. yfinance
  2. Stooq CSV download
"""

import time
import logging
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from typing import Optional
import pandas as pd
import requests
import yfinance as yf

from constants import TICKER_MAP

logger = logging.getLogger(__name__)


def normalize(ticker: str) -> str:
    return TICKER_MAP.get(ticker, ticker)


def fetch_price(ticker: str) -> Optional[float]:
    """Fetch the latest price for a single ticker. Returns None on failure."""
    yticker = normalize(ticker)
    try:
        t = yf.Ticker(yticker)
        price = t.fast_info.last_price
        if price and price > 0:
            return round(float(price), 2)
        # Fallback: last close from 1d history
        hist = t.history(period="1d", interval="1m")
        if not hist.empty:
            return round(float(hist["Close"].iloc[-1]), 2)
        return None
    except Exception as e:
        logger.error("Failed to fetch %s: %s", ticker, e)
        return None


def fetch_prices(
    tickers: list[str],
    delay: float = 0.15,
    gsheets_url: str = "",
) -> dict[str, Optional[float]]:
    """
    Fetch prices for a list of tickers via yfinance.
    Returns dict: { ticker: price | None }
    Adds a small delay between requests to avoid rate-limiting.

    If gsheets_url is provided, any tickers that yfinance could not fetch
    are retried against the published Google Sheets CSV.
    """
    results = {}
    for ticker in tickers:
        results[ticker] = fetch_price(ticker)
        if delay:
            time.sleep(delay)
    fetched = sum(1 for v in results.values() if v is not None)
    logger.info("Fetched %d/%d prices via yfinance", fetched, len(tickers))

    # GSheets fallback for tickers that yfinance could not resolve
    missing = [t for t, p in results.items() if p is None]
    if missing and gsheets_url:
        logger.info("Trying GSheets fallback for %d ticker(s): %s", len(missing), missing)
        gs_prices = fetch_prices_from_gsheets(gsheets_url, missing)
        for t, p in gs_prices.items():
            if p is not None:
                results[t] = p

    return results


def fetch_benchmark_prices(sp500_ticker: str = "^GSPC",
                           ndx_ticker: str = "^NDX") -> dict[str, Optional[float]]:
    """Fetch S&P 500 and NASDAQ-100 index prices for ROI tracking.

    Falls back to Stooq if yfinance returns None for either index.
    """
    sp500 = fetch_price(sp500_ticker)
    ndx   = fetch_price(ndx_ticker)

    if sp500 is None or ndx is None:
        logger.warning(
            "yfinance returned None for benchmark(s) — trying Stooq fallback "
            "(sp500=%s, ndx=%s)", sp500, ndx
        )
        stooq = fetch_benchmark_prices_stooq(sp500_ticker, ndx_ticker)
        sp500 = sp500 if sp500 is not None else stooq.get("sp500")
        ndx   = ndx   if ndx   is not None else stooq.get("ndx")

    return {"sp500": sp500, "ndx": ndx}


def fetch_benchmark_prices_stooq(
    sp500_ticker: str = "^GSPC",
    ndx_ticker: str = "^NDX",
) -> dict[str, Optional[float]]:
    """Download the most-recent close for S&P 500 and NASDAQ-100 from Stooq.

    Stooq uses lowercase symbols, e.g. '^gspc', '^ndx'.
    Returns {"sp500": float|None, "ndx": float|None}.
    """
    def _latest_close(symbol: str) -> Optional[float]:
        url = f"https://stooq.com/q/d/l/?s={symbol.lower()}&i=d"
        try:
            resp = requests.get(url, timeout=15)
            resp.raise_for_status()
            text = resp.text.strip()
            if not text or text.startswith("No data"):
                return None
            df = pd.read_csv(StringIO(text), parse_dates=["Date"])
            if "Close" not in df.columns or df.empty:
                return None
            df = df.dropna(subset=["Date", "Close"])
            df = df.sort_values("Date")
            return round(float(df["Close"].iloc[-1]), 4)
        except Exception as exc:
            logger.warning("Stooq fallback failed for %s: %s", symbol, exc)
            return None

    return {
        "sp500": _latest_close(sp500_ticker),
        "ndx":   _latest_close(ndx_ticker),
    }


def fetch_prices_from_gsheets(
    url: str,
    tickers: list[str],
) -> dict[str, Optional[float]]:
    """Read live prices from a Google Sheets CSV published to the web.

    The sheet must have at least two columns:
      - First  column: ticker symbol  (header: 'Ticker' or 'ticker' or 'Symbol')
      - Second column: current price   (header: 'Price', 'Precio', 'Last', 'Close')

    Returns {ticker: price | None}.
    """
    result: dict[str, Optional[float]] = {t: None for t in tickers}
    if not url:
        return result
    try:
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
        df = pd.read_csv(StringIO(resp.text))

        # Normalise column names
        df.columns = [c.strip() for c in df.columns]
        ticker_col = next(
            (c for c in df.columns if c.lower() in ("ticker", "symbol", "accion", "acción")),
            None,
        )
        price_col = next(
            (c for c in df.columns if c.lower() in ("price", "precio", "last", "close", "ultimo")),
            None,
        )
        if ticker_col is None or price_col is None:
            logger.warning(
                "Google Sheets CSV missing expected columns. Found: %s", list(df.columns)
            )
            return result

        df[ticker_col] = df[ticker_col].astype(str).str.strip()
        ticker_set = set(tickers)
        for _, row in df.iterrows():
            t = row[ticker_col]
            if t in ticker_set:
                try:
                    val = float(str(row[price_col]).replace(",", "."))
                    if val > 0:
                        result[t] = round(val, 2)
                except (ValueError, TypeError):
                    pass

        fetched = sum(1 for v in result.values() if v is not None)
        logger.info("GSheets fallback: fetched %d/%d prices", fetched, len(tickers))
    except Exception as exc:
        logger.warning("Google Sheets price fetch failed: %s", exc)

    return result


def fetch_historical_prices(
    tickers: list[str],
    start_date: date,
    end_date: date,
    delay: float = 0.15,
) -> dict[str, dict[date, float]]:
    """
    Fetch daily close prices for a date range, inclusive.
    Returns {ticker: {trading_date: close_price}}.
    """
    results: dict[str, dict[date, float]] = {ticker: {} for ticker in tickers}
    range_end = end_date + timedelta(days=1)

    for ticker in tickers:
        yticker = normalize(ticker)
        try:
            # auto_adjust=True ensures prices are split-adjusted (F-02).
            # NOTE: if using a pre-existing parquet cache built with auto_adjust=False,
            # regenerate it to avoid mixing adjusted and unadjusted prices.
            hist = yf.Ticker(yticker).history(
                start=start_date.isoformat(),
                end=range_end.isoformat(),
                interval="1d",
                auto_adjust=True,
            )
            if hist.empty:
                continue

            closes = hist["Close"].dropna()
            for idx, value in closes.items():
                trading_date = idx.date() if hasattr(idx, "date") else idx
                price = float(value)
                if price > 0:
                    results[ticker][trading_date] = round(price, 2)
        except Exception as e:
            logger.error(
                "Failed to fetch historical prices for %s (%s to %s): %s",
                ticker, start_date, end_date, e
            )
        if delay:
            time.sleep(delay)

    fetched = sum(len(days) for days in results.values())
    logger.info(
        "Fetched %d historical closes across %d ticker(s) for %s..%s",
        fetched, len(tickers), start_date, end_date
    )
    return results


def fetch_historical_prices_from_parquet(
    parquet_path: str,
    tickers: list[str],
    start_date: date,
    end_date: date,
) -> dict[str, dict[date, float]]:
    """
    Load daily close prices from a parquet cache with yfinance-style
    MultiIndex columns, e.g. ('Close', 'AAPL').
    """
    results: dict[str, dict[date, float]] = {ticker: {} for ticker in tickers}
    if not parquet_path:
        return results

    path = Path(parquet_path).expanduser()
    if not path.exists():
        logger.warning("Historical parquet not found: %s", path)
        return results

    try:
        df = pd.read_parquet(path)
    except Exception as e:
        logger.error("Failed to read historical parquet %s: %s", path, e)
        return results

    if not isinstance(df.index, pd.DatetimeIndex):
        logger.warning("Historical parquet %s has unsupported index type", path)
        return results

    window = df.loc[(df.index >= pd.Timestamp(start_date)) & (df.index <= pd.Timestamp(end_date))]
    if window.empty:
        return results

    for ticker in tickers:
        column = None
        for candidate in (ticker, normalize(ticker)):
            for field in ("Close", "Adj Close"):
                key = (field, candidate)
                if key in window.columns:
                    column = key
                    break
            if column:
                break

        if not column:
            continue

        series = pd.to_numeric(window[column], errors="coerce").dropna()
        for idx, value in series.items():
            price = float(value)
            if price > 0:
                results[ticker][idx.date()] = round(price, 2)

    fetched = sum(len(days) for days in results.values())
    logger.info(
        "Loaded %d parquet historical closes across %d ticker(s) for %s..%s",
        fetched, len(tickers), start_date, end_date
    )
    return results
