import asyncio
import json
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot_ui
from aiogram.exceptions import TelegramBadRequest
from config_manager import RuntimeConfig
from live_under_monitor import ApiHealth, UnderMarket, fetch_ui_markets, poll_once, prepare_alert_history
from tests.test_live_under_monitor import MarketAPI, NOW


class FrozenClock(datetime):
    """datetime whose now() is the test's NOW."""
    @classmethod
    def now(cls, tz=None):
        return NOW


class BotFeatureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"
        self.config = RuntimeConfig(self.path)
        self.old = bot_ui.config, bot_ui.market_fetcher, bot_ui.test_sender
        bot_ui.config = self.config
        bot_ui.market_fetcher = None
        bot_ui.test_sender = None

    def tearDown(self):
        bot_ui.config, bot_ui.market_fetcher, bot_ui.test_sender = self.old
        self.tmp.cleanup()

    def callback(self, data):
        message = SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
        return SimpleNamespace(data=data, message=message, answer=AsyncMock())

    def test_settings_actions_are_reachable_from_the_settings_submenu(self):
        actions = ["menu_status", "menu_schedule", "edit_alert_cooldown", "menu_auto_sell", "toggle_daily_report",
                   "all_time_stats", "report_market", "test_notification"]
        main_menu = bot_ui.get_main_menu_kb()
        main_actions = [row[0].callback_data for row in main_menu.inline_keyboard]
        self.assertIn("menu_settings", main_actions)
        self.assertTrue(set(actions).isdisjoint(main_actions))
        self.assertEqual(main_actions[main_actions.index("menu_leagues") - 1], "menu_thresholds")

        callback = self.callback("menu_settings")
        state = AsyncMock()
        asyncio.run(bot_ui.cb_menu_settings(callback, state))
        settings = callback.message.edit_text.await_args.kwargs["reply_markup"]
        self.assertEqual(
            [row[0].callback_data for row in settings.inline_keyboard],
            actions + ["menu_main"],  # Status is first; Fair Value is no longer offered
        )
        self.assertEqual(settings.inline_keyboard[2][0].text, "❄️ Edit Cooldown")
        state.clear.assert_awaited_once()

    @unittest.skip("Fair Value is commented out")
    def test_fair_value_switch_is_persisted_and_applies_to_alerts(self):
        callback = self.callback("toggle_fair_value")
        asyncio.run(bot_ui.cb_toggle_fair_value(callback))
        settings = callback.message.edit_text.await_args.kwargs["reply_markup"]
        self.assertIn("📈 Fair Value · Off", [row[0].text for row in settings.inline_keyboard])
        reloaded = RuntimeConfig(self.path)
        self.assertFalse(reloaded.fair_value_enabled)
        sender = AsyncMock(return_value=True)
        with sqlite3.connect(":memory:") as db:
            prepare_alert_history(db)
            asyncio.run(poll_once(MarketAPI(), reloaded, db, sender, ApiHealth(), NOW))
        self.assertGreater(sender.await_count, 0)
        self.assertTrue(all("Fair Value" not in call.args[0] for call in sender.await_args_list))
        asyncio.run(bot_ui.cb_toggle_fair_value(callback))
        self.assertTrue(RuntimeConfig(self.path).fair_value_enabled)

    def test_threshold_view_identifies_custom_values_and_disabled_leagues(self):
        self.config.set_under_threshold("La Liga", 5.5, .75)
        self.config.active_leagues.remove("La Liga")
        callback = self.callback("view_thresholds:0")
        asyncio.run(bot_ui.cb_view_thresholds(callback))
        text = callback.message.edit_text.await_args.args[0]
        self.assertIn("La Liga (disabled)", text)
        self.assertIn("Under 5.5: 75¢ ✏️", text)
        self.assertIn("Under 6.5: 85¢", text)

    def test_live_view_fetches_current_markets_and_uses_current_limit(self):
        # fetch_ui_markets is what the Live Markets screen calls on every open or page change.
        with patch("live_under_monitor.datetime", FrozenClock):
            snapshot = asyncio.run(fetch_ui_markets(MarketAPI(), self.config, ApiHealth()))
        self.assertEqual(snapshot["at"], NOW)
        # Only the live, open, full-game lines of enabled leagues; a market without asks is kept with no price.
        self.assertEqual(sorted(((market.line, price) for market, price in snapshot["markets"]), key=str),
                         sorted([(5.5, .80), (6.5, .85), (7.5, .851), (5.5, None), (7.5, .86)], key=str))
        bot_ui.market_fetcher = AsyncMock(return_value=snapshot)
        self.config.set_under_threshold("Premier League", 5.5, .81)
        callback = self.callback("live_markets:0")
        asyncio.run(bot_ui.cb_live_markets(callback))
        text = callback.message.edit_text.await_args.args[0]
        self.assertIn("Ask: 80¢", text)
        self.assertNotIn("No ask", text)
        self.assertIn("Fetched:", text)
        bot_ui.market_fetcher.assert_awaited_once()

    def test_live_view_shows_match_minute_and_a_clean_title_without_the_limit(self):
        market = UnderMarket("Premier League", 5.5, "Arsenal vs. Chelsea - More Markets", "slug", "1-0", "c1", elapsed="67:12")
        bot_ui.market_fetcher = AsyncMock(return_value={"at": NOW, "markets": [(market, .80)]})
        callback = self.callback("live_markets:0")
        asyncio.run(bot_ui.cb_live_markets(callback))
        text = callback.message.edit_text.await_args.args[0]
        self.assertIn("Arsenal vs. Chelsea\n", text)
        self.assertNotIn("More Markets", text)
        self.assertIn("Ask: 80¢ · Score: 1-0 · ⏱ 67:12", text)
        self.assertNotIn("limit:", text)
        quiet = UnderMarket("Premier League", 5.5, "Roma vs. Lazio", "slug2", "", "c2")
        bot_ui.market_fetcher = AsyncMock(return_value={"at": NOW, "markets": [(quiet, .80)]})
        asyncio.run(bot_ui.cb_live_markets(callback))
        self.assertNotIn("⏱", callback.message.edit_text.await_args.args[0])

    def test_live_view_has_a_refresh_button_that_reloads_the_same_page(self):
        rows = [(UnderMarket("Premier League", 5.5, f"Team {n} vs. Other {n}", f"s{n}", "", f"c{n}"), .70) for n in range(8)]
        bot_ui.market_fetcher = AsyncMock(return_value={"at": NOW, "markets": rows})
        callback = self.callback("live_markets:1")
        asyncio.run(bot_ui.cb_live_markets(callback))
        kb = callback.message.edit_text.await_args.kwargs["reply_markup"]
        buttons = [button for row in kb.inline_keyboard for button in row]
        self.assertIn(("🔄 Refresh", "live_markets:1"), [(b.text, b.callback_data) for b in buttons])
        # A refresh that changes nothing makes Telegram refuse the edit; that is not an error.
        callback.message.edit_text.side_effect = TelegramBadRequest(method=None, message="message is not modified")
        asyncio.run(bot_ui.cb_live_markets(callback))
        callback.message.edit_text.side_effect = TelegramBadRequest(method=None, message="message to edit not found")
        with self.assertRaises(TelegramBadRequest):
            asyncio.run(bot_ui.cb_live_markets(callback))
        fetch_error = AsyncMock(side_effect=OSError("offline"))
        bot_ui.market_fetcher = fetch_error
        callback.message.edit_text.side_effect = None
        asyncio.run(bot_ui.cb_live_markets(callback))
        failed_kb = callback.message.edit_text.await_args.kwargs["reply_markup"]
        self.assertIn("🔄 Refresh", [b.text for row in failed_kb.inline_keyboard for b in row])

    def test_cooldown_quick_buttons_save_a_value_in_one_tap(self):
        callback = self.callback("edit_alert_cooldown")
        asyncio.run(bot_ui.cb_edit_alert_cooldown(callback, AsyncMock()))
        kb = callback.message.edit_text.await_args.kwargs["reply_markup"]
        self.assertEqual([(b.text, b.callback_data) for b in kb.inline_keyboard[0]],
                         [("5 min", "set_cooldown:5"), ("10 min", "set_cooldown:10"),
                          ("✅ 15 min", "set_cooldown:15"), ("20 min", "set_cooldown:20")])
        state = AsyncMock()
        callback = self.callback("set_cooldown:10")
        asyncio.run(bot_ui.cb_set_cooldown(callback, state))
        self.assertEqual(RuntimeConfig(self.path).alert_cooldown_minutes, 10)
        state.clear.assert_awaited_once()
        self.assertIn("10-minute", callback.message.edit_text.await_args.args[0])
        # A value outside 5-20 (a stale or forged button) is refused and changes nothing.
        callback = self.callback("set_cooldown:30")
        asyncio.run(bot_ui.cb_set_cooldown(callback, state))
        self.assertEqual(self.config.alert_cooldown_minutes, 10)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    def test_status_shows_hours_without_the_timezone_or_any_limits(self):
        callback = self.callback("menu_status")
        asyncio.run(bot_ui.cb_menu_status(callback))
        text = callback.message.edit_text.await_args.args[0]
        self.assertIn("Polling: every", text)
        for gone in ("limits", "Asia", "Jerusalem"):
            self.assertNotIn(gone, text)

    def test_live_view_only_shows_enabled_leagues_at_or_below_each_limit(self):
        self.config.active_leagues = ["Premier League"]
        self.config.set_under_threshold("Premier League", 5.5, .77)
        rows = [
            (UnderMarket("Premier League", 5.5, "Below limit", "below", ""), .76),
            (UnderMarket("Premier League", 5.5, "At limit", "equal", ""), .77),
            (UnderMarket("Premier League", 5.5, "Above limit", "above", ""), .78),
            (UnderMarket("Premier League", 6.5, "Other line above", "six", ""), .86),
            (UnderMarket("Premier League", 5.5, "Missing ask", "missing", ""), None),
            (UnderMarket("Premier League", 5.5, "Invalid ask", "invalid", ""), 0),
            (UnderMarket("La Liga", 5.5, "Disabled league", "disabled", ""), .50),
        ]
        bot_ui.market_fetcher = AsyncMock(return_value={"at": NOW, "markets": rows})
        callback = self.callback("live_markets:9")
        asyncio.run(bot_ui.cb_live_markets(callback))
        text = callback.message.edit_text.await_args.args[0]
        for title in ("Below limit", "At limit"):
            self.assertIn(title, text)
        for title in ("Above limit", "Other line above", "Missing ask", "Invalid ask", "Disabled league"):
            self.assertNotIn(title, text)
        self.config.set_under_threshold("Premier League", 5.5, .75)
        asyncio.run(bot_ui.cb_live_markets(callback))
        text = callback.message.edit_text.await_args.args[0]
        self.assertIn("No live markets at or below your limits in enabled leagues.", text)
        self.assertNotIn("Below limit", text)

    def test_live_view_fetches_on_each_use_and_reports_failures(self):
        market = UnderMarket("Premier League", 5.5, "Match", "match", "")
        bot_ui.market_fetcher = AsyncMock(side_effect=[
            {"at": NOW, "markets": [(market, .8)]},
            {"at": NOW, "markets": [(market, .7)]},
            OSError("offline"),
        ])
        callback = self.callback("live_markets:0")
        for expected in ("Ask: 80¢", "Ask: 70¢", "Could not fetch current markets"):
            asyncio.run(bot_ui.cb_live_markets(callback))
            self.assertIn(expected, callback.message.edit_text.await_args.args[0])
        self.assertEqual(bot_ui.market_fetcher.await_count, 3)

    def test_cooldown_setting_and_rearm_callback(self):
        state = AsyncMock()
        message = SimpleNamespace(text="1", answer=AsyncMock())
        for bad in ("1", "4", "21", "1440"):
            message.text = bad
            asyncio.run(bot_ui.process_alert_cooldown(message, state))
            self.assertEqual(self.config.alert_cooldown_minutes, 15)
        state.clear.assert_not_awaited()

        message.text = "20"
        asyncio.run(bot_ui.process_alert_cooldown(message, state))
        self.assertEqual(RuntimeConfig(self.path).alert_cooldown_minutes, 20)
        state.clear.assert_awaited_once()

        button_id = "a" * 32
        callback = self.callback(f"rearm_alert:{button_id}")
        with patch.object(bot_ui, "rearm_alert", return_value=15) as rearm:
            asyncio.run(bot_ui.cb_rearm_alert(callback))
        self.assertEqual(rearm.call_args.args[0], button_id)
        self.assertIn("15 minutes", callback.answer.await_args.args[0])

    def test_rearm_turns_the_button_green_with_the_time_it_can_alert_again(self):
        self.config.monitor_timezone = "UTC"
        now = datetime(2026, 5, 1, 18, 0, tzinfo=timezone.utc)
        callback = self.callback(f"rearm_alert:{'a' * 32}")
        with patch.object(bot_ui, "rearm_alert", return_value=15), patch.object(bot_ui, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            asyncio.run(bot_ui.cb_rearm_alert(callback))
        markup = callback.message.edit_reply_markup.await_args.kwargs["reply_markup"]
        button = markup.inline_keyboard[0][0]
        self.assertEqual(button.style, "success")
        self.assertEqual(button.text, "✅ Rearmed · alerts again from 18:15")
        self.assertEqual(button.callback_data, f"rearm_done:{int(now.timestamp()) + 900}")
        self.assertIn("18:15", callback.answer.await_args.args[0])

        # Tapping the green button only repeats the time; it rearms nothing.
        done = self.callback(button.callback_data)
        with patch.object(bot_ui, "rearm_alert") as rearm:
            asyncio.run(bot_ui.cb_rearm_done(done))
        rearm.assert_not_called()
        self.assertIn("Already rearmed", done.answer.await_args.args[0])
        self.assertIn("18:15", done.answer.await_args.args[0])

    def test_rearm_still_confirms_when_the_button_cannot_be_edited(self):
        callback = self.callback(f"rearm_alert:{'b' * 32}")
        callback.message.edit_reply_markup.side_effect = TelegramBadRequest(method=None, message="message is not modified")
        with patch.object(bot_ui, "rearm_alert", return_value=15):
            asyncio.run(bot_ui.cb_rearm_alert(callback))
        self.assertIn("15 minutes", callback.answer.await_args.args[0])

    def test_failed_rearm_leaves_the_button_unchanged(self):
        callback = self.callback(f"rearm_alert:{'c' * 32}")
        with patch.object(bot_ui, "rearm_alert", return_value=None):
            asyncio.run(bot_ui.cb_rearm_alert(callback))
        callback.message.edit_reply_markup.assert_not_awaited()
        self.assertIn("already rearmed or has been replaced", callback.answer.await_args.args[0])

    def test_test_notification_reports_delivery_outcomes(self):
        for result, expected in [(True, "sent"), (False, "failed"), (None, "uncertain")]:
            bot_ui.test_sender = AsyncMock(return_value=result)
            callback = self.callback("test_notification")
            asyncio.run(bot_ui.cb_test_notification(callback))
            self.assertIn(expected, callback.answer.await_args.args[0])
            self.assertIn("Test notification", bot_ui.test_sender.await_args.args[0])

    def test_schedule_persistence_overnight_in_israel_time(self):
        # Israel is UTC+2 in January: 22:30-02:15 local is 20:30-00:15 UTC.
        self.assertTrue(self.config.set_monitor_schedule("22:30", "02:15"))
        config = RuntimeConfig(self.path)
        self.assertEqual(config.monitor_timezone, "Asia/Jerusalem")
        self.assertTrue(config.monitoring_active(datetime(2026, 1, 1, 21, tzinfo=timezone.utc)))
        self.assertTrue(config.monitoring_active(datetime(2026, 1, 2, 0, 14, tzinfo=timezone.utc)))
        self.assertFalse(config.monitoring_active(datetime(2026, 1, 2, 0, 15, tzinfo=timezone.utc)))
        self.assertEqual(config.next_monitor_start(datetime(2026, 1, 2, 0, 15, tzinfo=timezone.utc)).hour, 22)
        with patch.object(config, "save", return_value=False):
            self.assertFalse(config.set_monitor_schedule("10:00", "11:00"))
        self.assertEqual(config.monitor_start, "22:30")
        with self.assertRaises(ValueError):
            config.set_monitor_schedule("12:00", "12:00")

    def test_saved_timezone_is_ignored_and_not_written(self):
        with open(self.path, "w") as f:
            json.dump({"monitor_schedule": {"start": "10:00", "end": "11:00", "timezone": "UTC"}}, f)
        config = RuntimeConfig(self.path)
        self.assertEqual((config.monitor_start, config.monitor_end, config.monitor_timezone), ("10:00", "11:00", "Asia/Jerusalem"))
        config.save()
        with open(self.path) as f:
            self.assertNotIn("timezone", json.load(f)["monitor_schedule"])

    def test_schedule_telegram_validation_and_success(self):
        message = SimpleNamespace(text="25:00-10:00", answer=AsyncMock())
        state = AsyncMock()
        for bad in ("25:00-10:00", "09:30 18:15 UTC", "09:30", "09:30-09:30", "09:30-18:15-20:00"):
            message.text = bad
            asyncio.run(bot_ui.process_schedule(message, state))
        state.clear.assert_not_awaited()
        self.assertEqual(RuntimeConfig(self.path).monitor_end, "23:00")
        message.text = "13:00-23:30"
        asyncio.run(bot_ui.process_schedule(message, state))
        state.clear.assert_awaited_once()
        saved = RuntimeConfig(self.path)
        self.assertEqual((saved.monitor_start, saved.monitor_end), ("13:00", "23:30"))
        # Spaces and an en dash around the separator are accepted too.
        message.text = "09:30 – 18:15"
        asyncio.run(bot_ui.process_schedule(message, state))
        self.assertEqual(RuntimeConfig(self.path).monitor_end, "18:15")
        # A missing leading zero is filled in, so "9:00" is stored as "09:00".
        message.text = "9:00-8:05"
        asyncio.run(bot_ui.process_schedule(message, state))
        saved = RuntimeConfig(self.path)
        self.assertEqual((saved.monitor_start, saved.monitor_end), ("09:00", "08:05"))
        message.text = "9:0-10:00"
        asyncio.run(bot_ui.process_schedule(message, state))
        self.assertEqual(RuntimeConfig(self.path).monitor_end, "08:05")


if __name__ == "__main__":
    unittest.main()


class AllTimeStatsTests(unittest.TestCase):
    def test_counts_wins_per_line_once_per_market(self):
        from daily_report import all_time_stats_text, prepare_report_tables
        db = sqlite3.connect(":memory:")
        prepare_report_tables(db)
        rows = [("a", 2.5, "won", None), ("a", 2.5, None, None),  # rearmed: one market
                ("b", 2.5, "lost", None), ("c", 3.5, "lost", .93), ("d", 3.5, None, None)]
        for i, (token, line, outcome, peak) in enumerate(rows):
            db.execute("INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, outcome, peak_bid)"
                       " VALUES (?, 'c', ?, 't', 'L', ?, .8, ?, ?)", (token, i, line, outcome, peak))
        text = all_time_stats_text(db)
        self.assertIn("Wins: 67% (2/3)", text)
        self.assertIn("U2.5: 50% (1/2)", text)
        self.assertIn("U3.5: 100% (1/1)", text)
        self.assertIn("1 pending alert not counted", text)
        self.assertIn("• 🥇 U3.5: 100% (1/1)", text)  # the better line gets gold, the other silver
        self.assertIn("• 🥈 U2.5: 50% (1/2)", text)
        empty = sqlite3.connect(":memory:")
        prepare_report_tables(empty)
        self.assertIn("No decided alerts", all_time_stats_text(empty))


class LineMedalTests(unittest.TestCase):
    def group(self, wins, total):
        return [{"outcome": "won", "peak_bid": None}] * wins + [{"outcome": "lost", "peak_bid": None}] * (total - wins)

    def test_the_three_best_lines_get_gold_silver_and_bronze_and_the_rest_none(self):
        from daily_report import _line_medals
        by_line = {5.5: self.group(3, 4), 6.5: self.group(1, 4), 7.5: self.group(4, 4), 8.5: self.group(0, 4)}
        self.assertEqual(_line_medals(by_line), {7.5: "🥇 ", 5.5: "🥈 ", 6.5: "🥉 "})

    def test_equal_rates_share_a_medal_and_one_line_alone_gets_none(self):
        from daily_report import _line_medals
        self.assertEqual(_line_medals({5.5: self.group(1, 2), 6.5: self.group(2, 4), 7.5: self.group(0, 2)}),
                         {5.5: "🥇 ", 6.5: "🥇 ", 7.5: "🥈 "})
        self.assertEqual(_line_medals({5.5: self.group(1, 2)}), {})
