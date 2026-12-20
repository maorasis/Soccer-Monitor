import importlib.util
import unittest
from decimal import Decimal as D
from pathlib import Path

import leagues
from settings import Settings, parse_stake
from store import Store


class StakeParsingTests(unittest.TestCase):
    def test_accepts_plain_and_dollar_amounts(self):
        self.assertEqual(parse_stake('250'), D('250'))
        self.assertEqual(parse_stake(' $99.50 '), D('99.50'))
        self.assertEqual(parse_stake('1,000'), D('1000'))

    def test_rejects_bad_amounts(self):
        for text in ('abc', '', '4.99', '10001', '-5', '10.123', 'nan', 'inf'):
            with self.subTest(text=text):
                self.assertIsNone(parse_stake(text))


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.settings = Settings(self.store)

    def test_a_damaged_saved_league_list_falls_back_to_the_defaults(self):
        self.store.put('leagues', '{not json')
        self.assertEqual(self.settings.leagues, [n for n in leagues.SUPPORTED_LEAGUES if n in leagues.DEFAULT_ACTIVE_LEAGUES])

    def test_defaults(self):
        self.assertEqual(self.settings.stake, D(100))
        self.assertFalse(self.settings.paused)
        self.assertEqual(self.settings.leagues, leagues.DEFAULT_ACTIVE_LEAGUES)

    def test_changes_survive_a_restart(self):
        self.settings.set_stake(D('250'))
        self.settings.set_paused(True)
        self.settings.toggle_league('La Liga')
        again = Settings(self.store)
        self.assertEqual(again.stake, D('250'))
        self.assertTrue(again.paused)
        self.assertNotIn('La Liga', again.leagues)

    def test_toggle_turns_a_league_on_and_off_and_ignores_unknown_names(self):
        self.assertTrue(self.settings.toggle_league('Champions League'))
        self.assertIn('Champions League', self.settings.leagues)
        self.assertFalse(self.settings.toggle_league('Champions League'))
        self.assertIsNone(self.settings.toggle_league('Nonexistent League'))


class LeagueListMatchesSoccerBotTests(unittest.TestCase):
    def test_list_is_a_copy_of_the_soccer_bots(self):
        path = Path(__file__).resolve().parents[2] / 'football_monitor' / 'config_manager.py'
        if not path.exists():
            self.skipTest('football_monitor is not next to this folder')
        spec = importlib.util.spec_from_file_location('soccer_config', path)
        soccer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(soccer)
        self.assertEqual(leagues.SUPPORTED_LEAGUES, {n: d['flag'] for n, d in soccer.SUPPORTED_LEAGUES.items()})
        self.assertEqual(leagues.DEFAULT_ACTIVE_LEAGUES, soccer.DEFAULT_ACTIVE_LEAGUES)


if __name__ == '__main__':
    unittest.main()
