"""Replay dated research reports with the live model, using next-session fills."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date, datetime
import json
from math import isfinite
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

from analyze import PUBLIC, render_result


HORIZON = 252
MODES = ("equal", "legacy", "annual_candidate")
NEW_YORK = ZoneInfo("America/New_York")
KNOWN_DATES = frozenset(("period_end", "close_date", "published_on", "available_on",
                        "shares_date", "shares_available_on", "filed"))


def units(value, minimum=0, maximum=1e20):
    return type(value) in (int, float) and isfinite(value) and minimum <= value <= maximum


def available_date(snapshot):
    day = date.fromisoformat(snapshot["as_of"])
    if not snapshot.get("observed_at"):
        return day
    observed = datetime.fromisoformat(snapshot["observed_at"].replace("Z", "+00:00"))
    if observed.utcoffset() is None:
        raise ValueError("observed_at must include a time zone")
    return max(day, observed.astimezone(NEW_YORK).date())


def check_report_dates(value, ceiling):
    if isinstance(value, list):
        for entry in value:
            check_report_dates(entry, ceiling)
    elif isinstance(value, dict):
        for name, field in value.items():
            timed = name in KNOWN_DATES or name.endswith(("_published_on", "_filed"))
            if timed and field and date.fromisoformat(field) > ceiling:
                raise ValueError(f"future {name} in research report")
            if isinstance(field, (dict, list)):
                check_report_dates(field, ceiling)


def prepare(data, spread_bps):
    sessions = [date.fromisoformat(value) for value in data["sessions"]]
    if not sessions or sorted(set(sessions)) != sessions:
        raise ValueError("sessions must be unique, sorted completed exchange sessions")
    quotes, spreads, sources = defaultdict(dict), {}, {}
    calendar = set(sessions)
    for ticker, history in data["prices"].items():
        source = history.get("source", "")
        spread = history.get("spread_bps", spread_bps)
        if history.get("currency") != "USD" or not PUBLIC(source) or not units(spread, maximum=1000):
            raise ValueError(f"bad USD price source or spread for {ticker}")
        spreads[ticker], sources[ticker] = spread, source
        for value, close in history["closes"].items():
            day = date.fromisoformat(value)
            if day not in calendar or not units(close, minimum=1e-10):
                raise ValueError(f"invalid total-return close for {ticker} on {day}")
            quotes[day][ticker] = close
    benchmark = data["benchmark"]
    if benchmark not in sources:
        raise ValueError("benchmark requires a sourced USD total-return price series")
    terminal, inactive = defaultdict(dict), {}
    for event in data.get("terminal_events", []):
        day, ticker = date.fromisoformat(event["session"]), event["ticker"]
        value, source = event["total_return_value"], event.get("source", "")
        if (day not in calendar or ticker not in spreads or ticker in inactive
                or not units(value) or not PUBLIC(source)):
            raise ValueError("terminal event requires one dated, sourced value on the adjusted price basis")
        terminal[day][ticker], inactive[ticker] = (value, source), day
    scheduled, rejects = defaultdict(dict), Counter()
    for snapshot in data["snapshots"]:
        try:
            report = snapshot["report"]
            date_as_of = date.fromisoformat(snapshot["as_of"])
            observed = available_date(snapshot)
            ticker, row = report["resolved_ticker"], report["target"]
            if (report["instrument"] != "equity" or report["model_sector"] != "healthcare"
                    or not row or row["quote_currency"] != "USD"):
                raise ValueError("snapshot is outside US healthcare equity replay")
            if observed < sessions[0]:
                raise ValueError("exchange calendar starts after the research snapshot")
            check_report_dates(report, date_as_of)
            slot = scheduled[bisect_right(sessions, observed)]
            if ticker in slot and slot[ticker][0] == observed:
                raise ValueError("duplicate ticker for the same research date")
            if ticker not in slot or slot[ticker][0] < observed:
                slot[ticker] = (observed, snapshot)
        except (KeyError, TypeError, ValueError) as error:
            rejects[str(error)] += 1
    return sessions, quotes, spreads, sources, terminal, inactive, scheduled, rejects


class Portfolio:
    def __init__(self, cash, commission_bps, flat_fee):
        self.cash = cash
        self.units = {}
        self.commission_bps = commission_bps
        self.flat_fee = flat_fee
        self.trades = []

    def mark(self, quotes):
        missing = [ticker for ticker in self.units if ticker not in quotes]
        if missing:
            return None, missing
        return self.cash + sum(q * quotes[ticker] for ticker, q in self.units.items()), []

    def trade(self, day, ticker, price, half_spread_bps, budget=None):
        sell = budget is None
        commission_rate = self.commission_bps / 10_000
        spread_rate = half_spread_bps / 10_000
        rate = commission_rate + spread_rate
        if sell:
            quantity = self.units.get(ticker, 0)
            if not quantity:
                return False
            gross = quantity * price
            if gross * (1 - rate) < self.flat_fee:
                return False
            self.units.pop(ticker)
        else:
            spend = min(budget, self.cash)
            if spend <= self.flat_fee:
                return False
            gross = (spend - self.flat_fee) / (1 + rate)
            self.units[ticker] = self.units.get(ticker, 0) + gross / price
        commission = self.flat_fee + gross * commission_rate
        spread = gross * spread_rate
        self.cash += (gross if sell else -gross) - commission - spread
        if abs(self.cash) < 1e-8:
            self.cash = 0.0
        self.trades.append(dict(session=day.isoformat(), ticker=ticker, side="sell" if sell else "buy",
                                notional=gross, commission=commission, spread=spread))
        return True

    def settle(self, day, events):
        for ticker, (value, source) in events.items():
            if ticker in self.units:
                proceeds = self.units.pop(ticker) * value
                self.cash += proceeds
                self.trades.append(dict(session=day.isoformat(), ticker=ticker, side="terminal",
                                        notional=proceeds, commission=0, spread=0, source=source))


def signals(snapshots, before, portfolio, mode, target_weight, max_weight, diagnostics):
    nav, _ = portfolio.mark(before)
    budgets, decisions = {}, {}
    for ticker, (cutoff, snapshot) in sorted(snapshots.items()):
        if nav is None:
            diagnostics["decisions skipped: unpriced holdings"] += 1
            continue
        target_value = before.get(ticker, 0) * portfolio.units.get(ticker, 0)
        budget = min(nav * target_weight, max(0, nav * max_weight - target_value))
        account = dict(ticker=ticker, as_of=cutoff.isoformat(), currency="USD", net_assets=nav,
                       position_value=target_value, available_cash=portfolio.cash)
        try:
            _, result = render_result(snapshot["report"], cutoff, ticker,
                                      portfolio=account, add_amount=budget, max_weight=max_weight,
                                      sec_facts=snapshot.get("sec_facts"),
                                      sec_peer_facts=snapshot.get("sec_peer_facts"),
                                      sec_provenance=snapshot.get("sec_provenance"),
                                      quote_checks=snapshot.get("quote_checks"),
                                      healthcare_annual_weights=mode, allow_observation_weights=True,
                                      require_industry=True)
            decision = result["decision"]
            action = decision["action"]
            if action not in {"buy", "sell", "hold", "observe", "insufficient"}:
                raise ValueError("unknown model action")
        except (AssertionError, KeyError, TypeError, ValueError) as error:
            diagnostics["snapshot rejected by policy: " + str(error)] += 1
            continue
        score = result.get("score")
        decisions[ticker] = dict(action=action, reason=decision.get("reason"), confidence=decision.get("confidence"),
                                 score=score if type(score) in (int, float) and isfinite(score) else -1)
        budgets[ticker] = budget
    return decisions, budgets


def execute(day, decisions, budgets, quotes, portfolio, spreads, inactive, max_weight, diagnostics):
    trades = sorted((ticker for ticker in decisions if decisions[ticker]["action"] in {"buy", "sell"}),
                    key=lambda ticker: (decisions[ticker]["action"] == "buy", -decisions[ticker]["score"], ticker))
    for ticker in trades:
        sell = decisions[ticker]["action"] == "sell"
        if sell and ticker not in portfolio.units:
            continue
        if ticker not in quotes or day >= inactive.get(ticker, date.max):
            diagnostics["orders unfilled: no tradable close"] += 1
            continue
        price = quotes[ticker]
        budget = None
        if not sell:
            nav, _ = portfolio.mark(quotes)
            if nav is None:
                diagnostics["orders unfilled: unpriced holdings"] += 1
                continue
            capacity = max(0, nav * max_weight - portfolio.units.get(ticker, 0) * price)
            budget = min(budgets[ticker], capacity)
        if not portfolio.trade(day, ticker, price, spreads[ticker] / 2, budget):
            diagnostics["orders unfilled: cash, capacity or fees"] += 1


def performance(path, initial):
    if not path or None in path:
        return dict(net_return=None, max_drawdown=None)
    peak, drawdown = initial, 0
    for current in path:
        peak = max(current, peak)
        drawdown = min(drawdown, current / peak - 1)
    return dict(net_return=path[-1] / initial - 1, max_drawdown=drawdown)


def replay_mode(prepared, benchmark, mode, *, initial_cash, target_weight, max_weight,
                commission_bps, flat_fee):
    sessions, prices, spreads, _, terminals, inactive, scheduled, _ = prepared
    windows, eligible = [], sorted(scheduled)
    earliest = 0
    for start in eligible:
        if start < earliest:
            continue
        portfolio = Portfolio(initial_cash, commission_bps, flat_fee)
        benchmark_portfolio = Portfolio(initial_cash, commission_bps, flat_fee)
        end = start + HORIZON
        if end >= len(sessions):
            observations, diagnostics = [], Counter()
            for index in eligible:
                if index < start:
                    continue
                before = prices[sessions[index - 1]] if index else {}
                decisions, _ = signals(scheduled[index], before, portfolio, mode, target_weight, max_weight, diagnostics)
                observations.extend(decisions.values())
            windows.append(dict(status="immature", entry=sessions[start].isoformat() if start < len(sessions) else None,
                                completed_sessions_after_entry=max(0, len(sessions) - start - 1),
                                decisions=dict(Counter(item["action"] for item in observations)),
                                diagnostics=dict(diagnostics), strategy=performance([], initial_cash),
                                benchmark=performance([], initial_cash)))
            break
        strategy_path, benchmark_path, diagnostics, counts, valuations = [], [], Counter(), Counter(), {}
        for index in range(start, end + 1):
            day, quotes = sessions[index], prices[sessions[index]]
            before = prices[sessions[index - 1]] if index else {}
            if index < end:
                # Research decisions use the portfolio known before the next close.
                decisions, budgets = signals(scheduled.get(index, {}), before, portfolio, mode,
                                             target_weight, max_weight, diagnostics)
                counts.update(item["action"] for item in decisions.values())
            if index == start:
                if (benchmark not in quotes or day >= inactive.get(benchmark, date.max)
                        or not benchmark_portfolio.trade(day, benchmark, quotes[benchmark],
                                                         spreads[benchmark] / 2, initial_cash)):
                    diagnostics["benchmark entry missing"] += 1
            portfolio.settle(day, terminals[day])
            benchmark_portfolio.settle(day, terminals[day])
            if index < end:
                execute(day, decisions, budgets, quotes, portfolio, spreads, inactive, max_weight, diagnostics)
            else:
                for book in (portfolio, benchmark_portfolio):
                    for ticker in list(book.units):
                        if ticker in quotes and not book.trade(day, ticker, quotes[ticker], spreads[ticker] / 2):
                            diagnostics["closing liquidation could not cover fees"] += 1
            strategy_nav, missing = portfolio.mark(quotes)
            benchmark_nav, benchmark_missing = benchmark_portfolio.mark(quotes)
            if missing or benchmark_missing:
                valuations[day.isoformat()] = sorted(set(missing + benchmark_missing))
            strategy_path.append(strategy_nav)
            benchmark_path.append(benchmark_nav)
        strategy = performance(strategy_path, initial_cash)
        benchmark_result = performance(benchmark_path if not diagnostics["benchmark entry missing"] else [], initial_cash)
        starting_snapshots = sum(len(scheduled.get(idx, {})) for idx in range(start, end))
        complete = (not valuations and not any(diagnostics.values()) and not portfolio.units
                    and not benchmark_portfolio.units and sum(counts.values()) == starting_snapshots)
        sold_or_bought = [item for item in portfolio.trades if item["side"] != "terminal"]
        windows.append(dict(
            status="complete" if complete else "incomplete", entry=sessions[start].isoformat(),
            exit=sessions[end].isoformat(), submitted_snapshots=starting_snapshots,
            decisions=dict(counts), strategy=strategy, benchmark=benchmark_result,
            excess_return=(strategy["net_return"] - benchmark_result["net_return"]
                           if complete else None),
            trade_notional_to_initial=sum(item["notional"] for item in sold_or_bought) / initial_cash,
            simulated_transaction_cost=sum(item["commission"] + item["spread"] for item in sold_or_bought),
            diagnostics={key: value for key, value in diagnostics.items() if value},
            missing_closes=valuations, trades=portfolio.trades,
        ))
        earliest = end
    completed = [window for window in windows if window["status"] == "complete"]
    return dict(windows=windows, complete_windows=len(completed),
                incomplete_windows=sum(item["status"] == "incomplete" for item in windows),
                immature_windows=sum(item["status"] == "immature" for item in windows),
                mean_net_return=mean(item["strategy"]["net_return"] for item in completed) if completed else None,
                mean_benchmark_net_return=mean(item["benchmark"]["net_return"] for item in completed) if completed else None,
                mean_excess_return=mean(item["excess_return"] for item in completed) if completed else None)


def replay(data, *, modes=MODES, initial_cash=100_000, target_weight=.1, max_weight=.2,
           commission_bps=5, flat_fee=0, spread_bps=10):
    if (not units(initial_cash, minimum=1e-8) or not units(target_weight, minimum=1e-8, maximum=1)
            or not units(max_weight, minimum=target_weight, maximum=1)
            or not units(commission_bps, maximum=1000) or not units(spread_bps, maximum=1000)
            or not units(flat_fee, maximum=initial_cash) or not set(modes) <= set(MODES)):
        raise ValueError("invalid replay costs, capital, position weights or policy mode")
    prepared = prepare(data, spread_bps)
    source_map, rejected = prepared[3], prepared[-1]
    return dict(
        horizon_sessions=HORIZON, benchmark=data["benchmark"], sources=source_map,
        supplied_snapshots=len(data["snapshots"]), rejected_snapshots=dict(rejected),
        assumptions=dict(initial_cash=initial_cash, target_buy_weight=target_weight, max_single_weight=max_weight,
                         commission_bps=commission_bps, flat_fee=flat_fee,
                         default_full_spread_bps=spread_bps, annual_candidate="research_only",
                         fills="next completed close using continuous USD total-return units",
                         summary="return means cover complete windows only. Audit omissions and compare matched dates.",
                         portfolio="cash after sells may be reused for same-close buys, no cash interest"),
        modes={mode: replay_mode(prepared, data["benchmark"], mode, initial_cash=initial_cash,
                                 target_weight=target_weight, max_weight=max_weight,
                                 commission_bps=commission_bps, flat_fee=flat_fee) for mode in modes},
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Dated snapshots, verified sessions and USD total-return history.")
    parser.add_argument("--snapshot-dir", type=Path, help="Also read research snapshots created by analyze.py.")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--mode", choices=MODES, action="append", help="Repeat to compare policy modes.")
    parser.add_argument("--initial-cash", type=float, default=100_000)
    parser.add_argument("--target-weight", type=float, default=.1)
    parser.add_argument("--max-weight", type=float, default=.2)
    parser.add_argument("--commission-bps", type=float, default=5)
    parser.add_argument("--flat-fee", type=float, default=0)
    parser.add_argument("--spread-bps", type=float, default=10)
    args = parser.parse_args()
    data = json.loads(args.input.read_text(encoding="utf-8"))
    if args.snapshot_dir:
        dated_reports = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(args.snapshot_dir.glob("*.json"))]
        data.setdefault("snapshots", []).extend(dated_reports)
    result = replay(data, modes=args.mode or MODES,
                    initial_cash=args.initial_cash, target_weight=args.target_weight, max_weight=args.max_weight,
                    commission_bps=args.commission_bps, flat_fee=args.flat_fee, spread_bps=args.spread_bps)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as output:
            output.write(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
