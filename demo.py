#!/usr/bin/env python3
"""Replay two historical US healthcare stock cases without network access."""
import json
from pathlib import Path
import subprocess
import sys


MODEL = Path(__file__).resolve().parent / "stock-research-model"
CASES = (
    ("MD", "md-2026-12-08-labor-stress.json"),
    ("THC", "thc-2026-12-08-cash-flow-gap.json"),
)
ENGLISH = {
    "buy": "passes model research screen",
    "hold": "hold",
    "sell": "review for reduction",
    "observe": "watch",
    "insufficient": "insufficient evidence",
}


def main():
    if sys.version_info < (3, 9):
        raise SystemExit("The demo requires Python 3.9 or later.")
    print("Stock Research Audit | Historical offline demo")
    print("US close on 2026-12-08 | Equal weights | USD")
    for ticker, name in CASES:
        fixture = MODEL / "examples" / name
        report = json.loads(fixture.read_text(encoding="utf-8"))
        run = subprocess.run(
            [sys.executable, "-B", str(MODEL / "analyze.py"), ticker,
             "--as-of", "2026-12-09", "--input-json", str(fixture),
             "--healthcare-annual-weights", "equal", "--signal-only"],
            check=True, capture_output=True, text=True, encoding="utf-8",
        )
        signal = json.loads(run.stdout)
        decision = signal["decision"]
        target = report["target"]
        print(f"\n{ticker} | ${target['close']:.2f} close | {ENGLISH[decision['action']]}")
        value = signal.get("value_investing_review", {})
        level = value.get("review_price")
        if level is not None:
            print(f"  Stressed review level: ${level:.2f}")
        cash_basis = report["value_investing"]["cash"]
        if cash_basis.get("reference_basis") == "unknown":
            print(f"  Cash-flow evidence gap: {cash_basis['reference_detail']}")
        elif value.get("reason"):
            print(f"  {value['reason']}")
        print(f"  SEC filing: {target['filing']}")


if __name__ == "__main__":
    main()
