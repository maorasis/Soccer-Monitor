"""The 0-0 halftime log: the Over 0.5 price recorded with each alert, and its place in the daily report and
All-Time Statistics."""
import asyncio
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import aiohttp

from config_manager import RuntimeConfig
from daily_report import (
    HALFTIME_MAX_CHARS, WON, LOST, all_time_stats_text, day_bounds, format_report, halftime_rows, record_alert,
    record_halftime, refresh_outcomes, report_due, send_due_report,
)
from live_under_monitor import ApiHealth, UnderMarket, poll_once, prepare_alert_history
from market_discovery import HalftimeMatch, fetch_live_markets, over_half_market
from tests.test_halftime import SERIE_A, HalftimeBase, halftime_event
from tests.test_daily_report import AT_REPORT, OutcomeAPI
from tests.test_live_under_monitor import NOW, event

ZONE = ZoneInfo("Asia/Jerusalem")
DAY = NOW.astimezone(ZONE).date()


def match(slug="sea-a-b", title="Juventus vs. Milan", league="Serie A", over=("c-" + "sea-a-b", "over-token")):
    return HalftimeMatch(league, title, slug, "0-0", "HT", (), over)


def totals(line, condition="cond", token="t"):
    return {"question": f"A vs. B: O/U {line}", "sportsMarketType": "totals", "acceptingOrders": True,
            "conditionId": condition, "outcomes": '["Over", "Under"]', "clobTokenIds": f'["over-{token}", "{token}"]'}


class OverHalfMarketTests(unittest.TestCase):
    def test_finds_the_whole_game_over_point_five_token_and_condition(self):
        markets = [totals(1.5, "c15", "x"), totals(0.5, "c05", "y"), totals(0.5, "c-other", "z")]
        markets[2]["question"] = "A vs. B: 1st Half O/U 0.5"
        self.assertEqual(over_half_market({"markets": markets}), ("c05", "over-y"))

    def test_none_when_there_is_no_usable_market(self):
        self.assertEqual(over_half_market({}), ())
        self.assertEqual(over_half_market({"markets": [totals(1.5)]}), ())
        broken = totals(0.5)
        broken["outcomes"] = '["Yes", "No"]'
        self.assertEqual(over_half_market({"markets": [broken]}), ())
        broken = totals(0.5)
        broken["clobTokenIds"] = "not json"
        self.assertEqual(over_half_market({"markets": [broken]}), ())
        broken = totals(0.5)
        del broken["outcomes"]
        self.assertEqual(over_half_market({"markets": [broken]}), ())

    def test_the_scan_carries_it_onto_the_halftime_match(self):
        class Scan(HalftimeBase):
            def runTest(self):
                pass
        scan = Scan()
        scan.setUp()
        try:
            scan.config.toggle_halftime_league("Serie A")
            sub = halftime_event("sea-a-b-2026-11-20-more-markets", markets=[totals(0.5, "c05", "y"), totals(2.5)], period="HT")
            found = scan.scan(halftime_event(), sub)
            self.assertEqual(found["sea-a-b-2026-11-20"].over, ("c05", "over-y"))
        finally:
            scan.tearDown()


