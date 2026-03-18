"""
tests/test_signals.py — Unit tests for signals.py

Covers:
  - compute_bands: basic cases and boundary values
  - detect_and_save: sanity check (F-01), deduplication, missing price skip
"""

import sys
import types
from unittest.mock import MagicMock, patch
from datetime import date

import pytest


# ─── Minimal stubs so signals.py can be imported without a real DB ──────────
_db_stub = types.ModuleType("database")
_db_stub.get_all_stocks         = MagicMock(return_value=[])
_db_stub.save_price             = MagicMock()
_db_stub.save_signal            = MagicMock(return_value=42)
_db_stub.get_latest_price       = MagicMock(return_value=None)
_db_stub.update_last_op_price   = MagicMock()
sys.modules.setdefault("database", _db_stub)

# constants.py is a real file — just import normally
import importlib
importlib.invalidate_caches()

from signals import compute_bands, detect_and_save, _MAX_PRICE_DEVIATION


# ─── compute_bands ───────────────────────────────────────────────────────────

class TestComputeBands:
    def test_basic(self):
        """Standard 1% threshold: bottom = ref/1.01, upper = ref*1.01"""
        bottom, upper = compute_bands(100.0, 1.01)
        assert bottom == pytest.approx(100.0 / 1.01, rel=1e-4)
        assert upper  == pytest.approx(100.0 * 1.01, rel=1e-4)

    def test_larger_threshold(self):
        bottom, upper = compute_bands(200.0, 1.05)
        assert bottom == pytest.approx(200.0 / 1.05, rel=1e-4)
        assert upper  == pytest.approx(200.0 * 1.05, rel=1e-4)

    def test_threshold_one_gives_equal_bands(self):
        """threshold=1.0 means bands equal last_op_price (never fires in practice)"""
        bottom, upper = compute_bands(150.0, 1.0)
        assert bottom == 150.0
        assert upper  == 150.0

    def test_precision(self):
        """Results rounded to 4 decimal places"""
        bottom, upper = compute_bands(123.456, 1.03)
        assert len(str(bottom).split(".")[-1]) <= 4
        assert len(str(upper).split(".")[-1]) <= 4


# ─── detect_and_save: F-01 sanity check ─────────────────────────────────────

class TestDetectAndSaveSanityCheck:
    """
    F-01: Prices that deviate wildly from last_op_price must be rejected
    so that a $0.01 yfinance parse-error cannot permanently corrupt last_op_price.
    """

    def _make_stock(self, ticker, last_op_price, threshold=1.01):
        return {
            "ticker":       ticker,
            "threshold":    threshold,
            "last_op_price": last_op_price,
            "type":         "signal",
        }

    def test_anomalous_low_price_rejected(self):
        """$0.01 when last_op=$180 exceeds the 3x deviation limit → no signal, no update"""
        stock = self._make_stock("AAPL", 180.0, 1.01)
        _db_stub.get_all_stocks.return_value = [stock]
        _db_stub.save_signal.reset_mock()
        _db_stub.update_last_op_price.reset_mock()

        result = detect_and_save({"AAPL": 0.01})

        _db_stub.save_signal.assert_not_called()
        _db_stub.update_last_op_price.assert_not_called()
        assert result == []

    def test_anomalous_high_price_rejected(self):
        """$10_000 when last_op=$180 (>3x) → no signal"""
        stock = self._make_stock("AAPL", 180.0, 1.01)
        _db_stub.get_all_stocks.return_value = [stock]
        _db_stub.save_signal.reset_mock()
        _db_stub.update_last_op_price.reset_mock()

        result = detect_and_save({"AAPL": 10_000.0})

        _db_stub.save_signal.assert_not_called()
        assert result == []

    def test_normal_buy_signal_accepted(self):
        """Price just below BUY band (within 3x range) → signal fires normally"""
        last_op = 180.0
        threshold = 1.01
        buy_band = last_op / threshold     # ≈178.21
        live_price = buy_band - 0.01       # just below BUY band

        stock = self._make_stock("AAPL", last_op, threshold)
        _db_stub.get_all_stocks.return_value = [stock]
        _db_stub.get_latest_price.return_value = None   # no previous price
        _db_stub.save_signal.reset_mock()
        _db_stub.save_signal.return_value = 1
        _db_stub.update_last_op_price.reset_mock()

        result = detect_and_save({"AAPL": live_price})

        _db_stub.save_signal.assert_called_once()
        _db_stub.update_last_op_price.assert_called_once_with("AAPL", live_price)
        assert len(result) == 1
        assert result[0]["signal_type"] == "BUY"
        assert "id" in result[0]

    def test_missing_price_skipped(self):
        """Ticker with None price is skipped without error"""
        stock = self._make_stock("TSLA", 200.0)
        _db_stub.get_all_stocks.return_value = [stock]
        _db_stub.save_price.reset_mock()

        result = detect_and_save({"TSLA": None})

        _db_stub.save_price.assert_not_called()
        assert result == []

    def test_sanity_boundary_just_inside(self):
        """Price exactly at 1/3 of last_op (not rejected, riding the boundary)"""
        last_op = 180.0
        # lo = 180 / 3 = 60, so 60.0 is at the boundary (not strictly <)
        stock = self._make_stock("AAPL", last_op, 1.01)
        buy_band = last_op / 1.01   # ≈178.21; 60 < 178.21, so it IS a BUY signal
        live_price = last_op / _MAX_PRICE_DEVIATION   # exactly at lo boundary

        _db_stub.get_all_stocks.return_value = [stock]
        _db_stub.get_latest_price.return_value = None
        _db_stub.save_signal.reset_mock()
        _db_stub.save_signal.return_value = 99
        _db_stub.update_last_op_price.reset_mock()

        # price == lo is NOT rejected (condition is strict: live_price < lo)
        result = detect_and_save({"AAPL": live_price})
        # 60.0 <= buy_band (178.21), so BUY fires; and it's >= lo (60.0), so not rejected
        _db_stub.save_signal.assert_called_once()
