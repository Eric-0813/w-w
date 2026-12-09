import json
import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from analyze import operation_signal, render_result, research_decision, score
from signal_monitor import record_check


SAMPLE = Path(__file__).with_name("examples") / "md-2026-12-08.json"
CUTOFF = date(2026, 12, 9)


class ModelPolicyTest(unittest.TestCase):
    def setUp(self):
        self.report = json.loads(SAMPLE.read_text(encoding="utf-8"))

    def test_old_report_distinguishes_missing_evidence_from_holding(self):
        body, signal = render_result(self.report, CUTOFF, "MD")
        self.assertEqual(signal["decision"]["action"], "insufficient")
        self.assertEqual(signal["action"], "证据不足")
        self.assertIn("**研究结论 · 证据不足**", body)
        self.assertFalse(signal["qualified"])
        self.assertEqual(signal["healthcare_annual_scoring"]["active_mode"], "equal")

    def test_independent_close_conflict_excludes_valuation(self):
        checks = {"NYSE:MD": {"close": {"status": "different"}}}
        _, signal = render_result(self.report, CUTOFF, "MD", quote_checks=checks, require_industry=False)
        self.assertEqual(signal["decision"]["action"], "insufficient")
        self.assertEqual(signal["entry_valuation"]["status"], "unavailable")

    def test_fundamental_candidate_reaches_monitor_without_a_peer_score(self):
        body, signal = render_result(self.report, CUTOFF, "MD", require_industry=False)
        self.assertEqual(signal["decision"]["action"], "buy")
        self.assertEqual(signal["action"], "买入")
        self.assertIsNone(signal["score"])
        self.assertFalse(signal["peer_qualified"])
        self.assertIn(signal["decision"]["label"], body)
        now = datetime.fromisoformat("2026-12-09T09:00:00+08:00")
        with TemporaryDirectory() as folder:
            monitor = Path(folder) / "watch.json"
            self.assertTrue(record_check(monitor, signal, now))
            self.assertFalse(record_check(monitor, signal, now))
            _, insufficient = render_result(self.report, CUTOFF, "MD")
            self.assertTrue(record_check(monitor, insufficient, now))
            state = json.loads(monitor.read_text(encoding="utf-8"))
            self.assertEqual(state["NYSE:MD"]["last_decision"]["action"], "证据不足")

    def test_active_weights_also_drive_the_entry_gate(self):
        _, signal = render_result(self.report, CUTOFF, "MD", require_industry=False)
        row = dict(self.report["target"], peer_group="医疗服务")
        positive = [0] * 5
        vectors = [positive] + [[1, -1 if index < 2 else 1, -1, -1, 1] for index in range(10)]
        issuers = [row] + [
            dict(row, ticker=f"NYSE:PEER{index}", issuer_id=f"cik{index}",
                 filing=f"https://www.sec.gov/Archives/edgar/data/{index}/000000000000000000/filing.htm",
                 share_filing=f"https://www.sec.gov/Archives/edgar/data/{index}/000000000000000000/filing.htm")
            for index in range(1, 11)
        ]
        group = [(issuer, (100, 1000, False, .10, 9, True, vector)) for issuer, vector in zip(issuers, vectors)]
        _, equal, _ = score(group, annual_mode="equal")
        _, legacy, _ = score(group, annual_mode="legacy")
        self.assertLess(equal["score"], 50)
        self.assertGreater(legacy["score"], 50)
        self.assertTrue(all(check["score"] < 50 for check in equal["peer_checks"]))
        for ranking, action in ((equal, "hold"), (legacy, "buy")):
            peer = operation_signal(self.report, ranking, 100)
            choice = research_decision(peer, CUTOFF, row=row, assessment=group[0][1],
                                       audit=signal["source_audit"], entry=signal["entry_valuation"],
                                       value=signal["value_investing_review"])
            self.assertEqual(choice["action"], action)


if __name__ == "__main__":
    unittest.main()
