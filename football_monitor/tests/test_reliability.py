"""Outcome refresh, all-time breakdowns, rate-limit backoff and the poll watchdog."""
import asyncio
import sqlite3
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp

import bot_ui
import daily_report
import live_under_monitor
from common import MAX_RATE_LIMIT_DELAY, ApiHealth
from daily_report import all_time_stats_text, pending_outcome_alerts, prepare_report_tables, refresh_outcomes

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def alert_db(rows):
    db = sqlite3.connect(":memory:")
    prepare_report_tables(db)
    for token, league, line, ask, outcome, peak, sent in rows:
        db.execute("INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, outcome, peak_bid)"
                   " VALUES (?, ?, ?, 't ' || ?, ?, ?, ?, ?, ?)",
                   (token, "cond-" + token, sent, token, league, line, ask, outcome, peak))
    return db


class AllTimeBreakdownTests(unittest.TestCase):
    def test_wins_are_split_by_league_and_by_alert_price(self):
        db = alert_db([("a", "Premier League", 5.5, .80, "won", None, 1), ("b", "Premier League", 5.5, .85, "lost", None, 2),
                       ("c", "La Liga", 6.5, .89, "lost", .93, 3), ("d", "La Liga", 6.5, .90, None, None, 4)])
        text = all_time_stats_text(db)
        self.assertIn("🏆 By league", text)
        self.assertIn("• 🇪🇸 La Liga: 100% (1/1)", text)
        self.assertIn("• 🏴󠁧󠁢󠁥󠁮󠁧󠁿 Premier League: 50% (1/2)", text)
        self.assertIn("Wins: 67% (2/3)", text)
        self.assertNotIn("Win = ", text)  # the definition of a win is not shown here
        self.assertIn("💲 By alert price", text)
        self.assertIn("• <84¢: 100% (1/1)", text)
        self.assertIn("• 84–87¢: 0% (0/1)", text)
        self.assertIn("• 88¢+: 100% (1/1)", text)
        self.assertIn("1 pending alert not counted", text)

    def test_leagues_are_ranked_by_win_rate_weighted_by_how_many_alerts_it_rests_on(self):
        rows = [("s1", "La Liga", 5.5, .80, "won", None, 1), ("s2", "La Liga", 5.5, .80, "won", None, 2)]  # 100% of 2
        rows += [(f"b{i}", "Premier League", 5.5, .80, "won" if i < 40 else "lost", None, 10 + i) for i in range(50)]  # 80% of 50
        text = all_time_stats_text(alert_db(rows))
        self.assertLess(text.index("Premier League: 80% (40/50)"), text.index("La Liga: 100% (2/2)"))

    def test_a_rearmed_market_is_counted_once_under_its_first_alerts_league_and_price(self):
        db = alert_db([("a", "La Liga", 5.5, .80, None, None, 1)])
        db.execute("INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, outcome, peak_bid)"
                   " VALUES ('a', 'cond-a', 2, 't', 'La Liga', 5.5, .90, 'won', NULL)")
        text = all_time_stats_text(db)
        self.assertIn("Wins: 100% (1/1)", text)
        self.assertIn("• <84¢: 100% (1/1)", text)
        self.assertNotIn("88¢+", text)


