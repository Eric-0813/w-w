#!/usr/bin/env python3
"""Fit healthcare factor weights directly on 252-session labels and compare matched portfolios."""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
import json
import math
from pathlib import Path
from zipfile import ZipFile

import duckdb
import numpy as np

from historical_fundamentals import Fundamentals
from historical_prices import Prices
from train import BASELINE, FEATURES, write_atomic
from train_million import HEALTH_SIC, ROOT, SOURCE_LINKS, build_universe, day_num, sha256, simplex, snapshot_events

FIRST_TRAIN = date(2011, 1, 1)
FIRST_WALK = date(2015, 1, 1)
FIRST_FROZEN = date(2024, 1, 1)
SHORT, ANNUAL = 63, 252
MIN_PEERS = 3
COSTS = (25, 50, 100)
MIN_CLOSE, MIN_DOLLAR_VOLUME = 2.0, 1_000_000.0
MODELS = ("equal_factors", "old_weights", "new_annual_weights")


@dataclass
class Security:
    ticker: str
    adjusted: np.ndarray
    ambiguous: np.ndarray
    identity_through: int

    def label(self, calendar_days, entry, exit_):
        if exit_ >= len(calendar_days) or calendar_days[exit_] > self.identity_through + 366:
            return None
        if not (self.adjusted[entry] > 0 and self.adjusted[exit_] > 0):
            return None
        if self.ambiguous[exit_] >= calendar_days[entry]:
            return None
        return float(self.adjusted[exit_] / self.adjusted[entry] - 1)

    def path(self, entry, exit_):
        values = self.adjusted[entry:exit_ + 1]
        known = np.maximum.accumulate(np.where(values > 0, np.arange(len(values)), 0))
        return values[known] / values[0], int(np.count_nonzero(~(values > 0)))


@dataclass
class Observation:
    cik: int
    factors: np.ndarray
    filed: int
    period_end: int
    shares_filed: int
    short_return: float | None
    annual_return: float | None


def iso(epoch):
    return (date(1970, 1, 1) + timedelta(days=int(epoch))).isoformat()


def monthly_signals(calendar):
    return [i for i in range(1, len(calendar)) if calendar[i] >= FIRST_TRAIN
            and (calendar[i].year, calendar[i].month) != (calendar[i - 1].year, calendar[i - 1].month)]


