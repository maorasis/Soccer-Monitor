import asyncio
import sqlite3
import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot_ui
from aiogram.exceptions import TelegramBadRequest

from config_manager import SUPPORTED_LEAGUES, RuntimeConfig
from live_under_monitor import ApiHealth, poll_once, prepare_alert_history
from market_discovery import fetch_live_markets, halftime_match
from tests.test_live_under_monitor import NOW, MarketAPI, event

SERIE_A = [{"label": "Soccer"}, {"label": "Serie A"}]


def halftime_event(slug="sea-a-b-2026-11-20", period="HT", score="0-0", tags=SERIE_A, **changes):
    return {"title": "Juventus vs. Milan", "slug": slug, "tags": tags, "startTime": "2026-11-20T16:00:00Z",
            "live": True, "ended": False, "elapsed": "", "period": period, "score": score, "markets": [], **changes}


class HalftimeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.config = RuntimeConfig(Path(self.tmp.name) / "config.json")
        self.api = MarketAPI()

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self, *events):
        self.api.events = list(events)
        found = {}
        asyncio.run(fetch_live_markets(self.api, self.config, NOW, found))
        return found

    def poll(self, db, sender, goals=(0, None)):
        from goal_inference import GoalEstimate
        with patch("live_under_monitor.goals_from_ladder", AsyncMock(return_value=(GoalEstimate(*goals), {}))):
            asyncio.run(poll_once(self.api, self.config, db, sender, ApiHealth(), NOW))


class HalftimeTests(HalftimeBase):
    def test_off_by_default_and_saved_per_league(self):
        self.assertEqual(self.config.halftime_leagues, [])
        self.assertEqual(self.scan(halftime_event()), {})
        self.assertTrue(self.config.toggle_halftime_league("Serie A"))
        self.assertEqual(RuntimeConfig(self.config.filepath).halftime_leagues, ["Serie A"])
        self.assertFalse(self.config.toggle_halftime_league("Serie A"))
        self.assertEqual(RuntimeConfig(self.config.filepath).halftime_leagues, [])
        self.assertTrue(self.config.set_halftime_leagues(True))
        self.assertEqual(self.config.halftime_leagues, list(SUPPORTED_LEAGUES))
        with self.assertRaises(ValueError):
            self.config.toggle_halftime_league("Nope")

    def test_only_goalless_halftimes_of_selected_leagues_are_found(self):
        self.config.toggle_halftime_league("Serie A")
        found = self.scan(
            halftime_event("sea-a-b"),
            halftime_event("sea-c-d", score="1-0"),
            halftime_event("sea-e-f", period="1H", elapsed="38"),
            halftime_event("sea-g-h", score=""),
            halftime_event("epl-i-j", tags=[{"label": "Premier League"}]),
            halftime_event("sea-k-l", live=False),
        )
        self.assertEqual(list(found), ["sea-a-b"])
        self.assertEqual(found["sea-a-b"].league, "Serie A")

    def test_works_when_the_league_is_not_active_for_under_alerts(self):
        self.config.toggle_league("Serie A")  # off
        self.config.toggle_halftime_league("Serie A")
        self.assertNotIn("Serie A", self.config.active_leagues)
        self.assertEqual(list(self.scan(halftime_event())), ["sea-a-b-2026-11-20"])

    def test_sub_event_and_main_event_are_one_match_keeping_the_ladder(self):
        self.config.toggle_halftime_league("Serie A")
        sub = event(2.5, "t", slug="sea-a-b-2026-11-20-more-markets", tags=SERIE_A, elapsed="", period="", score="")
        found = self.scan(halftime_event(), sub)
        self.assertEqual(list(found), ["sea-a-b-2026-11-20"])
        self.assertEqual(found["sea-a-b-2026-11-20"].ladder, ((2.5, "t"),))

    def test_alert_is_sent_once_with_the_match_details(self):
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event()]
        sender = AsyncMock(return_value=True)
        with closing(sqlite3.connect(Path(self.tmp.name) / "a.sqlite3")) as db:
            prepare_alert_history(db)
            self.poll(db, sender)
            self.poll(db, sender)
        self.assertEqual(sender.await_count, 1)
        text = sender.await_args.args[0]
        for part in ("HALFTIME 0-0", "Juventus vs. Milan", "Serie A", "0-0", "HT", "polymarket.com/event/sea-a-b-2026-11-20"):
            self.assertIn(part, text)

    def test_failed_delivery_is_retried_and_uncertain_is_not(self):
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event()]
        sender = AsyncMock(side_effect=[False, None, True])
        with closing(sqlite3.connect(Path(self.tmp.name) / "a.sqlite3")) as db:
            prepare_alert_history(db)
            for _ in range(3):
                self.poll(db, sender)
        self.assertEqual(sender.await_count, 2)

    def test_a_goal_the_score_has_not_shown_yet_holds_the_alert_back(self):
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event(), event(2.5, "t", slug="sea-a-b-2026-11-20-more-markets", tags=SERIE_A,
                                                    elapsed="", period="", score="")]
        sender = AsyncMock(return_value=True)
        with closing(sqlite3.connect(Path(self.tmp.name) / "a.sqlite3")) as db:
            prepare_alert_history(db)
            self.poll(db, sender, goals=(1, None))
            self.assertEqual(sender.await_count, 0)
            self.poll(db, sender, goals=(0, 2))
            self.assertEqual(sender.await_count, 1)