class RecordingTests(HalftimeBase):
    def setUp(self):
        super().setUp()
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event(), halftime_event("sea-a-b-2026-11-20-more-markets",
                                                            markets=[totals(0.5, "c05", "y")])]
        self.db = sqlite3.connect(":memory:")
        prepare_alert_history(self.db)

    def tearDown(self):
        self.db.close()
        super().tearDown()

    def run_poll(self, sender, books=None, fail=None):
        """Poll with the Over 0.5 lookup answered (or failing); every other book request gets no books."""
        asked = []

        async def fake(session, tokens):
            asked.append(tokens)
            if not any(token.startswith("over-") for token in tokens):
                return {}
            if fail:
                raise fail
            return books or {}
        with patch("live_under_monitor.fetch_order_books", fake):
            self.poll(self.db, sender)
        return [tokens for tokens in asked if any(token.startswith("over-") for token in tokens)]

    def books(self, asks=("0.64", "0.62"), bids=("0.58", "0.60")):
        return {"over-y": {"asks": [{"price": p, "size": "5"} for p in asks], "bids": [{"price": p, "size": "5"} for p in bids]}}

    def test_the_alert_shows_the_over_price_and_the_row_keeps_it(self):
        sender = AsyncMock(return_value=True)
        self.run_poll(sender, self.books())
        text = sender.await_args.args[0]
        self.assertIn("💰 Over 0.5: 62¢ ask · 60¢ bid", text)
        row = halftime_rows(self.db)[0]
        self.assertEqual((row["slug"], row["condition_id"], row["token_id"], row["league"], row["ask"], row["bid"], row["outcome"]),
                         ("sea-a-b-2026-11-20", "c05", "over-y", "Serie A", 0.62, 0.60, None))
        self.assertEqual(row["title"], "Juventus vs. Milan")
        self.assertEqual(row["sent_at"], NOW.timestamp())

    def test_an_empty_or_unreadable_book_still_logs_the_match_without_a_price(self):
        for case, kwargs in (("no book", {}), ("one-sided", {"books": {"over-y": {"asks": [], "bids": [{"price": "0.4", "size": "5"}]}}}),
                             ("lookup fails", {"fail": OSError("down")})):
            with self.subTest(case):
                self.db.execute("DELETE FROM halftime_alerted")
                self.db.execute("DELETE FROM halftime_log")
                sender = AsyncMock(return_value=True)
                if case == "lookup fails":
                    with self.assertLogs("LiveUnderMonitor", "WARNING"):
                        self.run_poll(sender, **kwargs)
                else:
                    self.run_poll(sender, **kwargs)
                self.assertEqual(sender.await_count, 1)
                self.assertEqual(len(halftime_rows(self.db)), 1)
                self.assertIsNone(halftime_rows(self.db)[0]["ask"])
        self.assertNotIn("Over 0.5:", sender.await_args.args[0])

    def test_a_match_without_an_over_market_is_still_logged(self):
        self.api.events = [halftime_event()]
        sender = AsyncMock(return_value=True)
        self.assertEqual(self.run_poll(sender), [])  # nothing to look up
        row = halftime_rows(self.db)[0]
        self.assertEqual((row["condition_id"], row["token_id"], row["ask"]), ("", "", None))

    def test_logged_once_even_when_polled_again_and_not_when_delivery_failed(self):
        sender = AsyncMock(side_effect=[False, True, True])
        for _ in range(3):
            self.run_poll(sender, self.books())
        self.assertEqual(len(halftime_rows(self.db)), 1)
        self.assertEqual(sender.await_count, 2)
        record_halftime(self.db, match("sea-a-b-2026-11-20"), 0.1, 0.1, NOW)  # same slug: ignored
        self.assertEqual(halftime_rows(self.db)[0]["ask"], 0.62)

    def test_an_uncertain_delivery_is_logged_too(self):
        self.run_poll(AsyncMock(return_value=None), self.books())
        self.assertEqual(len(halftime_rows(self.db)), 1)


