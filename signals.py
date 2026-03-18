"""
signals.py — BUY/SELL signal detection logic.

Signal rules:
  BUY  when live_price <= last_op_price / threshold   (price dropped X% below last operation)
  SELL when live_price >= last_op_price * threshold   (price rose X% above last operation)

'last_op_price' is the price of the last executed transaction (buy or sell).
It is stored in the stocks table and auto-updated each time a signal fires,
so the next cycle's bands are calculated from the new operation price.

This mirrors the Google Sheets behavior exactly:
  e.g. SELL fires at $202 → $202 becomes the new reference → next BUY band = $202/threshold
"""

import logging
from datetime import date
from typing import Optional
from database import (
    get_all_stocks, save_price,
    save_signal_and_update_price,
    get_latest_price,
)

logger = logging.getLogger(__name__)

# Maximum allowed deviation from last_op_price before a price is rejected.
# Applied BEFORE saving to the prices table — protects both last_op_price and
# the prices table from yfinance parse errors (e.g. $0.01 returned when the
# real price is ~$180, or $600 on a $200 stock).
#
# Used as a multiplier:
#   lo = last_op_price / _MAX_PRICE_DEVIATION
#   hi = last_op_price * _MAX_PRICE_DEVIATION
#
# Must be > 1. 1.25 means ±25% from last_op_price — wide enough for any
# legitimate intraday move while rejecting order-of-magnitude parse errors.
_MAX_PRICE_DEVIATION = 1.25


def compute_bands(last_op_price: float, threshold: float) -> tuple[float, float]:
    """
    Returns (bottom, upper) threshold prices.
      bottom = BUY  fires when live_price <= bottom   (last_op / threshold)
      upper  = SELL fires when live_price >= upper    (last_op * threshold)
    """
    bottom = round(last_op_price / threshold, 4)
    upper  = round(last_op_price * threshold, 4)
    return bottom, upper


def detect_and_save(prices: dict[str, Optional[float]]) -> list[dict]:
    """
    Compare live prices against each stock's threshold bands.
    Saves price snapshots and any new signals to the DB.
    When a signal fires, updates last_op_price to the current price
    so the next cycle's bands are recalculated from that new reference.

    Returns list of signal dicts for the current run.
    """
    stocks      = get_all_stocks()
    new_signals = []

    for stock in stocks:
        ticker        = stock["ticker"]
        threshold     = stock["threshold"]
        last_op_price = stock["last_op_price"]
        stype         = stock["type"]

        live_price = prices.get(ticker)
        if live_price is None:
            logger.warning("No price for %s — skipping", ticker)
            continue

        # ── FIX F-02: Sanity check BEFORE saving to prices table ─────
        # Reject prices that deviate wildly from last_op_price. This guard
        # now runs before save_price() so that corrupt data (e.g. a yfinance
        # parse error returning $600 on a $200 stock) is never written to the
        # DB at all — neither last_op_price nor the prices snapshot.
        #
        # Only applied to stocks with a known last_op_price; watch stocks and
        # stocks without a reference price are always saved as-is.
        if last_op_price:
            lo = last_op_price / _MAX_PRICE_DEVIATION
            hi = last_op_price * _MAX_PRICE_DEVIATION
            if not (lo <= live_price <= hi):
                logger.error(
                    "REJECTED %s: price $%.4f is outside sanity range "
                    "[$%.4f, $%.4f] (last_op=$%.2f). "
                    "Skipping save and signal detection. Possible bad data from yfinance.",
                    ticker, live_price, lo, hi, last_op_price,
                )
                continue

        # ── Compute threshold bands ──────────────────────────────────
        bottom = upper = None
        if threshold and last_op_price:
            bottom, upper = compute_bands(last_op_price, threshold)

        # ── FIX F-01: Read PREVIOUS snapshot BEFORE saving current ──
        # get_latest_price must be called here, before save_price(), so that
        # the deduplication check below compares against the prior cycle's
        # price — not the row we are about to insert. The original code called
        # this AFTER save_price(), which always returned the just-inserted row,
        # making signal != prev_signal permanently False and suppressing every
        # signal unconditionally.
        prev = get_latest_price(ticker) if stype == "signal" else None

        # ── Save price snapshot ──────────────────────────────────────
        save_price(ticker, live_price, bottom, upper)

        # ── Signal detection: only 'signal' type stocks with a known last_op_price ──
        if stype != "signal" or not threshold or not last_op_price:
            continue

        signal = None
        triggered_at = None
        if live_price <= bottom:
            signal       = "BUY"
            triggered_at = bottom
        elif live_price >= upper:
            signal       = "SELL"
            triggered_at = upper

        if signal:
            # Avoid duplicate: check if same signal was already active last cycle.
            # prev was fetched BEFORE save_price() so it reflects the prior snapshot.
            prev_signal = _infer_last_signal(prev, bottom, upper) if prev else None

            if signal != prev_signal:
                # ── Atomic write: signal row + last_op_price update ──
                # Both writes share one SQLite connection/transaction so a
                # mid-write crash cannot leave last_op_price stale while a
                # signal row already exists (which would re-fire the same
                # signal on every subsequent cycle).
                signal_id = save_signal_and_update_price(
                    ticker, signal, live_price, triggered_at
                )
                logger.info(
                    "last_op_price updated: %s → $%.2f (was $%.2f)",
                    ticker, live_price, last_op_price
                )

                pct = (live_price / last_op_price - 1) * 100
                new_signals.append({
                    "id":            signal_id,
                    "ticker":        ticker,
                    "signal_type":   signal,
                    "price":         live_price,
                    "threshold":     triggered_at,
                    "last_op_price": last_op_price,
                    "pct_from_ref":  round(pct, 2),
                })
                logger.info(
                    "%s %s @ $%.2f  (band $%.2f, last_op $%.2f, %+.2f%%)",
                    signal, ticker, live_price, triggered_at, last_op_price, pct
                )

    return new_signals


def _infer_last_signal(prev_row,
                       bottom: Optional[float],
                       upper: Optional[float]) -> Optional[str]:
    """Derive what signal zone the previous price snapshot was in."""
    if prev_row is None or bottom is None or upper is None:
        return None
    p = prev_row["price"]
    if p <= bottom:
        return "BUY"
    if p >= upper:
        return "SELL"
    return None
