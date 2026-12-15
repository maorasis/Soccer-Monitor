import asyncio
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp

import bot_ui
import daily_report
from config_manager import RuntimeConfig
from zoneinfo import ZoneInfo
from daily_report import alerts_for_day, format_report, record_alert, record_peak_bids, report_due, send_due_report
from live_under_monitor import ApiHealth, UnderMarket, poll_once, prepare_alert_history, schedule_rearm
from tests.test_live_under_monitor import NOW, MarketAPI, Response

# NOW is 19:00 in Israel (UTC+2 in November); the report is due from 09:00 the next day.
BEFORE_REPORT = datetime(2026, 11, 21, 6, 59, tzinfo=timezone.utc)
AT_REPORT = datetime(2026, 11, 21, 7, 0, tzinfo=timezone.utc)
AFTER_DEADLINE = datetime(2026, 11, 21, 8, 0, tzinfo=timezone.utc)


def market(line, condition, title="Arsenal vs. Chelsea"):
    return UnderMarket("Premier League", line, title, "slug", "1-1", condition)


class OutcomeAPI:
    """CLOB market lookups: winner flags per condition ID, or a failure."""

    def __init__(self, winners, fail=False):
        self.winners, self.fail, self.requested = winners, fail, []

    def get(self, url):
        condition = url.rsplit("/", 1)[1]
        self.requested.append(condition)
        if self.fail:
            raise aiohttp.ClientError("offline")
        return Response({"tokens": [
            {"token_id": token, "winner": winner} for token, winner in self.winners[condition].items()
        ]})


class DailyReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.config = RuntimeConfig(Path(self.tmp.name) / "config.json")
        self.db = sqlite3.connect(":memory:")
        prepare_alert_history(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def record_day(self):
        record_alert(self.db, "won", market(5.5, "c-won"), 0.80, NOW)
        record_alert(self.db, "lost", market(6.5, "c-lost"), 0.85, NOW + timedelta(minutes=5))
        record_alert(self.db, "open", market(7.5, "c-open", "Lazio vs. Roma"), 0.84, NOW + timedelta(minutes=9))
        return OutcomeAPI({
            "c-won": {"over-won": False, "won": True},
            "c-lost": {"over-lost": True, "lost": False},
            "c-open": {"over-open": False, "open": False},
        })

    def test_report_is_due_the_next_morning_only_after_alerts(self):
        self.assertIsNone(report_due(self.config, self.db, AT_REPORT))  # no alerts that day
        self.record_day()
        self.assertIsNone(report_due(self.config, self.db, BEFORE_REPORT))
        self.assertEqual(report_due(self.config, self.db, AT_REPORT).isoformat(), "2026-11-20")
        # Two days later only the previous day is considered, and it had no alerts.
        self.assertIsNone(report_due(self.config, self.db, AT_REPORT + timedelta(days=1)))

    def test_disabled_report_is_not_sent(self):
        self.record_day()
        self.config.set_daily_report(False)
        sender = AsyncMock(return_value=True)
        self.assertFalse(asyncio.run(send_due_report(OutcomeAPI({}), self.config, self.db, sender, AT_REPORT)))
        sender.assert_not_awaited()

    def test_report_counts_outcomes_and_is_sent_once(self):
        api = self.record_day()
        sender = AsyncMock(return_value=True)
        self.assertTrue(asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT)))
        text = sender.await_args.args[0]
        self.assertIn("Daily report · 2026-11-20", text)
        self.assertIn("Alerts: 3 on 2 matches", text)
        self.assertIn("✅ Wins: 1 · ❌ 1 · ⏳ 1 pending", text)
        self.assertIn("Win = ✅ Under or 🎯 92–95¢", text)
        self.assertNotIn("P&L", text)
        self.assertIn("━━ 🏆 <b>Premier League</b> ━━\n<b>Arsenal vs. Chelsea</b>\n"
                      "19:00 U5.5 @ 80¢ → ✅ +20¢\n"
                      "19:05 U6.5 @ 85¢ → ❌ -85¢", text)
        self.assertIn("19:05 U6.5 @ 85¢ → ❌ -85¢\n\n<b>Lazio vs. Roma</b>\n19:09 U7.5 @ 84¢ → ⏳", text)
        self.assertEqual(text.count("🏆"), 1)
        self.assertEqual(self.db.execute("SELECT outcome FROM alert_log ORDER BY id").fetchall(),
                         [("won",), ("lost",), (None,)])

        self.assertFalse(asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT)))
        self.assertEqual(sender.await_count, 1)

    def test_report_groups_matches_by_league(self):
        api = self.record_day()
        serie_a = UnderMarket("Serie A", 5.5, "Inter vs. Genoa - More Markets", "slug", "0-0", "c-inter")
        record_alert(self.db, "inter", serie_a, 0.85, NOW - timedelta(hours=1))
        record_alert(self.db, "won-2", market(5.5, "c-won-2", "Arsenal vs. Chelsea - More Markets"), 0.90,
                     NOW + timedelta(minutes=20))
        api.winners.update({"c-inter": {"inter": True}, "c-won-2": {"won-2": True}})
        sender = AsyncMock(return_value=True)
        asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT))
        text = sender.await_args.args[0]
        self.assertNotIn("More Markets", text)
        # Leagues and matches follow their first alert; later alerts join their match.
        self.assertIn("━━ 🏆 <b>Serie A</b> ━━\n<b>Inter vs. Genoa</b>\n18:00 U5.5 @ 85¢ → ✅ +15¢\n\n"
                      "━━ 🏆 <b>Premier League</b> ━━\n<b>Arsenal vs. Chelsea</b>\n", text)
        self.assertIn("19:05 U6.5 @ 85¢ → ❌ -85¢\n19:20 U5.5 @ 90¢ → ✅ +10¢", text)
        self.assertEqual(text.count("Arsenal vs. Chelsea"), 1)

    def test_explicit_delivery_failure_is_retried(self):
        api = self.record_day()
        sender = AsyncMock(side_effect=[False, None])
        self.assertFalse(asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT)))
        # Uncertain delivery counts as sent so the report is not duplicated.
        self.assertTrue(asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT)))
        self.assertIsNone(report_due(self.config, self.db, AT_REPORT))

    def test_failed_outcome_lookups_wait_until_the_deadline(self):
        self.record_day()
        offline = OutcomeAPI({}, fail=True)
        sender = AsyncMock(return_value=True)
        self.assertFalse(asyncio.run(send_due_report(offline, self.config, self.db, sender, AT_REPORT)))
        sender.assert_not_awaited()
        self.assertTrue(asyncio.run(send_due_report(offline, self.config, self.db, sender, AFTER_DEADLINE)))
        self.assertIn("⏳ 3 pending", sender.await_args.args[0])

    def test_report_shows_the_best_sell_price_in_the_target_window(self):
        api = self.record_day()
        for line in (2.5, 3.5):
            record_alert(self.db, f"t{line}", market(line, "c-open", "Ajax vs. PSV"), 0.84, NOW)
        record_peak_bids(self.db, {"won": 0.97, "lost": 0.93, "open": 0.88, "t2.5": 0.92}, NOW + timedelta(minutes=30))
        sender = AsyncMock(return_value=True)
        asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT))
        text = sender.await_args.args[0]
        self.assertIn("🎯 Exit at 92–95¢ possible: 3/4 alerts", text)
        # Reaching the window is a win even when the match went Over, and so is the
        # still-pending alert that reached it.
        self.assertIn("✅ Wins: 3 · ❌ 0 · ⏳ 2 pending", text)
        self.assertIn("U5.5 @ 80¢ → ✅ +20¢ · 🎯 95¢", text)  # capped at the window top
        self.assertIn("U6.5 @ 85¢ → ✅ +8¢ · 🎯 93¢", text)  # went Over, sold at 93¢
        self.assertIn("U7.5 @ 84¢ → ⏳ · ✗\n", text)  # never reached the window
        self.assertIn("U2.5 @ 84¢ → ⏳ · 🎯 92¢", text)
        self.assertIn("U3.5 @ 84¢ → ⏳\n", text)  # never had a bid

    def test_win_is_a_won_under_or_the_sell_window(self):
        from daily_report import format_report
        from zoneinfo import ZoneInfo
        def alert(outcome, peak):
            return {"sent_at": NOW.timestamp(), "title": "A vs. B", "league": "L", "line": 2.5, "ask": 0.8,
                    "outcome": outcome, "peak_bid": peak}
        alerts = [alert("won", 0.92), alert("won", 0.99), alert("won", 0.919), alert("won", None),
                  alert("lost", 0.95), alert(None, 0.95), alert("lost", 0.919), alert("lost", None),
                  alert(None, 0.5)]
        text = format_report(NOW.date(), alerts, ZoneInfo("Asia/Jerusalem"))
        self.assertIn("✅ Wins: 6 · ❌ 2 · ⏳ 1 pending", text)
        # A won Under never shows ✗, even when no poll saw its bid reach the window.
        self.assertIn("U2.5 @ 80¢ → ✅ +20¢\n", text)
        self.assertNotIn("✅ +20¢ · ✗", text)
        self.assertIn("U2.5 @ 80¢ → ✅ +15¢ · 🎯 95¢", text)  # went Over, sold at 95¢
        # ❌ already says the bid never reached the window, so no ✗ beside it.
        self.assertIn("U2.5 @ 80¢ → ❌ -80¢\n", text)
        self.assertNotIn("❌ -80¢ · ✗", text)
        self.assertIn("U2.5 @ 80¢ → ⏳ · ✗", text)  # ✗ stays on pending alerts

    def test_peak_bid_only_rises_and_ignores_old_or_resolved_alerts(self):
        record_alert(self.db, "a", market(5.5, "c"), 0.8, NOW)
        record_alert(self.db, "old", market(6.5, "c"), 0.8, NOW - timedelta(hours=7))
        record_alert(self.db, "done", market(7.5, "c"), 0.8, NOW)
        self.db.execute("UPDATE alert_log SET outcome = 'won' WHERE token_id = 'done'")
        record_alert(self.db, "later", market(4.5, "c"), 0.8, NOW + timedelta(hours=1))
        for bid in (0.90, 0.94, 0.91):
            record_peak_bids(self.db, {"a": bid, "old": bid, "done": bid, "later": bid}, NOW)
        self.assertEqual(dict(self.db.execute("SELECT token_id, peak_bid FROM alert_log")),
                         {"a": 0.94, "old": None, "done": None, "later": None})

    def test_alert_stores_the_match_time_shown_at_alert_time(self):
        timed = UnderMarket("Premier League", 5.5, "Arsenal vs. Chelsea", "slug", "1-1", "c-timed", elapsed="67:12")
        record_alert(self.db, "timed", timed, 0.84, NOW)
        record_alert(self.db, "untimed", market(6.5, "c-untimed"), 0.84, NOW)  # no match time shown
        self.assertEqual(dict(self.db.execute("SELECT token_id, elapsed FROM alert_log")),
                         {"timed": "67:12", "untimed": None})

    def test_report_line_shows_the_match_minute_of_the_alert(self):
        for token, elapsed, line in (("m1", "67:12", 5.5), ("m2", "45+2:10", 6.5), ("m3", "", 7.5), ("m4", "HT", 8.5)):
            timed = UnderMarket("Premier League", line, "Arsenal vs. Chelsea", "slug", "", f"c-{token}", elapsed=elapsed)
            record_alert(self.db, token, timed, 0.84, NOW)
        text = format_report(NOW.date(), alerts_for_day(self.db, NOW.date(), ZoneInfo("Asia/Jerusalem")),
                             ZoneInfo("Asia/Jerusalem"))
        self.assertIn("19:00 ⏱67' U5.5 @ 84¢", text)
        self.assertIn("19:00 ⏱45+2' U6.5 @ 84¢", text)
        self.assertIn("19:00 U7.5 @ 84¢", text)   # no match time stored: the line stays as before
        self.assertIn("19:00 U8.5 @ 84¢", text)   # not a minute

    def test_existing_alert_log_gains_the_peak_and_match_time_columns(self):
        db = sqlite3.connect(":memory:")
        db.execute("""CREATE TABLE alert_log (id INTEGER PRIMARY KEY, token_id TEXT NOT NULL,
            condition_id TEXT NOT NULL, sent_at REAL NOT NULL, title TEXT NOT NULL, league TEXT NOT NULL,
            line REAL NOT NULL, ask REAL NOT NULL, outcome TEXT)""")
        db.execute("INSERT INTO alert_log VALUES (1, 't', 'c', 0, 'x', 'y', 5.5, 0.8, NULL)")
        prepare_alert_history(db)
        prepare_alert_history(db)  # idempotent
        self.assertEqual(db.execute("SELECT token_id, peak_bid, elapsed FROM alert_log").fetchall(),
                         [("t", None, None)])
        db.close()

    def test_long_days_are_truncated(self):
        api = self.record_day()
        for minute in range(120):
            record_alert(self.db, f"won-{minute}", market(5.5, f"c-{minute}", f"Home FC {minute} vs. Away FC {minute}"),
                         0.80, NOW + timedelta(minutes=minute))
            api.winners[f"c-{minute}"] = {f"won-{minute}": True}
        sender = AsyncMock(return_value=True)
        asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT))
        text = sender.await_args.args[0]
        self.assertRegex(text, r"…and \d+ more alerts on \d+ matches\n\n━+\n📊")
        self.assertIn("💲 <b>Wins by alert price</b>", text)  # the stats always fit
        self.assertLess(len(text), 4096)

    def test_report_shows_how_long_the_bid_took_to_reach_the_window(self):
        api = self.record_day()
        for minutes, bid in ((5, 0.90), (18, 0.93), (30, 0.96)):
            record_peak_bids(self.db, {"won": bid}, NOW + timedelta(minutes=minutes))
        self.assertEqual(self.db.execute("SELECT target_at FROM alert_log WHERE token_id = 'won'").fetchone()[0],
                         (NOW + timedelta(minutes=18)).timestamp())
        sender = AsyncMock(return_value=True)
        asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT))
        self.assertIn("U5.5 @ 80¢ → ✅ +20¢ · 🎯 95¢ (+18 min)", sender.await_args.args[0])

    def test_stats_at_the_bottom_cover_the_last_seven_days(self):
        api = self.record_day()  # report day: won @80¢, lost @85¢, pending @84¢
        serie_a = UnderMarket("Serie A", 6.5, "Inter vs. Genoa", "slug", "0-0", "c-inter")
        record_alert(self.db, "inter", serie_a, 0.86, NOW - timedelta(days=6))  # unresolved until now
        record_alert(self.db, "old", market(5.5, "c-old"), 0.80, NOW - timedelta(days=7))  # too old
        api.winners.update({"c-inter": {"inter": True}, "c-old": {"old": True}})
        sender = AsyncMock(return_value=True)
        asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT))
        text = sender.await_args.args[0]
        self.assertTrue(text.endswith(
            "\n\n━━━━━━━━━━━━━━━━\n📊 <b>Last 7 days</b>\n"
            "Wins: 67% (2/3)\n"
            "• 🥇 U5.5 100% (1/1)\n• 🥈 U6.5 50% (1/2)\n\n"
            "💲 <b>Wins by alert price</b> (7 days)\n"
            "• &lt;84¢ 100% (1/1)\n• 84–87¢ 50% (1/2)"), text)  # escaped for Telegram HTML
        self.assertNotIn("c-old", api.requested)


    def test_rearmed_market_is_one_line_in_the_report(self):
        api = self.record_day()
        # The lost U6.5 was rearmed and alerted again 20 minutes later at a lower ask.
        record_alert(self.db, "lost", market(6.5, "c-lost"), 0.83, NOW + timedelta(minutes=25))
        record_peak_bids(self.db, {"lost": 0.93}, NOW + timedelta(minutes=40))
        sender = AsyncMock(return_value=True)
        asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT))
        text = sender.await_args.args[0]
        self.assertIn("Alerts: 3 on 2 matches", text)
        # First alert's time and ask; the bid reached the window after the follow-up.
        self.assertIn("19:05 U6.5 @ 85¢ → ✅ +8¢ · 🎯 93¢ (+35 min)\n", text)  # no rearm mark
        self.assertNotIn("🔁", text)
        self.assertNotIn("19:25", text)
        self.assertIn("✅ Wins: 2 · ❌ 0 · ⏳ 1 pending", text)
        # The outcome is stored on every row of the market, so the follow-up stops being tracked too.
        self.assertEqual(self.db.execute("SELECT outcome FROM alert_log WHERE token_id = 'lost'").fetchall(),
                         [("lost",), ("lost",)])

    def test_rearmed_market_counts_once_in_the_seven_day_stats(self):
        api = self.record_day()
        record_alert(self.db, "won", market(5.5, "c-won"), 0.79, NOW + timedelta(minutes=30))
        record_alert(self.db, "won", market(5.5, "c-won"), 0.78, NOW + timedelta(minutes=60))
        sender = AsyncMock(return_value=True)
        asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT))
        text = sender.await_args.args[0]
        self.assertIn("19:00 U5.5 @ 80¢ → ✅ +20¢\n", text)
        self.assertIn("Wins: 50% (1/2)", text)
        self.assertIn("Wins: 50% (1/2)\n• 🥇 U5.5 100% (1/1)\n• 🥈 U6.5 0% (0/1)\n", text)

    def test_follow_up_after_midnight_stays_with_the_first_alert(self):
        zone = daily_report.ZoneInfo(self.config.monitor_timezone)
        record_alert(self.db, "late", market(5.5, "c-late"), 0.80, NOW + timedelta(hours=4, minutes=50))  # 23:50
        record_alert(self.db, "late", market(5.5, "c-late"), 0.81, NOW + timedelta(hours=5, minutes=10))  # 00:10
        first_day, next_day = AT_REPORT.date() - timedelta(days=1), AT_REPORT.date()
        [alert] = alerts_for_day(self.db, first_day, zone)
        self.assertEqual(alert["ask"], 0.80)
        self.assertEqual(alerts_for_day(self.db, next_day, zone), [])
        self.assertIsNone(report_due(self.config, self.db, AT_REPORT + timedelta(days=1)))  # nothing new that day

    def test_different_markets_and_same_second_alerts_stay_separate_or_merged_correctly(self):
        zone = daily_report.ZoneInfo(self.config.monitor_timezone)
        record_alert(self.db, "a", market(5.5, "c-a"), 0.80, NOW)
        record_alert(self.db, "b", market(5.5, "c-b", "Lazio vs. Roma"), 0.80, NOW)
        record_alert(self.db, "a", market(5.5, "c-a"), 0.82, NOW)  # same instant: the lower id is first
        alerts = alerts_for_day(self.db, NOW.date(), zone)
        self.assertEqual([(a["token_id"], a["ask"]) for a in alerts], [("a", 0.80), ("b", 0.80)])


