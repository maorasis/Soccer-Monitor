import asyncio
import math
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import goals_model as gm
import under_engine as engine
import under_shadow as shadow
from goal_inference import GoalEstimate
from market_discovery import UnderMarket

CONFIG = engine.EngineConfig()


class GoalsModelTests(unittest.TestCase):
    def test_posterior_with_no_data_is_the_prior_rate(self):
        self.assertAlmostEqual(gm.posterior_rate(2.7, 0, 0, 8), 2.7 / 90)

    def test_posterior_moves_toward_the_observed_rate(self):
        # 3 goals in 20 minutes (0.15/min) against a prior of 0.03/min: the rate rises, but not all the way
        rate = gm.posterior_rate(2.7, 3, 20, 8)
        self.assertTrue(2.7 / 90 < rate < 0.15)

    def test_nbinom_pmf_sums_to_one_and_matches_poisson_for_large_r(self):
        self.assertAlmostEqual(sum(gm.nbinom_pmf(k, 1.5, 6) for k in range(200)), 1.0, places=9)
        self.assertAlmostEqual(gm.nbinom_cdf(3, 1.5, 1e7), gm.poisson_cdf(3, 1.5), places=5)

    def test_fatter_tail_for_small_r(self):
        self.assertGreater(1 - gm.nbinom_cdf(6, 1.5, 2), 1 - gm.poisson_cdf(6, 1.5))

    def test_under_is_zero_when_goals_exceed_the_line(self):
        self.assertEqual(gm.under_probability(4.5, 5, 1.0, 6), 0.0)

    def test_under_is_one_with_no_time_left(self):
        mu = gm.remaining_mean(2.7, 2, 93, 8, 93)
        self.assertEqual(mu, 0.0)
        self.assertEqual(gm.under_probability(4.5, 2, mu, 6), 1.0)
        self.assertEqual(gm.under_probability(4.5, 2, gm.remaining_mean(2.7, 2, 120, 8, 93), 6), 1.0)

    def test_minute_zero_and_ninety(self):
        self.assertAlmostEqual(gm.remaining_mean(2.7, 0, 0, 8, 93), 2.7 / 90 * 93)
        self.assertGreater(gm.remaining_mean(2.7, 0, 90, 8, 93), 0)

    def test_line_exactly_on_remaining_allowed_goals(self):
        # Under 2.5 with 2 goals scored allows 0 more goals: P = P(X = 0)
        self.assertAlmostEqual(gm.under_probability(2.5, 2, 0.8, None), math.exp(-0.8))

    def test_expected_total_from_unders(self):
        # P(total >= n) = 1 - Under(n - 0.5): a total that is always 2 has Under 0.5 = 0, 1.5 = 0, 2.5.. = 1
        self.assertAlmostEqual(gm.expected_total_from_unders([0, 0, 1, 1, 1, 1, 1, 1, 1]), 2.0)

    def test_expected_total_repairs_a_stale_price(self):
        self.assertAlmostEqual(gm.expected_total_from_unders([0.5, 0.4, 0.9]), 0.5 + 0.5 + 0.1)


