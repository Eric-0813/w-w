#!/usr/bin/env python3
"""Train a separate mainland-China price model and test transfer to US equities."""
import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from train import write_atomic
from train_million import FEATURES as FUNDAMENTALS, ROOT, sha256
from train_price_extension import FEATURES, HORIZON, TRADE_COST, evaluate, fit, rank_columns, score

SNAPSHOT = "95601e2f1f5b62595a80e735a52da3a64c7446ebe7f8c984e3394b96f90e4778"
DOWNLOAD = "https://github.com/noblechang/a-share-data/releases/tag/FREE_DATA_v0"
DATA_NOTES = "https://github.com/noblechang/a-share-data/blob/main/DATA_SOURCE_DECISION.md"
RETURN_METHOD = "https://www.baostock.com/mainContent?file=localdatafactorInfo.md"
MINIMUM = 10_000_000
LOOKBACK = 84
INTERMEDIATE = (LOOKBACK + 21) // 2
PHASES = (
    ("train", "2010-01-04", "2024-12-31"),
    ("validation", "2025-01-01", "2025-06-30"),
    ("test", "2025-07-01", "2026-09-24"),
)


def build_panel(db, snapshot):
    db.execute("ATTACH ? AS snapshot (READ_ONLY)", [str(snapshot)])
    db.execute("CREATE TABLE phases(phase INTEGER, first_day DATE, last_day DATE)")
    db.executemany("INSERT INTO phases VALUES (?, ?, ?)",
                   [(i, lo, hi) for i, (_, lo, hi) in enumerate(PHASES, 1)])
    bar_count, bar_keys, raw_start, raw_end = db.execute("""
        SELECT count(*), count(DISTINCT (security_id, trade_date)), min(trade_date), max(trade_date)
        FROM snapshot.bars
    """).fetchone()
    n_securities, unique_securities = db.execute("""
        SELECT count(*), count(DISTINCT security_id) FROM snapshot.security_master
    """).fetchone()
    assert bar_count == bar_keys and n_securities == unique_securities
    invalid_scope, = db.execute("""
        SELECT count(*) FROM snapshot.bars b
        LEFT JOIN snapshot.security_master s USING(security_id)
        LEFT JOIN snapshot.trade_calendar c ON b.trade_date = c.calendar_date
        WHERE s.security_id IS NULL OR c.is_trading_day IS DISTINCT FROM 1
           OR b.trade_date < s.list_date OR b.trade_date > s.delist_date
    """).fetchone()
    assert invalid_scope == 0
    db.execute("""
        CREATE TABLE calendar AS
        SELECT calendar_date AS session, (row_number() OVER (ORDER BY calendar_date) - 1)::INTEGER AS t
        FROM snapshot.trade_calendar WHERE is_trading_day = 1
    """)
    db.execute(f"""
        CREATE TABLE panel AS
        WITH source AS (
            SELECT b.security_id, b.trade_date, c.t, s.exchange, b.close, b.volume, b.preclose, b.pctChg,
                (b.tradestatus = 1 AND isfinite(b.close) AND b.close > 0 AND b.volume > 0
                    AND isfinite(b.preclose) AND b.preclose > 0 AND isfinite(b.pctChg)
                    AND abs((b.close / b.preclose - 1) * 100 - b.pctChg) <= .03) AS traded,
                (b.tradestatus = 0 AND b.volume = 0 AND b.preclose > 0 AND b.close = b.preclose) AS flat_suspension
            FROM snapshot.bars b JOIN snapshot.security_master s USING(security_id)
            JOIN calendar c ON b.trade_date = c.session
            WHERE (s.exchange = 'SSE' AND regexp_full_match(s.symbol, '6[0-9]{{5}}'))
               OR (s.exchange = 'SZSE' AND regexp_full_match(s.symbol, '[03][0-9]{{5}}'))
        ), step AS (
            SELECT *, CASE WHEN traded THEN ln(close / preclose) WHEN flat_suspension THEN 0 END AS log_step,
                lag(t) OVER (PARTITION BY security_id ORDER BY t) AS previous_t
            FROM source
        ), segments AS (
            SELECT *, sum((previous_t IS NULL OR previous_t != t - 1 OR log_step IS NULL)::INTEGER)
                    OVER (PARTITION BY security_id ORDER BY t) AS segment
            FROM step
        ), adjusted AS (
            SELECT *, sum(coalesce(log_step, 0)) OVER (PARTITION BY security_id, segment ORDER BY t) AS log_price
            FROM segments
        ), windows AS (
            SELECT *,
                max(log_price) FILTER (WHERE traded) OVER wback AS lback,
                max(log_price) FILTER (WHERE traded) OVER wmid AS lmid,
                max(log_price) FILTER (WHERE traded) OVER w21 AS l21,
                max(log_price) FILTER (WHERE traded) OVER wnext AS lnext,
                max(log_price) FILTER (WHERE traded) OVER wend AS lend,
                CASE WHEN count(log_step) FILTER (WHERE traded) OVER wvol >= 55
                     THEN -stddev_samp(log_step) FILTER (WHERE traded) OVER wvol END AS low_volatility,
                ln(avg(close * volume) FILTER (WHERE traded) OVER wliquid) AS liquidity
            FROM adjusted WINDOW w AS (PARTITION BY security_id, segment ORDER BY t),
                wback AS (w RANGE BETWEEN {LOOKBACK} PRECEDING AND {LOOKBACK} PRECEDING),
                wmid AS (w RANGE BETWEEN {INTERMEDIATE} PRECEDING AND {INTERMEDIATE} PRECEDING),
                w21 AS (w RANGE BETWEEN 21 PRECEDING AND 21 PRECEDING),
                wnext AS (w RANGE BETWEEN 1 FOLLOWING AND 1 FOLLOWING),
                wend AS (w RANGE BETWEEN {HORIZON + 1} FOLLOWING AND {HORIZON + 1} FOLLOWING),
                wvol AS (w RANGE BETWEEN 62 PRECEDING AND CURRENT ROW),
                wliquid AS (w RANGE BETWEEN 20 PRECEDING AND CURRENT ROW)
        ), labeled AS (
            SELECT w.security_id, w.exchange, p.phase,
                CASE WHEN i.snap_date >= w.trade_date - INTERVAL 100 DAYS
                    THEN nullif(split_part(i.industry, '-', 1), '') END AS dated_industry,
                date_diff('day', DATE '1970-01-01', w.trade_date)::INTEGER AS signal,
                date_diff('day', DATE '1970-01-01', e.session)::INTEGER AS entry,
                date_diff('day', DATE '1970-01-01', x.session)::INTEGER AS exit,
                exp(l21 - lback) - 1 AS medium_momentum,
                exp(l21 - lmid) - 1 AS intermediate_momentum,
                1 - exp(log_price - l21) AS short_reversal, low_volatility, liquidity,
                exp(lend - lnext) - 1 AS forward_return
            FROM windows w
            JOIN calendar e ON e.t = w.t + 1
            JOIN calendar x ON x.t = w.t + {HORIZON + 1}
            JOIN phases p ON w.trade_date >= p.first_day AND x.session <= p.last_day
            ASOF LEFT JOIN snapshot.industry i ON w.security_id = i.security_id AND w.trade_date > i.snap_date
            WHERE traded AND lnext IS NOT NULL AND lend IS NOT NULL
        )
        SELECT *, coalesce(dated_industry, 'unclassified:' || exchange) AS industry, 'all' AS focus
        FROM labeled WHERE {" AND ".join(f"isfinite({name})" for name in (*FEATURES, "forward_return"))}
        QUALIFY count(*) OVER (PARTITION BY signal, industry) >= 3
    """)
    return dict(raw_bars=bar_count, raw_security_codes=n_securities, first_date=str(raw_start), last_date=str(raw_end))


