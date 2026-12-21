"""The U5.5 wait: a passing U5.5 is bought only after 10 minutes, and a higher line that shows up meanwhile replaces it."""
import sqlite3
import unittest
from decimal import Decimal as D
from unittest import mock

import rules
from store import Store
from test_trader import NOW, TITLE, FakeBroker, Notes, make_book
from trader import Trader

WAIT = rules.WAIT_SECONDS


class Base(unittest.TestCase):
    def setUp(self):
        self.alerts = sqlite3.connect(':memory:')
        self.alerts.execute('CREATE TABLE alert_log (id INTEGER PRIMARY KEY, token_id TEXT, condition_id TEXT, sent_at REAL,'
                            ' title TEXT, league TEXT, line REAL, ask REAL, elapsed TEXT)')
        self.store = Store(':memory:')
        self.broker, self.notes = FakeBroker(), Notes()
        self.now = NOW
        self.trader = Trader(self.store, self.broker, self.notes, self.alerts, sleep=lambda s: None, clock=lambda: self.now)
        self.trader.start_cursor()

    def tearDown(self):
        self.alerts.close()
        self.store.close()

    def alert(self, line, ask, token=None, title=TITLE, elapsed=''):
        token = token or f'tok{line}'
        self.alerts.execute('INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, elapsed)'
                            ' VALUES (?,?,?,?,?,?,?,?)', (token, 'cond' + token, self.now, title, 'Premier League', line, ask, elapsed))
        self.broker.book.setdefault(token, make_book(round(ask - 0.01, 3), ask))
        self.trader.handle_alerts()
        self.trader.process_pending()

    def at(self, seconds):
        self.now = NOW + seconds
        self.trader.process_pending()

    def decisions(self):
        return [r['decision'] for r in self.store.db.execute('SELECT decision FROM alerts_log ORDER BY id')]

    def buys(self):
        return [c for c in self.broker.calls if c[0] == 'buy']


