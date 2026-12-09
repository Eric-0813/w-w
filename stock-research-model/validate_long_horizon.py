#!/usr/bin/env python3
"""Evaluate the stock score at a 252-session horizon using completed price bars."""
import argparse
from collections import Counter
from datetime import date, timedelta
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from historical_prices import Prices
from train import FEATURES, write_atomic
from train_million import ROOT, fit, sha256, ticker_key


HOLDING_SESSIONS = 252
BASE_MODEL = ROOT / "训练结果-100万条.json"
COST_BPS = (25, 50, 100)
RANK_FRACTION = 0.2


def dates_to_test(calendar, start, end):
    """Select annual windows in chronological order without inspecting returns."""
    previous_exit = date.min
    for signal, entry, exit_ in zip(calendar, calendar[1:], calendar[HOLDING_SESSIONS + 1:]):
        if signal >= start and entry > previous_exit and exit_ <= end:
            yield signal, entry, exit_
            previous_exit = exit_


def quote_reader(args, inputs):
    """Load the adjusted closes and ambiguous actions needed on the test dates."""
    db = duckdb.connect()
    boundaries = sorted({day for windows in inputs.values() for _, entry, exit_ in windows for day in (entry, exit_)})
    boundary = pd.DataFrame({"day": pd.to_datetime(boundaries)})
    db.register("annual_boundaries", boundary)
    closes = db.execute(
        """
        SELECT symbol, date, adj_close FROM read_parquet(?) p
        SEMI JOIN annual_boundaries b ON p.date = b.day
        WHERE volume > 0 AND adj_close > 0 AND isfinite(adj_close)
        """,
        [str(args.prices)],
    ).fetchall()
    quotes = {(symbol, day): close for symbol, day, close in closes}
    if len(quotes) != len(closes):
        raise ValueError("同一证券在试验边界出现重复行情")
    special_events = db.execute(
        """
        SELECT symbol, date FROM read_parquet(?)
        WHERE split_ratio > 0 AND isfinite(split_ratio)
          AND abs(greatest(split_ratio, 1 / split_ratio)
                  - round(greatest(split_ratio, 1 / split_ratio))) > 0.000001
        """,
        [str(args.prices)],
    ).fetchall()
    flagged = {}
    for symbol, day in special_events:
        flagged.setdefault(symbol, []).append(day)
    return db, quotes, flagged


def identity_valid(history, cik, signal, exit_):
    return (
        len(history) == 1 and history[0]["cik"] == cik
        and date.fromisoformat(history[0]["first_observed"]) < signal
        and exit_ <= date.fromisoformat(history[0]["last_observed"]) + timedelta(days=366)
    )


def history_labels(frame, quotes, flagged, links, signal, entry, exit_):
    for row in frame.itertuples():
        history = links.get(ticker_key(row.ticker), [])
        if not identity_valid(history, row.cik, signal, exit_):
            yield row.Index, None, "发行人或代码有效期未核实"
            continue
        buy = quotes.get((row.ticker, entry))
        sell = quotes.get((row.ticker, exit_))
        if buy is None or sell is None:
            yield row.Index, None, "买入或卖出日缺少可用复权收盘"
        elif any(entry < day <= exit_ for day in flagged.get(row.ticker, [])):
            yield row.Index, None, "持有期公司行动口径待核"
        else:
            yield row.Index, sell / buy - 1, ""


def yahoo_label_inputs(cache, tickers):
    prices, omitted = {}, {}
    for symbol, cik in tickers:
        price_file = cache / f"price-{symbol}.json"
        fact_file = cache / f"CIK-{symbol}.json"
        try:
            raw = json.loads(price_file.read_text())
            meta = raw["chart"]["result"][0]["meta"]
            actual_cik = int(json.loads(fact_file.read_text())["cik"])
            if actual_cik != cik or meta["symbol"] != symbol or meta["currency"] != "USD":
                omitted[symbol, cik] = "行情代码、币种或SEC发行人不一致"
            else:
                prices[symbol, cik] = Prices(raw)
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            omitted[symbol, cik] = "缺少或无法读取同发行人Yahoo及SEC缓存"
    return prices, omitted


def yahoo_labels(frame, prices, omitted, links, signal, entry, exit_):
    for row in frame.itertuples():
        instrument = row.ticker, row.cik
        quote = prices.get(instrument)
        if not identity_valid(links.get(ticker_key(row.ticker), []), row.cik, signal, exit_):
            yield row.Index, None, "发行人或代码有效期未核实"
        elif quote is None:
            yield row.Index, None, omitted[instrument]
        else:
            buy, sell = quote.adjusted(entry), quote.adjusted(exit_)
            if buy is None or sell is None:
                yield row.Index, None, "买入或卖出日缺少可用复权收盘"
            elif not quote.returns_ok(entry, exit_):
                yield row.Index, None, "持有期公司行动口径待核"
            else:
                yield row.Index, sell / buy - 1, ""


