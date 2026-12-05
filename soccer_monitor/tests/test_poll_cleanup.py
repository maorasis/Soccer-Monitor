"""Order-book price parsing, peak-bid writes and the poll interval shown in Status."""
import asyncio
import sqlite3
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot_ui
from config_manager import RuntimeConfig
from daily_report import prepare_report_tables, record_peak_bids
from market_discovery import POLL_INTERVAL_SECONDS, highest_bid, lowest_ask
from tests.test_live_under_monitor import NOW


def levels(*pairs):
    return [{"price": price, "size": size} for price, size in pairs]


class OrderBookPriceTests(unittest.TestCase):
    """lowest_ask and highest_bid share one parser; each reads only its own side of the book."""

    def test_best_price_of_each_side(self):
        book = {"asks": levels(("0.90", "5"), ("0.80", "5"), ("0.85", "5")),
                "bids": levels(("0.70", "5"), ("0.75", "5"), ("0.60", "5"))}
        self.assertEqual((lowest_ask(book), highest_bid(book)), (0.80, 0.75))

    def test_each_side_ignores_the_other(self):
        self.assertEqual((lowest_ask({"bids": levels(("0.5", "1"))}), highest_bid({"asks": levels(("0.5", "1"))})),
                         (None, None))

    def test_empty_or_missing_sides_have_no_price(self):
        for book in ({}, {"asks": None, "bids": None}, {"asks": [], "bids": []}):
            with self.subTest(book=book):
                self.assertEqual((lowest_ask(book), highest_bid(book)), (None, None))

    def test_price_must_be_above_zero_and_at_most_one(self):
        side = levels(("0", "5"), ("-0.1", "5"), ("1.01", "5"), ("inf", "5"), ("nan", "5"), ("0.001", "5"), ("1", "5"))
        self.assertEqual((lowest_ask({"asks": side}), highest_bid({"bids": side})), (0.001, 1.0))

    def test_size_must_be_positive(self):
        side = levels(("0.10", "0"), ("0.20", "-3"), ("0.30", "nan"), ("0.40", "1"))
        self.assertEqual((lowest_ask({"asks": side}), highest_bid({"bids": side})), (0.40, 0.40))

    def test_malformed_levels_are_skipped_not_fatal(self):
        side = [None, "junk", 5, {}, {"price": "0.5"}, {"size": "1"}, {"price": "abc", "size": "1"},
                {"price": None, "size": "1"}, {"price": "0.5", "size": None}, {"price": "0.65", "size": "2"}]
        self.assertEqual((lowest_ask({"asks": side}), highest_bid({"bids": side})), (0.65, 0.65))

    def test_numeric_values_are_accepted_as_well_as_strings(self):
        self.assertEqual(lowest_ask({"asks": [{"price": 0.8, "size": 10}]}), 0.8)


class PeakBidWriteTests(unittest.TestCase):
    """record_peak_bids writes only rows of tokens with a recent unresolved alert."""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        prepare_report_tables(self.db)
        self.statements = []
        self.db.set_trace_callback(self.statements.append)

    def tearDown(self):
        self.db.close()

    def alert(self, token, minutes_ago=10, outcome=None):
        self.db.execute("INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, outcome) "
                        "VALUES (?, 'c', ?, 'A vs B', 'Premier League', 5.5, .8, ?)",
                        (token, (NOW - timedelta(minutes=minutes_ago)).timestamp(), outcome))

    def peaks(self):
        return dict(self.db.execute("SELECT token_id, peak_bid FROM alert_log ORDER BY id"))

    def writes(self):
        return [s for s in self.statements if s.lstrip().upper().startswith("UPDATE")]

    def test_poll_without_tracked_alerts_writes_nothing(self):
        record_peak_bids(self.db, {f"live-{i}": .9 for i in range(50)}, NOW)
        self.assertEqual(self.writes(), [])

    def test_only_the_alerted_token_is_written(self):
        self.alert("alerted")
        self.statements.clear()
        record_peak_bids(self.db, {"alerted": .93, **{f"live-{i}": .99 for i in range(50)}}, NOW)
        self.assertEqual(self.peaks(), {"alerted": .93})
        self.assertTrue(self.writes())
        self.assertTrue(all("'alerted'" in s for s in self.writes()))

    def test_old_resolved_and_future_alerts_are_not_tracked(self):
        self.alert("too-old", minutes_ago=6 * 60 + 1)
        self.alert("resolved", outcome="WON")
        self.alert("future", minutes_ago=-5)  # logged after this poll's time
        self.statements.clear()
        record_peak_bids(self.db, {"too-old": .99, "resolved": .99, "future": .99}, NOW)
        self.assertEqual(self.writes(), [])
        self.assertEqual(set(self.peaks().values()), {None})

    def test_alert_from_this_very_poll_is_tracked(self):
        self.alert("now", minutes_ago=0)
        record_peak_bids(self.db, {"now": .94}, NOW)
        self.assertEqual(self.peaks(), {"now": .94})

    def test_peak_only_rises(self):
        self.alert("a")
        for bid in (.90, .95, .92):
            record_peak_bids(self.db, {"a": bid}, NOW)
        self.assertEqual(self.peaks(), {"a": .95})


class StatusIntervalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.old = bot_ui.config, bot_ui.health
        bot_ui.config, bot_ui.health = RuntimeConfig(Path(self.tmp.name) / "config.json"), None

    def tearDown(self):
        bot_ui.config, bot_ui.health = self.old
        self.tmp.cleanup()

    def status_text(self):
        callback = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())
        asyncio.run(bot_ui.cb_menu_status(callback))
        return callback.message.edit_text.await_args.args[0]

    def test_status_shows_the_interval_the_monitor_polls_at(self):
        self.assertIn(f"every {POLL_INTERVAL_SECONDS} seconds", self.status_text())
        with patch.object(bot_ui, "POLL_INTERVAL_SECONDS", 30):
            self.assertIn("every 30 seconds", self.status_text())

    def test_monitor_and_status_use_the_same_constant(self):
        import live_under_monitor
        self.assertIs(live_under_monitor.POLL_INTERVAL_SECONDS, POLL_INTERVAL_SECONDS)
        self.assertEqual(POLL_INTERVAL_SECONDS, 15)


if __name__ == "__main__":
    unittest.main()