class WaitTests(Base):
    def test_a_u55_alert_is_not_bought_at_once(self):
        self.alert(5.5, 0.84)
        self.assertEqual(self.broker.calls, [])
        self.assertEqual(self.decisions(), ['WAIT_HIGHER_LINE'])
        self.assertTrue(self.store.has_pending(rules.match_id_from_title(TITLE)))
        self.assertEqual(self.store.match(rules.match_id_from_title(TITLE)), (None, 0))  # the match's one shot is still free

    def test_nothing_happens_before_the_wait_is_over(self):
        self.alert(5.5, 0.84)
        self.at(WAIT - 1)
        self.assertEqual(self.broker.calls, [])

    def test_after_the_wait_it_buys_at_the_live_ask_when_still_in_range(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.85, 0.86)  # moved up, still inside 82.5-86c
        self.at(WAIT)
        self.assertEqual(self.buys()[0][1:3], ('tok5.5', D(100)))
        self.assertEqual(self.buys()[0][3], D('0.86'))
        self.assertEqual(self.decisions(), ['WAIT_HIGHER_LINE', 'EXECUTED'])
        self.assertFalse(self.store.has_pending(rules.match_id_from_title(TITLE)))

    def test_the_live_ask_bounds_are_82_5_to_86_cents(self):
        for ask, expected in ((0.824, 'SKIP_PRICE_MOVED'), (0.825, 'EXECUTED'), (0.86, 'EXECUTED'), (0.87, 'SKIP_PRICE_MOVED')):
            with self.subTest(ask=ask):
                self.setUp()
                self.alert(5.5, 0.84)
                self.broker.book['tok5.5'] = make_book(round(ask - 0.01, 3), ask)
                self.at(WAIT)
                self.assertEqual(self.decisions()[-1], expected)
                if expected != 'EXECUTED':  # a skipped entry leaves the match free
                    self.assertEqual(self.store.match(rules.match_id_from_title(TITLE)), (None, 0))
                self.tearDown()

    def test_a_higher_line_during_the_wait_is_bought_at_once_and_replaces_the_u55(self):
        self.alert(5.5, 0.84)
        self.now = NOW + 120
        self.alert(6.5, 0.88)  # 2 minutes later: the old velocity rule would have blacklisted this
        self.assertEqual([c[1] for c in self.buys()], ['tok6.5'])
        self.at(WAIT)
        self.assertEqual([c[1] for c in self.buys()], ['tok6.5'])  # the U5.5 is not bought as well
        self.assertEqual(self.decisions(), ['WAIT_HIGHER_LINE', 'EXECUTED', 'SKIP_SUPERSEDED'])
        self.assertFalse(self.store.has_pending(rules.match_id_from_title(TITLE)))

    def test_a_higher_line_with_a_bad_book_leaves_the_u55_to_go_ahead(self):
        self.alert(5.5, 0.84)
        self.now = NOW + 120
        self.broker.book['tok6.5'] = make_book(0.90, 0.93)  # ask far above the U6.5 range: skipped, the match stays free
        self.alert(6.5, 0.88)
        self.at(WAIT)
        self.assertEqual([c[1] for c in self.buys()], ['tok5.5'])

    def test_u65_and_up_are_bought_at_once_without_a_wait(self):
        for line in (6.5, 7.5, 8.5):
            self.setUp()
            self.alert(line, 0.88, title=f'Team {line} vs. Other {line}')
            self.assertEqual(self.decisions(), ['EXECUTED'], line)
            self.tearDown()

    def test_the_wait_survives_a_restart(self):
        self.alert(5.5, 0.84)
        reopened = Trader(self.store, self.broker, self.notes, self.alerts, sleep=lambda s: None, clock=lambda: self.now)
        self.now = NOW + WAIT
        reopened.process_pending()
        self.assertEqual(len(self.buys()), 1)

    def test_pausing_during_the_wait_stops_the_buy(self):
        self.alert(5.5, 0.84)
        self.trader.settings.set_paused(True)
        self.at(WAIT)
        self.assertEqual(self.buys(), [])
        self.assertEqual(self.decisions()[-1], 'REJECT_PAUSED')

    def test_a_collapse_during_the_wait_blacklists_the_match_and_cancels_the_buy(self):
        self.alert(5.5, 0.84, token='same')
        self.now = NOW + 60
        self.alert(5.5, 0.76, token='same')  # rearmed at 76c: the market expects many goals
        self.at(WAIT)
        self.assertEqual(self.buys(), [])
        self.assertEqual(self.decisions()[-1], 'REJECT_BLACKLIST')

    def test_a_wait_found_long_overdue_after_downtime_is_dropped_not_bought(self):
        self.alert(5.5, 0.84)
        self.at(WAIT + 301)
        self.assertEqual(self.buys(), [])
        self.assertEqual(self.decisions()[-1], 'REJECT_STALE')

    def test_the_elapsed_minute_is_logged_with_every_decision(self):
        self.alert(5.5, 0.84, elapsed="12'")
        self.assertEqual(self.store.db.execute('SELECT elapsed FROM alerts_log').fetchone()[0], "12'")


class StopLossOffTests(Base):
    """With the stop loss off, a position whose bid falls into the old stop window is simply held."""

    def test_no_stop_loss_sale_but_the_hold_still_works(self):
        with mock.patch.object(rules, 'WAIT_SECONDS', 0):
            self.alert(6.5, 0.88)  # bought at once
        self.assertEqual(rules.STOP_LOSS_ENABLED, False)
        self.broker.book['tok6.5'] = make_book(0.40, 0.42)  # inside the old 35-55% window
        self.trader.cycle_positions()
        self.assertEqual([c[0] for c in self.broker.calls if c[0] in ('cancel', 'sell')], [])
        self.assertEqual(self.store.positions('OPEN')[0]['status'], 'OPEN')
        # An hour later with a high bid it still swaps the 95c order for the 98c hold sell.
        self.now += 3601
        self.broker.book['tok6.5'] = make_book(0.90, 0.91)
        self.trader.cycle_positions()
        self.assertEqual(self.store.db.execute('SELECT status FROM positions').fetchone()[0], 'HOLD_SETTLEMENT')


if __name__ == '__main__':
    unittest.main()
