"""Replay a Berkshire 13F observation on the audited 252-session healthcare panel."""
import argparse
from collections import defaultdict
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
import json
import math

import duckdb

from berkshire_disclosures import (
    HOLDINGS_FILE, ROOT, TRANSACTIONS_FILE, comparable_quarters, holdings_by_period, read_filings,
    reported_trades, valid_cusip,
)


PANEL_FILE = ROOT / "训练结果-美股医疗一年期.样本.parquet"
REPORT_FILE = ROOT / "伯克希尔医疗观察回测.json"
EPOCH = date(1970, 1, 1)
COSTS_BPS = (25, 50, 100)
OVERLAY = 0.05
TRADE_LOOKBACK_DAYS = 90
FEATURES = ("cash_quality", "valuation", "growth", "leverage", "momentum")
# Dates below include a conservative month-end or year-end publication allowance.
# The CIK identifies an issuer and the CUSIP identifies the exact share class.
IDENTITIES = {
    200406: ("JNJ", "478160104", "2010-02-09",
             "https://www.sec.gov/Archives/edgar/data/200406/000009374810000028/johnjext09.txt"),
    927066: ("DVA", "23918K108", "2010-05-04",
             "https://www.sec.gov/Archives/edgar/data/927066/000091957410003102/d1096664_13g.htm"),
    1551152: ("ABBV", "00287Y109", "2018-12-31",
              "https://www.sec.gov/divisions/corpfin/cf-noaction/14a-8/2018/unitedchurchetal122118-14a8-incoming.pdf#page=17"),
    14272: ("BMY", "110122108", "2010-08-31",
            "https://www.sec.gov/Archives/edgar/data/923202/000093247110002757/taxmanaged102.htm"),
    78003: ("PFE", "717081103", "2019-03-31",
            "https://www.sec.gov/files/divisions/corpfin/cf-noaction/14a-8/2019/internationalbrotherhoodetal022819-14a8.pdf#page=22"),
    875045: ("BIIB", "09062X103", "2019-02-08",
             "https://www.sec.gov/Archives/edgar/data/875045/000110465919006789/a19-4191_8sc13ga.htm"),
    927653: ("MCK", "58155Q103", "2017-02-07",
             "https://www.sec.gov/Archives/edgar/data/927653/000008025517001072/mck13gadec16.txt"),
    1932393: ("GEHC", "36266G107", "2024-02-09",
              "https://www.sec.gov/Archives/edgar/data/1422848/000142284824000041/SEC13G_Filing.htm"),
}


def date_at(offset):
    return EPOCH + timedelta(days=offset)


def midrank(values):
    counts = defaultdict(int)
    for value in values:
        counts[value] += 1
    ranks, below = {}, 0
    for value, count in sorted(counts.items()):
        ranks[value] = (below + (count - 1) / 2) / (len(values) - 1)
        below += count
    return [ranks[value] for value in values]


def top_fifth(rows, scores):
    # Keep selection counts identical even when the comparison changes a tie.
    return sorted(range(len(rows)), key=lambda i: (-round(scores[i], 12), rows[i][0]))[:math.ceil(len(rows) / 5)]


def historical_flags(filings, signal):
    visible = [filing for filing in filings if date.fromisoformat(filing["filed"]) < signal]
    positive = {}
    for cik, (ticker, cusip, verified, _) in IDENTITIES.items():
        if date.fromisoformat(verified) >= signal:
            continue
        periods = holdings_by_period(visible, cusip)
        end_dates = sorted(periods, reverse=True)
        if len(end_dates) < 2:
            continue
        current, previous = (periods[end] for end in end_dates[:2])
        if not comparable_quarters(current, previous):
            continue
        if current["shares"] > 0 and previous["shares"] == 0:
            positive[cik] = dict(ticker=ticker, period_end=current["period_end"], filed=current["filed"],
                                 shares=current["shares"], source=current["source"])
    return positive


def transaction_matches(filings_by_issuer, signal, group):
    earliest = (signal - timedelta(days=TRADE_LOOKBACK_DAYS)).isoformat()
    signal_text = signal.isoformat()
    matches = []
    for cik, ticker, *_ in group:
        filings = [record for record in filings_by_issuer.get(cik, [])
                   if record["filed"] < signal_text]
        recent = [
            trade for trade in reported_trades(filings, f"cik{cik}")
            if trade["date"] and trade["date"] <= trade["filed"] and (trade.get("shares") or 0) > 0
            and earliest <= trade["filed"]
        ]
        if recent:
            matches.append(dict(ticker=ticker, cik=cik, signal=signal_text, recent=recent))
    return matches