class OutcomeRefreshTests(unittest.TestCase):
    def test_only_recent_markets_without_a_result_are_looked_up_once_each(self):
        old = NOW.timestamp() - 40 * 86400
        db = alert_db([("a", "L", 5.5, .8, None, None, NOW.timestamp() - 3600), ("b", "L", 5.5, .8, "won", None, NOW.timestamp() - 3600),
                       ("c", "L", 5.5, .8, None, None, old)])
        db.execute("INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask)"
                   " VALUES ('a', 'cond-a', ?, 't', 'L', 5.5, .8)", (NOW.timestamp() - 600,))  # rearm of a
        self.assertEqual([a["token_id"] for a in pending_outcome_alerts(db, NOW)], ["a"])

    def test_resolved_markets_get_their_result_and_unresolved_ones_stay_pending(self):
        db = alert_db([("a", "L", 5.5, .8, None, None, NOW.timestamp() - 3600), ("b", "L", 5.5, .8, None, None, NOW.timestamp() - 3600)])

        async def outcome(session, condition, token):
            return "lost" if token == "a" else None
        with patch.object(daily_report, "fetch_outcome", side_effect=outcome), \
                patch.object(daily_report, "fetch_final_score", AsyncMock(return_value=("2-1", 3))), \
                patch.object(daily_report, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            self.assertTrue(asyncio.run(refresh_outcomes(None, db)))
        self.assertEqual(dict(db.execute("SELECT token_id, outcome FROM alert_log")), {"a": "lost", "b": None})
        # The final score is stored with the result, and only for the market that resolved.
        self.assertEqual(dict((t, (s, g)) for t, s, g in db.execute("SELECT token_id, final_score, final_goals FROM alert_log")),
                         {"a": ("2-1", 3), "b": (None, None)})

    def test_the_final_score_is_read_from_a_finished_event_only(self):
        def session(event):
            class Reply:
                async def __aenter__(self_inner):
                    return self_inner

                async def __aexit__(self_inner, *exc):
                    return False

                def raise_for_status(self_inner):
                    pass

                async def json(self_inner):
                    return [{"events": [event]}]
            return SimpleNamespace(get=lambda url: Reply())
        fetch = daily_report.fetch_final_score
        self.assertEqual(asyncio.run(fetch(session({"score": "3-2", "ended": True}), "c")), ("3-2", 5))
        self.assertIsNone(asyncio.run(fetch(session({"score": "1-0", "ended": False}), "c")))  # still being played
        self.assertIsNone(asyncio.run(fetch(session({"score": None, "ended": True}), "c")))
        self.assertIsNone(asyncio.run(fetch(session({}), "c")))

    def test_opening_all_time_statistics_refreshes_results_first(self):
        db = alert_db([("a", "L", 5.5, .8, "won", None, 1)])
        order = []

        async def refresher():
            order.append("refresh")
        callback = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock(side_effect=lambda *a, **k: order.append("show"))),
                                   answer=AsyncMock())
        with patch.object(bot_ui, "alert_db", db), patch.object(bot_ui, "outcome_refresher", refresher):
            asyncio.run(bot_ui.cb_all_time_stats(callback))
        self.assertEqual(order, ["refresh", "show"])

    def test_a_failing_refresh_still_shows_the_statistics(self):
        db = alert_db([("a", "L", 5.5, .8, "won", None, 1)])

        async def broken():
            raise aiohttp.ClientError("down")
        callback = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())
        with patch.object(bot_ui, "alert_db", db), patch.object(bot_ui, "outcome_refresher", broken):
            asyncio.run(bot_ui.cb_all_time_stats(callback))
        callback.message.edit_text.assert_awaited_once()


