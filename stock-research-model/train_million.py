#!/usr/bin/env python3
"""Train the existing factor family on a large, historical US equity panel.

Public inputs: historical equity prices, SEC 10-K/10-Q Company Facts,
historical SEC insider ticker/CIK links and SEC statement industry codes.
Requires NumPy, pandas and DuckDB. No credentials are read.
"""
import argparse
from collections import Counter, defaultdict
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import duckdb
import numpy as np

from historical_fundamentals import Fundamentals
from train import BASELINE, FEATURES, write_atomic

ROOT = Path(__file__).resolve().parent
MINIMUM = 1_000_000
HORIZON = 63
WIKI_PHASES = (
    ("train", "2011-01-01", "2015-12-31"),
    ("validation", "2016-01-01", "2016-12-31"),
    ("test", "2017-01-01", "2018-03-27"),
)
RECENT_PHASES = (
    ("train", "2010-01-01", "2023-12-31"),
    ("validation", "2024-01-01", "2024-06-30"),
    ("test", "2024-07-01", "2025-12-04"),
)
SOURCE_LINKS = {
    "wiki_prices": "https://www.kaggle.com/datasets/marketneutral/quandl-wiki-prices-us-equites",
    "wiki_documentation": "https://data.nasdaq.com/databases/WIKIP/documentation",
    "recent_prices": "https://huggingface.co/datasets/weib08/Stocks-Daily-Price",
    "split_events": "https://huggingface.co/datasets/defeatbeta/yahoo-finance-data",
    "financials": "https://www.sec.gov/search-filings/edgar-application-programming-interfaces",
    "ticker_identity": "https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets",
    "industry": "https://www.sec.gov/data-research/sec-markets-data/financial-statement-data-sets",
    "calendar": "https://finance.yahoo.com/quote/MDT/history/",
}
HEALTH_SIC = {2833, 2834, 2835, 2836, 3841, 3842, 3843, 3844, 3845, 5047, 5122, *range(8000, 8100)}
TELECOM_SIC = {3661, 3663, 3669, 4812, 4813, 4822, 4841, 4899}


def day_num(values):
    return np.asarray(values, dtype="datetime64[D]").astype(np.int32)


def ticker_key(value):
    return str(value).strip().upper().replace(".", "-")


def snapshot_events(fundamentals, start, end):
    """Evaluate at each boundary where information or freshness can change."""
    events = {start}
    for tag, periods in fundamentals.facts.items():
        for (_, period_end), facts in periods.items():
            # The extractor requires disclosures strictly before the signal day.
            events.update(f.filed + timedelta(days=1) for f in facts)
            if tag == "EntityCommonStockSharesOutstanding":
                events.add(period_end + timedelta(days=367))
    events.update(f.end + timedelta(days=221) for f in fundamentals.reports.values())
    dates = sorted(event for event in events if start <= event <= end)
    rows = [fundamentals.at(event) for event in dates]
    matrix = np.full((len(rows), 6), np.nan)
    filing = np.zeros(len(rows), dtype=np.int32)
    period = np.zeros(len(rows), dtype=np.int32)
    shares_filed = np.zeros(len(rows), dtype=np.int32)
    for i, row in enumerate(rows):
        if row is None:
            continue
        cash, spending, earnings, debt, ebitda, growth, shares = (
            row[name] for name in ("ocf", "capex", "earnings", "net_debt", "ebitda", "growth", "shares_m")
        )
        if any(value is None or not np.isfinite(value) for value in (cash, spending, earnings, debt, ebitda, growth, shares)):
            continue
        if spending < 0 or min(earnings, ebitda, shares) <= 0:
            continue
        fcf = cash - spending
        shares_day = day_num(row["shares_date"]).item()
        matrix[i] = fcf / earnings, fcf, growth, -debt / ebitda, shares, shares_day
        filing[i] = day_num(row["published_on"]).item()
        period[i] = day_num(row["period_end"]).item()
        shares_filed[i] = day_num(row["shares_available_on"]).item()
    return day_num(dates), matrix, filing, period, shares_filed


