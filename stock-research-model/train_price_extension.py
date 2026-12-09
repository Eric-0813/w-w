#!/usr/bin/env python3
"""Fit a price-history model and compare it with the five-factor incumbent on shared rows."""
import argparse
from datetime import date
from itertools import combinations_with_replacement
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import numpy as np

from historical_prices import Prices
from train import write_atomic
from train_million import (
    FEATURES as FUNDAMENTAL_FEATURES, HEALTH_SIC, HORIZON, RECENT_PHASES,
    ROOT, SOURCE_LINKS, TELECOM_SIC, build_universe, sha256, simplex,
)

MINIMUM = 5_000_000
FEATURES = ("medium_momentum", "intermediate_momentum", "short_reversal", "low_volatility", "liquidity")
TRADE_COST = 0.005
BLENDS = (0.0, 0.1, 0.2, 0.3, 0.5, 1.0)


def make_panel(db, args):
    lookback = args.lookback
    intermediate = (lookback + 21) // 2
    candidates = db.execute(
        "SELECT symbol, count(*) FROM read_parquet(?) WHERE date BETWEEN ? AND ? GROUP BY symbol",
        [str(args.prices), *RECENT_PHASES[0][1:]],
    ).fetchall()
    universe = build_universe(candidates, args.identity, args.industry)
    calendar = Prices(json.loads(args.calendar.read_text())).days
    calendar = [day for day in calendar if day <= date.fromisoformat(RECENT_PHASES[-1][2])]
    db.execute("CREATE TABLE calendar(t INTEGER PRIMARY KEY, session DATE UNIQUE)")
    db.executemany("INSERT INTO calendar VALUES (?,?)", enumerate(calendar))
    db.execute("CREATE TABLE phases(phase INTEGER, first_day DATE, last_day DATE)")
    db.executemany("INSERT INTO phases VALUES (?,?,?)",
                   [(phase, lo, hi) for phase, (_, lo, hi) in enumerate(RECENT_PHASES, 1)])
    db.execute("CREATE TABLE issuers(ticker VARCHAR PRIMARY KEY, cik BIGINT UNIQUE, identity_from INTEGER, identity_to INTEGER)")
    db.executemany("INSERT INTO issuers VALUES (?,?,?,?)",
                   [(ticker, cik, first, last) for ticker, (cik, _, first, last, _) in universe.items()])
    db.execute("CREATE TABLE observed_sic(cik BIGINT, filed INTEGER, sic INTEGER)")
    # If two same-day filings disagree, use the last dated industry observation,
    # with the same deterministic tie order as the incumbent.
    db.executemany("INSERT INTO observed_sic VALUES (?,?,?)", [
        (cik, filed, sic) for cik, industry, *_ in universe.values() for filed, sic in dict(industry).items()
    ])
    health = ", ".join(map(str, sorted(HEALTH_SIC)))
    telecom = ", ".join(map(str, sorted(TELECOM_SIC)))
    db.execute(f"""
        CREATE TABLE panel AS
        WITH source AS (
            SELECT i.*, c.t, date_diff('day', DATE '1970-01-01', c.session)::INTEGER AS signal,
                   p.close, p.adj_close AS price, p.volume, p.split_ratio
            FROM read_parquet(?) p JOIN issuers i ON p.symbol = i.ticker
            JOIN calendar c ON p.date = c.session
            WHERE p.volume > 0 AND p.close > 0 AND p.adj_close > 0
              AND isfinite(p.volume) AND isfinite(p.close) AND isfinite(p.adj_close)
        ), windows AS (
            SELECT *,
              max(price) OVER wback AS pback, max(price) OVER wmid AS pmid, max(price) OVER w21 AS p21,
              max(price) OVER wnext AS pnext, max(price) OVER wend AS pend,
              CASE WHEN lag(t) OVER w = t - 1 THEN ln(price / lag(price) OVER w) END AS log_return,
              max(CASE WHEN split_ratio > 0 AND greatest(split_ratio,1/split_ratio)
                         != round(greatest(split_ratio,1/split_ratio)) THEN 1 ELSE 0 END)
                  OVER (PARTITION BY ticker ORDER BY t RANGE BETWEEN {lookback} PRECEDING AND {HORIZON + 1} FOLLOWING) AS has_complex_action
            FROM source WINDOW w AS (PARTITION BY ticker ORDER BY t),
                wback AS (w RANGE BETWEEN {lookback} PRECEDING AND {lookback} PRECEDING),
                wmid AS (w RANGE BETWEEN {intermediate} PRECEDING AND {intermediate} PRECEDING),
                w21 AS (w RANGE BETWEEN 21 PRECEDING AND 21 PRECEDING),
                wnext AS (w RANGE BETWEEN 1 FOLLOWING AND 1 FOLLOWING),
                wend AS (w RANGE BETWEEN {HORIZON + 1} FOLLOWING AND {HORIZON + 1} FOLLOWING)
        ), features AS (
            SELECT *,
              p21 / pback - 1 AS medium_momentum,
              p21 / pmid - 1 AS intermediate_momentum,
              1 - price / p21 AS short_reversal,
              CASE WHEN count(log_return) OVER volatility_window >= 55
                   THEN -stddev_samp(log_return) OVER volatility_window END AS low_volatility,
              ln(avg(close * volume) OVER (
                  PARTITION BY ticker ORDER BY t RANGE BETWEEN 20 PRECEDING AND CURRENT ROW
              )) AS liquidity
            FROM windows
            WINDOW volatility_window AS (PARTITION BY ticker ORDER BY t RANGE BETWEEN 62 PRECEDING AND CURRENT ROW)
        ), eligible AS (
            SELECT phase, f.cik, ticker, sic, (sic // 100)::INTEGER AS industry, signal,
                date_diff('day', DATE '1970-01-01', e.session)::INTEGER AS entry,
                date_diff('day', DATE '1970-01-01', x.session)::INTEGER AS exit,
                CASE WHEN sic IN ({health}) THEN 'healthcare'
                     WHEN sic IN ({telecom}) THEN 'telecom' ELSE 'other' END AS focus,
                {", ".join(FEATURES)}, pend / pnext - 1 AS forward_return
            FROM features f
            ASOF JOIN observed_sic s ON f.cik = s.cik AND f.signal > s.filed
            JOIN calendar e ON e.t = f.t + 1
            JOIN calendar x ON x.t = f.t + {HORIZON + 1}
            JOIN calendar c ON c.t = f.t
            JOIN phases p ON c.session >= p.first_day AND x.session <= p.last_day
            WHERE pnext IS NOT NULL AND pend IS NOT NULL AND has_complex_action = 0
                AND signal > identity_from
                AND date_diff('day', DATE '1970-01-01', x.session) <= identity_to + 366
                AND sic BETWEEN 100 AND 9999 AND (sic < 6000 OR sic >= 7000)
        )
        SELECT * FROM eligible
        WHERE {" AND ".join(f"isfinite({name})" for name in (*FEATURES, "forward_return"))}
        QUALIFY count(*) OVER (PARTITION BY signal, industry) >= 3
    """, [str(args.prices)])
    return len(universe)


