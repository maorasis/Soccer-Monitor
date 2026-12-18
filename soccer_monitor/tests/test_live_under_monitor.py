import asyncio
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import Chat, Message

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot_ui
from config_manager import RuntimeConfig, SUPPORTED_LEAGUES
from live_under_monitor import ApiHealth, fetch_live_markets, poll_once, prepare_alert_history, schedule_rearm


NOW = datetime(2026, 11, 20, 17, tzinfo=timezone.utc)


def event(line, token, **changes):
    return {
        "title": "Arsenal vs. Chelsea",
        "slug": "epl-ars-che-2026-11-20-more-markets",
        "tags": [{"label": "Premier League"}],
        "startTime": "2026-11-20T16:00:00Z",
        "live": True,
        "ended": False,
        "markets": [{
            "question": f"Arsenal vs. Chelsea: O/U {line}",
            "sportsMarketType": "totals",
            "acceptingOrders": True,
            "outcomes": '["Over", "Under"]',
            "clobTokenIds": f'["over-{token}", "{token}"]',
        }],
        **changes,
    }


class Response:
    def __init__(self, data):
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    def raise_for_status(self):
        pass

    async def json(self):
        return self.data


class MarketAPI:
    def __init__(self):
        self.events = [
            event(5.5, "five"), event(6.5, "six"), event(7.5, "seven"),
            event(5.5, "empty"), event(7.5, "eight-asks"),
            event(5.5, "upcoming", live=False), event(5.5, "finished", ended=True),
            event(5.5, "stale", startTime="2026-11-19T16:00:00Z"),
            event(5.5, "disabled", tags=[{"label": "Champions League"}]),
            event(3.5, "other-line"), event(6.5, "first-half"), event(7.5, "closed"),
        ]
        self.events[-2]["markets"][0]["question"] = "Arsenal vs. Chelsea: 1st Half O/U 6.5"
        self.events[-1]["markets"][0]["closed"] = True
        self.requested = []
        self.bids = {}  # token -> bid prices, for peak-bid tracking tests

    def get(self, url, *, params):
        if params.get("after_cursor"):
            return Response({"events": self.events[2:]})
        return Response({"events": self.events[:2], "next_cursor": "page-2"})

    def post(self, url, *, json):
        self.requested = [item["token_id"] for item in json]
        return Response([
            {"asset_id": token, "asks": [{"price": price, "size": "10"} for price in prices],
             "bids": [{"price": price, "size": "10"} for price in self.bids.get(token, [])]}
            for token, prices in {
                "five": ["0.90", "0.80"], "six": ["0.85"], "seven": ["0.851"],
                "empty": [], "eight-asks": ["0.86"],
            }.items() if token in self.requested
        ])


