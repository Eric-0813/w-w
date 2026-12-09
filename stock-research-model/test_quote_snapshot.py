"""Regression tests for the regular-session quote and split reconciliation."""
from datetime import date, datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import URLError

from quote_snapshot import QuoteSnapshots


def stamp(year, month, day, hour):
    return int(datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp())


def chart(*, partial=False, currency="USD", symbol="MD"):
    timestamps = [stamp(2025, 12, 8, 15), stamp(2026, 12, 7, 15), stamp(2026, 12, 8, 15)]
    bar_end = stamp(2026, 12, 8, 21)
    split = {"date": timestamps[-1], "numerator": 2, "denominator": 1, "splitRatio": "2:1"}
    meta = {"currency": currency, "symbol": symbol, "instrumentType": "EQUITY", "exchangeName": "NYQ",
            "exchangeTimezoneName": "America/New_York", "dataGranularity": "1d",
            "regularMarketTime": bar_end - 3600 if partial else bar_end,
            "currentTradingPeriod": {"regular": {"end": bar_end}}}
    record = {"meta": meta, "timestamp": timestamps, "events": {"splits": {"latest": split}},
              "indicators": {"quote": [{"close": [20, 30, 31]}], "adjclose": [{"adjclose": [20, 30, 31]}]}}
    return {"chart": {"result": [record]}}


class QuoteSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cache = Path(self.temp.name)
        self.prices = self.cache / "price-MD.json"
        self.cutoff = date(2026, 12, 8)
        self.row = {"ticker": "NYSE:MD", "close_date": "2026-12-08", "close": 31, "quote_currency": "USD",
                    "return_currency": "USD", "total_return": 55, "shares_date": "2026-12-07",
                    "share_basis_matches": True}

    def results(self, data, **overrides):
        self.prices.write_text(json.dumps(data))
        return QuoteSnapshots(self.cache).get(dict(self.row, **overrides), self.cutoff)

    def test_close_and_returns_reconcile_but_known_split_changes_share_basis(self):
        result = self.results(chart())
        self.assertEqual(result["listing"]["status"], "matched")
        self.assertEqual(result["close"]["status"], "matched")
        self.assertEqual(result["currency"]["status"], "matched")
        self.assertEqual(result["total_return"]["status"], "matched")
        self.assertEqual(result["share_basis"]["status"], "different")

    def test_historical_close_uses_nominal_price_before_split(self):
        result = self.results(chart(), close_date="2026-12-07", close=60)
        self.assertEqual(result["close"]["observed"], 60)
        self.assertEqual(result["close"]["status"], "matched")

    def test_conflicting_identity_or_currency_cannot_verify_prices(self):
        wrong_id = self.results(chart(symbol="FAKE"))
        self.assertEqual(wrong_id["listing"]["status"], "different")
        self.assertEqual(wrong_id["close"]["status"], "unavailable")
        wrong_ccy = self.results(chart(currency="CAD"))
        self.assertEqual(wrong_ccy["currency"]["status"], "different")
        self.assertEqual(wrong_ccy["close"]["status"], "unavailable")

    def test_unfinished_or_future_session_cannot_confirm_regular_close(self):
        unfinished = self.results(chart(partial=True))
        self.assertEqual(unfinished["close"]["status"], "unavailable")
        future = QuoteSnapshots(self.cache).get(self.row, date(2026, 12, 7))
        self.assertEqual(future["reason"], "close_outside_as_of_date")

    def test_network_failure_is_unavailable(self):
        with patch("quote_snapshot.urlopen", side_effect=URLError("network unavailable")):
            result = QuoteSnapshots(self.cache, allow_network=True).get(self.row, self.cutoff)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["close"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
