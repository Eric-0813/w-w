"""Rebuild the fundamentals known before each signal day from SEC Company Facts."""
from collections import defaultdict
from datetime import date
from functools import lru_cache
from typing import NamedTuple, Optional

FLOW_TAGS = {
    "ocf": ("NetCashProvidedByUsedInOperatingActivities",),
    "continuing_ocf": ("NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",),
    "discontinued_ocf": ("CashProvidedByUsedInOperatingActivitiesDiscontinuedOperations",),
    "capex": ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireOtherPropertyPlantAndEquipment",
              "PaymentsToAcquireProductiveAssets", "PaymentsToAcquireOtherProductiveAssets"),
    "earnings": ("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"),
    "sales": ("RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet", "Revenues",
              "RevenueFromContractWithCustomerIncludingAssessedTax"),
    "operating_income": ("OperatingIncomeLoss",),
    "da": ("DepreciationDepletionAndAmortization", "DepreciationAndAmortization"),
    "depreciation": ("Depreciation",),
    "amortization": ("AdjustmentForAmortization", "AmortizationOfIntangibleAssets"),
    "pretax": ("IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
               "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"),
    "interest": ("InterestExpense", "InterestExpenseNonoperating", "InterestAndDebtExpense", "InterestExpenseDebt",
                 "InterestExpenseBorrowings"),
}
BALANCE_TAGS = {
    "cash": ("CashAndCashEquivalentsAtCarryingValue",),
    "long_debt": ("LongTermDebtAndFinanceLeaseObligationsNoncurrent", "LongTermDebtAndCapitalLeaseObligations",
                  "LongTermDebtNoncurrent"),
    "current_debt": ("DebtCurrent",),
    "current_portion": ("LongTermDebtAndFinanceLeaseObligationsCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent",
                        "LongTermDebtCurrent"),
    "short_borrowings": ("ShortTermBorrowings", "ShortTermDebtCurrent"),
}
SHARES = "EntityCommonStockSharesOutstanding"
MILLION = 1_000_000


class Fact(NamedTuple):
    start: Optional[date]
    end: date
    filed: date
    value: int
    accession: str


