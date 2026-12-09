import unittest
from datetime import date, timedelta
from unittest.mock import patch

from replay_healthcare_policy import HORIZON, replay


SOURCE = "https://www.sec.gov/Archives/edgar/data/123/000000000000000000/test.htm"
STOCK = "NYSE:ABC"
BENCHMARK = "NYSEARCA:ETF"


class ReplayTest(unittest.TestCase):
    def setUp(self):
        first = date(2023, 1, 1)
        self.days = []
        for count in range(400):
            day = first + timedelta(days=count)
            if day.weekday() < 5:
                self.days.append(day.isoformat())
        self.data = dict(
            sessions=self.days, benchmark=BENCHMARK,
            prices={
                STOCK: dict(source=SOURCE, currency="USD",
                            closes={day: 100 if index < 2 else 110 for index, day in enumerate(self.days)}),
                BENCHMARK: dict(source=SOURCE, currency="USD",
                                closes={day: 100 for day in self.days}),
            },
            snapshots=[self.snapshot(0)],
        )

    def snapshot(self, index):
        day = self.days[index]
        return dict(as_of=day, report=dict(instrument="equity", model_sector="healthcare",
                                          resolved_ticker=STOCK,
                                          target=dict(quote_currency="USD", close_date=day)))

    @staticmethod
    def decision(action, state):
        return "", dict(decision=dict(action=action, confidence="verified"), score=95, state=state)

    def test_replays_exact_policy_and_fills_next_session_net_of_costs(self):
        def policy(report, cutoff, ticker, **state):
            assert ticker == STOCK
            assert cutoff.isoformat() == report["target"]["close_date"]
            assert state["portfolio"]["as_of"] == cutoff.isoformat()
            assert state["require_industry"]
            return self.decision("buy" if state["healthcare_annual_weights"] == "equal" else "hold", state)

        with patch("replay_healthcare_policy.render_result", side_effect=policy):
            result = replay(self.data, modes=("equal", "legacy"), commission_bps=10, spread_bps=20)
        equal = result["modes"]["equal"]["windows"][0]
        legacy = result["modes"]["legacy"]["windows"][0]
        self.assertEqual(equal["status"], "complete")
        self.assertEqual(equal["entry"], self.days[1])
        self.assertEqual(equal["exit"], self.days[HORIZON + 1])
        self.assertEqual([trade["session"] for trade in equal["trades"]], [self.days[1], self.days[HORIZON + 1]])
        self.assertAlmostEqual(equal["strategy"]["net_return"], .1 * (1.1 * .998 / 1.002 - 1))
        self.assertAlmostEqual(equal["benchmark"]["net_return"], .998 / 1.002 - 1)
        self.assertEqual(legacy["strategy"]["net_return"], 0)
        self.assertGreater(equal["simulated_transaction_cost"], 0)

    def test_explicit_zero_recovery_is_a_loss_and_missing_close_is_unpriced(self):
        with patch("replay_healthcare_policy.render_result", return_value=self.decision("buy", {})):
            close = self.data["prices"][STOCK]["closes"]
            close.pop(self.days[2])
            missing = replay(self.data, modes=("equal",))["modes"]["equal"]["windows"][0]
            self.assertEqual(missing["status"], "incomplete")
            self.assertIsNone(missing["excess_return"])
            self.assertEqual(missing["missing_closes"][self.days[2]], [STOCK])
            self.data["terminal_events"] = [
                dict(ticker=STOCK, session=self.days[2], total_return_value=0, source=SOURCE),
            ]
            lost = replay(self.data, modes=("equal",))["modes"]["equal"]["windows"][0]
            self.assertEqual(lost["status"], "complete")
            self.assertAlmostEqual(lost["strategy"]["net_return"], -.1)
            self.assertEqual(lost["trades"][-1]["side"], "terminal")

    def test_future_report_rejected_and_late_observation_is_immature(self):
        self.data["snapshots"][0]["report"]["target"]["published_on"] = self.days[1]
        late = self.snapshot(-2)
        self.data["snapshots"].append(late)
        with patch("replay_healthcare_policy.render_result", return_value=self.decision("insufficient", {})):
            result = replay(self.data, modes=("equal",))
        self.assertEqual(result["rejected_snapshots"], {"future published_on in research report": 1})
        window = result["modes"]["equal"]["windows"][0]
        self.assertEqual(window["entry"], self.days[-1])
        self.assertEqual(window["status"], "immature")
        self.assertEqual(window["decisions"], {"insufficient": 1})
        self.assertIsNone(window["strategy"]["net_return"])


if __name__ == "__main__":
    unittest.main()