class HalftimeReportBase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.config = RuntimeConfig(Path(self.tmp.name) / "config.json")
        self.db = sqlite3.connect(":memory:")
        prepare_alert_history(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def log(self, slug, title, league, ask, outcome=None, minutes=0, bid=None):
        record_halftime(self.db, match(slug, title, league, over=(f"c-{slug}", f"o-{slug}")), ask, bid, NOW + timedelta(minutes=minutes))
        if outcome:
            self.db.execute("UPDATE halftime_log SET outcome = ? WHERE slug = ?", (outcome, slug))

    def sample(self):
        self.log("a", "Juventus vs. Milan", "Serie A", 0.62, WON)
        self.log("b", "Inter vs. Torino - More Markets", "Serie A", 0.58, LOST, 2)
        self.log("c", "Getafe vs. Osasuna", "La Liga", 0.66, None, 4)
        self.log("d", "Roma vs. Lazio", "Serie A", None, WON, 6)

    def rows(self):
        return halftime_rows(self.db, *day_bounds(DAY, ZONE))


class DailyReportBlockTests(HalftimeReportBase):
    def report(self, alerts=True):
        if alerts:
            record_alert(self.db, "tok", UnderMarket("Premier League", 5.5, "Arsenal vs. Chelsea", "slug", "1-1", "c"), 0.8, NOW)
            self.db.execute("UPDATE alert_log SET outcome = 'won'")  # decided, so the seven-day summary shows
        from daily_report import alerts_for_day
        history = alerts_for_day(self.db, DAY, ZONE, days=7)
        return format_report(DAY, alerts_for_day(self.db, DAY, ZONE), ZONE, history, self.rows())

    def test_the_block_sits_between_the_under_alerts_and_the_seven_day_summary_grouped_by_league(self):
        self.sample()
        text = self.report()
        under, block, stats = text.index("Arsenal vs. Chelsea"), text.index("0-0 at halftime"), text.index("Last 7 days")
        self.assertLess(under, block)
        self.assertLess(block, stats)
        self.assertLess(text.index("━━ 🏆 <b>Serie A</b>"), text.index("━━ 🏆 <b>La Liga</b>"))
        self.assertEqual(text.count("━━ 🏆 <b>Serie A</b>"), 1)  # three Serie A matches under one heading
        self.assertGreater(text.index("Roma vs. Lazio"), text.index("Juventus vs. Milan"))
        self.assertLess(text.index("Roma vs. Lazio"), text.index("━━ 🏆 <b>La Liga</b>"))

    def test_lines_show_price_result_and_profit(self):
        self.sample()
        text = self.report()
        self.assertIn("0-0 at halftime</b> · 4 matches", text)
        self.assertIn("19:00 · Over 0.5 @ 62¢ → ✅ +38¢", text)
        self.assertIn("<b>Inter vs. Torino</b>", text)  # "- More Markets" dropped
        self.assertIn("19:02 · Over 0.5 @ 58¢ → ❌ -58¢", text)
        self.assertIn("19:04 · Over 0.5 @ 66¢ → ⏳", text)
        self.assertIn("19:06 · Over 0.5 @ n/a → ✅", text)  # no price: no cents
        # decided and priced: (+38 − 58) / 2 = −10; the unpriced win counts in the rate only
        self.assertIn("Over 0.5 hit: 67% (2/3) · avg −10.0¢", text)

    def test_nothing_decided_shows_no_rate_and_nothing_logged_shows_no_block(self):
        self.log("a", "Juventus vs. Milan", "Serie A", 0.62)
        text = self.report()
        self.assertIn("0-0 at halftime</b> · 1 match\n", text)
        self.assertNotIn("Over 0.5 hit", text)
        self.db.execute("DELETE FROM halftime_log")
        self.assertNotIn("0-0 at halftime", self.report())

    def test_a_day_with_only_halftimes_has_no_empty_under_summary(self):
        self.sample()
        text = self.report(alerts=False)
        self.assertIn("Daily report", text)
        self.assertNotIn("Alerts: 0", text)
        self.assertNotIn("Wins:", text)
        self.assertIn("0-0 at halftime", text)

    def test_titles_and_leagues_are_escaped(self):
        self.log("a", "A <b>& B", "L<i>", 0.5, WON)
        text = self.report(alerts=False)
        self.assertIn("A &lt;b&gt;&amp; B", text)
        self.assertIn("L&lt;i&gt;", text)

    def test_a_huge_day_is_capped_and_the_report_fits_a_telegram_message(self):
        for i in range(120):
            self.log(f"s{i}", f"Some Long Club Name {i} vs. Another Long Club Name {i}", f"League {i % 9}", 0.6, WON, i)
        text = self.report()
        self.assertLessEqual(len(text), 4096)
        self.assertIn("…and ", text)
        block = text[text.index("0-0 at halftime"):text.index("Last 7 days")]
        self.assertLessEqual(len(block), HALFTIME_MAX_CHARS + 200)


class SevenDayReviewTests(HalftimeReportBase):
    """The 0-0 halftime review of the last 7 days at the bottom of the daily report."""

    def week(self):
        return halftime_rows(self.db, day_bounds(DAY - timedelta(days=6), ZONE)[0], day_bounds(DAY, ZONE)[1])

    def report(self):
        return format_report(DAY, [], ZONE, [], self.rows(), self.week())

    def test_shows_the_hit_rate_overall_by_league_and_by_price_below_the_under_stats(self):
        self.sample()
        self.log("old", "Napoli vs. Lecce", "Serie A", 0.50, WON, -3 * 24 * 60)  # three days earlier
        text = format_report(DAY, [], ZONE, [], self.rows(), self.week())
        review = text[text.index("0-0 at halftime · last 7 days"):]
        # decided and priced: Juventus +38, Inter -58, Napoli +50; Roma is a win without a price
        self.assertIn("Over 0.5 hit: 75% (3/4) · avg +10.0¢", review)
        self.assertIn("Serie A: 75% (3/4) · +10.0¢", review)
        self.assertNotIn("La Liga", review)  # its only match is still pending
        self.assertIn("55–65¢: 50% (1/2)", review)
        self.assertIn("&lt;55¢: 100% (1/1)", review)
        self.assertIn("1 pending, not counted", review)

    def test_it_comes_after_the_under_win_rates(self):
        self.sample()
        record_alert(self.db, "tok", UnderMarket("Premier League", 5.5, "Arsenal vs. Chelsea", "slug", "1-1", "c"), 0.8, NOW)
        self.db.execute("UPDATE alert_log SET outcome = 'won'")
        from daily_report import alerts_for_day
        history = alerts_for_day(self.db, DAY, ZONE, days=7)
        text = format_report(DAY, alerts_for_day(self.db, DAY, ZONE), ZONE, history, self.rows(), self.week())
        self.assertLess(text.index("Last 7 days"), text.index("0-0 at halftime · last 7 days"))

    def test_nothing_decided_in_the_week_shows_no_review(self):
        self.log("a", "Juventus vs. Milan", "Serie A", 0.62)
        self.assertNotIn("last 7 days", self.report())
        self.assertNotIn("last 7 days", format_report(DAY, [], ZONE, [], self.rows(), []))

    def test_days_outside_the_week_are_not_counted(self):
        self.log("old", "Napoli vs. Lecce", "Serie A", 0.50, LOST, -8 * 24 * 60)
        self.log("new", "Roma vs. Lazio", "Serie A", 0.60, WON)
        review = self.report()
        self.assertIn("Over 0.5 hit: 100% (1/1)", review[review.index("last 7 days"):])

    def test_it_fits_a_telegram_message_with_many_leagues(self):
        for i in range(60):
            self.log(f"s{i}", f"Club {i} vs. Club {i}", f"League {i}", 0.4 + i / 200, WON if i % 2 else LOST, i)
        self.assertLessEqual(len(self.report()), 4096)

    def test_the_sent_report_resolves_earlier_days_and_includes_them(self):
        self.log("early", "Napoli vs. Lecce", "Serie A", 0.50, None, -2 * 24 * 60)
        self.log("a", "Juventus vs. Milan", "Serie A", 0.62)
        api = OutcomeAPI({"c-early": {"o-early": True, "u": False}, "c-a": {"o-a": False, "u": True}})
        sender = AsyncMock(return_value=True)
        self.assertTrue(asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT)))
        text = sender.await_args.args[0]
        self.assertIn("Over 0.5 hit: 50% (1/2)", text[text.index("last 7 days"):])


