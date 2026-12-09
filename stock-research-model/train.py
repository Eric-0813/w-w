#!/usr/bin/env python3
"""Fit and test the stock analyzer's peer ranks using public US history."""
import argparse
import gzip
import hashlib
import json
import math
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from statistics import mean
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen

from analyze import FACTORS, assess
from historical_fundamentals import Fundamentals
from historical_prices import Prices

ROOT = Path(__file__).resolve().parent
GROUPS = {
    "medical_devices": {"MDT": 1613103, "ABT": 1800, "BSX": 885725, "SYK": 310764,
                        "BDX": 10795, "EW": 1099800, "ISRG": 1035267, "ZBH": 1136869},
    "large_pharma": {"JNJ": 200406, "MRK": 310158, "PFE": 78003, "BMY": 14272,
                     "ABBV": 1551152, "LLY": 59478, "AMGN": 318154, "GILD": 882095},
    "wireless_telecom": {"T": 732717, "VZ": 732712, "TMUS": 1283699, "USM": 821130},
}
PHASES = {"train": (2016, 2020), "validation": (2021, 2022), "test": (2023, 2025)}
WEEKLY_PHASES = {**PHASES, "train": (2011, 2020)}
MIN_TRAINING_OBSERVATIONS = 10_000
HOLDING_SESSIONS = 63
BASELINE = tuple(weight / 100 for _, weight in FACTORS.values())
FEATURES = tuple(FACTORS)
PRICE_QUERY = "period1=1262304000&period2={end}&interval=1d&includeAdjustedClose=true&events=div%2Csplits%2CcapitalGains"


def write_atomic(path, blob):
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as output:
        draft = Path(output.name)
        try:
            output.write(blob)
            output.close()
            draft.replace(path)
        finally:
            draft.unlink(missing_ok=True)


def read_asset(cache, name, url, download):
    path = cache / name
    if not path.exists() and download:
        headers = {"User-Agent": "Public equities research"}
        if name.startswith("price-"):
            headers["User-Agent"] = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
        with urlopen(Request(url, headers=headers), timeout=35) as response:
            blob = response.read()
        json.loads(blob)
        write_atomic(path, blob)
    blob = path.read_bytes()
    return json.loads(blob), hashlib.sha256(blob).hexdigest()


def load_universe(path):
    if path is None:
        return GROUPS
    payload = json.loads(path.read_text(encoding="utf-8"))
    groups = payload.get("universe", payload)
    ciks, tickers = set(), set()
    for sector, companies in groups.items():
        if not sector or not companies:
            raise ValueError("同行组缺失。")
        for ticker, cik in companies.items():
            if not re.fullmatch(r"[A-Z0-9]{1,12}(?:-[A-Z0-9]{1,5})?", ticker) or type(cik) is not int or cik <= 0:
                raise ValueError(f"证券身份格式不正确 {ticker}")
            if cik in ciks or ticker in tickers:
                raise ValueError(f"同一发行人出现多次 {ticker} / CIK {cik}")
            ciks.add(cik)
            tickers.add(ticker)
    return groups


def load_prices_and_financials(cache, download, universe=GROUPS):
    instruments, metadata, unavailable = {}, {}, {}
    today = datetime.now(timezone.utc).date()
    end = int(datetime(today.year, today.month, today.day, tzinfo=timezone.utc).timestamp())
    query = PRICE_QUERY.format(end=end)
    for group, companies in universe.items():
        for ticker, cik in companies.items():
            price_endpoint = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
            price_url = f"{price_endpoint}?{query}"
            sec_url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
            try:
                price_data, price_hash = read_asset(cache, f"price-{ticker}.json", price_url, download)
                facts, facts_hash = read_asset(cache, f"CIK-{ticker}.json", sec_url, download)
                prices, fundamentals = Prices(price_data), Fundamentals(facts)
                if int(facts["cik"]) != cik or price_data["chart"]["result"][0]["meta"]["symbol"] != ticker:
                    raise ValueError("证券身份不一致")
                if prices.currency != "USD":
                    raise ValueError("报价币种与财报币种不一致")
            except (OSError, ValueError, KeyError) as error:
                unavailable[ticker] = str(error)
                continue
            instruments[ticker] = group, prices, fundamentals
            metadata[ticker] = {
                "sector": group, "cik": cik, "price_endpoint": price_endpoint, "sec_url": sec_url,
                "price_sha256": price_hash, "sec_sha256": facts_hash, "days": len(prices.days),
                "first_price_day": prices.days[0], "last_price_day": prices.days[-1], "price_issues": prices.issues,
            }
    return instruments, metadata, unavailable


