"""The stop-loss simulation and the by-minute breakdown of All-Time Statistics."""
import sqlite3
import unittest

from daily_report import all_time_stats_text, prepare_report_tables
from stop_simulation import simulate, stop_simulation_text


def db_with(rows):
    """rows: (token, ask, outcome, peak, low, elapsed)"""
    db = sqlite3.connect(":memory:")
    prepare_report_tables(db)
    for i, (token, ask, outcome, peak, low, elapsed) in enumerate(rows):
        db.execute("INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, outcome, peak_bid,"
                   " low_bid, elapsed) VALUES (?, ?, ?, 't', 'La Liga', 5.5, ?, ?, ?, ?, ?)",
                   (token, "c-" + token, i, ask, outcome, peak, low, elapsed))
    return db


def market(ask, outcome, peak, low):
    return {"ask": ask, "outcome": outcome, "peak_bid": peak, "low_bid": low}


class SimulationTests(unittest.TestCase):
    def test_a_stop_saves_a_loser_and_costs_a_winner(self):
        # Entry 80¢, 25% -> the stop fires at 60¢ or lower.
        loser = market(.80, "lost", None, .40)    # stop sells at 60¢ instead of 0: +60¢ vs hold
        winner = market(.80, "won", None, .50)    # stop sells at 60¢ instead of 100¢: -40¢ vs hold
        untouched = market(.80, "won", None, .70)  # never reaches 60¢: no difference
        r = simulate([loser, winner, untouched], 25)
        self.assertEqual(r["stops"], 2)
        self.assertEqual(r["ambiguous"], 0)
        self.assertAlmostEqual(r["vs_hold"][0], (.60 - .40) / 3)
        self.assertEqual(r["vs_hold"][0], r["vs_hold"][1])  # no unknown order, so no range

    def test_a_dip_and_the_sell_window_in_one_market_gives_a_range(self):
        both = market(.80, "lost", .93, .50)  # sold at the window, or stopped first: order unknown
        r = simulate([both], 25)
        self.assertEqual((r["stops"], r["ambiguous"]), (0, 1))
        self.assertAlmostEqual(r["vs_hold"][1], 0.0)             # generous: already sold at the window
        self.assertAlmostEqual(r["vs_hold"][0], .60 - .93)       # cautious: the stop fired first

    def test_a_wider_stop_fires_less_often(self):
        markets = [market(.80, "lost", None, .55), market(.80, "lost", None, .35)]
        self.assertEqual(simulate(markets, 25)["stops"], 2)
        self.assertEqual(simulate(markets, 50)["stops"], 1)

    def test_text_marks_the_current_percent_and_warns_about_a_small_sample(self):
        db = db_with([("a", .80, "lost", None, .40, "10:00"), ("b", .80, "won", None, .75, "20:00")])
        text = stop_simulation_text(db, 33)
        self.assertIn("2 finished alerts", text)
        self.assertIn("Fewer than 30", text)
        self.assertIn("33% ⭐", text)
        self.assertIn("Verdict:", text)
        self.assertIn("Won anyway", text)

    def test_a_stop_that_sold_a_future_winner_is_counted_and_marked_worse(self):
        db = db_with([("a", .80, "won", None, .50, None)])
        text = stop_simulation_text(db, 33)
        self.assertIn("1 of 1", text)
        self.assertIn("❌", text)
        self.assertIn("no stop beats holding", text)

    def test_markets_without_a_result_or_a_low_bid_are_left_out(self):
        db = db_with([("a", .80, None, None, .40, None), ("b", .80, "won", None, None, None)])
        self.assertIn("nothing to replay", stop_simulation_text(db, 33))


class ByMinuteTests(unittest.TestCase):
    def test_wins_and_profit_are_split_by_the_minute_of_the_alert(self):
        db = db_with([("a", .80, "won", None, None, "12:30"), ("b", .80, "lost", None, None, "25:00"),
                      ("c", .80, "won", None, None, "67:12"), ("d", .80, "won", None, None, "45+2:10"),
                      ("e", .80, "won", None, None, "HT"), ("f", .80, "won", None, None, None)])
        text = all_time_stats_text(db)
        self.assertIn("⏱ By match minute", text)
        self.assertIn("• 0–30': 50% (1/2) · −30.0¢", text)    # +20¢ and -80¢ averaged
        self.assertIn("• 31–60': 100% (1/1) · +20.0¢", text)  # "45+2" counts as minute 45
        self.assertIn("• 61–75': 100% (1/1) · +20.0¢", text)
        self.assertIn("2 without a match time not counted", text)


if __name__ == "__main__":
    unittest.main()
