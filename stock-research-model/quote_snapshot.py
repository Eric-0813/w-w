"""Reconcile reported US equity closes with an independent daily bar archive."""
from bisect import bisect_right
from datetime import datetime, timedelta
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from historical_prices import Prices
from source_audit import date_or_none


LISTINGS = {
    "NYSE": {"NYQ"},
    "NASDAQ": {"NMS", "NGM", "NCM", "NAS"},
    "AMEX": {"ASE"},
    "NYSEAMERICAN": {"ASE"},
}
FIELDS = ("listing", "close", "currency", "share_basis", "total_return")
MAX_RESPONSE = 2_000_000


def available(value):
    return type(value) in (int, float) and abs(value) <= 1e20 and isfinite(value)


def comparison(reported, observed, tolerance, **metadata):
    if observed is None:
        return dict(status="unavailable", **metadata)
    if not available(reported):
        return dict(status="unavailable", observed=observed, **metadata)
    return dict(status="matched" if abs(reported - observed) <= tolerance else "different",
                reported=reported, observed=observed, **metadata)


class QuoteSnapshots:
    """Read local Yahoo raw daily charts and optionally add a verified cache snapshot."""

    def __init__(self, cache_dir, *, allow_network=False):
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.allow_network = allow_network
        self._responses = {}

    def _snapshot(self, symbol, requested):
        key = (symbol, requested)
        if key in self._responses:
            return self._responses[key]
        price_page = f"https://finance.yahoo.com/quote/{symbol}/history/"
        chart_url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        query = urlencode({"interval": "1d", "range": "2y", "events": "div,splits", "includePrePost": "false"})
        default = (None, None, dict(source=price_page, status="unavailable", reason="daily_vendor_bars_unavailable"))
        files = []
        if self.cache_dir is not None:
            archived = sorted((self.cache_dir / "archive").glob(f"price-{symbol}-*.json"), reverse=True)
            files = [self.cache_dir / f"price-{symbol}.json", *archived]
        best = default
        for file in files:
            try:
                snapshot = self._decode(file.read_bytes(), price_page, "cache")
            except (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError):
                continue
            if best is default or snapshot[0].days[-1] > best[0].days[-1]:
                best = snapshot
            if requested in snapshot[0].days and snapshot[0].raw(requested) is not None:
                best = snapshot
                break
        if self.allow_network and (best is default or best[0].raw(requested) is None):
            try:
                request = Request(f"{chart_url}?{query}", headers={"Accept": "application/json", "User-Agent": "StockResearch/1.0"})
                with urlopen(request, timeout=8) as response:
                    body = response.read(MAX_RESPONSE + 1)
                downloaded = self._decode(body, price_page, "network")
            except (OSError, URLError, ValueError, KeyError, TypeError, OverflowError, AttributeError):
                pass
            else:
                if downloaded[1].get("symbol") == symbol:
                    self._store(symbol, body, downloaded)
                if best is default or downloaded[0].raw(requested) is not None:
                    best = downloaded
        self._responses[key] = best
        return best

    @staticmethod
    def _decode(payload, source, read_from):
        if len(payload) > MAX_RESPONSE:
            raise ValueError("Daily chart exceeds the cache size limit")
        chart = json.loads(payload)
        bars = Prices(chart)
        metadata = chart["chart"]["result"][0]["meta"]
        return bars, metadata, dict(
            source=source, status="ready", read_from=read_from, snapshot_sha256=sha256(payload).hexdigest(),
            data_from=bars.days[0].isoformat(), data_through=bars.days[-1].isoformat(), issues=bars.issues,
        )

    def _store(self, symbol, payload, snapshot):
        if self.cache_dir is None:
            return
        archive = self.cache_dir / "archive"
        meta = snapshot[2]
        filename = f"price-{symbol}-{meta['data_through']}-{meta['snapshot_sha256'][:12]}.json"
        try:
            archive.mkdir(parents=True, exist_ok=True)
            target = archive / filename
            if not target.exists():
                with NamedTemporaryFile(dir=archive, prefix="quote-", delete=False) as output:
                    draft = Path(output.name)
                    try:
                        output.write(payload)
                        output.close()
                        draft.replace(target)
                    finally:
                        draft.unlink(missing_ok=True)
        except OSError:
            # Read-only or unavailable cache does not invalidate a downloaded bar.
            pass

    def get(self, row, cutoff):
        checks = {field: {"status": "unavailable"} for field in FIELDS}
        ticker = row.get("ticker")
        listing, _, symbol = (ticker.upper() if isinstance(ticker, str) else "").partition(":")
        listing = re.sub("[^A-Z]", "", listing)
        symbol = symbol.replace(".", "-")
        close_day = date_or_none(row.get("close_date"))
        if isinstance(cutoff, datetime):
            cutoff = cutoff.date()
        if listing not in LISTINGS or not re.fullmatch(r"[A-Z0-9]{1,12}(?:-[A-Z0-9]{1,5})?", symbol):
            return dict(checks, status="unavailable", reason="listing_outside_us_equity_coverage")
        if close_day is None or close_day > cutoff:
            return dict(checks, status="unavailable", reason="close_outside_as_of_date")

        prices, metadata, audit = self._snapshot(symbol, close_day)
        if prices is None:
            return dict(checks, **audit)
        exchange = metadata.get("exchangeName")
        reported_type = metadata.get("instrumentType")
        vendor_symbol = metadata.get("symbol")
        status = "unavailable"
        if all((exchange, vendor_symbol, reported_type)):
            status = "matched" if (
                vendor_symbol == symbol and exchange in LISTINGS[listing] and reported_type == "EQUITY"
            ) else "different"
        checks["listing"] = dict(status=status, vendor_symbol=vendor_symbol, vendor_exchange=exchange,
                                 vendor_instrument_type=reported_type)
        if status != "matched":
            return dict(checks, **audit)

        currency = row.get("quote_currency")
        checks["currency"] = dict(
            status=("matched" if currency == prices.currency else "different") if currency else "unavailable",
            reported=currency, observed=prices.currency,
        )
        if checks["currency"]["status"] != "matched":
            return dict(checks, **audit)
        close = prices.raw(close_day)
        checks["close"] = comparison(row.get("close"), close, max(0.00501, (close or 0) * 1e-7),
                                     date=close_day.isoformat(), regular_session=True)
        shares_day = date_or_none(row.get("shares_date"))
        if close is not None and shares_day is not None and prices.days[0] <= shares_day:
            # A known split invalidates the original share-count basis. An
            # unconfirmed adjustment is an evidence gap. The chart alone does
            # not verify an ADR ratio or the issuance/ownership share class.
            split = any(shares_day < event <= close_day for event in prices._splits)
            if shares_day > close_day or split:
                checks["share_basis"] = dict(status="different", reason="share_count_date_or_confirmed_split")
            elif row.get("share_basis_matches") is True and prices.share_basis_ok(shares_day, close_day):
                checks["share_basis"] = dict(status="matched", scope="chart_split_basis_only")

        if row.get("return_currency") == prices.currency:
            anniversary = close_day - timedelta(days=365)
            index = bisect_right(prices.days, anniversary) - 1
            if index >= 0:
                start = prices.days[index]
                end_price = prices.adjusted(close_day)
                if end_price is not None and (anniversary - start).days <= 7 and prices.returns_ok(start, close_day):
                    observed = 100 * (end_price / prices.adjusted(start) - 1)
                    checks["total_return"] = comparison(row.get("total_return"), observed, 0.25,
                                                        from_date=start.isoformat(), date=close_day.isoformat(),
                                                        currency=prices.currency)
        return dict(checks, **audit)
