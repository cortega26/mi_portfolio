"""
constants.py — Shared constants across all modules.

Single source of truth for values used in multiple places.
"""

# Yahoo Finance uses different naming for some tickers.
# e.g. Google Sheets / IBKR use "BRK.B" but yfinance requires "BRK-B".
TICKER_MAP: dict[str, str] = {
    "BRK.B": "BRK-B",
}