def assemble(db, args):
    price_end, = db.execute("SELECT max(date) FROM read_parquet(?)", [str(args.prices)]).fetchone()
    calendar = [day for day in Prices(json.loads(args.calendar.read_text())).days if day <= price_end]
    days = day_num(calendar)
    signals = np.asarray(monthly_signals(calendar))
    back = np.searchsorted(days, days[signals] - 365, side="right") - 1
    good_momentum = (back >= 0) & (days[signals] - 365 - days[np.maximum(back, 0)] <= 7)
    signals, back = signals[good_momentum], back[good_momentum]
    candidates = db.execute("""
        SELECT symbol, count(*) FROM read_parquet(?) WHERE date <= DATE '2023-12-31' GROUP BY symbol
    """, [str(args.prices)]).fetchall()
    universe = {ticker: entry for ticker, entry in build_universe(candidates, args.identity, args.industry).items()
                if any(sic in HEALTH_SIC for _, sic in entry[1])}
    db.execute("CREATE TABLE healthcare_symbols(symbol VARCHAR PRIMARY KEY)")
    db.executemany("INSERT INTO healthcare_symbols VALUES (?)", ((ticker,) for ticker in universe))
    raw = db.execute("""
        SELECT symbol,date,close,adj_close,volume,split_ratio
        FROM read_parquet(?) JOIN healthcare_symbols USING(symbol) ORDER BY symbol,date
    """, [str(args.prices)]).fetchnumpy()
    boundaries = np.r_[0, np.flatnonzero(raw["symbol"][1:] != raw["symbol"][:-1]) + 1, len(raw["symbol"])]
    cohorts, securities, counts = defaultdict(lambda: defaultdict(list)), {}, Counter()
    with ZipFile(args.facts) as archive:
        entries = {Path(name).name: name for name in archive.namelist()}
        for left, right in zip(boundaries[:-1], boundaries[1:]):
            ticker = str(raw["symbol"][left])
            cik, sic_changes, identity_from, identity_through, _ = universe[ticker]
            facts_file = entries.get(f"CIK{cik:010d}.json")
            if facts_file is None:
                counts["missing_company_facts"] += 1
                continue
            companyfacts = json.loads(archive.read(facts_file))
            if "cik" not in companyfacts or not companyfacts.get("facts"):
                counts["missing_company_facts"] += 1
                continue
            if int(companyfacts["cik"]) != cik:
                raise ValueError(f"SEC issuer mismatch: {ticker}")
            facts = Fundamentals(companyfacts)
            close, adj, volume, splits = [np.full(len(days), np.nan) for _ in range(4)]
            q_dates = day_num(raw["date"][left:right])
            q_indexes = np.searchsorted(days, q_dates)
            matches = (q_indexes < len(days)) & (days[np.minimum(q_indexes, len(days) - 1)] == q_dates)
            q_indexes = q_indexes[matches]
            if len(q_indexes) != len(np.unique(q_indexes)):
                raise ValueError(f"Duplicate regular session: {ticker}")
            for series, key in ((close, "close"), (adj, "adj_close"), (volume, "volume"), (splits, "split_ratio")):
                series[q_indexes] = np.ma.filled(raw[key][left:right][matches], np.nan)
            valid_quote = (close > 0) & (adj > 0) & (volume > 0)
            adj = np.where(valid_quote, adj, np.nan)
            split = np.isfinite(splits) & (splits > 0) & ~np.isclose(splits, 1)
            reciprocal = np.divide(1, splits, where=splits > 0, out=np.full_like(splits, np.nan))
            factor = np.maximum(splits, reciprocal)
            odd = split & ~np.isclose(factor, np.round(factor))
            latest_odd = np.maximum.accumulate(np.where(odd, days, -100_000))
            latest_split = np.maximum.accumulate(np.where(split, days, -100_000))
            trade_value = np.where(valid_quote, close * volume, 0)
            cumulative = np.r_[0, np.cumsum(trade_value)]
            average_value = (cumulative[signals + 1] - cumulative[np.maximum(0, signals - 19)]) / 20
            sic_dates, sic_codes = np.asarray(sic_changes).T
            known = np.searchsorted(sic_dates, days[signals], side="left") - 1
            sics = sic_codes[np.maximum(known, 0)]
            eligible = (known >= 0) & np.isin(sics, list(HEALTH_SIC)) & (days[signals] > identity_from)
            eligible &= (days[signals] <= identity_through + 366) & (average_value >= MIN_DOLLAR_VOLUME)
            eligible &= (close[signals] >= MIN_CLOSE) & (adj[signals] > 0) & (adj[back] > 0)
            eligible &= latest_odd[signals] <= days[back]
            if not eligible.any():
                continue
            events, matrix, filings, periods, shares_filed = snapshot_events(facts, calendar[signals[0]], calendar[signals[-1]])
            facts._trailing_window.cache_clear()
            loc = np.searchsorted(events, days[signals], side="right") - 1
            candidates = matrix[loc]
            eligible &= np.isfinite(candidates).all(axis=1) & (candidates[:, 5] > latest_split[signals])
            security = Security(ticker, adj, latest_odd, identity_through)
            for pos in np.flatnonzero(eligible):
                i, j, k = signals[pos], back[pos], loc[pos]
                cash_q, fcf, growth, leverage, shares, _ = candidates[pos]
                features = np.array([cash_q, fcf / (close[i] * shares), growth, leverage, adj[i] / adj[j] - 1])
                assert filings[k] < days[i] and shares_filed[k] < days[i]
                cohorts[int(i)][int(sics[pos]) // 100].append(Observation(
                    cik, features, int(filings[k]), int(periods[k]), int(shares_filed[k]),
                    security.label(days, i + 1, i + 1 + SHORT), security.label(days, i + 1, i + 1 + ANNUAL),
                ))
            if eligible.any():
                securities[cik] = security
    result = {i: {group: rows for group, rows in groups.items() if len(rows) >= MIN_PEERS}
              for i, groups in cohorts.items()}
    return calendar, {i: groups for i, groups in result.items() if groups}, securities, dict(counts)


def ranks(values):
    _, index, counts = np.unique(values, return_inverse=True, return_counts=True)
    return ((np.cumsum(counts) - (counts + 1) / 2) / (len(values) - 1) - .5)[index]


def eligible_training(groups, field):
    for rows in groups.values():
        targets = [getattr(item, field) for item in rows]
        if all(value is not None for value in targets) and len(set(targets)) > 1:
            yield rows, np.asarray(targets)