class AlertLogTests(unittest.TestCase):
    def test_rearm_follow_up_from_polling_is_one_report_line(self):
        with TemporaryDirectory() as tmp, closing(sqlite3.connect(Path(tmp) / "alerts.sqlite3")) as db:
            config = RuntimeConfig(Path(tmp) / "config.json")
            prepare_alert_history(db)
            api = MarketAPI()
            sender = AsyncMock(return_value=True)
            asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW))
            first = sender.await_count
            button = next(call.kwargs["reply_markup"]["inline_keyboard"][0][0] for call in sender.await_args_list
                          if "Under 5.5" in call.args[0])
            self.assertEqual(schedule_rearm(db, button["callback_data"].split(":")[1], NOW), 15)
            asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW + timedelta(minutes=16)))
            self.assertEqual(sender.await_count, first + 1)  # the follow-up was sent
            self.assertEqual(db.execute("SELECT COUNT(*) FROM alert_log WHERE token_id = 'five'").fetchone()[0], 2)
            alerts = alerts_for_day(db, NOW.date(), daily_report.ZoneInfo(config.monitor_timezone))
            self.assertEqual(len(alerts), first)
            five = next(a for a in alerts if a["token_id"] == "five")
            self.assertEqual(five["sent_at"], NOW.timestamp())

    def test_poll_logs_delivered_and_uncertain_alerts_only(self):
        with TemporaryDirectory() as tmp, closing(sqlite3.connect(Path(tmp) / "alerts.sqlite3")) as db:
            config = RuntimeConfig(Path(tmp) / "config.json")
            prepare_alert_history(db)
            api = MarketAPI()
            api.events[0]["markets"][0]["conditionId"] = "0xfive"
            sender = AsyncMock(side_effect=[True, False])
            asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW))
            self.assertEqual(db.execute("SELECT token_id, condition_id, ask, line FROM alert_log").fetchall(),
                             [("five", "0xfive", 0.8, 5.5)])

            sender = AsyncMock(return_value=None)
            asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW))
            self.assertEqual([row[0] for row in db.execute("SELECT token_id FROM alert_log ORDER BY id")],
                             ["five", "six"])

    def test_poll_tracks_the_highest_bid_after_an_alert(self):
        with TemporaryDirectory() as tmp, closing(sqlite3.connect(Path(tmp) / "alerts.sqlite3")) as db:
            config = RuntimeConfig(Path(tmp) / "config.json")
            prepare_alert_history(db)
            api = MarketAPI()
            api.bids = {"five": ["0.78", "0.79", "0"], "seven": ["0.84"]}
            sender = AsyncMock(return_value=True)
            asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW))
            api.bids = {"five": ["0.93"]}
            asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW + timedelta(minutes=1)))
            api.bids = {"five": ["0.90"], "six": []}
            asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW + timedelta(minutes=2)))
            self.assertEqual(dict(db.execute("SELECT token_id, peak_bid FROM alert_log")),
                             {"five": 0.93, "six": None})


class ReportToggleTests(unittest.TestCase):
    def test_menu_button_switches_and_persists_the_report(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            config = RuntimeConfig(path)
            previous = bot_ui.config
            bot_ui.config = config
            try:
                self.assertIn("🗓 Daily Report · On", [row[0].text for row in bot_ui.get_settings_menu_kb().inline_keyboard])
                callback = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())
                asyncio.run(bot_ui.cb_toggle_daily_report(callback))
                self.assertFalse(RuntimeConfig(path).daily_report_enabled)
                edit = callback.message.edit_text.await_args
                self.assertIn("Settings", edit.args[0])
                self.assertIn("🗓 Daily Report · Off", [row[0].text for row in edit.kwargs["reply_markup"].inline_keyboard])
                self.assertIn("Daily report off", callback.answer.await_args.args[0])

                asyncio.run(bot_ui.cb_toggle_daily_report(callback))
                self.assertTrue(RuntimeConfig(path).daily_report_enabled)
            finally:
                bot_ui.config = previous


if __name__ == "__main__":
    unittest.main()
