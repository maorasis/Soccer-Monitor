import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from config_manager import DEFAULT_ACTIVE_LEAGUES, SUPPORTED_LEAGUES, RuntimeConfig
from live_under_monitor import fetch_live_markets
from tests.test_live_under_monitor import NOW, MarketAPI, event


class LeagueMatchingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.config = RuntimeConfig(Path(self.tmp.name) / "config.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_portuguese_dutch_and_israeli_leagues_are_supported_and_enabled_by_default(self):
        for league in ("Primeira Liga", "Eredivisie", "Israeli Premier League"):
            self.assertIn(league, SUPPORTED_LEAGUES)
            self.assertIn(league, DEFAULT_ACTIVE_LEAGUES)

    def test_belgian_and_swiss_leagues_are_supported_and_enabled_by_default(self):
        for league in ("Belgian Pro League", "Swiss Super League"):
            self.assertIn(league, SUPPORTED_LEAGUES)
            self.assertIn(league, DEFAULT_ACTIVE_LEAGUES)

    def test_tag_labels_match_exactly_and_case_insensitively(self):
        expected = {
            "Primeira Liga": "Primeira Liga", "Liga Portugal": "Primeira Liga", "POR": "Primeira Liga",
            "Eredivisie": "Eredivisie", "ere": "Eredivisie",
            "Israel Premier League": "Israeli Premier League", "Israeli Premier League": "Israeli Premier League",
            "isr": "",
            "Belgium Pro League": "Belgian Pro League", "Jupiler Pro League": "Belgian Pro League", "bel1": "Belgian Pro League",
            "Swiss Super League": "Swiss Super League", "Switzerland Super League": "Swiss Super League", "SUI": "Swiss Super League",
            "Belgium": "", "Switzerland": "", "Super League": "", "Pro League": "",
            # Real Gamma labels of the cups, taken from live events and /tags/slug.
            "DFB-Pokal": "DFB Pokal", "Copa Del Rey": "Copa del Rey", "Coppa Italia": "Coppa Italia",
            "FA Cup": "FA Cup", "Carabao Cup": "Carabao Cup", "EFL Cup": "Carabao Cup",
            "Europa Conference League": "Conference League", "UCL": "Champions League", "UEL": "Europa League",
            "EFL Championship": "", "League One": "", "dfb": "", "cdr": "", "efl": "",
            "Portugal": "", "Netherlands": "", "Israel": "", "Premier League": "Premier League", "Soccer": "",
        }
        for label, league in expected.items():
            with self.subTest(label=label):
                self.assertEqual(self.config.match_league_name(label), league)

    def test_live_markets_in_the_new_leagues_are_found(self):
        api = MarketAPI()
        api.events = [
            event(5.5, "porto", tags=[{"label": "Soccer"}, {"label": "Primeira Liga"}]),
            event(6.5, "psv", tags=[{"label": "Soccer"}, {"label": "Eredivisie"}]),
            event(7.5, "maccabi", tags=[{"label": "Soccer"}, {"label": "Israel Premier League"}]),
        ]
        markets = asyncio.run(fetch_live_markets(api, self.config, NOW))
        self.assertEqual(markets["porto"].league, "Primeira Liga")
        self.assertEqual(markets["psv"].league, "Eredivisie")
        self.assertEqual(markets["maccabi"].league, "Israeli Premier League")

        self.config.toggle_league("Eredivisie")
        self.assertNotIn("psv", asyncio.run(fetch_live_markets(api, self.config, NOW)))

    def test_live_markets_in_the_belgian_and_swiss_leagues_are_found(self):
        api = MarketAPI()
        api.events = [
            event(5.5, "brugge", tags=[{"label": "Soccer"}, {"label": "Belgium Pro League"}]),
            event(6.5, "basel", tags=[{"label": "Soccer"}, {"label": "Swiss Super League"}]),
        ]
        markets = asyncio.run(fetch_live_markets(api, self.config, NOW))
        self.assertEqual((markets["brugge"].league, markets["basel"].league), ("Belgian Pro League", "Swiss Super League"))

    def test_sub_events_without_a_live_flag_count_while_their_match_runs(self):
        # Gamma leaves "live" unset on Israel Premier League and DFB-Pokal "-more-markets" events.
        self.config.toggle_league("DFB Pokal")
        isr = [{"label": "Soccer"}, {"label": "Israel Premier League"}]
        dfb = [{"label": "Soccer"}, {"label": "DFB-Pokal"}]
        api = MarketAPI()
        api.events = [
            # No main event in the scan: counts for 2 hours after kickoff.
            event(5.5, "isr-running", slug="isr-a-b-2026-11-20-more-markets", tags=isr, live=None, ended=None,
                  startTime="2026-11-20T15:15:00Z"),
            event(5.5, "isr-old", slug="isr-c-d-2026-11-20-more-markets", tags=isr, live=None, ended=None,
                  startTime="2026-11-20T14:45:00Z"),
            # The main event says whether the match is still on.
            {"slug": "dfb-e-f-2026-11-20", "startTime": "2026-11-20T16:00:00Z", "live": True, "elapsed": "61",
             "tags": dfb, "markets": []},
            event(6.5, "dfb-running", slug="dfb-e-f-2026-11-20-more-markets", tags=dfb, live=None, ended=None),
            {"slug": "dfb-g-h-2026-11-20", "startTime": "2026-11-20T16:00:00Z", "live": False, "ended": True,
             "tags": dfb, "markets": []},
            event(6.5, "dfb-finished", slug="dfb-g-h-2026-11-20-more-markets", tags=dfb, live=None, ended=None),
        ]
        markets = asyncio.run(fetch_live_markets(api, self.config, NOW))
        self.assertEqual(sorted(markets), ["dfb-running", "isr-running"])
        self.assertEqual(markets["isr-running"].league, "Israeli Premier League")
        self.assertEqual(markets["dfb-running"].league, "DFB Pokal")
        self.assertEqual(markets["dfb-running"].elapsed, "61")


if __name__ == "__main__":
    unittest.main()