def calendar_windows(calendar_json, phase_bounds):
    # Use the regular-session prices of one liquid NYSE issuer as the date grid.
    from historical_prices import Prices

    calendar = day_num(Prices(json.loads(calendar_json.read_text())).days)
    max_exit = day_num(phase_bounds[-1][2]).item()
    calendar = calendar[calendar <= max_exit]
    signals = np.arange(len(calendar) - HORIZON - 1)
    buy = signals + 1
    sell = buy + HORIZON
    years_ago = np.searchsorted(calendar, calendar[signals] - 365, side="right") - 1
    safe_back = np.maximum(years_ago, 0)
    momentum_ok = (years_ago >= 0) & ((calendar[signals] - 365 - calendar[safe_back]) <= 7)
    phase = np.zeros(len(signals), dtype=np.int8)
    for index, (_, first, last) in enumerate(phase_bounds, 1):
        eligible = momentum_ok & (calendar[signals] >= day_num(first)) & (calendar[sell] <= day_num(last))
        phase[eligible] = index
    keep = phase > 0
    return calendar, signals[keep], buy[keep], sell[keep], safe_back[keep], phase[keep]


def sector_tags(sic):
    if sic in HEALTH_SIC:
        return "healthcare"
    if sic in TELECOM_SIC:
        return "telecom"
    return "other"


def build_universe(prices, history_path, industries_path):
    history_data = json.loads(history_path.read_text())
    links = history_data["ticker_links"]
    industries_data = json.loads(industries_path.read_text())
    by_cik = defaultdict(list)
    for cik, sic, filed in sorted(industries_data["rows"], key=lambda item: item[2]):
        by_cik[int(cik)].append((day_num(filed).item(), int(sic)))
    universe = {}
    for name, observations in prices:
        candidates = links.get(ticker_key(name), [])
        if len(candidates) != 1:
            continue
        item = candidates[0]
        cik = int(item["cik"])
        if sum(item["records_by_year"].values()) < 2 or cik not in by_cik:
            continue
        start, end = day_num(item["first_observed"]).item(), day_num(item["last_observed"]).item()
        universe[name] = (cik, by_cik[cik], start, end, observations)
    # Keep one listed class per filing issuer. Prefer the symbol with the most
    # historical training-period trading sessions, with lexical ties.
    by_issuer = {}
    for symbol, entry in universe.items():
        cik = entry[0]
        current = by_issuer.get(cik)
        if current is None or (-entry[-1], symbol) < (-universe[current][-1], current):
            by_issuer[cik] = symbol
    return {symbol: universe[symbol] for symbol in sorted(by_issuer.values())}


def eligible_cohorts(panel):
    grouping = panel.groupby(["signal", "industry"], sort=False)["forward_return"]
    eligible = grouping.transform("size").ge(3) & grouping.transform("nunique").gt(1)
    return panel.loc[eligible].reset_index(drop=True)


