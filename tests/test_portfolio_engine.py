"""
tests/test_portfolio_engine.py — Unit tests for portfolio_engine.py

Covers:
  - project_portfolio_totals: anchor day, interpolation, carry-forward, empty states
"""

from datetime import date, timedelta
import pytest

from portfolio_engine import PortfolioState, project_portfolio_totals


def _state(day: date, cash: float, total: float, saldos: dict) -> PortfolioState:
    return PortfolioState(
        trading_day=day,
        cash_balance=cash,
        total_value=total,
        saldos=saldos,
    )


ANCHOR = date(2024, 1, 2)   # Tuesday
MID    = date(2024, 1, 3)   # Wednesday (between ANCHOR and OP2)
OP2    = date(2024, 1, 4)   # Thursday  (second operation day)


class TestProjectPortfolioTotals:

    def test_anchor_day_returns_exact_total(self):
        """On an operation day the exact workbook total is returned (no projection)."""
        state = _state(ANCHOR, cash=1000.0, total=5000.0, saldos={"AAPL": 4000.0})
        states = {ANCHOR: state}
        history = {"AAPL": {ANCHOR: 150.0, MID: 155.0}}

        totals = project_portfolio_totals([ANCHOR], states, history)

        assert totals[ANCHOR] == pytest.approx(5000.0)

    def test_interpolated_day(self):
        """Non-operation day: saldo is scaled by price ratio, cash carried flat."""
        state = _state(ANCHOR, cash=1000.0, total=5000.0, saldos={"AAPL": 4000.0})
        states = {ANCHOR: state}
        # AAPL goes from 100 → 110 (10% gain)
        history = {"AAPL": {ANCHOR: 100.0, MID: 110.0}}

        totals = project_portfolio_totals([ANCHOR, MID], states, history)

        expected_mid = 1000.0 + 4000.0 * (110.0 / 100.0)  # 1000 + 4400 = 5400
        assert totals[MID] == pytest.approx(expected_mid, rel=1e-4)

    def test_ticker_without_history_carries_forward_saldo(self):
        """If a ticker has no price history the original saldo is carried forward unchanged."""
        state = _state(ANCHOR, cash=500.0, total=1500.0, saldos={"TSLA": 1000.0})
        states = {ANCHOR: state}
        history = {}   # no history at all

        totals = project_portfolio_totals([ANCHOR, MID], states, history)

        # MID: cash=500, TSLA carry-forward=1000 → 1500
        assert totals[MID] == pytest.approx(1500.0)

    def test_empty_states_returns_empty(self):
        states = {}
        history = {"AAPL": {ANCHOR: 100.0}}

        totals = project_portfolio_totals([ANCHOR, MID], states, history)

        assert totals == {}

    def test_empty_trading_days_returns_empty(self):
        state = _state(ANCHOR, cash=1000.0, total=5000.0, saldos={"AAPL": 4000.0})
        states = {ANCHOR: state}
        history = {"AAPL": {ANCHOR: 100.0}}

        totals = project_portfolio_totals([], states, history)

        assert totals == {}

    def test_day_before_first_state_is_skipped(self):
        """Trading days before the first known state produce no entry (bisect returns -1)."""
        state = _state(ANCHOR, cash=1000.0, total=5000.0, saldos={})
        states = {ANCHOR: state}
        before = ANCHOR - timedelta(days=1)

        totals = project_portfolio_totals([before, ANCHOR], states, {})

        assert before not in totals
        assert ANCHOR in totals

    def test_multiple_states_uses_most_recent_anchor(self):
        """For a day between two operation days, the earlier state is used as anchor."""
        state1 = _state(ANCHOR, cash=0.0, total=4000.0, saldos={"AAPL": 4000.0})
        state2 = _state(OP2,   cash=0.0, total=5000.0, saldos={"AAPL": 5000.0})
        states = {ANCHOR: state1, OP2: state2}
        history = {"AAPL": {ANCHOR: 100.0, MID: 105.0, OP2: 110.0}}

        totals = project_portfolio_totals([ANCHOR, MID, OP2], states, history)

        # MID uses ANCHOR as anchor: 4000 * (105/100) = 4200
        assert totals[MID] == pytest.approx(4200.0, rel=1e-4)
        # OP2 is itself an operation day → exact total
        assert totals[OP2] == pytest.approx(5000.0)

    def test_zero_saldo_ticker_excluded(self):
        """Tickers with zero (or near-zero) saldo are excluded from projection."""
        state = _state(ANCHOR, cash=500.0, total=500.0,
                       saldos={"AAPL": 0.0, "MSFT": 1e-10})
        states = {ANCHOR: state}
        history = {"AAPL": {ANCHOR: 100.0, MID: 999.0},
                   "MSFT": {ANCHOR: 200.0, MID: 999.0}}

        totals = project_portfolio_totals([ANCHOR, MID], states, history)

        # Only cash carried; both saldos are effectively zero
        assert totals[MID] == pytest.approx(500.0)