class HalftimeEdgeCaseTests(HalftimeBase):
    """Extreme and odd inputs."""

    def history(self):
        return closing(sqlite3.connect(Path(self.tmp.name) / "a.sqlite3"))

    def test_label_and_score_spellings(self):
        parent = {}
        for period in ("HT", "ht", " HT "):
            with self.subTest(period=period):
                self.assertIsNotNone(halftime_match(halftime_event(period=period), parent, "Serie A"))
        # The periods Polymarket uses while a match is on or over, and a minute that is merely 45.
        for period in ("", "1H", "2H", "VFT", "FT", "HTX", None):
            with self.subTest(period=period):
                self.assertIsNone(halftime_match(halftime_event(period=period), parent, "Serie A"))
        self.assertIsNone(halftime_match(halftime_event(period="1H", elapsed="45"), parent, "Serie A"))
        self.assertIsNone(halftime_match(halftime_event(period=None, elapsed="HT"), parent, "Serie A"))  # the minute alone is not the marker
        for score in ("0-0", "0 - 0", "0:0", " 0–0 "):
            with self.subTest(score=score):
                self.assertIsNotNone(halftime_match(halftime_event(score=score), parent, "Serie A"))
        for score in ("1-0", "0-1", "10-0", "0-10", "0-0-0", "00", "nil", None, 0):
            with self.subTest(score=score):
                self.assertIsNone(halftime_match(halftime_event(score=score), parent, "Serie A"))

    def test_the_real_polymarket_shape_five_events_of_one_match_are_one_alert(self):
        # Read from the live API (La Liga, Valencia vs Espanyol, 0-2 at the break, so made 0-0 here): the main
        # event and each sub-event all carry period HT with an empty elapsed; only More Markets has totals.
        self.config.toggle_halftime_league("La Liga")
        laliga = [{"label": "Sports"}, {"label": "Games"}, {"label": "Soccer"}, {"label": "La Liga"}]
        base = "lal-val-esp-2026-12-19"

        def real(suffix, title, markets):
            return halftime_event(f"{base}{suffix}", title=f"Valencia CF vs. RCD Espanyol de Barcelona{title}", tags=laliga,
                                  startTime="2026-11-20T16:00:00Z", markets=markets)
        totals = event(2.5, "t")["markets"]
        found = self.scan(real("", "", []), real("-more-markets", " - More Markets", totals),
                          real("-halftime-result", " - Halftime Result", []), real("-exact-score", " - Exact Score", []),
                          real("-first-to-score", " - First Team to Score", []))
        self.assertEqual(list(found), [base])
        self.assertEqual(found[base].title, "Valencia CF vs. RCD Espanyol de Barcelona")
        self.assertEqual(found[base].ladder, ((2.5, "t"),))
        self.assertEqual(found[base].elapsed, "HT")

    def test_an_event_without_a_slug_is_ignored(self):
        self.assertIsNone(halftime_match(halftime_event(slug=""), {}, "Serie A"))

    def test_an_extra_time_break_is_not_a_halftime(self):
        self.config.toggle_halftime_league("Serie A")
        late = self.scan(halftime_event(startTime="2026-11-20T14:55:00Z"))  # 125 min after kickoff
        self.assertEqual(late, {})
        delayed = self.scan(halftime_event(startTime="2026-11-20T15:35:00Z"))  # 85 min: a delayed first half
        self.assertEqual(list(delayed), ["sea-a-b-2026-11-20"])

    def test_sub_event_without_live_flag_takes_the_halftime_from_its_main_event(self):
        self.config.toggle_halftime_league("Serie A")
        sub = event(2.5, "t", slug="sea-a-b-2026-11-20-more-markets", tags=[{"label": "Soccer"}], live=None, ended=None)
        found = self.scan(halftime_event(), sub)  # the sub-event has no league tag, no period, no score
        self.assertEqual(list(found), ["sea-a-b-2026-11-20"])
        self.assertEqual(found["sea-a-b-2026-11-20"].league, "Serie A")
        self.assertEqual(found["sea-a-b-2026-11-20"].ladder, ((2.5, "t"),))
        self.assertEqual(self.scan(halftime_event(live=False, ended=True), sub), {})  # the match is over

    def test_a_match_that_has_no_main_event_in_the_scan_is_still_found(self):
        self.config.toggle_halftime_league("Serie A")
        found = self.scan(halftime_event("sea-a-b-2026-11-20-more-markets"))
        self.assertEqual(list(found), ["sea-a-b-2026-11-20-more-markets"])

    def test_two_matches_are_two_alerts(self):
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event("sea-a-b-2026-11-20"), halftime_event("sea-c-d-2026-11-20")]
        sender = AsyncMock(return_value=True)
        with self.history() as db:
            prepare_alert_history(db)
            self.poll(db, sender)
        self.assertEqual(sender.await_count, 2)

    def test_no_active_leagues_still_gives_halftime_alerts_and_no_under_alerts(self):
        self.config.active_leagues.clear()
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event(), event(5.5, "five")]
        sender = AsyncMock(return_value=True)
        health = ApiHealth()
        with self.history() as db:
            prepare_alert_history(db)
            asyncio.run(poll_once(self.api, self.config, db, sender, health, NOW))
        self.assertEqual(sender.await_count, 1)
        self.assertIn("HALFTIME 0-0", sender.await_args.args[0])

    def test_nothing_is_scanned_for_halftime_when_no_league_is_selected(self):
        self.api.events = [halftime_event()]
        found = {}
        asyncio.run(fetch_live_markets(self.api, self.config, NOW, found))
        self.assertEqual(found, {})
        self.config.active_leagues.clear()
        self.api.requested = None
        self.assertEqual(asyncio.run(fetch_live_markets(self.api, self.config, NOW, found)), {})

    def test_under_and_halftime_alerts_are_both_sent_in_one_poll(self):
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event(), event(5.5, "five")]
        sender = AsyncMock(return_value=True)
        with self.history() as db:
            prepare_alert_history(db)
            self.poll(db, sender)
        self.assertEqual([("HALFTIME" in call.args[0]) for call in sender.await_args_list], [True, False])

    def test_a_halftime_failure_does_not_stop_the_under_alerts(self):
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event(), event(5.5, "five")]
        sender = AsyncMock(return_value=True)
        with self.history() as db, patch("live_under_monitor.send_halftime_alerts", AsyncMock(side_effect=RuntimeError("boom"))), \
                self.assertLogs("LiveUnderMonitor", "ERROR"):
            prepare_alert_history(db)
            asyncio.run(poll_once(self.api, self.config, db, sender, ApiHealth(), NOW))
        self.assertEqual(sender.await_count, 1)
        self.assertIn("LIVE UNDER PRICE ALERT", sender.await_args.args[0])

    def test_a_failed_ladder_lookup_does_not_hide_the_alert(self):
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event(), event(2.5, "t", slug="sea-a-b-2026-11-20-more-markets", tags=SERIE_A,
                                                    elapsed="", period="", score="")]
        sender = AsyncMock(return_value=True)
        with self.history() as db, patch("live_under_monitor.goals_from_ladder", AsyncMock(side_effect=OSError("down"))), \
                self.assertLogs("LiveUnderMonitor", "WARNING"):
            prepare_alert_history(db)
            asyncio.run(poll_once(self.api, self.config, db, sender, ApiHealth(), NOW))
        self.assertEqual(sender.await_count, 1)

    def test_a_restart_does_not_repeat_the_alert(self):
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event()]
        sender = AsyncMock(return_value=True)
        for _ in range(2):  # a new connection to the same file, as after a restart
            with self.history() as db:
                prepare_alert_history(db)
                self.poll(db, sender)
        self.assertEqual(sender.await_count, 1)

    def test_the_title_is_escaped_and_the_more_markets_suffix_dropped(self):
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event(title="Inter <b>&</b> Milan - More Markets")]
        sender = AsyncMock(return_value=True)
        with self.history() as db:
            prepare_alert_history(db)
            self.poll(db, sender)
        text = sender.await_args.args[0]
        self.assertIn("Inter &lt;b&gt;&amp;&lt;/b&gt; Milan", text)
        self.assertNotIn("More Markets", text)

    def test_the_polling_window_closing_does_not_lose_or_repeat_a_claim(self):
        # A cancelled send (the polling window closed mid-poll) keeps the claim: no duplicate, like the Under alerts.
        self.config.toggle_halftime_league("Serie A")
        self.api.events = [halftime_event()]
        with self.history() as db:
            prepare_alert_history(db)
            with self.assertRaises(asyncio.CancelledError):
                self.poll(db, AsyncMock(side_effect=asyncio.CancelledError))
            sender = AsyncMock(return_value=True)
            self.poll(db, sender)
        self.assertEqual(sender.await_count, 0)


class HalftimeConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_an_old_config_without_the_field_loads_with_no_halftime_leagues(self):
        self.path.write_text(json.dumps({"active_leagues": ["Serie A"]}))
        self.assertEqual(RuntimeConfig(self.path).halftime_leagues, [])

    def test_a_corrupt_field_is_ignored_and_unknown_leagues_are_dropped(self):
        for bad, expected in (("Serie A", []), (None, []), (7, []), ({"Serie A": 1}, []), ([["Serie A"], 5, None], []),
                              (["Nope", "Serie A", "Serie A", "La Liga"], ["La Liga", "Serie A"])):
            with self.subTest(bad=bad):
                self.path.write_text(json.dumps({"halftime_leagues": bad}))
                self.assertEqual(RuntimeConfig(self.path).halftime_leagues, expected)

    def test_a_failed_save_rolls_back(self):
        config = RuntimeConfig(self.path)
        config.toggle_halftime_league("Serie A")
        with patch.object(config, "save", return_value=False):
            self.assertTrue(config.toggle_halftime_league("Serie A"))  # still on
            self.assertEqual(config.halftime_leagues, ["Serie A"])
            self.assertFalse(config.toggle_halftime_league("La Liga"))  # still off
            self.assertFalse(config.set_halftime_leagues(False))
            self.assertEqual(config.halftime_leagues, ["Serie A"])

    def test_the_setting_is_independent_of_the_active_leagues(self):
        config = RuntimeConfig(self.path)
        before = list(config.active_leagues)
        config.toggle_halftime_league("Champions League")  # not an active league by default
        self.assertEqual(config.active_leagues, before)
        config.toggle_league("Serie A")
        self.assertEqual(config.halftime_leagues, ["Champions League"])


class HalftimeMenuTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.config = RuntimeConfig(Path(self.tmp.name) / "config.json")
        self.old = bot_ui.config
        bot_ui.config = self.config

    def tearDown(self):
        bot_ui.config = self.old
        self.tmp.cleanup()

    def callback(self, data):
        message = SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
        return SimpleNamespace(data=data, message=message, answer=AsyncMock())

    def rows(self, callback):
        kb = callback.message.edit_reply_markup.await_args.kwargs["reply_markup"]
        return {button.callback_data: button.text for row in kb.inline_keyboard for button in row}

    def test_main_menu_has_the_button_and_the_menu_lists_every_league(self):
        self.assertIn("menu_halftime", [row[0].callback_data for row in bot_ui.get_main_menu_kb().inline_keyboard])
        callback = self.callback("menu_halftime")
        asyncio.run(bot_ui.cb_menu_halftime(callback, SimpleNamespace(clear=AsyncMock())))
        kb = callback.message.edit_text.await_args.kwargs["reply_markup"]
        data = [button.callback_data for row in kb.inline_keyboard for button in row]
        for league in SUPPORTED_LEAGUES:
            self.assertIn(f"toggle_ht_{league}", data)
        self.assertTrue(all(len(item.encode()) <= 64 for item in data))  # Telegram's callback_data limit

    def test_tapping_a_league_toggles_it_and_the_button_follows(self):
        callback = self.callback("toggle_ht_Serie A")
        asyncio.run(bot_ui.cb_toggle_halftime_league(callback))
        self.assertEqual(self.config.halftime_leagues, ["Serie A"])
        self.assertTrue(self.rows(callback)["toggle_ht_Serie A"].startswith("✅"))
        self.assertTrue(self.rows(callback)["toggle_ht_La Liga"].startswith("❌"))
        asyncio.run(bot_ui.cb_toggle_halftime_league(callback))
        self.assertEqual(self.config.halftime_leagues, [])

    def test_an_unknown_league_is_refused(self):
        callback = self.callback("toggle_ht_Nope")
        asyncio.run(bot_ui.cb_toggle_halftime_league(callback))
        self.assertEqual(self.config.halftime_leagues, [])
        callback.message.edit_reply_markup.assert_not_awaited()

    def test_all_and_none_buttons_including_when_nothing_changes(self):
        callback = self.callback("halftime_all:1")
        asyncio.run(bot_ui.cb_halftime_all(callback))
        self.assertEqual(self.config.halftime_leagues, list(SUPPORTED_LEAGUES))
        callback.message.edit_reply_markup.side_effect = TelegramBadRequest(method=None, message="message is not modified")
        asyncio.run(bot_ui.cb_halftime_all(callback))  # already all on: Telegram refuses the identical edit
        callback = self.callback("halftime_all:0")
        asyncio.run(bot_ui.cb_halftime_all(callback))
        self.assertEqual(self.config.halftime_leagues, [])

    def test_a_failed_save_is_reported(self):
        callback = self.callback("halftime_all:1")
        with patch.object(self.config, "save", return_value=False):
            asyncio.run(bot_ui.cb_halftime_all(callback))
        self.assertEqual(self.config.halftime_leagues, [])
        self.assertTrue(callback.answer.await_args.kwargs.get("show_alert"))


if __name__ == "__main__":
    unittest.main()