def rank_columns(names):
    group = "PARTITION BY signal, industry"
    return ", ".join(
        f"(rank() OVER ({group} ORDER BY {name}) + (count(*) OVER ({group}, {name}) - 1) / 2 - 1)"
        f" / (count(*) OVER ({group}) - 1) - .5 AS r_{name}" for name in names
    )


def fit(db):
    features = [f"r_{name}" for name in FEATURES]
    products = list(combinations_with_replacement(range(len(features)), 2))
    moments = [f"sum(w * {features[i]} * {features[j]}) / sum(w)" for i, j in products]
    moments += [f"sum(w * {feature} * r_forward_return) / sum(w)" for feature in features]
    values = db.execute(f"""
        WITH ranks AS (
            SELECT signal, industry, {rank_columns((*FEATURES, "forward_return"))},
                   count(*) OVER (PARTITION BY signal, industry) AS cohort
            FROM panel WHERE phase = 1
        ), groups AS (
            SELECT signal, count(DISTINCT industry) AS peer_groups FROM ranks GROUP BY signal
        ), weighted AS (
            SELECT ranks.*, 1.0 / (cohort * peer_groups) AS w FROM ranks JOIN groups USING(signal)
        )
        SELECT {", ".join(moments)} FROM weighted
    """).fetchone()
    n = len(features)
    gram = np.zeros((n, n))
    for (i, j), value in zip(products, values):
        gram[i, j] = gram[j, i] = value
    regularization = .003
    prior = np.full(n, 1 / n)
    gram += np.eye(n) * regularization
    goal = np.asarray(values[len(products):]) + regularization * prior
    step = 1 / np.linalg.eigvalsh(gram).max()
    weights = prior
    for _ in range(5000):
        updated = simplex(weights - step * (gram @ weights - goal))
        if np.max(np.abs(updated - weights)) < 1e-12:
            return dict(zip(FEATURES, map(float, updated)))
        weights = updated
    raise RuntimeError("Price-factor fit did not converge")


def score(weights):
    return " + ".join(f"r_{name} * {weight:.17g}" for name, weight in weights.items())