def moments(cohorts, horizon):
    field = "annual_return" if horizon == ANNUAL else "short_return"
    output = []
    for i, groups in sorted(cohorts.items()):
        gram, goal, n, peer_groups = np.zeros((5, 5)), np.zeros(5), 0, 0
        for rows, realized in eligible_training(groups, field):
            factor_ranks = np.apply_along_axis(ranks, 0, np.stack([row.factors for row in rows]))
            # Subtracting the same cohort benchmark leaves the excess-return ranks unchanged.
            target = ranks(realized - realized.mean())
            gram += factor_ranks.T @ factor_ranks / len(rows)
            goal += factor_ranks.T @ target / len(rows)
            n += len(rows)
            peer_groups += 1
        if peer_groups:
            output.append((i + 1 + horizon, gram / peer_groups, goal / peer_groups, n))
    return output


def fit_available(statistics, as_of):
    complete = [row for row in statistics if row[0] < as_of]
    if not complete:
        return None, dict(rows=0, dates=0, last_exit_index=None)
    penalty = .003
    gram = np.mean([row[1] for row in complete], axis=0) + np.eye(5) * penalty
    goal = np.mean([row[2] for row in complete], axis=0) + penalty * np.asarray(BASELINE)
    step = 1 / np.linalg.eigvalsh(gram).max()
    weights = np.asarray(BASELINE)
    for _ in range(5000):
        updated = simplex(weights - step * (gram @ weights - goal))
        if np.max(np.abs(updated - weights)) < 1e-12:
            return updated, dict(rows=sum(row[3] for row in complete), dates=len(complete), last_exit_index=complete[-1][0])
        weights = updated
    raise ValueError("Weight fitting did not converge.")


def selection(matrix, weights):
    combined = np.round(matrix @ weights, 12)
    count = math.ceil(len(combined) * .2)
    return combined >= np.partition(combined, len(combined) - count)[-count]


def window_result(signal, groups, calendar, securities, weights, fit_info):
    entry, exit_ = signal + 1, signal + 1 + ANNUAL
    paths = defaultdict(list)
    omitted, carried = 0, 0
    for rows in groups.values():
        matrix = np.apply_along_axis(ranks, 0, np.stack([row.factors for row in rows]))
        picks = {key: selection(matrix, w) for key, w in weights.items()}
        if any(row.annual_return is None for row in rows):
            omitted += len(rows)
            continue
        values, carried_marks = zip(*(securities[row.cik].path(entry, exit_) for row in rows))
        carried += sum(carried_marks)
        values = np.asarray(values)
        assert np.allclose(values[:, -1] - 1, [row.annual_return for row in rows], rtol=0, atol=1e-10)
        paths["peer"].append(values.mean(axis=0))
        for key, mask in picks.items():
            paths[key].append(values[mask].mean(axis=0))
    if not paths:
        return None
    portfolio = {key: np.mean(values, axis=0) for key, values in paths.items()}
    result = dict(signal=str(calendar[signal]), entry=str(calendar[entry]), exit=str(calendar[exit_]),
                  whole_cohorts=len(paths["peer"]), candidates=sum(map(len, groups.values())),
                  omitted_candidates=omitted, carried_marks=carried, fit=fit_info,
                  weights={name: dict(zip(FEATURES, map(float, w))) for name, w in weights.items()},
                  gross={key: float(path[-1] - 1) for key, path in portfolio.items()})
    return result, portfolio