def net(gross, bps):
    """A round-trip cost scenario, as a percentage of terminal position value."""
    return (1 + gross) * (1 - bps / 10000) - 1


def score_metrics(frame, weights):
    """Rank before reading outcomes and compare both models on the same cohorts."""
    cohort_results = []
    for _, cohort in frame.groupby("industry", sort=False):
        if len(cohort) < 3:
            continue
        peer_ranks = (cohort[list(FEATURES)].rank().to_numpy() - 1) / (len(cohort) - 1)
        outcomes = cohort["annual_return"]
        fitted = pd.Series(np.round(peer_ranks @ weights, 12), index=cohort.index)
        equal = pd.Series(np.round(peer_ranks.mean(axis=1), 12), index=cohort.index)
        selection_count = int(np.ceil(len(cohort) * RANK_FRACTION))
        fitted_top = fitted >= fitted.nlargest(selection_count).min()
        equal_top = equal >= equal.nlargest(selection_count).min()
        finite = outcomes.notna()
        measured = bool(finite.loc[fitted_top | equal_top].all() and finite.sum() >= 3)
        details = {
            "candidates": len(cohort), "labeled": int(finite.sum()),
            "complete": bool(finite.all()), "measured": measured,
            "fitted_top": int(fitted_top.sum()), "equal_top": int(equal_top.sum()),
        }
        if measured:
            details["fitted_gross"] = float(outcomes.loc[fitted_top].mean())
            details["equal_factor_gross"] = float(outcomes.loc[equal_top].mean())
            details["equal_stock_peer_gross"] = float(outcomes.mean())
            details["fitted_rank_ic"] = float(fitted[finite].rank().corr(outcomes[finite].rank())) if (
                fitted[finite].nunique() > 1 and outcomes[finite].nunique() > 1
            ) else None
        cohort_results.append(details)
    included = [row for row in cohort_results if row["measured"]]
    complete = [row for row in included if row["complete"]]
    return {
        "candidate_cohorts": len(cohort_results),
        "included_cohorts": len(included),
        "labeled_candidates": int(frame.annual_return.notna().sum()),
        "candidate_rows": len(frame),
        "complete_cohorts": average_metrics(complete),
        "labeled_peers": average_metrics(included),
    }


def average_metrics(rows):
    if not rows:
        return None
    fields = ("fitted_gross", "equal_factor_gross", "equal_stock_peer_gross", "fitted_rank_ic")
    result = {}
    for field in fields:
        values = [r[field] for r in rows if r[field] is not None]
        result[field] = float(np.mean(values)) if values else None
    # These are matched, separate long-only portfolios, not additive cash returns.
    fitted, equal, peer = (result[field] for field in fields[:3])
    result["fitted_minus_equal_factor_gross"] = fitted - equal
    result["fitted_minus_peer_gross"] = fitted - peer
    result["cost_sensitivity"] = {
        bps: {
            "fitted_net": net(fitted, bps),
            "equal_factor_net": net(equal, bps),
            "fitted_net_minus_equal_factor_net": net(fitted, bps) - net(equal, bps),
            "fitted_net_minus_peer_gross": net(fitted, bps) - peer,
        }
        for bps in COST_BPS
    }
    return result


def report_window(frame, labels, window, weights, train_rows, max_train_exit):
    signal, entry, exit_ = window
    frame = frame.copy()
    exclusions = Counter()
    for index, outcome, reason in labels:
        if outcome is None:
            exclusions[reason] += 1
        else:
            frame.loc[index, "annual_return"] = outcome
    assert len(frame.loc[frame.annual_return.isna()]) == sum(exclusions.values())
    return {
        "signal": signal, "entry": entry, "exit": exit_,
        "training_rows": train_rows,
        "last_training_label_end": max_train_exit,
        "weights": dict(zip(FEATURES, map(float, weights))),
        "unavailable_outcomes": dict(exclusions),
        "results": {
            scope: score_metrics(frame if scope == "all" else frame.loc[frame.focus == scope], weights)
            for scope in ("all", "healthcare", "telecom")
        },
    }


def window_summary(reports):
    summary = {}
    for scope in ("all", "healthcare", "telecom"):
        summary[scope] = {}
        for view in ("complete_cohorts", "labeled_peers"):
            rows = [r["results"][scope][view] for r in reports if r["results"][scope][view] is not None]
            averaged = average_metrics(rows)
            summary[scope][view] = {
                "non_overlapping_windows": len(rows),
                "windows_beating_equal_factor": sum(r["fitted_minus_equal_factor_gross"] > 0 for r in rows),
                "windows_beating_peer_after_50bps": sum(r["cost_sensitivity"][50]["fitted_net_minus_peer_gross"] > 0 for r in rows),
                "average_per_window": averaged,
            }
    return summary


