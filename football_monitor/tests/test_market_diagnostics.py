import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

import bot_ui
from config_manager import RuntimeConfig
from live_under_monitor import fetch_live_markets, prepare_alert_history
from market_diagnostics import MarketDiagnostics, parse_polymarket_link
from tests.test_live_under_monitor import MarketAPI, NOW, Response, event


LEAGUE = "DFB Pokal"
SLUG = "dfb-stu-dyn-2026-12-01"
EVENT_LINK = f"https://polymarket.com/sports/dfb/{SLUG}"
MARKET_SLUG = f"{SLUG}-total-5pt5"
NEW_TAG = "German DFB Cup"


class ReportAPI(MarketAPI):
    def __init__(self):
        super().__init__()
        self.main = {
            "slug": SLUG, "title": "Stuttgart vs. Dynamo Dresden",
            "startTime": "2026-11-20T16:00:00Z", "live": True,
            "tags": [{"label": "DFB-Pokal"}], "markets": [],
        }
        self.sub = event(
            5.5, "five", slug=f"{SLUG}-more-markets", live=None,
            title="Stuttgart vs. Dynamo Dresden - More Markets",
            tags=[{"label": "Soccer", "slug": "soccer"}, {"label": NEW_TAG, "slug": "dfb-pokal"}],
        )
        self.sub["markets"][0]["slug"] = MARKET_SLUG
        self.events = [self.main, self.sub]
        self.soccer_slugs = {SLUG, self.sub["slug"]}

    def get(self, url, *, params=None):
        if "/markets/slug/" in url:
            result = dict(self.sub["markets"][0], events=[{"slug": self.sub["slug"]}])
        elif "/events/slug/" in url:
            result = next((event for event in self.events if url.endswith("/" + event["slug"])), {})
        else:
            assert url.endswith("/events/keyset")
            assert params["tag_slug"] == "soccer"
            slugs = params.get("slug", self.soccer_slugs)
            result = {"events": [event for event in self.events
                                 if event["slug"] in self.soccer_slugs and event["slug"] in slugs]}
        response = Response(result)
        response.status = 200 if result else 404
        return response


class MarketDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.database_path = Path(tmp.name) / "history.sqlite3"
        self.config = RuntimeConfig(Path(tmp.name) / "settings.json")
        self.config.toggle_league(LEAGUE)
        self.db = sqlite3.connect(self.database_path)
        self.addCleanup(self.db.close)
        prepare_alert_history(self.db)
        self.config.use_league_tags(self.db)
        self.api = ReportAPI()
        self.diagnostics = MarketDiagnostics(self.api, self.config, self.db)

    async def test_game_report_checks_sub_event_tag_and_next_scan_reads_approved_mapping(self):
        match = await self.diagnostics.resolve(EVENT_LINK)
        self.assertEqual(match.title, "Stuttgart vs. Dynamo Dresden")
        diagnosis = await self.diagnostics.diagnose(match, LEAGUE, NOW)
        self.assertIn("Under 5.5 · More Markets", diagnosis.text)
        self.assertIn("No recognized competition tag", diagnosis.text)
        self.assertIn("80¢ is at or below", diagnosis.text)
        self.assertEqual(diagnosis.tags_to_add, (NEW_TAG,))
        self.assertNotIn("five", await fetch_live_markets(self.api, self.config, NOW))

        self.assertTrue(self.config.add_league_tag(LEAGUE, NEW_TAG))
        self.assertEqual((await fetch_live_markets(self.api, self.config, NOW))["five"].league, LEAGUE)
        after_restart = RuntimeConfig(self.config.filepath)
        with closing(sqlite3.connect(self.database_path)) as reopened:
            after_restart.use_league_tags(reopened)
            self.assertEqual(after_restart.match_league_name(NEW_TAG.upper()), LEAGUE)
            self.assertEqual(after_restart.match_league_name("dfb-pokal"), LEAGUE)
            self.assertFalse(after_restart.add_league_tag(LEAGUE, NEW_TAG.upper()))
            with self.assertRaisesRegex(ValueError, "another league"):
                after_restart.add_league_tag("Bundesliga", NEW_TAG.upper())

    async def test_market_report_identifies_soccer_filter_exclusion_and_never_offers_tag(self):
        match = await self.diagnostics.resolve(f"https://polymarket.com/market/{MARKET_SLUG}")
        self.assertEqual(match.market_slug, MARKET_SLUG)
        self.api.soccer_slugs.remove(self.api.sub["slug"])
        diagnosis = await self.diagnostics.diagnose(match, LEAGUE, NOW)
        self.assertIn("missing from Gamma's soccer filter", diagnosis.text)
        self.assertEqual(diagnosis.tags_to_add, ())

    async def test_report_explains_previous_alert_and_current_price_without_proposing_a_tag(self):
        self.api.sub["tags"] = [{"label": "DFB-Pokal"}]
        self.config.set_under_threshold(LEAGUE, 5.5, .75)
        with self.db:
            self.db.execute("INSERT INTO alerted VALUES ('five')")
            self.db.execute("""
                INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask)
                VALUES ('five', 'condition', ?, 'Match', ?, 5.5, .70)
            """, (NOW.timestamp(), LEAGUE))
        match = await self.diagnostics.resolve(f"https://polymarket.com/event/{SLUG}/{MARKET_SLUG}?tid=123")
        diagnosis = await self.diagnostics.diagnose(match, LEAGUE, NOW)
        self.assertIn("Previous alert recorded", diagnosis.text)
        self.assertIn("blocked until this line is rearmed", diagnosis.text)
        self.assertIn("above the 75¢ limit", diagnosis.text)
        self.assertEqual(diagnosis.tags_to_add, ())

    async def test_competition_conflict_is_reported_without_suggesting_an_alias(self):
        self.api.sub["tags"].insert(0, {"label": "Bundesliga"})
        match = await self.diagnostics.resolve(EVENT_LINK)
        diagnosis = await self.diagnostics.diagnose(match, LEAGUE, NOW)
        self.assertIn("assigns this event to Bundesliga", diagnosis.text)
        self.assertEqual(diagnosis.tags_to_add, ())

    async def test_telegram_requires_separate_approval_and_rejects_stale_buttons(self):
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=2, user_id=3))
        callback = SimpleNamespace(
            data=f"report_league:{LEAGUE}", answer=AsyncMock(),
            message=SimpleNamespace(edit_text=AsyncMock()),
        )
        message = SimpleNamespace(text=EVENT_LINK, answer=AsyncMock())
        with patch.object(bot_ui, "config", self.config), patch.object(bot_ui, "market_diagnostics", self.diagnostics):
            await bot_ui.cb_report_league(callback, state)
            await bot_ui.process_market_link(message, state)
            preview = message.answer.await_args.kwargs["reply_markup"]
            check_button = preview.inline_keyboard[0][0].callback_data
            self.assertEqual(self.config.match_league_name(NEW_TAG), "")

            callback.data = check_button
            await bot_ui.cb_check_reported_match(callback, state)
            proposal = callback.message.edit_text.await_args.kwargs["reply_markup"]
            add_button = proposal.inline_keyboard[0][0].callback_data
            self.assertEqual(self.config.match_league_name(NEW_TAG), "")

            callback.data = add_button.replace(add_button.split(":")[1], "0" * 32)
            await bot_ui.cb_add_reported_tag(callback, state)
            self.assertEqual(self.config.match_league_name(NEW_TAG), "")

            callback.data = add_button
            await bot_ui.cb_add_reported_tag(callback, state)
            self.assertEqual(self.config.match_league_name(NEW_TAG), LEAGUE)
            await bot_ui.cb_add_reported_tag(callback, state)
            self.assertIn("expired", callback.answer.await_args.args[0])

    def test_only_polymarket_game_and_market_links_are_supported(self):
        for link in (
            "https://polymarket.com.evil.example/event/match",
            "https://polymarket.com@evil.example/event/match",
            "https://polymarket.com/event/%2e%2e",
            "https://polymarket.com/",
        ):
            with self.subTest(link=link), self.assertRaises(ValueError):
                parse_polymarket_link(link)