class DailyReportFlowTests(HalftimeReportBase):
    def test_a_day_with_only_halftimes_is_due_and_resolves_the_over_result(self):
        self.log("a", "Juventus vs. Milan", "Serie A", 0.62)
        self.log("b", "Inter vs. Torino", "Serie A", 0.58)
        self.assertEqual(report_due(self.config, self.db, AT_REPORT), DAY)
        api = OutcomeAPI({"c-a": {"o-a": True, "u": False}, "c-b": {"o-b": False, "u": True}})
        sender = AsyncMock(return_value=True)
        self.assertTrue(asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT)))
        text = sender.await_args.args[0]
        self.assertIn("→ ✅ +38¢", text)
        self.assertIn("→ ❌ -58¢", text)
        self.assertEqual([row["outcome"] for row in halftime_rows(self.db)], [WON, LOST])
        self.assertIsNone(report_due(self.config, self.db, AT_REPORT))  # sent once

    def test_no_alerts_and_no_halftimes_means_no_report(self):
        self.assertIsNone(report_due(self.config, self.db, AT_REPORT))

    def test_a_failed_lookup_waits_for_the_deadline_then_shows_pending(self):
        self.log("a", "Juventus vs. Milan", "Serie A", 0.62)
        offline = OutcomeAPI({}, fail=True)
        sender = AsyncMock(return_value=True)
        self.assertFalse(asyncio.run(send_due_report(offline, self.config, self.db, sender, AT_REPORT)))
        late = datetime(2026, 11, 21, 8, 0, tzinfo=timezone.utc)
        with self.assertLogs("DailyReport", "WARNING"):
            self.assertTrue(asyncio.run(send_due_report(offline, self.config, self.db, sender, late)))
        self.assertIn("→ ⏳", sender.await_args.args[0])

    def test_rows_without_a_market_are_never_looked_up(self):
        record_halftime(self.db, match(over=()), None, None, NOW)
        api = OutcomeAPI({})
        sender = AsyncMock(return_value=True)
        asyncio.run(send_due_report(api, self.config, self.db, sender, AT_REPORT))
        self.assertEqual(api.requested, [])

    def test_the_hourly_refresh_resolves_recent_halftimes(self):
        now = datetime.now(timezone.utc)
        record_halftime(self.db, match("fresh", over=("c-fresh", "o-fresh")), 0.5, None, now - timedelta(hours=3))
        record_halftime(self.db, match("old", over=("c-old", "o-old")), 0.5, None, now - timedelta(days=45))
        api = OutcomeAPI({"c-fresh": {"o-fresh": True}, "c-old": {"o-old": True}})
        self.assertTrue(asyncio.run(refresh_outcomes(api, self.db)))
        self.assertEqual(api.requested, ["c-fresh"])
        self.assertEqual({r["slug"]: r["outcome"] for r in halftime_rows(self.db)}, {"fresh": WON, "old": None})
        offline = OutcomeAPI({}, fail=True)
        record_halftime(self.db, match("later", over=("c-later", "o-later")), 0.5, None, now - timedelta(hours=1))
        with self.assertLogs("DailyReport", "WARNING"):
            self.assertFalse(asyncio.run(refresh_outcomes(offline, self.db)))  # offline: reported, no crash