def replay(panel, holdings, transactions):
    with duckdb.connect() as db:
        rows = db.execute(
            f"""SELECT cik, ticker, industry, signal, entry, exit252, {', '.join(FEATURES)}, return252
            FROM read_parquet(?) WHERE filed < signal AND shares_filed < signal
            ORDER BY signal, industry, cik""", [str(panel)]
        ).fetchall()
    filings = read_filings(holdings, date_at(max(row[3] for row in rows)))
    filings_by_issuer = defaultdict(list)
    for filing in read_filings(transactions, date_at(max(row[3] for row in rows))):
        filings_by_issuer[int(filing["issuer"]["cik"])].append(filing)
    originals = [date.fromisoformat(f["filed"]) for f in filings if f["amendment_type"] == "original"]
    if len(originals) < 2:
        raise ValueError("Two original 13F reports are required for a period comparison.")
    grouped = defaultdict(lambda: defaultdict(list))
    for cik, ticker, industry, signal, entry, exit_date, *metrics, ret in rows:
        grouped[signal][industry].append((cik, ticker, entry, exit_date, metrics, ret))
    windows, cohort_count, flags_seen, skipped, trade_matches = [], 0, [], 0, []
    for signal, groups in grouped.items():
        day = date_at(signal)
        if day <= originals[1]:
            continue
        overlay = historical_flags(filings, day)
        base_returns, shadow_returns, additions, removals, cohort_flags = [], [], [], [], []
        for group in groups.values():
            if len(group) < 3 or any(row[-1] is None for row in group):
                skipped += 1
                continue
            assert len({(row[2], row[3]) for row in group}) == 1
            flags = [row[0] in overlay and row[1] == overlay[row[0]]["ticker"] for row in group]
            cohort_flags.extend(overlay[row[0]] for row, matched in zip(group, flags) if matched)
            trade_matches.extend(transaction_matches(filings_by_issuer, day, group))
            matrix = [midrank(column) for column in zip(*(row[4] for row in group))]
            equal = [sum(ranks) / len(FEATURES) for ranks in zip(*matrix)]
            boost = [score + OVERLAY * matched for score, matched in zip(equal, flags)]
            base, shadow = top_fifth(group, equal), top_fifth(group, boost)
            base_returns.append(sum(group[index][-1] for index in base) / len(base))
            shadow_returns.append(sum(group[index][-1] for index in shadow) / len(shadow))
            additions.extend(group[index][1] for index in sorted(set(shadow) - set(base)))
            removals.extend(group[index][1] for index in sorted(set(base) - set(shadow)))
            entry, tail = group[0][2:4]
            cohort_count += 1
        if base_returns:
            flags_seen.extend(cohort_flags)
            windows.append(dict(
                signal=day.isoformat(), entry=date_at(entry).isoformat(), exit=date_at(tail).isoformat(),
                cohorts=len(base_returns), flags=cohort_flags, added=additions, removed=removals,
                equal_gross=sum(base_returns) / len(base_returns), shadow_gross=sum(shadow_returns) / len(shadow_returns),
            ))
    coverage = dict(
        candidate_panel_rows=len(rows), matched_cohorts=cohort_count, skipped_cohorts=skipped,
        flagged_issuer_months=len(flags_seen), distinct_flagged_issuers=len({f["ticker"] for f in flags_seen}),
        distinct_flagged_disclosures=len({(f["ticker"], f["period_end"], f["filed"]) for f in flags_seen}),
        filings_available_before_last_signal=len(filings),
    )
    unique_trades = {
        (match["cik"], trade["source"], trade["date"], trade["code"], trade["security"],
         trade["shares"], trade.get("price"))
        for match in trade_matches for trade in match["recent"]
    }
    diagnostic = dict(
        archive_supplied=transactions.is_file(), filing_lookback_calendar_days=TRADE_LOOKBACK_DAYS,
        matching_issuer_months=len(trade_matches), distinct_issuers=len({match["cik"] for match in trade_matches}),
        distinct_reported_purchase_tuples=sum(trade[3] == "P" for trade in unique_trades),
        distinct_reported_sale_tuples=sum(trade[3] == "S" for trade in unique_trades),
        matches=trade_matches,
    )
    return windows, coverage, diagnostic