class Fundamentals:
    """Use USD reports, original 10-K/10-Q and full-size outstanding shares."""

    def __init__(self, companyfacts):
        self.cik = int(companyfacts["cik"])
        self.facts = defaultdict(lambda: defaultdict(list))
        self.windows = defaultdict(list)
        self.reports = {}
        taxonomy = companyfacts["facts"]
        tags = {tag for group in (*FLOW_TAGS.values(), *BALANCE_TAGS.values()) for tag in group}
        for tag in tags | {SHARES}:
            namespace, unit = ("dei", "shares") if tag == SHARES else ("us-gaap", "USD")
            raw = taxonomy.get(namespace, {}).get(tag, {}).get("units", {}).get(unit, [])
            for item in raw:
                if item.get("form") not in {"10-K", "10-Q"}:
                    continue
                start = date.fromisoformat(item["start"]) if "start" in item else None
                end, filed = (date.fromisoformat(item[key]) for key in ("end", "filed"))
                if end > filed:
                    continue
                fact = Fact(start, end, filed, item["val"], item["accn"])
                self.facts[tag][(start, end)].append(fact)
                if tag in (*FLOW_TAGS["ocf"], *FLOW_TAGS["continuing_ocf"], *FLOW_TAGS["sales"]) and start:
                    if not 70 <= (end - start).days <= 400:
                        continue
                    if fact not in self.windows[start, end]:
                        self.windows[start, end].append(fact)
                    prior = self.reports.get(fact.accession)
                    if prior is None or (end, -start.toordinal()) > (prior.end, -prior.start.toordinal()):
                        self.reports[fact.accession] = fact

    def _url(self, fact):
        base = f"https://www.sec.gov/Archives/edgar/data/{self.cik}/{fact.accession.replace('-', '')}"
        return f"{base}/{fact.accession}-index.htm"

    @staticmethod
    def _known(facts, day):
        return max((f for f in facts if f.filed < day), key=lambda f: (f.filed, f.accession), default=None)

    def _preceding_year(self, start, end, day):
        candidates = [(s, e) for (s, e), facts in self.windows.items()
                      if 350 <= (start - s).days <= 380 and 350 <= (end - e).days <= 380
                      and abs((e - s).days - (end - start).days) <= 14 and self._known(facts, day)]
        return min(candidates, key=lambda window: (
            abs((end - window[1]).days - 365) + abs((start - window[0]).days - 365),
            abs((end - start).days - (window[1] - window[0]).days),
        ), default=None)

    @lru_cache(maxsize=256)
    def _trailing_window(self, window, day):
        start, end = window
        if 330 <= (end - start).days <= 400:
            return (window,)
        prior_ytd = self._preceding_year(start, end, day)
        prior_annual = [(s, e) for (s, e), facts in self.windows.items()
                        if (start - e).days == 1 and 330 <= (e - s).days <= 400 and self._known(facts, day)]
        if prior_ytd and prior_annual:
            annual = min(prior_annual, key=lambda pair: abs((pair[1] - pair[0]).days - 365))
            if abs((prior_ytd[0] - annual[0]).days) <= 7:
                return window, annual, prior_ytd
        return ()

    def _flow(self, metric, window, day):
        periods = self._trailing_window(window, day)
        if not periods:
            return None, []
        for tag in FLOW_TAGS[metric]:
            facts = [self._known(self.facts[tag].get(key, ()), day) for key in periods]
            if all(facts):
                amount = facts[0].value
                if len(facts) == 3:
                    amount += facts[1].value - facts[2].value
                return amount, facts
        return None, []

    def _balance(self, metric, end, day):
        for tag in BALANCE_TAGS[metric]:
            fact = self._known(self.facts[tag].get((None, end), ()), day)
            if fact:
                return fact
        return None

    def at(self, signal_day):
        report = max((f for f in self.reports.values() if f.filed < signal_day),
                     key=lambda f: (f.end, f.filed, -f.start.toordinal()), default=None)
        if report is None or (signal_day - report.end).days > 220:
            return None
        window = report.start, report.end
        inputs, provenance = {}, [report]
        for metric in FLOW_TAGS:
            inputs[metric], facts = self._flow(metric, window, signal_day)
            provenance.extend(facts)
        if inputs["ocf"] is None and None not in (inputs["continuing_ocf"], inputs["discontinued_ocf"]):
            inputs["ocf"] = inputs["continuing_ocf"] + inputs["discontinued_ocf"]
        prior = self._preceding_year(*window, signal_day)
        prior_sales, facts = self._flow("sales", prior, signal_day) if prior else (None, [])
        provenance.extend(facts)
        growth = (100 * (inputs["sales"] / prior_sales - 1)
                  if inputs["sales"] is not None and prior_sales is not None and prior_sales > 0 else None)
        balances = {metric: self._balance(metric, report.end, signal_day) for metric in BALANCE_TAGS}
        cash, long_debt = balances["cash"], balances["long_debt"]
        current = ([balances["current_debt"]] if balances["current_debt"] else
                   [balances["current_portion"], balances["short_borrowings"]])
        debt = None
        if cash and long_debt:
            debt = long_debt.value + sum(f.value for f in current if f) - cash.value
            provenance.extend(f for f in [cash, long_debt, *current] if f)
        op_income, da = inputs["operating_income"], inputs["da"]
        if da is None and None not in (inputs["depreciation"], inputs["amortization"]):
            da = inputs["depreciation"] + inputs["amortization"]
        if op_income is None and None not in (inputs["pretax"], inputs["interest"]):
            op_income = inputs["pretax"] + inputs["interest"]
        ebitda = op_income + da if op_income is not None and da is not None else None
        shares = max((fact for (start, end), facts in self.facts[SHARES].items() for fact in facts
                      if start is None and 0 < (signal_day - end).days <= 366
                      and fact.filed < signal_day and fact.value > 0),
                     key=lambda f: (f.end, f.filed, f.accession), default=None)
        numerators = {key: inputs[key] for key in ("ocf", "capex", "earnings")}
        numerators.update(ebitda=ebitda, net_debt=debt, shares_m=shares.value if shares else None)
        result = {name: value / MILLION if value is not None else None for name, value in numerators.items()}
        freshest = max(provenance, key=lambda f: (f.filed, f == report))
        return dict(result, growth=growth, period_end=str(report.end), published_on=str(freshest.filed),
                    shares_date=str(shares.end) if shares else "", shares_available_on=str(shares.filed) if shares else "",
                    filing=self._url(freshest), share_filing=self._url(shares) if shares else "")