def make_panel(source, quotes, universe, facts_path, calendar_path, phase_bounds):
    import pandas as pd

    if not universe:
        raise ValueError("历史发行人连接为空。")
    calendar, signal, buy, sell, back, phases = calendar_windows(calendar_path, phase_bounds)
    feature_dates = calendar[signal]
    start, finish = (date.fromisoformat(str(np.datetime64("1970-01-01") + np.timedelta64(int(x), "D")))
                     for x in (feature_dates[0], feature_dates[-1]))
    selected = pd.DataFrame({"symbol": list(universe)})
    source.register("eligible_symbols", selected)
    raw = source.execute(
        """SELECT p.symbol, p.date, p.close, p.adj_close, p.volume, p.split_ratio
             FROM read_parquet(?) p JOIN eligible_symbols e USING(symbol)
             ORDER BY p.symbol, p.date""",
        [str(quotes)],
    ).fetchnumpy()
    symbols = raw["symbol"]
    boundaries = np.r_[0, np.flatnonzero(symbols[1:] != symbols[:-1]) + 1, len(symbols)]
    output, rejects = [], Counter()
    with ZipFile(facts_path) as archive:
        entries = {Path(name).name: name for name in archive.namelist()}
        for left, right in zip(boundaries[:-1], boundaries[1:]):
            symbol = str(symbols[left])
            cik, sic_changes, identity_from, identity_through, _ = universe[symbol]
            json_name = entries.get(f"CIK{cik:010d}.json")
            if json_name is None:
                rejects["no SEC Company Facts"] += 1
                continue
            info = json.loads(archive.read(json_name))
            if not isinstance(info, dict) or "cik" not in info or not isinstance(info.get("facts"), dict):
                rejects["SEC Company Facts entry lacks issuer facts"] += 1
                continue
            if int(info["cik"]) != cik:
                raise ValueError(f"SEC CIK mismatch {symbol}")
            facts = Fundamentals(info)
            if not facts.reports or not any(f.filed.isoformat() <= phase_bounds[-1][2] for f in facts.reports.values()):
                rejects["no eligible US GAAP filing"] += 1
                continue
            prices, adjusted, split = [np.full(len(calendar), np.nan) for _ in range(3)]
            days = day_num(raw["date"][left:right])
            indexes = np.searchsorted(calendar, days)
            inside = indexes < len(calendar)
            exact = inside & (calendar[np.minimum(indexes, len(calendar)-1)] == days)
            if len(np.unique(indexes[exact])) != np.count_nonzero(exact):
                raise ValueError(f"duplicate market date {symbol}")
            valid = exact & (raw["volume"][left:right] > 0)
            for array, column in ((prices, "close"), (adjusted, "adj_close"), (split, "split_ratio")):
                array[indexes[valid]] = np.ma.filled(raw[column][left:right][valid], np.nan)
            split_dates = np.isfinite(split) & (split > 0) & ~np.isclose(split, 1.0)
            last_split = np.maximum.accumulate(np.where(split_dates, calendar, -100_000))
            # A fractional or unrecognized ratio can be a spin-off. Avoid intervals
            # crossing one if nominal/share/total-return alignment is uncertain.
            split_factor = np.maximum(split, np.divide(1, split, where=split > 0, out=np.full_like(split, np.nan)))
            unusual = split_dates & ~np.isclose(split_factor, np.round(split_factor))
            latest_unusual = np.maximum.accumulate(np.where(unusual, calendar, -100_000))
            # SEC Forms 3/4/5 evidence is a historical identity check, not a signal.
            # A 366-day trailing allowance retains quiet firms without extending far
            # beyond their last observed historical symbol disclosure.
            tradable = (feature_dates > identity_from) & (calendar[sell] <= identity_through + 366)
            sic_dates, sic_values = np.asarray(sic_changes).T
            industry_state = np.searchsorted(sic_dates, feature_dates, side="left") - 1
            sic = sic_values[np.maximum(industry_state, 0)]
            # Cash/debt-based factors have incompatible meanings for financial firms.
            tradable &= (industry_state >= 0) & (sic >= 100) & (sic <= 9999) & ((sic < 6000) | (sic >= 7000))
            tradable &= ((latest_unusual[sell] <= calendar[buy]) & (latest_unusual[signal] <= calendar[back]))
            for series in (prices[signal], adjusted[signal], adjusted[buy], adjusted[sell], adjusted[back]):
                tradable &= np.isfinite(series) & (series > 0)
            if not np.any(tradable):
                rejects["no matched forward or momentum window"] += 1
                continue
            boundaries_f, matrix, filings, periods, shares_filings = snapshot_events(facts, start, finish)
            state = np.searchsorted(boundaries_f, feature_dates, side="right") - 1
            financial = matrix[state]
            tradable &= np.isfinite(financial).all(axis=1) & (financial[:, 5] > last_split[signal])
            if not np.any(tradable):
                rejects["incomplete factors on eligible dates"] += 1
                continue
            selected_signal, selected_buy, selected_sell, selected_back = (x[tradable] for x in (signal, buy, sell, back))
            f = financial[tradable]
            cap = prices[selected_signal] * f[:, 4]
            returns = adjusted[selected_sell] / adjusted[selected_buy] - 1
            momentum = adjusted[selected_signal] / adjusted[selected_back] - 1
            indexes = state[tradable]
            period_sic = sic[tradable]
            rows = {
                "cik": cik, "ticker": symbol, "sic": period_sic, "industry": period_sic // 100,
                "focus": [sector_tags(value) for value in period_sic], "phase": phases[tradable],
                "signal": calendar[selected_signal], "entry": calendar[selected_buy], "exit": calendar[selected_sell],
                "filed": filings[indexes], "period_end": periods[indexes], "shares_filed": shares_filings[indexes],
                "cash_quality": f[:, 0], "valuation": f[:, 1] / cap, "growth": f[:, 2],
                "leverage": f[:, 3], "momentum": momentum, "forward_return": returns,
            }
            output.append(pd.DataFrame(rows))
            if len(output) % 250 == 0:
                print(f"已计算 {len(output):,} 家发行人的完整记录", flush=True)
    if not output:
        raise ValueError("没有取得完整训练记录。")
    panel = eligible_cohorts(pd.concat(output, ignore_index=True))
    assert not panel.duplicated(["cik", "signal"]).any()
    assert ((panel.filed < panel.signal) & (panel.shares_filed < panel.signal) &
            (panel.signal < panel.entry) & (panel.entry < panel.exit)).all()
    assert np.isfinite(panel[[*FEATURES, "forward_return"]]).all().all()
    for a, b in ((1, 2), (2, 3)):
        assert panel.loc[panel.phase == a, "exit"].max() < panel.loc[panel.phase == b, "signal"].min()
    return panel, rejects