class RateLimitBackoffTests(unittest.TestCase):
    def limited(self):
        return aiohttp.ClientResponseError(None, (), status=429)

    def test_delay_doubles_per_limited_poll_up_to_a_cap_and_resets_after_a_good_one(self):
        health = ApiHealth()
        self.assertEqual(health.poll_delay(10), 10)
        health.poll_failed(self.limited())
        self.assertEqual(health.poll_delay(10), 20)
        health.poll_failed(self.limited())
        self.assertEqual(health.poll_delay(10), 40)
        for _ in range(5):
            health.poll_failed(self.limited())
        self.assertEqual(health.poll_delay(10), MAX_RATE_LIMIT_DELAY)
        health.poll_ok()
        self.assertEqual(health.poll_delay(10), 10)

    def test_other_failures_keep_the_normal_interval(self):
        health = ApiHealth()
        health.poll_failed(self.limited())
        health.poll_failed(aiohttp.ClientError("timeout"))
        self.assertEqual(health.poll_delay(10), 10)

    def test_poll_once_records_a_limited_poll_and_then_a_good_one(self):
        health = ApiHealth()
        with patch.object(live_under_monitor, "fetch_market_books", AsyncMock(side_effect=self.limited())):
            asyncio.run(live_under_monitor.poll_once(None, None, None, AsyncMock(), health, NOW))
        self.assertEqual(health.rate_limited_polls, 1)
        self.assertIsNone(health.last_poll_ok)
        with patch.object(live_under_monitor, "fetch_market_books", AsyncMock(return_value=({}, {}))), \
                patch.object(live_under_monitor, "record_peak_bids"):
            asyncio.run(live_under_monitor.poll_once(None, SimpleNamespace(active_leagues=[]), sqlite3.connect(":memory:"),
                                                     AsyncMock(), health, NOW))
        self.assertEqual(health.rate_limited_polls, 0)
        self.assertIsNotNone(health.last_poll_ok)

    def poll_with(self, markets, books):
        health = ApiHealth()
        with patch.object(live_under_monitor, "fetch_market_books", AsyncMock(return_value=(markets, books))), \
                patch.object(live_under_monitor, "record_peak_bids"):
            asyncio.run(live_under_monitor.poll_once(None, SimpleNamespace(active_leagues=[]), sqlite3.connect(":memory:"),
                                                     AsyncMock(), health, NOW))
        return health

    def test_a_reply_without_order_books_is_not_a_finished_poll(self):
        markets = {f"t{n}": SimpleNamespace(league="Other") for n in range(4)}
        with self.assertLogs(live_under_monitor.logger, "WARNING") as logs:
            health = self.poll_with(markets, {"t0": {}})
        self.assertIsNone(health.last_poll_ok)
        self.assertIn("only 1 order books for 4 markets", logs.output[0])
        self.assertFalse(health.deps[live_under_monitor.DEP_BOOKS].ok)

    def test_enough_order_books_or_no_markets_is_a_finished_poll(self):
        markets = {f"t{n}": SimpleNamespace(league="Other") for n in range(4)}
        self.assertIsNotNone(self.poll_with(markets, {"t0": {}, "t1": {}}).last_poll_ok)
        self.assertIsNotNone(self.poll_with({}, {}).last_poll_ok)


class WatchdogTests(unittest.TestCase):
    def run_watchdog(self, active, steps):
        """Run the watchdog on a fake clock; `steps` maps a sleep number to an action on the health object."""
        clock = {"t": 100000.0, "sleeps": 0}
        sent = []
        health = ApiHealth()

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(clock["t"], tz)

        async def sleep(seconds):
            clock["sleeps"] += 1
            clock["t"] += 30
            if clock["sleeps"] in steps:
                steps[clock["sleeps"]](health, clock)
            if clock["sleeps"] >= 30:
                raise asyncio.CancelledError

        async def send(text):
            sent.append(text)
        config = SimpleNamespace(monitoring_active=lambda now: active(clock))
        with patch.object(live_under_monitor, "datetime", FakeDatetime), patch.object(live_under_monitor.asyncio, "sleep", sleep), \
                patch.object(live_under_monitor, "POLL_WATCHDOG_SECONDS", 300):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(live_under_monitor.run_watchdog(config, health, send))
        return sent

    def test_a_poll_that_never_finishes_is_reported_once_and_recovery_is_announced(self):
        sent = self.run_watchdog(lambda clock: True, {20: lambda health, clock: setattr(health, "last_poll_ok", clock["t"])})
        self.assertEqual(len(sent), 2)
        self.assertIn("Polling stopped", sent[0])
        self.assertIn("5 min", sent[0])
        self.assertIn("Polling is back", sent[1])

    def test_polls_that_keep_finishing_send_nothing(self):
        steps = {n: (lambda health, clock: setattr(health, "last_poll_ok", clock["t"])) for n in range(1, 30)}
        self.assertEqual(self.run_watchdog(lambda clock: True, steps), [])

    def test_nothing_is_reported_outside_the_monitoring_hours(self):
        self.assertEqual(self.run_watchdog(lambda clock: False, {}), [])


if __name__ == "__main__":
    unittest.main()