class EvaluateTests(unittest.TestCase):
    def run_evaluate(self, **overrides):
        args = dict(match_id="m", minute=20, home_goals=2, away_goals=0, line=4.5, market_price_cents=50,
                    pregame_total=2.7, config=CONFIG)
        args.update(overrides)
        return engine.evaluate(**args)

    def test_enter_with_a_large_edge(self):
        result = self.run_evaluate()
        self.assertEqual(result.decision, engine.ENTER)
        self.assertGreater(result.edge_points, 5)
        self.assertGreater(result.stake_pct, 0)
        self.assertLessEqual(result.stake_pct, CONFIG.max_stake_pct)
        self.assertGreater(result.fair_nb, 0.5)

    def test_watch_when_the_edge_is_below_the_threshold(self):
        fair = self.run_evaluate().fair_nb
        result = self.run_evaluate(market_price_cents=round((fair - 0.02) * 100, 2))
        self.assertEqual(result.decision, engine.WATCH)

    def test_skip_without_an_edge(self):
        self.assertEqual(self.run_evaluate(market_price_cents=99).decision, engine.SKIP)

    def test_skip_when_the_under_has_already_lost(self):
        result = self.run_evaluate(home_goals=3, away_goals=2)
        self.assertEqual(result.decision, engine.SKIP)
        self.assertEqual(result.fair_nb, 0.0)

    def test_fee_and_spread_reduce_the_edge(self):
        base = self.run_evaluate().edge_points
        costly = engine.EngineConfig(fee=0.01, spread=0.01)
        self.assertAlmostEqual(self.run_evaluate(config=costly).edge_points, base - 2.0)

    def test_stake_is_capped(self):
        capped = engine.EngineConfig(max_stake_pct=0.5)
        self.assertEqual(self.run_evaluate(config=capped).stake_pct, 0.5)

    def test_bad_inputs_never_raise(self):
        for bad in ({"minute": float("nan")}, {"minute": -3}, {"minute": 400}, {"market_price_cents": 0},
                    {"market_price_cents": 100}, {"pregame_total": 0}, {"pregame_total": None},
                    {"home_goals": -1}, {"line": "x"}, {"home_goals": None}):
            result = self.run_evaluate(**bad)
            self.assertEqual(result.decision, engine.SKIP, bad)
            self.assertTrue(result.reason, bad)

    def test_message_marks_shadow_mode_and_unproven_segment(self):
        text = engine.format_message(self.run_evaluate(), "A vs. B", CONFIG)
        self.assertIn("SHADOW MODE", text)
        self.assertIn("UNPROVEN SEGMENT", text)
        self.assertIn("DECISION: ENTER", text)
        self.assertIn("Under 4.5", text)

    def test_config_file_missing_or_broken_gives_defaults(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "model.json"
            self.assertEqual(engine.load_config(path), engine.EngineConfig())
            path.write_text("not json", encoding="utf-8")
            self.assertEqual(engine.load_config(path), engine.EngineConfig())
            path.write_text('{"dispersion_r": 9, "unknown": 1}', encoding="utf-8")
            self.assertEqual(engine.load_config(path).dispersion_r, 9)

    def test_invalid_config_values_fall_back_to_the_defaults(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "model.json"
            for bad in ('{"dispersion_r": 0}', '{"dispersion_r": -1}', '{"total_minutes": 0}', '{"prior_strength_a": "x"}',
                        '{"kelly_fraction": 2}', '{"fee": -0.1}', '{"max_stake_pct": 150}', '{"spread": null}', '[1, 2]'):
                path.write_text(bad, encoding="utf-8")
                self.assertEqual(engine.load_config(path), engine.EngineConfig(), bad)

    def test_last_instant_of_the_match_does_not_crash(self):
        # a mean so small that r / (r + mean) rounds to exactly 1 used to raise a math domain error
        for mean in (1e-20, 1e-300):
            self.assertAlmostEqual(gm.nbinom_pmf(0, mean, 40), 1.0)
            self.assertAlmostEqual(gm.nbinom_cdf(2, mean, 40), 1.0)
        result = self.run_evaluate(minute=92.99999999999999)
        self.assertNotIn("engine error", result.reason)

    def test_whole_and_odd_lines_are_skipped(self):
        for line in (4, 4.0, 0, 4.25, -1.5, 0.3):
            result = self.run_evaluate(line=line)
            self.assertEqual(result.decision, engine.SKIP, line)
        self.assertNotEqual(self.run_evaluate(line=0.5, home_goals=0, away_goals=0, market_price_cents=1).reason,
                            "not a half-goal line (a whole line can be a push)")

    def test_fractional_goals_are_skipped(self):
        self.assertEqual(self.run_evaluate(home_goals=1.9).reason, "goals are not whole numbers")
        self.assertEqual(self.run_evaluate(home_goals="2").decision, engine.ENTER)

    def test_inputs_at_the_boundaries(self):
        self.assertEqual(self.run_evaluate(minute=0, home_goals=0, away_goals=0).goals, 0)
        self.assertEqual(self.run_evaluate(minute=93).fair_nb, 1.0)       # no time left, 2 goals, line 4.5
        self.assertEqual(self.run_evaluate(minute=150).decision, engine.ENTER)
        self.assertEqual(self.run_evaluate(minute=150.1).decision, engine.SKIP)
        self.assertEqual(self.run_evaluate(market_price_cents=0.01).decision, engine.ENTER)
        self.assertEqual(self.run_evaluate(market_price_cents=99.99).decision, engine.SKIP)

    def test_very_large_prior_and_line_do_not_hang(self):
        self.assertEqual(self.run_evaluate(pregame_total=60, line=8.5, home_goals=0, away_goals=0).decision, engine.SKIP)

    def test_goals_equal_to_the_floor_of_the_line_means_no_more_goal_allowed(self):
        result = self.run_evaluate(home_goals=4, away_goals=0, minute=60)
        self.assertAlmostEqual(result.fair_nb, gm.nbinom_pmf(0, result.mu, CONFIG.dispersion_r))

    def test_the_shipped_config_file_loads(self):
        self.assertTrue(engine.load_config().shadow_mode)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    async def json(self):
        return self.payload


class FakeHistory:
    """price-history API: every line's last price before kickoff is the same constant per token."""
    def __init__(self, prices):
        self.prices, self.calls = prices, 0

    def get(self, url, params=None):
        self.calls += 1
        return FakeResponse({"data": [{"timestamp": 1, "price": self.prices[params["token_id"]]}]})


class ShadowTests(unittest.TestCase):
    def setUp(self):
        shadow._pregame_cache.clear()
        self.db = sqlite3.connect(":memory:")
        self.ladder = tuple((n + 0.5, f"t{n}") for n in range(9))
        under = [0.03, 0.12, 0.33, 0.58, 0.78, 0.9, 0.96, 0.985, 0.995]
        self.session = FakeHistory({f"t{n}": under[n] for n in range(9)})
        self.market = UnderMarket("Premier League", 4.5, "A vs. B", "a-b", "0-0", "0xc", elapsed="20",
                                  ladder=self.ladder, kickoff=1_000_000.0)
        self.now = datetime.fromtimestamp(1_001_300, timezone.utc)

    def run_shadow(self, goals):
        asyncio.run(shadow.shadow_evaluate(self.session, self.db, "tok", self.market, 0.5, self.now, goals))
        return self.db.execute("SELECT decision, reason, goals, pregame_total, minute, minute_source, message "
                               "FROM shadow_evaluations").fetchall()

    def test_exact_goals_are_evaluated_and_logged(self):
        (decision, reason, goals, pregame, minute, source, message), = self.run_shadow(GoalEstimate(2, 2))
        self.assertEqual((goals, minute, source), (2, 20.0, "elapsed"))
        self.assertAlmostEqual(pregame, sum(1 - p for p in [0.03, 0.12, 0.33, 0.58, 0.78, 0.9, 0.96, 0.985, 0.995]))
        self.assertIn(decision, ("ENTER", "WATCH", "SKIP"))
        self.assertIn("SHADOW MODE", message)

    def test_pregame_total_is_cached_per_match(self):
        self.run_shadow(GoalEstimate(2, 2))
        calls = self.session.calls
        self.run_shadow(GoalEstimate(2, 2))
        self.assertEqual(self.session.calls, calls)

    def test_inexact_goals_are_logged_as_skip(self):
        (decision, reason, *_), = self.run_shadow(GoalEstimate(1, 3))
        self.assertEqual((decision, reason), ("SKIP", "goals so far not exact"))

    def test_missing_ladder_is_logged_as_skip(self):
        self.market = UnderMarket("Premier League", 4.5, "A vs. B", "a-b", "0-0", "0xc", elapsed="20",
                                  ladder=self.ladder[:5], kickoff=1_000_000.0)
        (decision, reason, *_), = self.run_shadow(GoalEstimate(2, 2))
        self.assertEqual((decision, reason), ("SKIP", "pre-game total unavailable"))

    def test_minute_falls_back_to_time_since_kickoff(self):
        self.market = UnderMarket("Premier League", 4.5, "A vs. B", "a-b", "0-0", elapsed="",
                                  ladder=self.ladder, kickoff=1_000_000.0)
        rows = self.run_shadow(GoalEstimate(2, 2))
        self.assertEqual((rows[0][4], rows[0][5]), (1300 / 60, "kickoff"))

    def test_a_failing_fetch_still_logs_a_skip_row(self):
        class Broken:
            def get(self, *args, **kwargs):
                raise RuntimeError("network down")
        asyncio.run(shadow.shadow_evaluate(Broken(), self.db, "tok", self.market, 0.5, self.now, GoalEstimate(2, 2)))
        self.assertEqual(self.db.execute("SELECT decision, reason FROM shadow_evaluations").fetchall(),
                         [("SKIP", "pre-game total unavailable")])
        self.assertNotIn("a-b", shadow._pregame_cache)  # a failure is not cached: the next alert retries

    def test_a_database_failure_is_swallowed(self):
        self.db.close()
        asyncio.run(shadow.shadow_evaluate(self.session, self.db, "tok", self.market, 0.5, self.now, GoalEstimate(2, 2)))

    def test_missing_goal_estimate_is_logged(self):
        (decision, reason, *_), = self.run_shadow(None)
        self.assertEqual((decision, reason), ("SKIP", "goals so far not exact"))

    def test_price_of_a_full_dollar_is_a_skip_not_a_crash(self):
        asyncio.run(shadow.shadow_evaluate(self.session, self.db, "tok", self.market, 1.0, self.now, GoalEstimate(2, 2)))
        self.assertEqual(self.db.execute("SELECT decision, reason FROM shadow_evaluations").fetchone(),
                         ("SKIP", "market price outside 0..100 cents"))

    def test_cache_is_bounded(self):
        shadow._pregame_cache.update({str(i): 2.5 for i in range(shadow.MAX_CACHED_MATCHES)})
        self.run_shadow(GoalEstimate(2, 2))
        self.assertLessEqual(len(shadow._pregame_cache), shadow.MAX_CACHED_MATCHES)
        self.assertIn("a-b", shadow._pregame_cache)

    def test_elapsed_formats(self):
        for elapsed, expected in (("45+2", (45.0, "elapsed")), ("90", (90.0, "elapsed")), (" 7'", (7.0, "elapsed")),
                                  ("HT", (10.0, "kickoff")), ("", (10.0, "kickoff"))):
            self.assertEqual(shadow.minute_of_match(elapsed, 1000.0, 1600.0), expected)
        self.assertEqual(shadow.minute_of_match("", 0.0, 1600.0), (None, ""))


if __name__ == "__main__":
    unittest.main()