def ranked(panel):
    grouped = panel.groupby(["signal", "industry"], sort=False)
    counts = grouped["cik"].transform("size").to_numpy()
    ranks = (grouped[[*FEATURES, "forward_return"]].rank(method="average").to_numpy() - 1) / (counts[:, None] - 1)
    return ranks - 0.5, counts


def simplex(values):
    ordered = np.sort(values)[::-1]
    offsets = (np.cumsum(ordered) - 1.0) / np.arange(1, len(values) + 1)
    index = np.where(ordered > offsets)[0][-1]
    return np.maximum(values - offsets[index], 0)


def fit(panel):
    x_y, counts = ranked(panel)
    peer_groups = panel[["signal", "industry"]].drop_duplicates().groupby("signal").size()
    fractions = 1.0 / (counts * panel.signal.map(peer_groups).to_numpy())
    fractions /= fractions.sum()
    x, y = x_y[:, :-1], x_y[:, -1]
    regularization = .003
    gram = x.T @ (x * fractions[:, None]) + np.eye(len(FEATURES)) * regularization
    goal = x.T @ (y * fractions) + regularization * np.asarray(BASELINE)
    step = 1 / np.linalg.eigvalsh(gram).max()
    weights = np.asarray(BASELINE)
    for _ in range(5000):
        updated = simplex(weights - step * (gram @ weights - goal))
        if np.max(np.abs(updated - weights)) < 1e-12:
            return updated
        weights = updated
    raise ValueError("权重求解未收敛。")


def evaluate(panel, factors, weights):
    frame = panel[["signal", "industry", "entry", "exit", "forward_return"]].copy()
    frame["predicted"] = np.round(factors[:, :-1] @ weights, 12)
    grouping = frame.groupby(["signal", "industry"], sort=False)
    rank_predicted = grouping.predicted.rank().to_numpy()
    rank_outcome = factors[:, -1]
    size = grouping.predicted.transform("size").to_numpy()
    center = rank_predicted - (size + 1) / 2
    frame["product"] = center * rank_outcome
    frame["var_x"] = center ** 2
    frame["var_y"] = rank_outcome ** 2
    frame["top_return"] = frame.forward_return.where(frame.predicted >= grouping.predicted.transform("max") - 1e-10)
    metric = grouping.agg(cov=("product", "sum"), vx=("var_x", "sum"), vy=("var_y", "sum"),
                          top=("top_return", "mean"), peer=("forward_return", "mean"))
    denom = np.sqrt(metric["vx"].to_numpy() * metric["vy"].to_numpy())
    metric["rank_ic"] = np.divide(metric["cov"].to_numpy(), denom, out=np.zeros_like(denom), where=denom > 0)
    metric["spread"] = metric["top"] - metric["peer"]
    daily = metric[["rank_ic", "spread"]].groupby(level="signal").mean()
    windows = frame[["signal", "entry", "exit"]].drop_duplicates().sort_values("entry")
    nonoverlap, last_exit = [], -100_000
    for signal, entry, exit_ in windows.itertuples(index=False, name=None):
        if entry > last_exit:
            nonoverlap.append(signal)
            last_exit = exit_
    return {
        "observations": int(len(frame)), "signal_dates": int(len(daily)),
        "rank_ic": float(daily.rank_ic.mean()), "gross_highest_score_minus_peers": float(daily.spread.mean()),
        "nonoverlapping_windows": len(nonoverlap), "nonoverlapping_rank_ic": float(daily.loc[nonoverlap, "rank_ic"].mean()),
        "nonoverlapping_gross_spread": float(daily.loc[nonoverlap, "spread"].mean()),
    }


