import asyncio
import json
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone

from daily_report import prepare_report_tables, record_alert
from goal_inference import GoalEstimate, book_price, infer_goals, whole_game_line
from market_discovery import UnderMarket, goals_from_ladder, under_ladder


class InferGoalsTests(unittest.TestCase):
    def test_no_collapsed_line_means_no_goals_proven(self):
        self.assertEqual(infer_goals({0.5: 0.10, 1.5: 0.40, 2.5: 0.70}), GoalEstimate(0, 0))

    def test_a_collapsed_line_proves_the_goal_and_the_next_live_line_caps_it(self):
        estimate = infer_goals({0.5: 0.0005, 1.5: 0.001, 2.5: 0.002, 3.5: 0.35, 4.5: 0.70})
        self.assertEqual(estimate, GoalEstimate(3, 3))
        self.assertTrue(estimate.exact)

    def test_only_a_lower_bound_when_no_line_above_is_priced(self):
        estimate = infer_goals({4.5: 0.0, 5.5: None})
        self.assertEqual(estimate, GoalEstimate(5, None))
        self.assertFalse(estimate.exact)

    def test_a_stale_price_below_a_collapsed_line_cannot_contradict_it(self):
        # Under 0.5 shows an old 5-cent trade while Under 1.5 has clearly lost: two goals, not a contradiction.
        self.assertEqual(infer_goals({0.5: 0.05, 1.5: 0.001, 2.5: 0.08}), GoalEstimate(2, 2))

    def test_a_cheap_line_still_in_play_is_not_a_goal(self):
        # Lopsided games trade Under 1.5 at 1.5 cents while it is alive; only about 0.05 cents is dead.
        self.assertEqual(infer_goals({0.5: 0.0005, 1.5: 0.0155, 2.5: 0.2}), GoalEstimate(1, 1))

    def test_a_line_without_a_price_is_ignored(self):
        self.assertEqual(infer_goals({1.5: None, 2.5: 0.4}), GoalEstimate(0, 2))

    def test_empty_ladder(self):
        self.assertEqual(infer_goals({}), GoalEstimate(0, None))


class BookPriceTests(unittest.TestCase):
    def test_uses_the_bid_or_falls_back_to_the_ask(self):
        self.assertEqual(book_price(0.4, 0.5), 0.4)
        self.assertEqual(book_price(None, 0.002), 0.002)
        self.assertIsNone(book_price(None, None))

    def test_a_dead_bid_under_a_high_ask_is_undecided(self):
        self.assertIsNone(book_price(0.001, 0.99))
        self.assertEqual(book_price(0.001, 0.01), 0.001)


class WholeGameLineTests(unittest.TestCase):
    def test_only_whole_game_totals(self):
        self.assertEqual(whole_game_line("Arsenal vs. Chelsea: O/U 3.5"), 3.5)
        self.assertIsNone(whole_game_line("Arsenal vs. Chelsea: 1st Half O/U 1.5"))
        self.assertIsNone(whole_game_line("Arsenal vs. Chelsea: O/U 9.5 Corners"))
        self.assertIsNone(whole_game_line("Arsenal vs. Chelsea: Arsenal O/U 1.5"))


def totals_market(line, token, **changes):
    return {"question": f"Arsenal vs. Chelsea: O/U {line}", "sportsMarketType": "totals",
            "outcomes": '["Over", "Under"]', "clobTokenIds": f'["over-{token}", "{token}"]', **changes}


class LadderTests(unittest.TestCase):
    def test_under_ladder_keeps_every_whole_game_total_whatever_its_state(self):
        event = {"markets": [
            totals_market(2.5, "t25", closed=True, acceptingOrders=False),
            totals_market(1.5, "t15"),
            {**totals_market(9.5, "corners"), "question": "Arsenal vs. Chelsea: O/U 9.5 Corners"},
            {**totals_market(1.5, "spread"), "sportsMarketType": "spreads"},
            {"question": "Arsenal vs. Chelsea: O/U 3.5", "sportsMarketType": "totals", "outcomes": "[]", "clobTokenIds": "[]"},
        ]}
        self.assertEqual(under_ladder(event), ((1.5, "t15"), (2.5, "t25")))

    def test_goals_from_ladder_reads_the_books(self):
        books = {"t15": {"asset_id": "t15", "bids": [{"price": "0.001", "size": "5"}], "asks": [{"price": "0.01", "size": "5"}]},
                 "t25": {"asset_id": "t25", "bids": [{"price": "0.30", "size": "5"}], "asks": [{"price": "0.35", "size": "5"}]}}

        class Response:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def raise_for_status(self):
                pass

            async def json(self):
                return list(books.values())

        class Session:
            def post(self, url, *, json):
                return Response()

        estimate, prices = asyncio.run(goals_from_ladder(Session(), ((1.5, "t15"), (2.5, "t25"))))
        self.assertEqual(estimate, GoalEstimate(2, 2))
        self.assertEqual(prices, {1.5: 0.001, 2.5: 0.30})


class RecordAlertTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc)
        self.market = UnderMarket("Premier League", 5.5, "Arsenal vs. Chelsea", "slug", "2-1", "c1", elapsed="55")

    def test_records_score_goals_and_ladder(self):
        with closing(sqlite3.connect(":memory:")) as db:
            prepare_report_tables(db)
            record_alert(db, "tok", self.market, 0.8, self.now, GoalEstimate(4, 4), {2.5: 0.001, 4.5: 0.4})
            row = db.execute("SELECT score, goals_low, goals_high, ladder FROM alert_log").fetchone()
        self.assertEqual(row[:3], ("2-1", 4, 4))
        self.assertEqual(json.loads(row[3]), {"2.5": 0.001, "4.5": 0.4})

    def test_the_match_minute_comes_from_the_clock_or_else_from_the_kickoff(self):
        kickoff = self.now.timestamp() - 17 * 60
        timed = UnderMarket("Premier League", 5.5, "A vs. B", "s", "", "c", elapsed="55'")
        untimed = UnderMarket("Premier League", 6.5, "A vs. B", "s", "", "c", kickoff=kickoff)
        unknown = UnderMarket("Premier League", 7.5, "A vs. B", "s", "", "c")
        with closing(sqlite3.connect(":memory:")) as db:
            prepare_report_tables(db)
            for token, market in (("t1", timed), ("t2", untimed), ("t3", unknown)):
                record_alert(db, token, market, 0.8, self.now)
            minutes = [row[0] for row in db.execute("SELECT match_minute FROM alert_log ORDER BY id")]
        self.assertEqual(minutes[0], 55.0)
        self.assertAlmostEqual(minutes[1], 17.0)
        self.assertIsNone(minutes[2])

    def test_kickoff_and_the_top_of_the_book_are_recorded(self):
        market = UnderMarket("Premier League", 5.5, "A vs. B", "s", "", "c", kickoff=1_700_000_000.0)
        book = {"bids": [{"price": "0.83", "size": "40"}, {"price": "0.80", "size": "900"}, {"price": "bad", "size": "1"}],
                "asks": [{"price": "0.85", "size": "12"}, {"price": "0.86", "size": "300"}]}
        with closing(sqlite3.connect(":memory:")) as db:
            prepare_report_tables(db)
            record_alert(db, "tok", market, 0.85, self.now, book=book)
            record_alert(db, "none", market, 0.85, self.now)
            rows = db.execute("SELECT kickoff, bid, bid_size, ask_size FROM alert_log ORDER BY id").fetchall()
        self.assertEqual(rows[0], (1_700_000_000.0, 0.83, 40.0, 12.0))
        self.assertEqual(rows[1], (1_700_000_000.0, None, None, None))

    def test_goals_stay_empty_when_the_ladder_could_not_be_read(self):
        with closing(sqlite3.connect(":memory:")) as db:
            prepare_report_tables(db)
            record_alert(db, "tok", UnderMarket("Premier League", 5.5, "A vs. B", "s", "", "c"), 0.8, self.now)
            row = db.execute("SELECT score, goals_low, goals_high, ladder FROM alert_log").fetchone()
        self.assertEqual(row, (None, None, None, None))

    def test_older_databases_gain_the_new_columns(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE alert_log (id INTEGER PRIMARY KEY, token_id TEXT NOT NULL, condition_id TEXT NOT NULL,"
                       " sent_at REAL NOT NULL, title TEXT NOT NULL, league TEXT NOT NULL, line REAL NOT NULL, ask REAL NOT NULL,"
                       " outcome TEXT)")
            prepare_report_tables(db)
            columns = {row[1] for row in db.execute("PRAGMA table_info(alert_log)")}
        self.assertTrue({"score", "goals_low", "goals_high", "ladder"} <= columns)


if __name__ == "__main__":
    unittest.main()
