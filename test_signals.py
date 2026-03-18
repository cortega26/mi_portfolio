"""
tests/test_signals.py — Unit tests for signal detection logic.

Run with:
    pytest tests/test_signals.py -v

These tests use a temporary SQLite database so they never touch portfolio.db.
Set PORTFOLIO_DB env variable before importing database to redirect all DB
operations to the temp file.
"""
import os
import tempfile
import pytest
from datetime import date
from unittest.mock import patch, MagicMock


# ─── Redirect DB to a temp file before any project imports ───────────────────

@pytest.fixture(autouse=True, scope="session")
def temp_db():
    """Create a fresh temporary SQLite DB for the entire test session."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        tmp_path = f.name
    os.environ["PORTFOLIO_DB"] = tmp_path

    # Patch DB_PATH before any module-level import resolves it
    import importlib
    import database as db_module
    from pathlib import Path
    db_module.DB_PATH = Path(tmp_path)
    db_module.init_db()

    yield tmp_path

    os.unlink(tmp_path)


# ─── compute_bands ────────────────────────────────────────────────────────────

from signals import compute_bands

class TestComputeBands:
    def test_basic_symmetric_gap(self):
        bottom, upper = compute_bands(200.0, 1.02)
        assert bottom == round(200.0 / 1.02, 4)
        assert upper == round(200.0 * 1.02, 4)

    def test_buy_band_below_sell_band(self):
        bottom, upper = compute_bands(150.0, 1.05)
        assert bottom < 150.0
        assert upper > 150.0
        assert bottom < upper

    def test_threshold_one_means_no_gap(self):
        """threshold=1.0 means BUY == SELL == last_op_price — edge case."""
        bottom, upper = compute_bands(100.0, 1.0)
        assert bottom == 100.0
        assert upper == 100.0

    @pytest.mark.parametrize("price,threshold", [
        (50.0,  1.01),
        (500.0, 1.02),
        (1.0,   1.10),
        (9999.0, 1.005),
    ])
    def test_bottom_lt_price_lt_upper(self, price, threshold):
        bottom, upper = compute_bands(price, threshold)
        assert bottom < price < upper


# ─── _MAX_PRICE_DEVIATION guard ───────────────────────────────────────────────

class TestPriceDeviationGuard:
    """
    Regression test for the _MAX_PRICE_DEVIATION constant.
    A value of 3.0 (the old setting) was too loose and allowed yfinance
    parse errors to corrupt last_op_price.  The new value is 0.25.
    """

    def test_max_deviation_is_safe(self):
        from signals import _MAX_PRICE_DEVIATION
        # Must be expressed as a multiplier > 1 (e.g. 1.25 = ±25%)
        # The lo/hi formula is: lo = last_op / MAX, hi = last_op * MAX
        # A value < 1 would invert lo and hi, breaking the guard entirely.
        assert _MAX_PRICE_DEVIATION > 1.0, (
            f"_MAX_PRICE_DEVIATION={_MAX_PRICE_DEVIATION} must be > 1.0 "
            "(it is used as a multiplier: lo = price/MAX, hi = price*MAX)"
        )
        assert _MAX_PRICE_DEVIATION <= 1.50, (
            f"_MAX_PRICE_DEVIATION={_MAX_PRICE_DEVIATION} is dangerously large (>{50}% swing). "
            "Values above 1.50 allow yfinance parse errors to corrupt last_op_price."
        )

    def test_signal_rejected_on_bad_price(self):
        """
        A live price of $600 when last_op_price=$200 must be rejected as a
        likely parse error (3x deviation) — no signal should fire, and
        last_op_price must remain at $200.
        """
        import database as db
        db.upsert_stock("TSTSANITY", "signal", 1.02, None, None, last_op_price=200.0)

        prices = {"TSTSANITY": 600.0}  # 3x deviation — well outside ±25%, should be rejected

        from signals import detect_and_save
        signals = detect_and_save(prices)

        assert not any(s["ticker"] == "TSTSANITY" for s in signals), (
            "Signal fired on a price that is 3x last_op_price — sanity guard failed"
        )
        # Verify last_op_price was NOT updated
        stock = next(s for s in db.get_all_stocks() if s["ticker"] == "TSTSANITY")
        assert float(stock["last_op_price"]) == 200.0


# ─── detect_and_save ─────────────────────────────────────────────────────────

class TestDetectAndSave:
    def setup_method(self):
        """Insert clean test stocks before each test."""
        import database as db
        # signal stock: last_op=$100, threshold=1.02 → BUY≤$98.04, SELL≥$102.00
        db.upsert_stock("TSTBUY", "signal", 1.02, None, None, last_op_price=100.0)
        db.upsert_stock("TSTSELL", "signal", 1.02, None, None, last_op_price=100.0)
        db.upsert_stock("TSTNONE", "signal", 1.02, None, None, last_op_price=100.0)
        db.upsert_stock("TSTWATCH", "watch", 1.02, None, None, last_op_price=100.0)

    def test_buy_signal_fires_below_bottom(self):
        from signals import detect_and_save
        signals = detect_and_save({"TSTBUY": 97.0})  # below $98.04
        buy_signals = [s for s in signals if s["ticker"] == "TSTBUY"]
        assert len(buy_signals) == 1
        assert buy_signals[0]["signal_type"] == "BUY"

    def test_sell_signal_fires_above_upper(self):
        from signals import detect_and_save
        signals = detect_and_save({"TSTSELL": 103.0})  # above $102.00
        sell_signals = [s for s in signals if s["ticker"] == "TSTSELL"]
        assert len(sell_signals) == 1
        assert sell_signals[0]["signal_type"] == "SELL"

    def test_no_signal_in_neutral_zone(self):
        from signals import detect_and_save
        signals = detect_and_save({"TSTNONE": 100.0})  # exactly at last_op_price
        assert not any(s["ticker"] == "TSTNONE" for s in signals)

    def test_watch_stock_never_generates_signal(self):
        from signals import detect_and_save
        # Price far below bottom band — still no signal for watch type
        signals = detect_and_save({"TSTWATCH": 1.0})
        assert not any(s["ticker"] == "TSTWATCH" for s in signals)

    def test_no_signal_without_last_op_price(self):
        import database as db
        db.upsert_stock("TSTNOOP", "signal", 1.02, None, None, last_op_price=None)
        from signals import detect_and_save
        signals = detect_and_save({"TSTNOOP": 50.0})
        assert not any(s["ticker"] == "TSTNOOP" for s in signals)

    def test_last_op_price_updated_atomically_after_signal(self):
        """
        Regression: last_op_price must be updated in the same transaction as
        the signal row.  If it is not, the signal re-fires every cycle.
        """
        import database as db
        db.upsert_stock("TSTATOM", "signal", 1.02, None, None, last_op_price=100.0)

        from signals import detect_and_save
        detect_and_save({"TSTATOM": 97.0})  # triggers BUY

        stock = next(s for s in db.get_all_stocks() if s["ticker"] == "TSTATOM")
        # last_op_price must have been updated to the triggered price
        assert float(stock["last_op_price"]) == pytest.approx(97.0, abs=0.01), (
            "last_op_price was not updated after BUY signal — "
            "the signal will re-fire on every subsequent cycle"
        )

    def test_duplicate_signal_suppressed(self):
        """
        If a price is already in the BUY zone from the previous cycle,
        a second signal must NOT fire (deduplication logic).
        """
        import database as db
        db.upsert_stock("TSTDUP", "signal", 1.02, None, None, last_op_price=100.0)

        from signals import detect_and_save
        signals_first  = detect_and_save({"TSTDUP": 97.0})
        signals_second = detect_and_save({"TSTDUP": 97.0})  # same price, next cycle

        assert len([s for s in signals_first  if s["ticker"] == "TSTDUP"]) == 1
        assert len([s for s in signals_second if s["ticker"] == "TSTDUP"]) == 0, (
            "Duplicate signal fired — deduplication check failed"
        )


# ─── save_signal_and_update_price atomicity ──────────────────────────────────

class TestAtomicWrite:
    def test_signal_row_and_price_written_together(self):
        """Both signal row and updated last_op_price must be visible after one call."""
        import database as db
        db.upsert_stock("TSTATOM2", "signal", 1.02, None, None, last_op_price=200.0)

        signal_id = db.save_signal_and_update_price("TSTATOM2", "SELL", 205.0, 204.0)

        # Signal row must exist
        signals = db.get_recent_signals(limit=10)
        assert any(s["id"] == signal_id and s["ticker"] == "TSTATOM2" for s in signals)

        # last_op_price must be updated
        stock = next(s for s in db.get_all_stocks() if s["ticker"] == "TSTATOM2")
        assert float(stock["last_op_price"]) == pytest.approx(205.0, abs=0.01)


# ─── mark_signals_notified ────────────────────────────────────────────────────

class TestMarkSignalsNotified:
    def test_empty_list_is_noop(self):
        """mark_signals_notified([]) must not raise OperationalError."""
        from database import mark_signals_notified
        # Should not raise
        mark_signals_notified([])

    def test_marks_correct_ids(self):
        import database as db
        db.upsert_stock("TSTMARK", "signal", 1.02, None, None, last_op_price=50.0)
        sid = db.save_signal("TSTMARK", "BUY", 48.0, 49.0)
        db.mark_signals_notified([sid])
        pending = [s for s in db.get_pending_signals() if s["id"] == sid]
        assert len(pending) == 0, "Signal was not marked as notified"


# ─── prune helpers ────────────────────────────────────────────────────────────

class TestPruneHelpers:
    def test_prune_old_prices_returns_int(self):
        from database import prune_old_prices
        deleted = prune_old_prices(days_to_keep=9999)  # nothing old enough to delete
        assert isinstance(deleted, int)
        assert deleted >= 0

    def test_prune_execution_log_returns_int(self):
        from database import prune_execution_log
        deleted = prune_execution_log(days_to_keep=9999)
        assert isinstance(deleted, int)
        assert deleted >= 0