def evaluate(db, frame, prediction, phase, focus="all"):
    frame_filter = "" if focus == "all" else "AND focus = ?"
    daily = db.execute(f"""
        WITH cohort AS (
            SELECT signal, industry, entry, exit, forward_return, round(({prediction}), 12) AS prediction
            FROM {frame} WHERE phase = ? {frame_filter}
            QUALIFY count(*) OVER (PARTITION BY signal, industry) >= 3
        ), ranked AS (
            SELECT *,
                   rank() OVER (PARTITION BY signal, industry ORDER BY prediction)
                       + (count(*) OVER (PARTITION BY signal, industry, prediction) - 1) / 2 AS pred_rank,
                   rank() OVER (PARTITION BY signal, industry ORDER BY forward_return)
                       + (count(*) OVER (PARTITION BY signal, industry, forward_return) - 1) / 2 AS ret_rank,
                   max(prediction) OVER (PARTITION BY signal, industry) AS best
            FROM cohort
        ), peer_groups AS (
            SELECT signal, industry, min(entry) AS entry, max(exit) AS exit, count(*) AS n,
                   corr(pred_rank, ret_rank) AS ic,
                   avg(forward_return) FILTER (WHERE prediction = best) - avg(forward_return) AS gross
            FROM ranked GROUP BY signal, industry
        )
        SELECT signal, min(entry), max(exit), sum(n),
               avg(CASE WHEN isfinite(ic) THEN ic ELSE 0 END), avg(gross)
        FROM peer_groups GROUP BY signal ORDER BY signal
    """, [phase] if focus == "all" else [phase, focus]).fetchall()
    if not daily:
        return None
    nonoverlap, last_exit = [], -100_000
    for row in daily:
        if row[1] > last_exit:
            last_exit = row[2]
            nonoverlap.append(row)
    ic = float(np.mean([row[4] for row in daily]))
    gross = float(np.mean([row[5] for row in daily]))
    nonoverlap_net = float(np.mean([row[5] for row in nonoverlap])) - TRADE_COST
    return dict(rows=sum(row[3] for row in daily), dates=len(daily), rank_ic=ic, gross_spread=gross,
                cost_adjusted_spread=gross - TRADE_COST, nonoverlap_windows=len(nonoverlap),
                nonoverlap_cost_adjusted_spread=nonoverlap_net)


def compare(db, args, trained):
    original = json.loads(args.incumbent_weights.read_text())["weights"]["trained"]
    reference = {name: float(original[name]) for name in FUNDAMENTAL_FEATURES}
    if not np.isfinite(list(reference.values())).all():
        raise ValueError("Existing weights are not finite")
    db.read_parquet(str(args.incumbent_panel)).create_view("incumbent", replace=True)
    db.execute("""
        CREATE TABLE common AS
        SELECT p.phase, p.industry, p.focus, p.signal, p.entry, p.exit, p.forward_return,
               p.* EXCLUDE (phase, industry, focus, signal, entry, exit, forward_return),
               i.cash_quality, i.valuation, i.growth, i.leverage, i.momentum
        FROM panel p JOIN incumbent i USING(cik, ticker, signal, industry, phase)
        WHERE p.phase IN (2, 3) AND p.entry = i.entry AND p.exit = i.exit
          AND abs(p.forward_return - i.forward_return) < 1e-8
        QUALIFY count(*) OVER (PARTITION BY p.signal, p.industry) >= 3
    """)
    db.execute(f"""
        CREATE TABLE paired AS
        WITH ranked AS (
            SELECT signal, industry, phase, focus, entry, exit, forward_return,
                   {rank_columns((*FEATURES, *FUNDAMENTAL_FEATURES))}
            FROM common
        ), scores AS (
            SELECT *, round(({score(trained)}), 12) AS price_score,
                   round(({score(reference)}), 12) AS fundamentals_score
            FROM ranked
        )
        SELECT *, {rank_columns(("price_score", "fundamentals_score"))} FROM scores
    """)
    blend_score = lambda w: f"{w} * r_price_score + {1 - w} * r_fundamentals_score"
    validation = {w: evaluate(db, "paired", blend_score(w), 2) for w in BLENDS}
    if any(view is None for view in validation.values()):
        raise ValueError("No matched rows for validation.")
    chosen = max(BLENDS, key=lambda w: (validation[w]["cost_adjusted_spread"], -w))
    test = {
        focus: {name: evaluate(db, "paired", expression, 3, focus) for name, expression in (
            ("incumbent", blend_score(0)), ("validation_selected_blend", blend_score(chosen)),
            ("price_only", blend_score(1)),
        )}
        for focus in ("all", "healthcare", "telecom")
    }
    return dict(validation=validation, chosen_price_weight=chosen, test=test)