def summary(windows):
    if not windows:
        return None
    gross = np.asarray([[record["gross"][key] for key in (*MODELS, "peer")] for record, _ in windows])
    result = {"windows": len(windows), "average_gross_peer_return": float(np.mean(gross[:, -1])),
              "cost_sensitivity": {}}
    for bps in COSTS:
        net = (1 + gross[:, :-1]) * (1 - bps / 10_000) - 1
        view = {}
        for j, key in enumerate(MODELS):
            wealth, peak, drawdown = 1.0, 1.0, 0.0
            for _, portfolio in windows:
                path = portfolio[key].copy() * math.sqrt(1 - bps / 10_000)
                path[-1] *= math.sqrt(1 - bps / 10_000)
                marks = wealth * path
                peaks = np.maximum.accumulate(np.r_[peak, marks])[1:]
                drawdown = min(drawdown, float(np.min(marks / peaks - 1)))
                peak, wealth = float(peaks[-1]), float(marks[-1])
            relative = net[:, j] - gross[:, -1]
            view[key] = dict(mean_net_return=float(np.mean(net[:, j])),
                             median_net_return=float(np.median(net[:, j])),
                             mean_net_minus_peer=float(np.mean(relative)),
                             median_net_minus_peer=float(np.median(relative)),
                             windows_beating_peers=int(np.sum(relative > 0)),
                             chained_total_net_return=wealth - 1, max_daily_drawdown=drawdown)
        delta = net[:, 2:3] - net[:, :2]
        stability = {}
        for j, reference in enumerate(MODELS[:2]):
            diffs = delta[:, j]
            drops = (diffs.sum() - diffs) / (len(windows) - 1) if len(windows) > 1 else None
            stability[reference] = dict(new_mean_minus_reference=float(diffs.mean()),
                                        new_median_minus_reference=float(np.median(diffs)),
                                        windows_new_wins=int(np.sum(diffs > 1e-10)),
                                        leave_one_window_out_range=list(map(float, [drops.min(), drops.max()]))
                                        if drops is not None else None)
        result["cost_sensitivity"][bps] = dict(models=view, new_weight_stability=stability)
    return result


def replay(cohorts, calendar, securities, dated_stats, old_fixed=None):
    old_stats, annual_stats = dated_stats
    frozen_start = next(i for i, day in enumerate(calendar) if day >= FIRST_FROZEN)
    frozen_w, frozen_training = fit_available(annual_stats, frozen_start)
    start = FIRST_WALK if old_fixed is None else FIRST_FROZEN
    next_signal, windows, skipped = 0, [], []
    for i, groups in sorted(cohorts.items()):
        if calendar[i] < start or i < next_signal or i + 1 + ANNUAL >= len(calendar):
            continue
        if old_fixed is None:
            prior, prior_training = fit_available(old_stats, i)
            annual, annual_training = fit_available(annual_stats, i)
        else:
            prior, prior_training = old_fixed, {}
            annual, annual_training = frozen_w, frozen_training
        if prior is None or annual is None:
            continue
        next_signal = i + 2 + ANNUAL
        info = {"old": dict(prior_training), "annual": dict(annual_training)}
        for item in info.values():
            last = item.pop("last_exit_index", None)
            if last is not None:
                assert last < i
                item["last_exit"] = str(calendar[last])
        result = window_result(i, groups, calendar, securities, dict(
            equal_factors=np.full(5, .2), old_weights=prior, new_annual_weights=annual,
        ), info)
        if result is None:
            skipped.append(str(calendar[i]))
        else:
            windows.append(result)
    return dict(summary=summary(windows), windows=[record for record, _ in windows], skipped_signals=skipped)


