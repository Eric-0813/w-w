"""Yahoo daily closes and the share basis used in historical valuations.

Yahoo's close is split-adjusted. Its adjusted close also reflects cash
distributions. Request daily bars and split events through the latest session
even if the backtest ends earlier, since later splits restate earlier closes.
"""
from bisect import bisect_left
from datetime import date, datetime
from math import isclose, isfinite, prod
from zoneinfo import ZoneInfo

# AT&T's WBD distribution had no split of AT&T's own common shares. Reversing
# Yahoo's reported factor reproduces the separately reported pre-distribution
# close to a cent. Keep the date excluded from total-return spans regardless.
# https://investors.att.com/stockholder-services/cost-basis-guide/worksheet/atandt-inc-wbd
# https://uk.investing.com/news/stock-market-news/premarket-prep-stock-of-the-day-att-2623705
KNOWN_DISTRIBUTIONS = {("T", date(2022, 4, 11)): (1.324, 24.14)}


def positive(value):
    return type(value) in (int, float) and isfinite(value) and value > 0


class Prices:
    """A daily price history in the listing's trading calendar and currency."""

    def __init__(self, chart_json):
        try:
            chart = chart_json["chart"]["result"][0]
            metadata = chart["meta"]
            timestamps = chart["timestamp"]
            closes = chart["indicators"]["quote"][0]["close"]
            adjusted = chart["indicators"]["adjclose"][0]["adjclose"]
            self.currency = metadata["currency"]
            timezone = ZoneInfo(metadata["exchangeTimezoneName"])
        except (IndexError, KeyError, TypeError) as error:
            raise ValueError("Yahoo chart is missing exchange metadata or daily closes") from error
        if metadata.get("dataGranularity") != "1d" or not (len(timestamps) == len(closes) == len(adjusted)):
            raise ValueError("Yahoo chart bars are not aligned daily data")

        session = metadata.get("currentTradingPeriod", {}).get("regular", {})
        regular_end, market_time = session.get("end"), metadata.get("regularMarketTime")
        incomplete = None
        if type(regular_end) is int and type(market_time) is int and market_time < regular_end:
            incomplete = datetime.fromtimestamp(regular_end, timezone).date()

        self._closes, self._adjusted = {}, {}
        for timestamp, close, total_return_close in zip(timestamps, closes, adjusted):
            if type(timestamp) is not int:
                raise ValueError("Yahoo chart contains an invalid daily timestamp")
            day = datetime.fromtimestamp(timestamp, timezone).date()
            if day == incomplete or not positive(total_return_close):
                continue
            if day in self._adjusted:
                raise ValueError("Yahoo chart contains multiple bars on one exchange date")
            self._adjusted[day] = total_return_close
            if positive(close):
                self._closes[day] = close

        self.days = sorted(self._adjusted)
        if not self.days:
            raise ValueError("Yahoo chart has no completed daily adjusted closes")
        # A truncated download cannot reconstruct nominal prices after Yahoo
        # retroactively applies a split whose event fell beyond our request.
        self._raw_available = type(market_time) is int and 0 <= (
            datetime.fromtimestamp(market_time, timezone).date() - self.days[-1]
        ).days <= 7
        self.issues = [] if self._raw_available else ["split history may end before the last market session"]

        self._splits, self._distributions, self._uncertain_dates = {}, {}, set()
        for event in chart.get("events", {}).get("splits", {}).values():
            timestamp = event.get("date")
            if type(timestamp) is not int:
                self._raw_available = False
                self.issues.append("split event has no valid exchange date")
                continue
            day = datetime.fromtimestamp(timestamp, timezone).date()
            if day <= self.days[0]:
                continue
            n, d = event.get("numerator"), event.get("denominator")
            factor = n / d if positive(n) and positive(d) else None
            # A spin-off can appear in the same Yahoo field with a fractional
            # ratio. Exclude ambiguous events rather than assume a share split.
            conventional = factor and (n == 1 or d == 1) and max(n, d) == int(max(n, d)) and n != d
            i = bisect_left(self.days, day)
            before = self._closes.get(self.days[i - 1])
            after = self._closes.get(day)
            known = KNOWN_DISTRIBUTIONS.get((metadata.get("symbol"), day))
            if known and factor and before and isclose(factor, known[0]) and abs(before * factor - known[1]) < 0.005:
                self._distributions[day] = factor
                continue
            if conventional and before and after and 0.65 <= after / before <= 1.5:
                if day not in self._splits or isclose(factor, self._splits[day]):
                    self._splits[day] = factor
                    continue
            self._uncertain_dates.add(day)
            self.issues.append(f"{day} unconfirmed share adjustment {event.get('splitRatio', '')}")

    def raw(self, day):
        """Reconstruct the nominal close in the share basis of that session."""
        close = self._closes.get(day)
        if close is None or not self._raw_available or any(day < event for event in self._uncertain_dates):
            return None
        adjustments = {**self._splits, **self._distributions}
        return close * prod(factor for event, factor in adjustments.items() if day < event)

    def adjusted(self, day):
        """Read the vendor's total-return-adjusted closing series."""
        return self._adjusted.get(day)

    def share_basis_ok(self, shares_day, price_day):
        """Check that disclosed shares and the nominal price share a split basis."""
        return shares_day <= price_day and not any(
            shares_day < event <= price_day for event in (*self._splits, *self._uncertain_dates)
        )

    def returns_ok(self, start, end):
        """Block return intervals that cross an ambiguous corporate action."""
        return start <= end and not any(
            start < event <= end for event in (*self._uncertain_dates, *self._distributions)
        )