class LiveUnderMonitorTests(unittest.TestCase):
    def test_rearm_waits_and_follows_current_limit_after_restart(self):
        with TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            history = Path(tmp) / "alerts.sqlite3"
            config = RuntimeConfig(config_path)
            api = MarketAPI()
            sender = AsyncMock(return_value=True)
            health = ApiHealth()
            with closing(sqlite3.connect(history)) as db:
                prepare_alert_history(db)
                asyncio.run(poll_once(api, config, db, sender, health, NOW))
                button = sender.await_args_list[0].kwargs["reply_markup"]["inline_keyboard"][0][0]
                self.assertEqual(button["text"], "🔁 Rearm in 15 min")
                self.assertEqual(button["style"], "primary")
                button_id = button["callback_data"].split(":")[1]
                self.assertTrue(config.set_alert_cooldown(18))
                self.assertEqual(schedule_rearm(db, button_id, NOW), 15)
                self.assertIsNone(schedule_rearm(db, button_id, NOW + timedelta(minutes=1)))

            config = RuntimeConfig(config_path)
            self.assertEqual(config.alert_cooldown_minutes, 18)
            with closing(sqlite3.connect(history)) as db:
                prepare_alert_history(db)
                asyncio.run(poll_once(api, config, db, sender, health, NOW + timedelta(minutes=14)))
                self.assertEqual(sender.await_count, 2)
                self.assertTrue(config.set_under_threshold("Premier League", 5.5, .79))
                asyncio.run(poll_once(api, config, db, sender, health, NOW + timedelta(minutes=15)))
                self.assertEqual(sender.await_count, 2)
                self.assertTrue(config.set_under_threshold("Premier League", 5.5, .8))
                sender.side_effect = [False, True]
                for minute in (16, 17, 18):
                    asyncio.run(poll_once(api, config, db, sender, health, NOW + timedelta(minutes=minute)))
                self.assertEqual(sender.await_count, 4)
                self.assertIn("Under 5.5", sender.await_args.args[0])
                followup = sender.await_args.kwargs["reply_markup"]["inline_keyboard"][0][0]
                self.assertEqual(followup["text"], "🔁 Rearm in 18 min")
                self.assertIsNone(schedule_rearm(db, button_id, NOW + timedelta(minutes=19)))

    def test_default_window_follows_israel_local_time(self):
        with TemporaryDirectory() as tmp:
            config = RuntimeConfig(Path(tmp) / "config.json")
            for month, offset in ((1, 2), (7, 3)):
                self.assertFalse(config.monitoring_active(datetime(2026, month, 15, 13 - offset, 59, tzinfo=timezone.utc)))
                self.assertTrue(config.monitoring_active(datetime(2026, month, 15, 14 - offset, tzinfo=timezone.utc)))
                self.assertTrue(config.monitoring_active(datetime(2026, month, 15, 22 - offset, 59, tzinfo=timezone.utc)))
                self.assertFalse(config.monitoring_active(datetime(2026, month, 15, 23 - offset, tzinfo=timezone.utc)))

    def test_alert_text_shows_match_time_without_more_markets_or_full_game(self):
        with TemporaryDirectory() as tmp:
            config = RuntimeConfig(Path(tmp) / "config.json")
            api = MarketAPI()
            api.events = [event(5.5, "five", title="Arsenal vs. Chelsea - More Markets",
                                elapsed="90+3'", score="1-1")]
            sender = AsyncMock(return_value=True)
            with closing(sqlite3.connect(Path(tmp) / "alerts.sqlite3")) as db:
                prepare_alert_history(db)
                asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW))
            text = sender.await_args.args[0]
            self.assertIn("⚽ <b>Arsenal vs. Chelsea</b>\n", text)
            self.assertIn("📊 Under 5.5 goals\n", text)
            self.assertIn("🎯 Score: 1-1 · ⏱ Match time: 90+3&#x27;\n", text)
            self.assertNotIn("More Markets", text)
            self.assertNotIn("Full game", text)

    def test_alerts_do_not_show_fair_value_even_when_the_saved_setting_is_on(self):
        with TemporaryDirectory() as tmp:
            config = RuntimeConfig(Path(tmp) / "config.json")
            config.fair_value_enabled = True
            api = MarketAPI()
            api.events = [event(line, token, score="3-1") for line, token in
                          [(5.5, "five"), (6.5, "six"), (7.5, "seven")]]
            quotes = {"five": (0.40, 0.41), "six": (0.67, 0.68), "seven": (0.85, 0.86)}
            for line in (5.5, 6.5, 7.5):
                config.set_under_threshold("Premier League", line, .90)
            response = Response([{"asset_id": token, "asks": [{"price": ask, "size": 10}], "bids": [{"price": bid, "size": 10}]}
                                 for token, (bid, ask) in quotes.items()])
            sender = AsyncMock(return_value=True)
            with patch.object(api, "post", return_value=response), closing(sqlite3.connect(":memory:")) as db:
                prepare_alert_history(db)
                asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW))
            self.assertGreater(sender.await_count, 0)
            self.assertTrue(all("Fair Value" not in call.args[0] for call in sender.await_args_list))

    @unittest.skip("Fair Value is commented out")
    def test_fair_value_uses_other_lines_from_the_same_poll(self):
        with TemporaryDirectory() as tmp:
            config = RuntimeConfig(Path(tmp) / "config.json")
            api = MarketAPI()
            api.events = [event(line, token, score="3-1") for line, token in
                          [(5.5, "five"), (6.5, "six"), (7.5, "seven")]]
            quotes = {"five": (0.40, 0.41), "six": (0.67, 0.68), "seven": (0.85, 0.86)}
            for line in (5.5, 6.5, 7.5):
                config.set_under_threshold("Premier League", line, .90)

            def post(url, *, json):
                return Response([
                    {"asset_id": token, "asks": [{"price": ask, "size": 10}],
                     "bids": [{"price": bid, "size": 10}]}
                    for token, (bid, ask) in quotes.items()
                ])

            with patch.object(api, "post", side_effect=post) as fetch_books:
                for six_quote, seven_quote, expected in [
                    ((.67, .68), (.85, .86), "Fair Value: 67.5¢ vs ask: 68¢ ❌"),
                    ((.62, .63), (.85, .86), "Fair Value: 67.5¢ vs ask: 63¢ 🟢⬆️"),
                    ((.67, .68), (.70, .71), "Fair Value: unavailable"),
                ]:
                    quotes["six"] = six_quote
                    quotes["seven"] = seven_quote
                    sender = AsyncMock(return_value=True)
                    with closing(sqlite3.connect(":memory:")) as db:
                        prepare_alert_history(db)
                        asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW))
                    messages = [call.args[0] for call in sender.await_args_list]
                    self.assertEqual(len(messages), 3)
                    under_six = next(message for message in messages if "Under 6.5" in message)
                    self.assertIn(expected, under_six)
                    if six_quote == (.67, .68) and seven_quote == (.85, .86):
                        for message in messages:
                            rows = message.splitlines()
                            ask_row = next(i for i, row in enumerate(rows) if "Lowest ask:" in row)
                            self.assertRegex(rows[ask_row + 1], r"Fair Value: [\d.]+¢ vs ask: [\d.]+¢ (?:🟢⬆️|❌)$")
                self.assertEqual(fetch_books.call_count, 3)

    def test_uefa_nations_league_markets_are_included(self):
        with TemporaryDirectory() as tmp:
            config = RuntimeConfig(Path(tmp) / "config.json")
            api = MarketAPI()
            league = "UEFA Nations League"
            api.events = [event(6.5, "nations-under", tags=[{"label": "Soccer"}, {"label": league}])]

            markets = asyncio.run(fetch_live_markets(api, config, NOW))

            self.assertEqual(markets["nations-under"].league, league)
            self.assertEqual(config.get_under_threshold(league, 6.5), 0.85)

    def test_alerts_on_first_qualifying_ask_once_across_restarts(self):
        with TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            config_path.write_text('{"active_leagues": ["Premier League"], "league_thresholds": {"Premier League": 0.1}}')
            config = RuntimeConfig(config_path)
            api = MarketAPI()
            sender = AsyncMock(return_value=True)
            history = Path(tmp) / "alerts.sqlite3"

            for _ in range(2):
                with closing(sqlite3.connect(history)) as db:
                    prepare_alert_history(db)
                    asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW))

            self.assertEqual(api.requested, ["five", "six", "seven", "empty", "eight-asks"])
            self.assertEqual(sender.await_count, 2)
            self.assertIn("Under 5.5", sender.await_args_list[0].args[0])
            self.assertNotIn("Match time:", sender.await_args_list[0].args[0])
            self.assertIn("Under 6.5", sender.await_args_list[1].args[0])

            config.set_under_threshold("Premier League", 7.5, 0.855)
            reloaded = RuntimeConfig(config_path)
            self.assertEqual(reloaded.get_under_threshold("Premier League", 7.5), 0.855)
            self.assertEqual(reloaded.get_under_threshold("La Liga", 7.5), 0.85)
            self.assertEqual(reloaded.get_under_threshold("Premier League", 5.5), 0.80)
            self.assertNotIn("league_thresholds", config_path.read_text())
            with closing(sqlite3.connect(history)) as db:
                asyncio.run(poll_once(api, reloaded, db, sender, ApiHealth(), NOW))
            self.assertEqual(sender.await_count, 3)
            self.assertIn("Under 7.5", sender.await_args.args[0])

            previous = bot_ui.config
            bot_ui.config = reloaded
            try:
                buttons = bot_ui.get_thresholds_menu_kb().inline_keyboard
                self.assertEqual(buttons[0][0].callback_data, "under_league:Premier League")
            finally:
                bot_ui.config = previous

    def test_telegram_edits_the_selected_line_in_cents(self):
        with TemporaryDirectory() as tmp:
            config = RuntimeConfig(Path(tmp) / "config.json")
            previous = bot_ui.config
            bot_ui.config = config
            try:
                state = AsyncMock()
                state.get_data.return_value = {"target_league": "La Liga", "target_under_line": 5.5}
                message = SimpleNamespace(text="NaN", answer=AsyncMock())
                asyncio.run(bot_ui.process_under_threshold(message, state))
                self.assertEqual(config.get_under_threshold("La Liga", 5.5), 0.80)
                state.clear.assert_not_awaited()

                message.text = "80.6"
                asyncio.run(bot_ui.process_under_threshold(message, state))
                self.assertEqual(config.get_under_threshold("La Liga", 5.5), 0.806)
                self.assertEqual(config.get_under_threshold("La Liga", 6.5), 0.85)
                self.assertEqual(config.get_under_threshold("Premier League", 5.5), 0.80)
                state.clear.assert_awaited_once()
            finally:
                bot_ui.config = previous

    def test_bulk_threshold_persists_all_leagues_and_preserves_other_lines(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            config = RuntimeConfig(path)
            config.set_under_threshold("La Liga", 5.5, 0.7)
            config.set_under_threshold("La Liga", 6.5, 0.6)
            self.assertTrue(config.set_under_threshold_all_leagues(5.5, 0.82))
            reloaded = RuntimeConfig(path)
            for league in SUPPORTED_LEAGUES:
                self.assertEqual(reloaded.get_under_threshold(league, 5.5), 0.82)
            self.assertEqual(reloaded.get_under_threshold("La Liga", 6.5), 0.6)
            with patch.object(config, "save", return_value=False):
                self.assertFalse(config.set_under_threshold_all_leagues(5.5, 0.9))
            self.assertEqual(config.get_under_threshold("La Liga", 5.5), 0.82)
            self.assertEqual(RuntimeConfig(path).get_under_threshold("La Liga", 5.5), 0.82)

    def test_telegram_bulk_threshold_flow(self):
        with TemporaryDirectory() as tmp:
            config = RuntimeConfig(Path(tmp) / "config.json")
            previous = bot_ui.config
            bot_ui.config = config
            try:
                self.assertTrue(any(row[0].callback_data == "under_all" for row in bot_ui.get_thresholds_menu_kb().inline_keyboard))
                callback = SimpleNamespace(data="under_all_edit:6.5", message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())
                state = AsyncMock()
                asyncio.run(bot_ui.cb_under_all_edit(callback, state))
                state.update_data.assert_awaited_once_with(target_league=None, target_under_line=6.5)
                state.get_data.return_value = {"target_league": None, "target_under_line": 6.5}
                message = SimpleNamespace(text="88.5", answer=AsyncMock())
                asyncio.run(bot_ui.process_under_threshold(message, state))
                self.assertTrue(all(config.get_under_threshold(league, 6.5) == 0.885 for league in SUPPORTED_LEAGUES))
                state.clear.assert_awaited_once()
            finally:
                bot_ui.config = previous

    def test_every_line_button_reaches_its_edit_handler(self):
        """Through the router's own filters (a direct handler call would skip them), Under 8.5 included."""
        def handler(callback):
            return next(h for h in bot_ui.router.callback_query.handlers if h.callback is callback)

        async def accepts(handler_object, data):
            passed, _ = await handler_object.check(SimpleNamespace(data=data))
            return passed

        all_leagues, one_league = handler(bot_ui.cb_under_all_edit), handler(bot_ui.cb_under_edit)
        all_buttons = [row[0].callback_data for row in bot_ui.get_under_all_lines_kb().inline_keyboard[:-1]]
        with TemporaryDirectory() as tmp, patch.object(bot_ui, "config", RuntimeConfig(Path(tmp) / "config.json")):
            league_buttons = [row[0].callback_data for row in bot_ui.get_under_lines_kb("Serie A").inline_keyboard[:-1]]
        self.assertEqual(len(all_buttons), len(bot_ui.UNDER_DEFAULT_THRESHOLDS))
        self.assertIn("under_all_edit:8.5", all_buttons)
        self.assertIn("under_edit:8.5:Serie A", league_buttons)
        for data in all_buttons:
            self.assertTrue(asyncio.run(accepts(all_leagues, data)), data)
        for data in league_buttons:
            self.assertTrue(asyncio.run(accepts(one_league, data)), data)
        self.assertFalse(asyncio.run(accepts(all_leagues, "under_all_edit:3.5")))  # unsupported line

    def test_telegram_bulk_threshold_flow_for_under_8_5(self):
        with TemporaryDirectory() as tmp:
            config = RuntimeConfig(Path(tmp) / "config.json")
            previous = bot_ui.config
            bot_ui.config = config
            try:
                state = AsyncMock()
                callback = SimpleNamespace(data="under_all_edit:8.5", message=SimpleNamespace(edit_text=AsyncMock()), answer=AsyncMock())
                asyncio.run(bot_ui.cb_under_all_edit(callback, state))
                state.update_data.assert_awaited_once_with(target_league=None, target_under_line=8.5)
                state.get_data.return_value = {"target_league": None, "target_under_line": 8.5}
                asyncio.run(bot_ui.process_under_threshold(SimpleNamespace(text="89", answer=AsyncMock()), state))
                self.assertEqual({config.get_under_threshold(league, 8.5) for league in SUPPORTED_LEAGUES}, {0.89})
                self.assertEqual(config.get_under_threshold("Serie A", 7.5), 0.85)  # other lines untouched
            finally:
                bot_ui.config = previous

    def test_only_confirmed_telegram_rejections_retry(self):
        with TemporaryDirectory() as tmp, closing(sqlite3.connect(":memory:")) as db:
            config = RuntimeConfig(Path(tmp) / "config.json")
            api = MarketAPI()
            sender = AsyncMock(side_effect=[False, None, True])
            prepare_alert_history(db)

            for _ in range(3):
                asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW))

            self.assertEqual(sender.await_count, 3)
            self.assertIn("Under 5.5", sender.await_args_list[0].args[0])
            self.assertIn("Under 6.5", sender.await_args_list[1].args[0])
            self.assertIn("Under 5.5", sender.await_args_list[2].args[0])

    def test_cancel_stops_an_under_threshold_edit(self):
        async def cancel():
            state = AsyncMock()
            state.get_state.return_value = bot_ui.BotStates.waiting_for_under_threshold.state
            async with Bot("12345:fake-token").context() as bot:
                message = Message(message_id=1, date=NOW, chat=Chat(id=1, type="private"), text="/cancel")
                with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
                    await bot_ui.router.propagate_event(
                        "message", message, bot=bot, state=state, raw_state=state.get_state.return_value
                    )
                state.clear.assert_awaited_once()
                self.assertIn("Cancelled", answer.await_args.args[0])

        asyncio.run(cancel())