def main():
    parser = argparse.ArgumentParser(description="用真实252交易日收益训练美股医疗股模型。")
    for name in ("prices", "facts", "identity", "industry", "calendar", "incumbent"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "训练结果-美股医疗一年期.json")
    args = parser.parse_args()
    output = args.output
    panel = output.with_suffix(".样本.parquet")
    draft = panel.with_suffix(".tmp.parquet")
    with duckdb.connect(config={"threads": "4", "memory_limit": "2000MB"}) as db:
        calendar, cohorts, securities, rejected = assemble(db, args)
        old_stats, annual_stats = moments(cohorts, SHORT), moments(cohorts, ANNUAL)
        print(f"核出 {len(securities)} 家有同业筛选资料，开始比较滚动年份。", flush=True)
        incumbent = json.loads(args.incumbent.read_text())
        old_weights = np.asarray([incumbent["weights"]["trained"][key] for key in FEATURES])
        if not np.isfinite(old_weights).all() or (old_weights < 0).any() or not math.isclose(float(old_weights.sum()), 1):
            raise ValueError("Old model weights are invalid.")
        assert incumbent["phase_bounds"][0][2] < FIRST_FROZEN.isoformat()
        rolling = replay(cohorts, calendar, securities, (old_stats, annual_stats))
        frozen = replay(cohorts, calendar, securities, (old_stats, annual_stats), old_fixed=old_weights)
        current, fit_info = fit_available(annual_stats, len(calendar))
        if current is None or rolling["summary"] is None or frozen["summary"] is None:
            raise ValueError("No comparable yearly backtests.")
        days = day_num(calendar)
        db.execute(f"""
            CREATE TABLE audit_panel(cik BIGINT, ticker VARCHAR, industry INTEGER, signal INTEGER, entry INTEGER,
                  exit63 INTEGER, exit252 INTEGER, filed INTEGER, period_end INTEGER, shares_filed INTEGER,
                  {", ".join(f"{key} DOUBLE" for key in FEATURES)}, return63 DOUBLE, return252 DOUBLE,
                  eligible_annual_training BOOLEAN)
        """)
        sample_rows = []
        for i, groups in sorted(cohorts.items()):
            eligible = {id(rows) for rows, _ in eligible_training(groups, "annual_return")}
            for group, rows in groups.items():
                sample_rows.extend(
                    (row.cik, securities[row.cik].ticker, group, int(days[i]),
                     int(days[i + 1]) if i + 1 < len(days) else None,
                     int(days[i + 1 + SHORT]) if i + 1 + SHORT < len(days) else None,
                     int(days[i + 1 + ANNUAL]) if i + 1 + ANNUAL < len(days) else None,
                     row.filed, row.period_end, row.shares_filed,
                     *map(float, row.factors), row.short_return, row.annual_return, id(rows) in eligible)
                    for row in rows
                )
        db.executemany(f"INSERT INTO audit_panel VALUES ({','.join('?' for _ in range(len(sample_rows[0])))})", sample_rows)
        counts = db.execute("""
            SELECT count(*),count(DISTINCT(cik,signal)),count(DISTINCT cik),count(return252),
                   count(*) FILTER(WHERE eligible_annual_training),
                   count(*) FILTER(WHERE filed>=signal OR shares_filed>=signal)
            FROM audit_panel
        """).fetchone()
        assert counts[0] == counts[1] and counts[5] == 0 and counts[4] == fit_info["rows"]
        db.execute("COPY audit_panel TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(draft)])
        draft.replace(panel)
    fit_info["last_exit"] = str(calendar[fit_info.pop("last_exit_index")])
    report = dict(
        market="US healthcare under historical SEC SIC", horizon_sessions=ANNUAL, last_calendar_date=str(calendar[-1]),
        selection_fraction=.2, assumed_round_trip_cost_bps=list(COSTS),
        liquidity_screen=dict(min_close_usd=MIN_CLOSE, min_20_session_mean_dollar_volume=MIN_DOLLAR_VOLUME),
        eligible=dict(rows=counts[0], issuers=counts[2], with_annual_labels=counts[3],
                      strict_annual_rows=counts[4], rejected_issuers=rejected),
        rolling_comparison=rolling, frozen_incumbent_comparison=frozen,
        prospective_candidate=dict(weights=dict(zip(FEATURES, map(float, current))), **fit_info),
        sample=dict(file=panel.name, sha256=sha256(panel), dates="days since 1970-01-01"),
        inputs={name: dict(file=getattr(args, name).name, sha256=sha256(getattr(args, name)))
                for name in ("prices", "facts", "identity", "industry", "calendar", "incumbent")},
        sources=SOURCE_LINKS,
        method=[
            "Monthly signals use as-filed five factors; only healthcare groups of three or more eligible issuers.",
            "The label is stock minus cohort return, from next regular close to the close 252 sessions later.",
            "Both rolling methods refit on the same monthly healthcare feature universe, using only earlier completed outcomes.",
            "The fixed comparison starts after the existing production model's training cutoff; both sets of weights are frozen.",
            "Freeze rankings before measuring outcomes, reject the full cohort if any endpoint is missing or the action is unverified.",
            "Select the top fifth of each cohort (include threshold ties), equal-weight cohorts, fixed positions across each window.",
            "Daily maximum drawdown uses marked adjusted prices, carrying missing intermediate marks; both legs split the same assumed cost.",
        ],
        limitations=[
            "Historic vendor data omit some delisting returns. Strict whole-cohort matching can still change which groups are evaluated.",
            "The healthcare subset has selective issuer and sector coverage. Health insurers with financial SIC codes are excluded.",
            "Previously used historical archive, with few truly independent nonoverlapping one-year windows.",
            "Holdings are simulated at adjusted closes. Actual spreads, taxes, liquidity and re-entry costs are unknown.",
        ],
    )
    write_atomic(output, (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode())
    print(output, flush=True)


if __name__ == "__main__":
    main()