def describe(windows):
    if not windows:
        return None
    costs = {}
    for cost in COSTS_BPS:
        retention = 1 - cost / 10_000
        equal = [(1 + row["equal_gross"]) * retention - 1 for row in windows]
        shadow = [(1 + row["shadow_gross"]) * retention - 1 for row in windows]
        diffs = [second - first for first, second in zip(equal, shadow)]
        costs[str(cost)] = dict(
            equal_mean_net_return=sum(equal) / len(equal),
            shadow_mean_net_return=sum(shadow) / len(shadow),
            shadow_minus_equal_mean=sum(diffs) / len(diffs),
            shadow_win_windows=sum(value > 1e-10 for value in diffs),
            shadow_loss_windows=sum(value < -1e-10 for value in diffs),
        )
    return dict(
        windows=len(windows), changed_windows=sum(bool(row["added"]) for row in windows),
        first_signal=windows[0]["signal"], last_signal=windows[-1]["signal"], net_cost_sensitivity=costs,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--holdings", type=Path, default=HOLDINGS_FILE)
    parser.add_argument("--transactions", type=Path, default=TRANSACTIONS_FILE)
    parser.add_argument("--panel", type=Path, default=PANEL_FILE)
    parser.add_argument("--output", type=Path, default=REPORT_FILE)
    args = parser.parse_args()
    assert all(valid_cusip(cusip) for _, cusip, _, _ in IDENTITIES.values())
    windows, coverage, diagnostic = replay(args.panel, args.holdings, args.transactions)
    independent, until = [], ""
    for window in windows:
        if window["entry"] > until:
            independent.append(window)
            until = window["exit"]
    report = dict(
        horizon_trading_sessions=252, score_bonus=OVERLAY,
        rule="Compare equal five-factor ranks with a fixed five-point bonus for a newly disclosed US share class.",
        production_status="observational_only",
        method=[
            "Use source dates strictly earlier than the signal. Quarter-end positions and subsequent amendments are not backfilled.",
            "Apply bonus when the latest public report shows positive long shares after zero reported shares in the preceding verified quarter. "
            "If the data indicate confidential omissions in that quarter, a missing security does not count as zero.",
            "Reconstruct the selected healthcare issuer universe and hold from the next regular close to the close 252 sessions later.",
            "Select a fixed top fifth within each eligible industry cohort; weight selected stocks and cohorts equally in both arms.",
            "Discard entire cohorts with missing endpoint returns. Apply the same round-trip cost to both portfolios.",
            "Non-overlapping sample chosen chronologically without regard to the strategy or return; monthly windows overlap.",
            "Separately count matched nonderivative Form 4/5 P and S disclosures in the prior 90 calendar days. "
            "Discard same-day filings and unresolved amendments. The trade diagnostic does not change the comparison.",
        ],
        limitations=[
            "Positive disclosure is a holding observation, not a contemporaneous trade or identification of the investment decision maker. "
            "Security-class changes and other corporate actions may affect the reported positions.",
            "CUSIP and CIK are manually mapped for verifiable candidate issuers only; other issuers have no overlay.",
            "Results describe this small healthcare panel and its historically available data; no predictive weight is promoted.",
        ],
        coverage=coverage, monthly_overlapping=describe(windows), non_overlapping=describe(independent),
        reported_transactions=diagnostic,
        identities={str(cik): dict(ticker=ticker, cusip=cusip, available_by=verified, source=source)
                    for cik, (ticker, cusip, verified, source) in IDENTITIES.items()},
        inputs={file.name: sha256(file.read_bytes()).hexdigest()
                for file in (args.panel, args.holdings, args.transactions) if file.is_file()},
        affected_windows=[window for window in windows if window["flags"]],
        non_overlapping_signal_dates=[window["signal"] for window in independent],
    )
    draft = args.output.with_suffix(".tmp")
    draft.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    draft.replace(args.output)
    print(json.dumps({key: report[key] for key in ("coverage", "monthly_overlapping", "non_overlapping")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