def execute(args):
    model = json.loads(BASE_MODEL.read_text())
    files = {name: getattr(args, name) for name in ("prices", "identity", "archive", "calendar")}
    digests = {name: sha256(path) for name, path in files.items()}
    checks = {"prices": model["input_files"]["prices"], "identity": model["input_files"]["identity"], "archive": model["panel"]}
    for name, expected in checks.items():
        if digests[name] != expected["sha256"]:
            raise ValueError(f"{name} 与存档训练数据版本不一致，无法验证发行人及历史因子")

    all_dates = Prices(json.loads(args.calendar.read_text())).days
    calendar = [day for day in all_dates if day <= args.latest_close]
    if not calendar:
        raise ValueError("截止日之前没有可用行情日历")
    broad_end = date.fromisoformat(model["phase_bounds"][-1][2])
    holdout_start = date.fromisoformat(model["phase_bounds"][-1][1])
    training_cutoff = date.fromisoformat(model["phase_bounds"][0][2])
    fresh_start = broad_end + timedelta(days=1)
    max_day = calendar[-1]
    windows = {
        "walk_forward": list(dates_to_test(calendar, date(2015, 1, 1), min(broad_end, max_day))),
        "frozen_weights": list(dates_to_test(calendar, holdout_start, max_day)),
    }
    db, quotes, flagged = quote_reader(args, windows)
    links = json.loads(args.identity.read_text())["ticker_links"]
    columns = ", ".join(FEATURES)
    panel = db.execute(
        f"""SELECT cik, ticker, industry, focus, phase, signal, entry, exit, filed, shares_filed,
                   {columns}, forward_return FROM read_parquet(?)""",
        [str(args.archive)],
    ).df()
    assert not panel.duplicated(["cik", "signal"]).any()
    assert (panel.filed.lt(panel.signal) & panel.shares_filed.lt(panel.signal)).all()

    eval_frame = panel.assign(annual_return=np.nan)
    last_epoch = date(1970, 1, 1)

    history_reports, frozen_reports = [], []
    for window in windows["walk_forward"]:
        signal, entry, exit_ = window
        num = (signal - last_epoch).days
        train = panel.loc[panel.exit < num]
        signal_rows = eval_frame.loc[panel.signal == num]
        if len(signal_rows) and len(train):
            last_training_exit = last_epoch + timedelta(days=int(train.exit.max()))
            weights = fit(train)
            history_reports.append(report_window(
                signal_rows, history_labels(signal_rows, quotes, flagged, links, signal, entry, exit_),
                window, weights, len(train), last_training_exit,
            ))

    frozen_weights = np.array([model["weights"]["trained"][key] for key in FEATURES])
    frozen_train = panel.loc[panel.phase == 1]
    latest_train_exit = last_epoch + timedelta(days=int(frozen_train.exit.max()))
    assert latest_train_exit <= training_cutoff < holdout_start
    frozen_frames = {
        window: eval_frame.loc[(panel.signal == (window[0] - last_epoch).days) & (panel.phase == 3)]
        for window in windows["frozen_weights"]
    }
    frozen_frames = {window: frame for window, frame in frozen_frames.items() if len(frame)}
    prices, omitted, fixed_cache = {}, {}, set()
    if args.recent_cache and frozen_frames:
        union = pd.concat(frozen_frames.values(), ignore_index=True)[["ticker", "cik"]].drop_duplicates()
        prices, omitted = yahoo_label_inputs(args.recent_cache, union.itertuples(index=False, name=None))
        fixed_cache = set.intersection(*(
            {(row.ticker, row.cik) for row in frame.itertuples()
             if (row.ticker, row.cik) in prices and prices[row.ticker, row.cik].adjusted(window[0]) is not None}
            for window, frame in frozen_frames.items()
        ))

    narrow_reports = []
    for window, signal_rows in frozen_frames.items():
        signal, entry, exit_ = window
        if exit_ <= broad_end:
            labels = history_labels(signal_rows, quotes, flagged, links, signal, entry, exit_)
            source = "训练行情归档的复权序列"
        elif args.recent_cache:
            labels = yahoo_labels(signal_rows, prices, omitted, links, signal, entry, exit_)
            source = "同证券Yahoo复权行情缓存"
        else:
            continue
        frozen_reports.append(dict(report_window(
            signal_rows, labels, window, frozen_weights, len(frozen_train), latest_train_exit,
        ), price_source=source))
        if fixed_cache:
            narrow = signal_rows.loc[[(row.ticker, row.cik) in fixed_cache for row in signal_rows.itertuples()]]
            narrow_reports.append(report_window(
                narrow, yahoo_labels(narrow, prices, omitted, links, signal, entry, exit_),
                window, frozen_weights, len(frozen_train), latest_train_exit,
            ))

    newest_index = next((i for i, day in enumerate(calendar) if day >= fresh_start), None)
    fresh_ready = newest_index is not None and len(calendar) - newest_index - 2 >= HOLDING_SESSIONS
    fresh_progress = {
        "first_post_archive_signal": calendar[newest_index] if newest_index is not None else None,
        "next_session_entry": calendar[newest_index + 1] if (newest_index is not None and newest_index + 1 < len(calendar)) else None,
        "completed_sessions_after_entry": max(0, len(calendar)-newest_index-2) if newest_index is not None else 0,
        "price_calendar_last_close": calendar[-1],
        "full_252_session_window_exists_on_calendar": fresh_ready,
        "evaluation": "前一版归档结束后采集的真正新一年度窗口需要另行评分；此处仅报告快照日历的成熟度。",
    }

    return {
        "horizon_sessions": HOLDING_SESSIONS,
        "requested_last_close": args.latest_close,
        "last_calendar_date_used": max_day,
        "inputs": {key: {"file": files[key].name, "sha256": val} for key, val in digests.items()},
        "sources": {
            **model["sources"],
            "yahoo_adjusted_close": "https://help.yahoo.com/kb/SLN28256.html",
            "rolling_validation": "https://otexts.com/fpp3/tscv.html",
        },
        "method": [
            "信号使用当时已披露股票因子。下一交易日复权收盘买入，之后第252个交易日复权收盘退出。",
            "历史逐年前推只用测试日之前已完成的63个交易日标签重新拟合，检验同一权重方法能否外推一年。另列已冻结原权重的原时间留出段。",
            "固定时间梯级的窗口持有日期不重叠。两段实验可能覆盖部分相同日期，不能相加充当独立窗口。",
            "每个比较组要求至少三家公司，按归档历史SIC设组。先冻结完整可评分名单和各组选前20%，截止分数并列全部纳入，再匹配退出行情。",
            "如任何一种前20%选择缺少退出价格，该同行组整组不计收益。两组都完整时可与有行情的同行等权比较，另有只使用所有同行完整的严格口径。",
            "同一窗口等权平均所纳入同行组，跨窗口也等权。25/50/100基点分别为对一次持有往返交易的独立假设，未估算实际点差、交易冲击、税费或汇率。",
        ],
        "walk_forward_scheduled_windows": len(windows["walk_forward"]),
        "walk_forward": {"summary": window_summary(history_reports), "windows": history_reports},
        "frozen_weight_holdout": {"summary": window_summary(frozen_reports), "windows": frozen_reports},
        "fixed_cached_holdout_sensitivity": {
            "matched_issuers": len(fixed_cache),
            "description": "两个留出窗口都在归档名单且有同发行人行情缓存和信号日行情的固定子样本。名单以现有缓存构造，有事后覆盖偏差。两个窗口均重新做同行排序并用同来源复权行情计收益。",
            "summary": window_summary(narrow_reports),
            "windows": narrow_reports,
        },
        "latest_independent_window_progress": fresh_progress,
        "limitations": [
            "历史价格和证券身份档案覆盖有选择性。归档因子行原本也要求63个交易日可比结果，排除了部分停牌或退市情形。年度退出缺失时不能等同零收益。",
            "一年期回放使用已存在的归档历史。窗口不重叠不保证市场表现统计独立，没有使用这次结果重新选择权重、门槛或交易规则。",
            "以同行替代市场指数，历史SIC同行组不完全等于实时选出的业务同行。样本是美股美元，不能直接外推澳股通信或其他市场。",
            "只检验相对排名，前20%筛选是统一的对照定义，不能当成已经发布的买卖信号，也不能用假设成本下的历史结果承诺未来表现。",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description="按252个交易日实际行情回放股票评分。")
    parser.add_argument("--archive", type=Path, default=ROOT / "训练结果-100万条.样本.parquet")
    parser.add_argument("--prices", type=Path, required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--calendar", type=Path, required=True)
    parser.add_argument("--recent-cache", type=Path)
    parser.add_argument("--latest-close", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "一年期信号验证.json")
    args = parser.parse_args()
    report = execute(args)
    write_atomic(args.output, (json.dumps(report, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\n").encode())
    print(args.output)


if __name__ == "__main__":
    main()