if __name__ == "__main__":
    unittest.main()


class Under85Tests(unittest.TestCase):
    def test_under_8_5_alerts_at_92_cents_or_lower_in_every_league(self):
        class API(MarketAPI):
            prices = {"nine": "0.92", "nine-high": "0.921", "nine-liga": "0.90"}

            def __init__(self):
                super().__init__()
                self.events = [event(8.5, "nine"), event(8.5, "nine-high"),
                               event(8.5, "nine-liga", tags=[{"label": "La Liga"}])]

            def post(self, url, *, json):
                requested = [item["token_id"] for item in json]
                if not self.requested:  # the poll's own request; later ones read an alert's ladder
                    self.requested = requested
                return Response([{"asset_id": token, "asks": [{"price": self.prices[token], "size": "10"}], "bids": []}
                                 for token in requested])

        with TemporaryDirectory() as tmp, closing(sqlite3.connect(":memory:")) as db:
            config = RuntimeConfig(Path(tmp) / "config.json")
            self.assertEqual({config.get_under_threshold(league, 8.5) for league in SUPPORTED_LEAGUES}, {0.92})
            prepare_alert_history(db)
            api, sender = API(), AsyncMock(return_value=True)
            asyncio.run(poll_once(api, config, db, sender, ApiHealth(), NOW))
            self.assertEqual(sorted(api.requested), ["nine", "nine-high", "nine-liga"])  # 8.5 is tracked
            texts = [call.args[0] for call in sender.await_args_list]
            self.assertEqual(len(texts), 2)  # 92¢ and 90¢ alert; 92.1¢ doesn't
            self.assertTrue(all("Under 8.5" in text for text in texts))
            self.assertEqual(sorted(token for (token,) in db.execute("SELECT token_id FROM alert_log")), ["nine", "nine-liga"])