class AllTimeTests(HalftimeReportBase):
    def test_section_has_the_rate_leagues_and_price_groups(self):
        for i, (league, ask, outcome) in enumerate([
                ("Premier League", 0.50, WON), ("Premier League", 0.52, WON), ("Premier League", 0.60, LOST),
                ("Serie A", 0.70, LOST), ("Serie A", 0.62, WON), ("La Liga", 0.45, None)]):
            self.log(f"s{i}", f"Home {i} vs. Away {i}", league, ask, outcome)
        text = all_time_stats_text(self.db)
        self.assertIn("⏸ 0-0 at halftime", text)
        self.assertIn("Over 0.5 hit: 60% (3/5) · avg +1.2¢", text)  # (+50 +48 −60 −70 +38) / 5
        self.assertIn("Premier League: 67% (2/3) · +12.7¢", text)
        self.assertIn("Serie A: 50% (1/2) · −16.0¢", text)
        self.assertLess(text.index("Premier League: 67%"), text.index("Serie A: 50%"))
        self.assertNotIn("La Liga:", text)  # nothing decided there
        self.assertIn("• <55¢: 100% (2/2)", text)
        self.assertIn("• 55–65¢: 50% (1/2)", text)
        self.assertIn("• 65¢+: 0% (0/1)", text)
        self.assertIn("(1 pending, not counted)", text)

    def test_it_shows_even_when_no_under_alert_is_decided_and_is_absent_without_data(self):
        self.assertNotIn("0-0 at halftime", all_time_stats_text(self.db))
        self.log("a", "Juventus vs. Milan", "Serie A", 0.62, WON)
        text = all_time_stats_text(self.db)
        self.assertTrue(text.startswith("📈 All-time statistics"))
        self.assertIn("No decided alerts yet.", text)
        self.assertIn("Over 0.5 hit: 100% (1/1) · avg +38.0¢", text)

    def test_only_pending_halftimes(self):
        self.log("a", "Juventus vs. Milan", "Serie A", 0.62)
        text = all_time_stats_text(self.db)
        self.assertIn("1 pending, not counted yet.", text)
        self.assertNotIn("Over 0.5 hit", text)

    def test_unpriced_halftimes_count_in_the_rate_but_not_in_price_groups_or_profit(self):
        self.log("a", "Juventus vs. Milan", "Serie A", None, WON)
        text = all_time_stats_text(self.db)
        self.assertIn("100% (1/1) · avg n/a", text)
        self.assertNotIn("By Over 0.5 price", text)

    def test_alongside_under_stats_the_section_comes_last(self):
        record_alert(self.db, "tok", UnderMarket("Premier League", 5.5, "A vs. B", "slug", "1-1", "c"), 0.8, NOW)
        self.db.execute("UPDATE alert_log SET outcome = 'won'")
        self.log("a", "Juventus vs. Milan", "Serie A", 0.62, WON)
        text = all_time_stats_text(self.db)
        self.assertLess(text.index("By alert price"), text.index("0-0 at halftime"))


if __name__ == "__main__":
    unittest.main()