def check_us_transfer(db, args, a_share_weights):
    db.read_parquet(str(args.us_prices_panel)).create_view("us_prices")
    db.read_parquet(str(args.us_fundamentals_panel)).create_view("us_fundamentals")
    db.execute(f"""
        CREATE TABLE us_common AS
        SELECT p.phase, p.industry, p.focus, p.signal, p.entry, p.exit, p.forward_return,
               {", ".join("p." + name for name in FEATURES)},
               {", ".join("f." + name for name in FUNDAMENTALS)}
        FROM us_prices p JOIN us_fundamentals f USING(cik, ticker, signal, industry, phase)
        WHERE p.phase = 3
           AND p.signal > date_diff('day', DATE '1970-01-01', DATE '{PHASES[0][2]}')
           AND p.entry = f.entry AND p.exit = f.exit
           AND abs(p.forward_return - f.forward_return) < 1e-8
        QUALIFY count(*) OVER (PARTITION BY p.signal, p.industry) >= 3
    """)
    db.execute(f"""
        CREATE TABLE us_ranked AS SELECT *, {rank_columns((*FEATURES, *FUNDAMENTALS))} FROM us_common
    """)
    fundamentals = json.loads(args.us_fundamentals_weights.read_text())["weights"]["trained"]
    us_price = json.loads(args.us_price_weights.read_text())["learned_weights"]
    weights = {
        "ashare_price_transfer": {key: a_share_weights[key] for key in FEATURES},
        "us_price_model": {key: float(us_price[key]) for key in FEATURES},
        "us_fundamentals_model": {key: float(fundamentals[key]) for key in FUNDAMENTALS},
    }
    return {
        focus: {name: evaluate(db, "us_ranked", score(fitted), 3, focus)
                for name, fitted in weights.items()}
        for focus in ("all", "healthcare", "telecom")
    }