def main():
    parser = argparse.ArgumentParser(description="训练真实历史发行人交易日样本上的行情模型。")
    for name in ("prices", "identity", "industry", "calendar", "incumbent-panel", "incumbent-weights"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--lookback", type=int, choices=(63, 84, 126, 252), default=84,
                        help="中期动量的交易日回看长度。")
    parser.add_argument("--output", type=Path, default=ROOT / "训练结果-500万条.json")
    args = parser.parse_args()
    output = args.output
    sample_path = output.with_suffix(".样本.parquet")
    draft = sample_path.with_suffix(".tmp.parquet")
    with TemporaryDirectory(prefix="stock-price-training-") as scratch:
        db = duckdb.connect(str(Path(scratch) / "working.duckdb"), config={
            "memory_limit": "2000MB", "threads": "4", "temp_directory": str(Path(scratch) / "spill"),
        })
        try:
            universe_size = make_panel(db, args)
            counts = db.execute("""
                SELECT phase, count(*), count(DISTINCT (cik, signal)), count(DISTINCT cik),
                       min(signal), max(exit), count(*) FILTER (WHERE signal >= entry OR entry >= exit)
                FROM panel GROUP BY phase ORDER BY phase
            """).fetchall()
            assert [row[0] for row in counts] == [1, 2, 3]
            assert all(n == distinct and bad == 0 for _, n, distinct, _, _, _, bad in counts)
            assert all(left[5] < right[4] for left, right in zip(counts, counts[1:]))
            print(f"训练、验证、测试行数 {[row[1] for row in counts]}", flush=True)
            db.read_parquet(str(args.incumbent_panel)).create_view("incumbent", replace=True)
            new_rows = db.execute("""
                SELECT count(*) FROM panel p ANTI JOIN incumbent i USING(cik, signal) WHERE p.phase = 1
            """).fetchone()[0]
            if new_rows < MINIMUM:
                raise ValueError(f"Only {new_rows:,} new distinct training issuer-days; expected {MINIMUM:,}.")
            print(f"原训练档案以外的实际发行人交易日 {new_rows:,}，开始拟合。", flush=True)
            trained = fit(db)
            print("拟合完成，检验留出期。", flush=True)
            db.execute(f"""
                CREATE TABLE price_holdout AS
                SELECT *, {rank_columns(FEATURES)} FROM panel WHERE phase IN (2,3)
            """)
            equal = dict.fromkeys(FEATURES, 1 / len(FEATURES))
            price_results = {
                name: {kind: evaluate(db, "price_holdout", score(weights), phase)
                       for kind, weights in (("fitted", trained), ("equal_price_factors", equal))}
                for phase, name in ((2, "validation"), (3, "test"))
            }
            paired = compare(db, args, trained)
            db.execute("COPY panel TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(draft)])
            draft.replace(sample_path)
            result = dict(
                model="supplemental price, risk and liquidity ranking", research_only=True,
                holding_sessions=HORIZON, phase_bounds=RECENT_PHASES, price_data_through=RECENT_PHASES[-1][2],
                feature_sessions=dict(medium_momentum=[args.lookback, 21],
                                      intermediate_momentum=[(args.lookback + 21) // 2, 21],
                                      short_reversal=21, low_volatility=63,
                                      minimum_observed_one_day_returns=55, liquidity=21),
                minimum_new_training_issuer_days=MINIMUM, new_training_issuer_days=new_rows,
                observations={RECENT_PHASES[phase - 1][0]: dict(rows=n, issuers=issuers)
                              for phase, n, _, issuers, *_ in counts},
                candidate_issuers=universe_size, learned_weights=trained,
                assumed_round_trip_cost=TRADE_COST, standalone_holdout=price_results, matched_holdout=paired,
                sample=dict(file=sample_path.name, sha256=sha256(sample_path), dates="days since 1970-01-01"),
                inputs={name: dict(file=getattr(args, name).name, sha256=sha256(getattr(args, name)))
                        for name in ("prices", "identity", "industry", "calendar", "incumbent_panel", "incumbent_weights")},
                sources=SOURCE_LINKS,
                limitations=[
                    "Rows have observed price, volume and price labels, without mandatory financial factors.",
                    "Earlier identities are dated SEC reports; a price symbol is linked to a single issuer across the panel.",
                    "Missing terminal/delisting prices can remove observations, and corporate actions can remain imperfect.",
                    "Forward windows overlap; nonoverlapping results are reported separately.",
                    "Previously used chronological holdout is a comparison, not a fresh external validation set.",
                    "Cost is a flat illustrative assumption, not a portfolio simulation or a guarantee of execution.",
                ],
            )
            write_atomic(output, (json.dumps(result, indent=2) + "\n").encode())
            print(output, flush=True)
        finally:
            db.close()
            draft.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
