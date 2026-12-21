"""The entry that buys the rest of the bet as the book settles, and the stop-loss messages."""
import sqlite3
import time
import unittest
from unittest import mock
from decimal import Decimal as D

import rules
import trader as trader_module
from broker import Fill, OrderRejected, OutcomeUnknown
from store import Store
from test_trader import NOW, TITLE, FakeBroker, Notes, make_book
from trader import Trader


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
        # These tests are about what happens after an entry: no wait for a higher line, and the stop loss is on.
        for name, value in (('WAIT_SECONDS', 0), ('STOP_LOSS_ENABLED', True)):
            patcher = mock.patch.object(rules, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.default_buy = FakeBroker.buy_fak.__get__(self.broker)

    def tearDown(self):
        self.alerts.close()
        self.store.close()

    def alert(self, line=5.5, ask=0.84, title=TITLE):
        token = f'tok{line}'
        self.alerts.execute('INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, elapsed)'
                            ' VALUES (?,?,?,?,?,?,?,?)', (token, 'cond' + token, NOW, title, 'Premier League', line, ask, ''))
        self.broker.book.setdefault(token, make_book(round(ask - 0.01, 3), ask))
        self.trader.handle_alerts()
        self.trader.process_pending()

    def first_buy_is(self, usdc):
        """The first buy fills only `usdc`; later buys behave like the normal fake."""
        state = {'n': 0}

        def buy(token, amount, max_price, tick):
            state['n'] += 1
            if state['n'] > 1:
                return self.default_buy(token, amount, max_price, tick)
            self.broker.calls.append(('buy', token, amount, max_price))
            price = D(str(max_price))
            shares = (D(usdc) / price).quantize(D('0.01'))
            return Fill('b1', shares, shares * price)
        self.broker.buy_fak = buy

    def position(self):
        row = self.store.db.execute('SELECT position_id FROM positions').fetchone()
        return self.store.position(row[0])

    def start_accumulating(self, usdc=30):
        self.first_buy_is(usdc)
        self.alert()
        self.store.update_position(self.position()['position_id'], created=self.now)  # created uses the real clock
        return self.position()

    def buys(self):
        return [c for c in self.broker.calls if c[0] == 'buy']

    def tps(self):
        return [c for c in self.broker.calls if c[0] == 'tp']


class AccumulateTests(Base):
    def test_a_partial_first_fill_keeps_the_position_accumulating_without_sell_order_or_message(self):
        position = self.start_accumulating(30)
        self.assertEqual(position['status'], 'ACCUMULATING')
        self.assertEqual(D(position['target_usdc']), D(100))
        self.assertEqual(D(position['cap_price']), D('0.86'))  # a waited U5.5 may be bought up to 86c
        self.assertEqual(self.tps(), [])
        self.assertEqual(self.notes.sent, [])
        self.assertEqual(self.store.open_count(), 1)  # it still uses its portfolio slot and the match's one shot

    def test_the_rest_is_bought_once_the_book_allows_and_then_the_position_is_complete(self):
        self.start_accumulating(30)
        self.trader.cycle_positions()
        buys = self.buys()
        self.assertEqual(len(buys), 2)
        self.assertAlmostEqual(float(buys[1][2]), 70, delta=0.1)  # the remainder, not the whole bet again
        position = self.position()
        self.assertEqual(position['status'], 'OPEN')
        self.assertEqual(D(position['shares']), D('35.71') + D('83.34'))
        self.assertEqual(len(self.tps()), 1)
        self.assertEqual(self.tps()[0][2], D(position['shares']))  # the sell order covers every share
        self.assertEqual(len([n for n in self.notes.sent if 'Bought' in n]), 1)
        self.assertIn('119.05 shares', self.notes.sent[-1])

    def test_nothing_is_bought_while_the_book_is_unsettled_and_it_buys_when_it_settles(self):
        self.start_accumulating(30)
        self.broker.book['tok5.5'] = make_book(0.70, 0.84)  # a goal just happened: spread 14c
        self.trader.cycle_positions()
        self.assertEqual(len(self.buys()), 1)
        self.assertEqual(self.position()['status'], 'ACCUMULATING')
        self.broker.book['tok5.5'] = make_book(0.83, 0.84)
        self.trader.cycle_positions()
        self.assertEqual(len(self.buys()), 2)

    def test_nothing_is_bought_above_the_entry_cap(self):
        self.start_accumulating(30)
        self.broker.book['tok5.5'] = make_book(0.85, 0.87)  # cap is alert + 1c = 85c
        self.trader.cycle_positions()
        self.assertEqual(len(self.buys()), 1)
        self.assertEqual(self.position()['status'], 'ACCUMULATING')

    def test_it_completes_with_what_it_has_when_the_time_is_up(self):
        self.start_accumulating(30)
        self.broker.book['tok5.5'] = make_book(0.70, 0.84)  # never settles
        self.now += trader_module.ACCUMULATE_SECONDS - 1
        self.trader.cycle_positions()
        self.assertEqual(self.position()['status'], 'ACCUMULATING')
        self.now += 2
        self.trader.cycle_positions()
        position = self.position()
        self.assertEqual(position['status'], 'OPEN')
        self.assertEqual(D(position['shares']), D('35.71'))
        self.assertEqual(len(self.tps()), 1)
        self.assertEqual(len(self.buys()), 1)

    def test_a_remainder_below_the_minimum_order_is_not_bought(self):
        self.first_buy_is('99.50')
        self.alert()
        position = self.position()
        self.assertEqual(position['status'], 'OPEN')  # nothing to accumulate: bought as usual
        self.assertEqual(len(self.buys()), 1)
        self.assertEqual(len(self.tps()), 1)

    def test_a_full_first_fill_is_unchanged(self):
        self.alert()
        self.assertEqual(self.position()['status'], 'OPEN')
        self.assertEqual(len(self.buys()), 1)

    def test_shares_that_arrived_in_the_wallet_beyond_the_record_are_adopted_first(self):
        self.start_accumulating(30)
        self.broker.held = D('119.05')  # a delayed match landed
        self.trader.cycle_positions()
        position = self.position()
        self.assertEqual(position['status'], 'OPEN')
        self.assertEqual(D(position['shares']), D('119.05'))
        self.assertEqual(len(self.buys()), 1)  # no second buy: the bet is already in the wallet

    def test_a_top_up_the_exchange_accepted_without_a_fill_is_not_repeated_for_six_seconds(self):
        self.start_accumulating(30)
        self.broker.buy_fak = lambda *args: Fill('b2', D(0), D(0))
        calls = []
        self.broker.buy_fak = lambda *args: (calls.append(1), Fill('b2', D(0), D(0)))[1]
        self.trader.cycle_positions()
        self.now += 3
        self.trader.cycle_positions()
        self.assertEqual(len(calls), 1)
        self.now += 4
        self.trader.cycle_positions()
        self.assertEqual(len(calls), 2)

    def test_it_completes_after_three_refusals(self):
        self.start_accumulating(30)

        def refuse(*args):
            raise OrderRejected('no', 'invalid_order')
        self.broker.buy_fak = refuse
        for _ in range(3):
            self.trader.cycle_positions()
            self.now += 3
        self.assertEqual(self.position()['status'], 'OPEN')
        self.assertEqual(len(self.tps()), 1)

    def test_an_unknown_outcome_waits_and_the_wallet_settles_it(self):
        self.start_accumulating(30)

        def unknown(*args):
            raise OutcomeUnknown('lost')
        self.broker.buy_fak = unknown
        self.trader.cycle_positions()
        self.assertEqual(self.position()['status'], 'ACCUMULATING')
        self.broker.held = D('119.05')
        self.now += 7
        self.trader.cycle_positions()
        self.assertEqual(self.position()['status'], 'OPEN')

    def test_it_resumes_after_a_restart_from_the_database(self):
        self.start_accumulating(30)
        restarted = Trader(self.store, self.broker, self.notes, self.alerts, sleep=lambda s: None, clock=lambda: self.now)
        restarted.cycle_positions()
        self.assertEqual(self.position()['status'], 'OPEN')

    def test_a_late_fill_waits_until_the_wallet_balance_stops_growing(self):
        self.broker.buy_fak = lambda *args: Fill('b1', D(0), D(0))
        balances = iter([D(7), D(30), D('71.17'), D('71.17')])
        last = {'v': D('71.17')}

        def held(token):
            last['v'] = next(balances, last['v'])
            return last['v']
        self.broker.shares_held = held
        self.alert()
        position = self.position()
        self.assertEqual(D(position['shares']), D('71.17'))  # not the 7 of the first read
        self.assertEqual(position['status'], 'ACCUMULATING')  # ~$60 of $100: the rest is still to buy

    def test_the_menu_and_the_daily_report_count_an_accumulating_position(self):
        self.start_accumulating(30)
        import report
        import store
        self.assertIn('ACCUMULATING', report.PENDING)
        self.assertIn('ACCUMULATING', store.ACTIVE)


class BookCheckTests(unittest.TestCase):
    def test_check_book_at_needs_a_settled_book_and_a_price_within_the_cap(self):
        self.assertEqual(rules.check_book_at(make_book(0.83, 0.84), D('0.85')).decision, 'OK')
        self.assertEqual(rules.check_book_at(make_book(0.70, 0.84), D('0.85')).decision, 'SUSPENDED')
        self.assertEqual(rules.check_book_at(make_book(0.85, 0.87), D('0.85')).decision, 'SKIP_PRICE_MOVED')


class StopLossMessageTests(Base):
    def setUp(self):
        super().setUp()
        self.alert(title='US Lecce vs. FC Internazionale Milano - More Markets')
        self.broker.book['tok5.5'] = make_book(0.40, 0.42)  # the stop loss is due
        self.unfilled = lambda token, shares, min_price, tick: Fill('', D(0), D(0))

    def test_a_filled_stop_loss_message_is_short_and_has_no_more_markets(self):
        self.trader.cycle_positions()
        text = self.notes.sent[-1]
        self.assertIn('Stop loss', text)
        self.assertNotIn('More Markets', text)
        self.assertNotIn('cap the loss', text)
        self.assertEqual(len(text.splitlines()), 5)

    def test_a_stop_loss_the_exchange_confirmed_late_is_booked_with_an_estimate_note(self):
        self.broker.sell_fak = self.unfilled
        self.broker.held = D(0)  # the wallet shows the sale happened
        self.trader.cycle_positions()
        self.assertEqual(self.position()['status'], 'SL_FILLED')
        text = self.notes.sent[-1]
        self.assertIn('Stop loss', text)
        self.assertIn('estimate', text)
        self.assertNotIn('Take-profit not placed', ''.join(self.notes.sent))

    def test_a_stop_loss_with_no_buyer_stays_silent_at_first_and_keeps_the_position(self):
        self.broker.sell_fak = self.unfilled
        self.broker.held = D('119.05')
        self.trader.cycle_positions()
        self.assertEqual(self.position()['status'], 'OPEN')
        sent = [n for n in self.notes.sent if 'not executed' in n]
        self.assertEqual(sent, [])

    def test_a_stop_loss_with_no_buyer_is_reported_after_a_long_streak(self):
        self.broker.sell_fak = self.unfilled
        self.broker.held = D('119.05')
        for _ in range(85):  # one attempt every 2 s: 170 s without a buyer
            self.trader.cycle_positions()
            self.now += 2
        self.assertEqual([n for n in self.notes.sent if 'not executed' in n], [])
        for _ in range(10):
            self.trader.cycle_positions()
            self.now += 2
        sent = [n for n in self.notes.sent if 'Stop loss not executed' in n]
        self.assertGreaterEqual(len(sent), 1)  # the real notifier sends it at most every 10 minutes
        self.assertIn('Internazionale Milano U5.5', sent[0])
        self.assertNotIn('More Markets', sent[0])
        self.assertIn('119.05 shares are still held', sent[0])
        self.assertEqual(self.position()['status'], 'OPEN')

    def test_a_broken_streak_starts_counting_again(self):
        self.broker.sell_fak = self.unfilled
        self.broker.held = D('119.05')
        self.trader.cycle_positions()
        self.now += 120
        self.trader.cycle_positions()  # a long gap: the price had left the window
        self.now += 100
        self.trader.cycle_positions()
        self.assertEqual([n for n in self.notes.sent if 'not executed' in n], [])

    def test_a_manual_sell_with_no_buyer_sends_no_stop_loss_message(self):
        self.broker.sell_fak = self.unfilled
        self.broker.held = D('119.05')
        position = self.position()
        self.now += 1000
        self.trader.exit_at_market(position, make_book(0.40, 0.42), 'MANUAL', D('0.38'))
        self.assertEqual([n for n in self.notes.sent if 'Stop loss' in n], [])

    def test_a_refused_take_profit_keeps_its_original_wording(self):
        position = self.position()
        self.broker.reject_next_tp = True
        self.trader.place_take_profit(position, D('0.01'))
        self.assertIn('Take-profit not placed', self.notes.sent[-1])


if __name__ == '__main__':
    unittest.main()