def sha256(path):
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description="用至少 100 万条发行人交易日样本训练五因子实验权重。")
    parser.add_argument("--prices", type=Path, required=True)
    parser.add_argument("--market-data", choices=("combined", "recent", "wiki"), default="combined")
    parser.add_argument("--facts", type=Path, required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--industry", type=Path, required=True)
    parser.add_argument("--calendar", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "训练结果-100万条.json")
    args = parser.parse_args()
    phase_bounds = WIKI_PHASES if args.market_data == "wiki" else RECENT_PHASES
    source = duckdb.connect()
    symbols = source.execute(
        "SELECT symbol, count(*) FROM read_parquet(?) WHERE date BETWEEN ? AND ? GROUP BY symbol",
        [str(args.prices), phase_bounds[0][1], phase_bounds[0][2]],
    ).fetchall()
    universe = build_universe(symbols, args.identity, args.industry)
    print(f"已核出 {len(universe):,} 个候选发行人", flush=True)
    panel, rejects = make_panel(source, args.prices, universe, args.facts, args.calendar, phase_bounds)
    partitions = {name: panel.loc[panel.phase == value].reset_index(drop=True)
                  for value, (name, _, _) in enumerate(phase_bounds, 1)}
    count = len(partitions["train"])
    print(", ".join(f"{phase}={len(group):,}" for phase, group in partitions.items()), flush=True)
    if count < MINIMUM:
        parser.exit(1, f"实际完整训练样本仅 {count:,}，低于 {MINIMUM:,}。\n")
    published = {}
    weights = {"trained": fit(partitions["train"]), "manual": np.asarray(BASELINE),
               "equal": np.repeat(1.0 / len(FEATURES), len(FEATURES))}
    for key, rows in partitions.items():
        ranks, _ = ranked(rows)
        metrics = {model: evaluate(rows, ranks, w) for model, w in weights.items()}
        if key == "test":
            focus_metrics = {}
            for scope in ("healthcare", "telecom"):
                focused = eligible_cohorts(rows.loc[rows.focus == scope])
                if len(focused):
                    ranks_focus, _ = ranked(focused)
                    focus_metrics[scope] = {model: evaluate(focused, ranks_focus, w)
                                            for model, w in weights.items()}
            metrics["focus_subsets"] = focus_metrics
        published[key] = {
            "observations": len(rows), "issuers": int(rows.cik.nunique()),
            "filing_periods": len(rows[["cik", "period_end"]].drop_duplicates()),
            "filing_updates": len(rows[["cik", "filed"]].drop_duplicates()),
            "focus_counts": rows.focus.value_counts().to_dict(), "metrics": metrics,
        }

    output = args.output
    panel_path = output.with_suffix(".样本.parquet")
    draft = panel_path.with_suffix(".tmp.parquet")
    source.register("verified_panel", panel)
    source.execute("COPY verified_panel TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(draft)])
    draft.replace(panel_path)
    inputs = {name: {"path": path.name, "sha256": sha256(path)}
              for name in ("prices", "facts", "identity", "industry", "calendar")
              if (path := getattr(args, name)).exists()}
    report = {
        "market": "US equity historical coverage, multiple sectors excluding financials",
        "market_data": args.market_data,
        "research_only": True, "phase_bounds": phase_bounds, "minimum_training_observations": MINIMUM,
        "weights": {name: dict(zip(FEATURES, [float(x) for x in weight])) for name, weight in weights.items()},
        "coverage_and_results": published, "issuers_after_historical_identity_and_sic": len(universe),
        "excluded_issuers_during_construction": dict(rejects), "sources": SOURCE_LINKS, "input_files": inputs,
        "panel": {"path": panel_path.name, "sha256": sha256(panel_path), "dates": "days since 1970-01-01",
                  "phase_labels": {i: row[0] for i, row in enumerate(phase_bounds, 1)}},
        "method": {
            "signal": "US trading-day close with SEC filing and SIC observation strictly earlier; actual shares and nominal close",
            "label": "dividend/split-adjusted next close to 63 trading sessions later; no synthetic labels",
            "score": "industry/day percentile ranks; convex nonnegative simplex regression on future return rank, ridge 0.003 toward manual weights; equal date and cohort weighting",
            "phase_selection": ("WIKI pilot ends in March 2018" if args.market_data == "wiki" else
                                "training extended from 2022 through 2023 for complete-row coverage before fitting; 2024 onward held out"),
            "limitations": ["historical price and SEC linkage coverage are selective and missing delisting returns can bias the panel",
                             "recent series reconstructs nominal closes from archived split events; cross-checked against WIKI and excludes flagged discrepancies",
                             "combined price data uses WIKI only for symbols absent from the cleaned recent feed; vendors are never spliced within one symbol",
                             "values repeat between filings and holding windows overlap; nonoverlap holdout also shown",
                             "reported revenue growth, not organic growth; coverage of taxes, EBITDA, and debt follows standard SEC tags",
                             "historically filed SIC and identity evidence may lag actual sector or share-class transitions",
                             "gross spread excludes trading costs, taxes, liquidity effects and portfolio compounding"],
        },
    }
    write_atomic(output, (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode())
    print(output)


if __name__ == "__main__":
    main()