def main():
    parser = argparse.ArgumentParser(description="训练独立沪深量价模型，并核查美股跨市场表现。")
    for name in ("snapshot", "us-prices-panel", "us-fundamentals-panel", "us-price-weights", "us-fundamentals-weights"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "训练结果-1000万条.json")
    args = parser.parse_args()
    output = args.output
    sample = output.with_suffix(".样本.parquet")
    draft = sample.with_suffix(".tmp.parquet")
    snapshot_hash = sha256(args.snapshot)
    if snapshot_hash != SNAPSHOT:
        raise ValueError("Downloaded snapshot does not match the release hash.")

    with TemporaryDirectory(prefix="ashare-training-") as scratch:
        db = duckdb.connect(str(Path(scratch) / "working.duckdb"), config={
            "memory_limit": "2400MB", "threads": "4", "temp_directory": str(Path(scratch) / "spill"),
        })
        try:
            raw_stats = build_panel(db, args.snapshot)
            checks = db.execute("""
                SELECT phase, count(*), count(DISTINCT (security_id, signal)), count(DISTINCT security_id),
                       min(signal), max(exit), count(*) FILTER (WHERE dated_industry IS NULL),
                       count(*) FILTER (WHERE NOT (signal < entry AND entry < exit))
                FROM panel GROUP BY phase ORDER BY phase
            """).fetchall()
            assert [row[0] for row in checks] == [1, 2, 3]
            assert all(n == distinct and bad == 0 for _, n, distinct, _, _, _, _, bad in checks)
            assert all(left[5] < right[4] for left, right in zip(checks, checks[1:]))
            print(f"训练、验证、测试行数 {[row[1] for row in checks]}", flush=True)
            if checks[0][1] < MINIMUM:
                raise ValueError(f"Only {checks[0][1]:,} unique training security-days")
            trained = fit(db)
            print("拟合完成，检验 A 股与美股留出期。", flush=True)
            db.execute(f"""
                CREATE TABLE holdout AS SELECT *, {rank_columns(FEATURES)} FROM panel WHERE phase IN (2,3)
            """)
            strategies = {"fitted": trained, "equal": dict.fromkeys(FEATURES, 1 / len(FEATURES))}
            local_holdout = {name: {kind: evaluate(db, "holdout", score(w), phase) for kind, w in strategies.items()}
                             for phase, name in ((2, "validation"), (3, "test"))}
            us_transfer = check_us_transfer(db, args, trained)
            db.execute("COPY panel TO ? (FORMAT PARQUET, COMPRESSION ZSTD)", [str(draft)])
            os.replace(draft, sample)
            result = dict(
                model="A-share price, risk and liquidity model", research_only=True,
                source=dict(release=DOWNLOAD, methodology=DATA_NOTES, adjustment_method=RETURN_METHOD,
                            snapshot_sha256=snapshot_hash, **raw_stats),
                holding_sessions=HORIZON, assumed_round_trip_cost=TRADE_COST, phase_bounds=PHASES,
                observations={PHASES[phase - 1][0]: dict(rows=n, securities=securities, without_dated_industry=missing)
                              for phase, n, _, securities, _, _, missing, _ in checks},
                learned_weights=trained, ashare_holdout=local_holdout,
                us_transfer_test_after=PHASES[0][2], us_identical_sample_test=us_transfer,
                sample=dict(file=sample.name, sha256=sha256(sample), dates="days since 1970-01-01"),
                limitations=[
                    "A-share exchange identifiers form a separate market namespace from prior SEC CIK samples.",
                    "Close-to-next-close adjusted price proxies use the exchange-provided previous close, not fill and position data.",
                    "Suspended endpoints and missing terminal/delisting quotes are excluded; a reported close does not guarantee fills near daily limits.",
                    "Monthly industry snapshots are lagged; observations without a recent snapshot use an exchange-specific group.",
                    "Overlapping forward windows and the reused US historical comparison limit independent evidence.",
                ],
            )
            write_atomic(output, (json.dumps(result, indent=2) + "\n").encode())
            print(output, flush=True)
        finally:
            db.close()
            draft.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