def quarters(calendar):
    """Buy at the next session's close and exit at the quarter's final close."""
    dates = defaultdict(list)
    for day in calendar:
        dates[day.year, (day.month - 1) // 3 + 1].append(day)
    for (year, quarter), sessions in sorted(dates.items()):
        phase = next((name for name, years in PHASES.items() if years[0] <= year <= years[1]), None)
        if phase is None or len(sessions) < 55:
            continue
        entry, exit_ = sessions[0], sessions[-1]
        last_month = quarter * 3
        if entry.month != last_month - 2 or entry.day > 7 or exit_.month != last_month or exit_.day < 24:
            continue
        index = bisect_right(calendar, entry) - 2
        if index >= 0:
            yield phase, calendar[index], entry, exit_


def weeks(calendar):
    """Sample each ISO week's last session and label the next 63 session return."""
    phase_by_year = {year: name for name, bounds in WEEKLY_PHASES.items()
                     for year in range(bounds[0], bounds[1] + 1)}
    for index, signal in enumerate(calendar[:-HOLDING_SESSIONS - 1]):
        entry = calendar[index + 1]
        if signal.isocalendar()[:2] == entry.isocalendar()[:2]:
            continue
        exit_ = calendar[index + 1 + HOLDING_SESSIONS]
        phase = phase_by_year.get(signal.year)
        if phase and phase == phase_by_year.get(exit_.year):
            yield phase, signal, entry, exit_


def signal_row(ticker, prices, fundamentals, signal, entry, exit_):
    finance = fundamentals.at(signal)
    start = signal - timedelta(days=365)
    i = bisect_right(prices.days, start) - 1
    price = prices.raw(signal)
    quote, buy, sell = (prices.adjusted(day) for day in (signal, entry, exit_))
    if not all((quote, buy, sell)) or not prices.returns_ok(entry, exit_):
        return None, "missing prices or ambiguous action in holding period"
    if finance is None:
        return None, "financial period unavailable"
    since = prices.days[i] if i >= 0 else None
    momentum = None
    if since and (start - since).days <= 7 and prices.returns_ok(since, signal):
        momentum = 100 * (quote / prices.adjusted(since) - 1)
    share_day = date.fromisoformat(finance["shares_date"]) if finance["shares_date"] else None
    share_match = bool(share_day and prices.share_basis_ok(share_day, signal))
    row = dict(finance, issuer_id=ticker, ticker=ticker, currency="USD", quote_currency=prices.currency,
               close_date=str(signal), close=price, available_on=finance["published_on"],
               quote=f"https://finance.yahoo.com/quote/{ticker}/history/", vendor_cap=None,
               total_return=momentum, return_currency=prices.currency, rank_exclusions=[], comparable=True,
               share_basis_matches=share_match)
    checked = assess(row, signal, "USD")
    factors = tuple(checked[-1])
    missing = [name for name, value in zip(FEATURES, factors) if value is None]
    if missing:
        return None, ", ".join(missing)
    assert date.fromisoformat(finance["published_on"]) < signal
    assert date.fromisoformat(finance["shares_available_on"]) < signal
    return (ticker, factors, sell / buy - 1, finance["published_on"], finance["filing"],
            finance["share_filing"], finance["period_end"]), ""


def rank(values):
    ordered = sorted(enumerate(values), key=lambda item: item[1])
    ranks = [0.0] * len(ordered)
    start = 0
    while start < len(ordered):
        end = start + 1
        while end < len(ordered) and math.isclose(ordered[start][1], ordered[end][1], abs_tol=1e-12, rel_tol=1e-10):
            end += 1
        average = (start + end - 1) / 2
        for position in range(start, end):
            ranks[ordered[position][0]] = average
        start = end
    return tuple(ranks)


def correlation(a, b):
    a_mean, b_mean = mean(a), mean(b)
    a_dev = tuple(value - a_mean for value in a)
    b_dev = tuple(value - b_mean for value in b)
    denominator = math.sqrt(sum(x*x for x in a_dev) * sum(y*y for y in b_dev))
    return sum(x*y for x, y in zip(a_dev, b_dev)) / denominator if denominator else 0.0


def make_panel(instruments, weekly=False):
    if weekly:
        if "MDT" not in instruments:
            raise ValueError("周频模型缺少统一交易日历所需的 MDT 历史行情。")
        sampling = weeks(instruments["MDT"][1].days)
    else:
        all_days = sorted(set().union(*(prices.days for _, prices, _ in instruments.values())))
        sampling = quarters(all_days)
    panel, skips = [], defaultdict(Counter)
    for phase, signal, entry, exit_ in sampling:
        sectors = defaultdict(list)
        for ticker, (sector, prices, fundamentals) in instruments.items():
            observation, reason = signal_row(ticker, prices, fundamentals, signal, entry, exit_)
            if reason:
                skips[ticker][reason] += 1
            else:
                sectors[sector].append(observation)
        for sector, rows in sectors.items():
            if len(rows) < 3:
                skips[sector]["sample dates with fewer than three complete issuers"] += 1
                continue
            if all(row[2] == rows[0][2] for row in rows):
                skips[sector]["sample dates with identical realized returns"] += 1
                continue
            panel.append(dict(phase=phase, sector=sector, signal=signal, entry=entry, exit=exit_, rows=rows))
    return panel, skips


def prepare(groups):
    prepared = []
    for group in groups:
        factors = [row[1] for row in group["rows"]]
        returns = tuple(row[2] for row in group["rows"])
        if min(returns) == max(returns):
            continue
        matrix = tuple(zip(*(rank(column) for column in zip(*factors))))
        prepared.append((group["entry"], group["sector"], matrix, returns, rank(returns)))
    return prepared


def weighted_scores(matrix, weights):
    quality, valuation, growth, leverage, momentum = weights
    return tuple(q * quality + v * valuation + g * growth + l * leverage + m * momentum
                 for q, v, g, l, m in matrix)


def evaluate(groups, weights, weekly=False):
    quarterly, sectors = defaultdict(list), defaultdict(list)
    for entry, sector, matrix, outcomes, outcomes_rank in groups:
        scores = weighted_scores(matrix, weights)
        highest = max(scores)
        top = [outcome for score, outcome in zip(scores, outcomes) if math.isclose(score, highest, abs_tol=1e-10)]
        ic = correlation(rank(scores), outcomes_rank)
        quarterly[entry].append((ic, mean(top) - mean(outcomes)))
        sectors[sector].append(ic)
    by_date = {day: {"rank_ic": mean(item[0] for item in rows),
                     "top_minus_peer_equal": mean(item[1] for item in rows)}
               for day, rows in sorted(quarterly.items())}
    period = "weeks" if weekly else "quarters"
    return {period: len(by_date), "peer_groups": len(groups), "issuers_observations": sum(len(item[2]) for item in groups),
            "rank_ic": mean(x["rank_ic"] for x in by_date.values()),
            "top_minus_peer_equal": mean(x["top_minus_peer_equal"] for x in by_date.values()),
            "by_sector": {sector: {period: len(series), "rank_ic": mean(series)}
                          for sector, series in sorted(sectors.items())},
            "by_week" if weekly else "by_quarter": {str(day): row for day, row in by_date.items()}}


def training_ic(groups, weights, per_date):
    # Midranks are centred at (n-1)/2, so centring the scores cancels
    # from the numerator against centred outcome ranks.
    value = 0.0
    for entry, _, matrix, _, outcome_ranks in groups:
        score_ranks = rank(weighted_scores(matrix, weights))
        center = (len(matrix) - 1) / 2
        covariance = score_variance = outcome_variance = 0.0
        for predicted, actual in zip(score_ranks, outcome_ranks):
            x, y = predicted - center, actual - center
            covariance += x * y
            score_variance += x * x
            outcome_variance += y * y
        if score_variance and outcome_variance:
            value += covariance / math.sqrt(score_variance * outcome_variance) / per_date[entry]
    return value / len(per_date)


@lru_cache(maxsize=None)
def compositions(total, dimensions):
    if dimensions == 1:
        return ((total,),)
    return tuple((first, *rest) for first in range(total+1)
                 for rest in compositions(total-first, dimensions-1))


def fit_model(data, include_growth, weekly=False):
    active = tuple(i for i, key in enumerate(FEATURES) if include_growth or key != "growth")
    baseline_sum = sum(BASELINE[i] for i in active)
    manual = tuple(BASELINE[i] / baseline_sum if i in active else 0 for i in range(len(FEATURES)))
    equal = tuple(1 / len(active) if i in active else 0 for i in range(len(FEATURES)))
    per_date = Counter(group[0] for group in data["train"])

    def expand(weights):
        return tuple(weights[active.index(i)] / 10 if i in active else 0 for i in range(len(FEATURES)))

    def objective(weights):
        distance = sum(abs(a-b) for a, b in zip(weights, manual))
        ic = training_ic(data["train"], weights, per_date)
        return ic - .02 * distance, -distance

    candidates = [manual, equal, *(expand(x) for x in compositions(10, len(active)))]
    learned = max(candidates, key=objective)
    models = {"trained": learned, "manual": manual, "equal": equal}
    return {name: {"weights_percent": {key: round(w * 100, 6) for key, w in zip(FEATURES, weights)},
                   "metrics": {phase: evaluate(groups, weights, weekly) for phase, groups in data.items()}}
            for name, weights in models.items()}


def non_overlapping_test(groups):
    windows = {group["entry"]: group["exit"] for group in groups if group["phase"] == "test"}
    chosen, previous_exit = set(), date.min
    for entry, exit_ in sorted(windows.items()):
        if entry > previous_exit:
            chosen.add(entry)
            previous_exit = exit_
    return prepare([group for group in groups if group["entry"] in chosen])


def phase_coverage(groups, sources):
    seen, filings, periods = set(), set(), set()
    for group in groups:
        for ticker, _, _, _, filing, _, period in group["rows"]:
            cik = sources[ticker]["cik"]
            issuer_date = cik, group["signal"]
            if issuer_date in seen:
                raise ValueError(f"同一发行人的样本重复 {issuer_date}")
            seen.add(issuer_date)
            filings.add((cik, filing))
            periods.add((cik, period))
    return {
        "observations": len(seen), "issuers": len({cik for cik, _ in seen}),
        "distinct_issuer_filing_periods": len(periods), "distinct_issuer_filing_accessions": len(filings),
        "signal_dates": len({group["signal"] for group in groups}),
        "first_signal": min(group["signal"] for group in groups),
        "last_signal": max(group["signal"] for group in groups),
        "last_label_exit": max(group["exit"] for group in groups),
    }


def main():
    parser = argparse.ArgumentParser(description="用 SEC 财报和 Yahoo 历史行情训练同行排名权重。")
    parser.add_argument("--cache-dir", type=Path, default=ROOT / "历史下载")
    parser.add_argument("--download", action="store_true", help="联网补齐缺少的公开输入。")
    parser.add_argument("--universe", type=Path, help="同行组与 SEC CIK 的 JSON 清单，或包含清单的旧训练结果。")
    parser.add_argument("--universe-sources", type=Path, help="同行清单的来源与日期记录。")
    parser.add_argument("--weekly", action="store_true", help="按周取样，仅在至少有 10,000 条训练记录时拟合。")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or ROOT / ("训练结果-10000条.json" if args.weekly else "训练结果.json")
    if args.download:
        args.cache_dir.mkdir(parents=True, exist_ok=True)
    universe = load_universe(args.universe)
    universe_sources = json.loads(args.universe_sources.read_text(encoding="utf-8")) if args.universe_sources else None
    instruments, sources, unavailable = load_prices_and_financials(args.cache_dir, args.download, universe)
    panel, skips = make_panel(instruments, args.weekly)
    phases = WEEKLY_PHASES if args.weekly else PHASES
    partitions = {phase: [group for group in panel if group["phase"] == phase] for phase in phases}
    data = {phase: prepare(groups) for phase, groups in partitions.items()}
    minimum_dates = {"train": 1, "validation": 1, "test": 1} if args.weekly else {"train": 12, "validation": 5, "test": 8}
    for phase, groups in data.items():
        if len({group[0] for group in groups}) < minimum_dates[phase]:
            parser.exit(1, f"{phase} 可用信号日期不足，缺数据的代码 {list(unavailable)}，分组数 {len(groups)}。\n")
    coverage = {phase: phase_coverage(groups, sources) for phase, groups in partitions.items()}
    if args.weekly:
        if coverage["train"]["observations"] < MIN_TRAINING_OBSERVATIONS:
            parser.exit(1, f"完整有效训练样本仅有 {coverage['train']['observations']:,} 条，至少需要 {MIN_TRAINING_OBSERVATIONS:,} 条。\n")
        for previous, following in zip(coverage, list(coverage)[1:]):
            if coverage[previous]["last_label_exit"] >= coverage[following]["first_signal"]:
                raise ValueError(f"收益窗口跨越训练与检验边界 {previous} → {following}")
        data["test_non_overlapping"] = non_overlapping_test(panel)
    print("有效样本 " + ", ".join(f"{phase}={stats['observations']:,}" for phase, stats in coverage.items()), flush=True)
    weighted_period = "weekly" if args.weekly else "quarterly"
    row_columns = ["ticker", list(FEATURES), "forward_return", "latest_filed_on", "filing", "share_filing", "fiscal_period_end"]
    report = {
        "market": "US listed USD only", "universe": universe, "universe_sources": universe_sources,
        "phase_years": phases, "coverage": coverage, "sampling": weighted_period,
        "sources": sources, "unavailable_sources": unavailable,
        "missing_inputs": skips, "group_counts_by_sector": dict(Counter(f"{g['phase']}/{g['sector']}" for g in panel)),
        "method": {
            "signal": ("last MDT calendar session of ISO week" if args.weekly else "quarter start prior regular close")
                      + ", SEC facts filed strictly before signal date",
            "label": ("next session close to 63 sessions later" if args.weekly else "next session close to quarter-end close")
                     + ", adjusted price return in USD",
            "fit": f"10 percentage point nonnegative simplex grid plus predefined baselines, mean {weighted_period} rank IC minus 0.02 × L1 distance from manual; validation and test are evaluation only",
            "known_biases": ["retrospectively fixed US stock list with survivor selection",
                             "reported TTM revenue YoY is not organic growth",
                             "debt uses standard-tag coverage and cash equivalents only; EBITDA uses operating income or pretax income plus interest, with reported D&A added",
                             "vendor adjusted prices may not capture every complex corporate action",
                             "gross performance excludes fees, spread and taxes",
                             "complete-case records only; historical cohorts can exceed the live report peer count"],
            "row_columns": row_columns,
        },
        "research_only": True,
        "four_factor": fit_model(data, False, args.weekly),
        "five_factor_reported_growth_proxy": fit_model(data, True, args.weekly),
    }
    if args.weekly:
        sample_file = output.with_suffix(".样本.json.gz")
        packed = gzip.compress(json.dumps(panel, default=str, separators=(",", ":")).encode("utf-8"), mtime=0)
        write_atomic(sample_file, packed)
        report["panel_file"] = {"path": sample_file.name, "sha256": hashlib.sha256(packed).hexdigest()}
        report["method"]["known_biases"].append("weekly 63-session labels overlap; a fixed earliest-first nonoverlapping holdout is reported separately")
        report["training_minimum_observations"] = MIN_TRAINING_OBSERVATIONS
    else:
        report["panel"] = panel
    report_json = json.dumps(report, default=str, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    write_atomic(output, report_json.encode("utf-8"))
    print(output)


if __name__ == "__main__":
    main()
