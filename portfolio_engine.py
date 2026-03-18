"""
portfolio_engine.py — Rebuild portfolio totals between operation days.

The original workbook stores end-of-day portfolio states only on rows where
operations were entered. For intervening trading days, the portfolio value
still changes because each ticker's market value ("Saldo") moves with price
while cash stays flat. This module projects those daily totals from the last
known workbook state using close-price ratios.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Optional

from openpyxl import load_workbook
from constants import TICKER_MAP
SUMMARY_HEADERS = {
    "Sub total Invertido",
    "Sub total Stocks",
    "Dividendos",
    "Sub-total Efecivo",    # original workbook spelling (typo)
    "Sub-total Efectivo",   # corrected spelling — accepted if workbook is fixed
    "Total",
}

# Both spellings of the cash column header are accepted so that a typo
# fix in the source workbook does not silently break cash_col detection
# (which would make load_portfolio_states return {} and blank the ROI chart).
_CASH_HEADER_VARIANTS = {"Sub-total Efecivo", "Sub-total Efectivo"}


@dataclass
class PortfolioState:
    trading_day: date
    cash_balance: float
    total_value: float
    saldos: dict[str, float]


def _norm_ticker(ticker: str) -> str:
    return TICKER_MAP.get(str(ticker).strip().upper(), str(ticker).strip().upper())


def _as_date(value) -> Optional[date]:
    if hasattr(value, "date"):
        return value.date()
    return None


def _as_float(value, default: float = 0.0) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    return default


def load_portfolio_states(workbook_path: str | Path) -> dict[date, PortfolioState]:
    """
    Load the final end-of-day state for each operation date from the workbook.

    If a date has multiple operation rows, the later row overwrites the earlier
    ones so the returned state matches the workbook's final total for that day.
    """
    path = Path(workbook_path).expanduser()
    if not path.exists():
        return {}

    wb = load_workbook(path, data_only=True, read_only=True)
    try:
        ws = wb["Stocks"]
        headers = [cell for cell in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]

        ticker_groups: list[tuple[str, int]] = []
        cash_col = total_col = None
        for idx, header in enumerate(headers, start=1):
            if header in _CASH_HEADER_VARIANTS:
                cash_col = idx
            elif header == "Total":
                total_col = idx
            elif (
                idx > 1
                and isinstance(header, str)
                and header
                and header not in SUMMARY_HEADERS
                and (idx - 2) % 4 == 0
            ):
                ticker_groups.append((_norm_ticker(header), idx))

        if cash_col is None or total_col is None:
            return {}

        states: dict[date, PortfolioState] = {}
        for row in ws.iter_rows(min_row=5, values_only=True):
            trading_day = _as_date(row[0])
            total_value = _as_float(row[total_col - 1], default=-1.0)
            if not trading_day or total_value < 0:
                continue

            saldos = {
                ticker: _as_float(row[start_col + 2])
                for ticker, start_col in ticker_groups
            }
            states[trading_day] = PortfolioState(
                trading_day=trading_day,
                cash_balance=_as_float(row[cash_col - 1]),
                total_value=round(total_value, 2),
                saldos=saldos,
            )

        return states
    finally:
        wb.close()


def _lookup_price(price_history: dict[date, float], day: date) -> Optional[float]:
    if day in price_history:
        return price_history[day]
    prior_days = [known_day for known_day in price_history if known_day <= day]
    if not prior_days:
        return None
    latest_day = max(prior_days)
    return price_history.get(latest_day)


def project_portfolio_totals(
    trading_days: list[date],
    states: dict[date, PortfolioState],
    close_history: dict[str, dict[date, float]],
) -> dict[date, float]:
    """
    Project total portfolio value for each requested trading day.

    For operation days we return the exact workbook total. For dates in between,
    we evolve each ticker's last known "Saldo" by the close-price ratio between
    the anchor operation day and the target day, while carrying cash forward.
    """
    if not trading_days or not states:
        return {}

    ordered_state_days = sorted(states)
    totals: dict[date, float] = {}

    for trading_day in trading_days:
        state_idx = bisect_right(ordered_state_days, trading_day) - 1
        if state_idx < 0:
            continue

        anchor_day = ordered_state_days[state_idx]
        state = states[anchor_day]
        if trading_day == anchor_day:
            totals[trading_day] = round(state.total_value, 2)
            continue

        total_value = state.cash_balance
        for ticker, saldo in state.saldos.items():
            if abs(saldo) < 1e-9:
                continue

            ticker_history = close_history.get(ticker, {})
            anchor_price = _lookup_price(ticker_history, anchor_day)
            target_price = _lookup_price(ticker_history, trading_day)
            if not anchor_price or not target_price:
                total_value += saldo
                continue

            total_value += saldo * (target_price / anchor_price)

        totals[trading_day] = round(total_value, 2)

    return totals
