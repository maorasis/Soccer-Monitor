import sqlite3
import unittest
from unittest import mock
from collections import Counter
from decimal import Decimal as D

import rules
import httpx

from broker import Fill, OrderRejected, OutcomeUnknown
from rules import parse_book
from store import Store
from trader import Trader

NOW = 100_000.0
TITLE = 'Anderlecht vs. Hoffenheim'


def make_book(bid, ask, size=500, tick='0.01'):
    return parse_book({'bids': [{'price': str(bid), 'size': str(size)}],
                       'asks': [{'price': str(ask), 'size': '300'}, {'price': str(D(str(ask)) + D('0.01')), 'size': '300'}],
                       'tick_size': tick})


class FakeBroker:
    def __init__(self):
        self.book = {}
        self.cash_value = D(1000)
        self.calls = []
        self.orders = {}  # id -> (status, matched)
        self.cross = False
        self.held = D(0)
        self.outcomes = {}
        self.next_id = 0
        self.reads = Counter()
        self.cancel_ok = True
        self.reject_next_tp = False

    def books(self, tokens):
        self.reads['books'] += 1
        return {t: self.book[t] for t in tokens if t in self.book}

    def cash(self):
        self.reads['cash'] += 1
        return self.cash_value

    def shares_held(self, token):
        self.reads['balance'] += 1
        return self.held

    def outcome(self, condition, token):
        self.reads['outcome'] += 1
        return self.outcomes.get(token)

    def order(self, order_id):
        self.reads['order'] += 1
        return self.orders.get(order_id, ('LIVE', D(0)))

    def buy_fak(self, token, amount, max_price, tick):
        self.calls.append(('buy', token, amount, max_price))
        price = D(str(max_price))
        shares = (D(amount) / price).quantize(D('0.01'))
        return Fill('buy1', shares, shares * price)

    def sell_post_only(self, token, shares, price, tick):
        self.calls.append(('tp', token, shares, price))
        if self.reject_next_tp:
            self.reject_next_tp = False
            raise OrderRejected('refused', 'invalid_order')
        if self.cross:
            raise OrderRejected('crosses', 'post_only_would_cross')
        self.next_id += 1
        order_id = f'tp{self.next_id}'
        self.orders[order_id] = ('LIVE', D(0))
        return order_id, D(price)

    def sell_fak(self, token, shares, min_price, tick):
        self.calls.append(('sell', token, shares, min_price))
        return Fill('sell1', D(shares), D(shares) * D(str(min_price)))

    def cancel(self, order_id):
        self.calls.append(('cancel', order_id))
        return self.cancel_ok


class Notes:
    def __init__(self):
        self.sent = []
        self.ok = True

    def send(self, text, key=None, every=0):
        self.sent.append(text)
        return self.ok


class TraderTests(unittest.TestCase):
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

    def tearDown(self):
        self.alerts.close()
        self.store.close()

    def alert(self, line, ask, at=None, token=None, title=TITLE, advance=True):
        token = token or f'tok{line}'
        if advance and at is not None:
            self.now = at  # the bot sees each alert right after it is written
        self.alerts.execute('INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, elapsed)'
                            ' VALUES (?,?,?,?,?,?,?,?)', (token, 'cond' + token, NOW if at is None else at, title, 'Premier League', line, ask, ''))
        self.broker.book.setdefault(token, make_book(round(ask - 0.01, 3), ask))
        self.trader.handle_alerts()
        self.trader.process_pending()

    def decisions(self):
        # The WAIT row of a U5.5 is bookkeeping; the tests here look at what became of each alert.
        return [r['decision'] for r in self.store.db.execute(
            "SELECT decision FROM alerts_log WHERE decision != 'WAIT_HIGHER_LINE' ORDER BY id")]

    def test_existing_alert_history_is_not_traded_on_first_start(self):
        self.alerts.execute("INSERT INTO alert_log VALUES (1,'old','c',?,?,'L',5.5,0.84,'')", (NOW, TITLE))
        fresh_store = Store(':memory:')
        self.addCleanup(fresh_store.close)
        fresh = Trader(fresh_store, self.broker, self.notes, self.alerts, sleep=lambda s: None, clock=lambda: self.now)
        fresh.start_cursor()
        fresh.handle_alerts()
        self.assertEqual(self.broker.calls, [])

    def test_a_good_alert_buys_100_dollars_and_rests_a_take_profit_at_95(self):
        self.alert(5.5, 0.84)
        self.assertEqual(self.broker.calls[0][:3], ('buy', 'tok5.5', D(100)))
        self.assertEqual(self.broker.calls[0][3], D('0.84'))
        self.assertEqual(self.broker.calls[1][0], 'tp')
        self.assertEqual(self.broker.calls[1][3], D('0.950'))
        position = self.store.positions('OPEN')[0]
        self.assertEqual(D(position['shares']), D('119.05'))
        self.assertEqual(position['tp_order_id'], 'tp1')
        self.assertEqual(self.decisions(), ['EXECUTED'])

    def test_high_entry_uses_the_lower_take_profit(self):
        self.alert(6.5, 0.89)
        self.assertEqual(self.broker.calls[1][3], D('0.945'))

    def test_one_position_per_match_across_lines(self):
        self.alert(5.5, 0.84, at=NOW - 1000)
        self.alert(6.5, 0.88, at=NOW)
        self.assertEqual([c[0] for c in self.broker.calls].count('buy'), 1)
        self.assertEqual(self.decisions(), ['EXECUTED', 'REJECT_ALREADY_TRADED'])

    def test_rejected_alerts_still_feed_the_history_that_blocks_later_lines(self):
        self.alert(5.5, 0.74, at=NOW - 2000)  # out of range, but a collapse signal
        self.alert(6.5, 0.88, at=NOW)
        self.assertEqual(self.broker.calls, [])
        self.assertEqual(self.decisions(), ['REJECT_PRICE', 'REJECT_BLACKLIST'])

    def test_a_fast_second_line_is_no_longer_blacklisted(self):
        self.alert(5.5, 0.80, at=NOW - 120)  # below the U5.5 range: rejected but recorded
        self.alert(6.5, 0.88, at=NOW)
        self.assertEqual(self.decisions(), ['REJECT_PRICE', 'EXECUTED'])
        self.alert(7.5, 0.88, at=NOW + 1)
        self.assertEqual(self.decisions()[-1], 'REJECT_ALREADY_TRADED')  # still one position per match

    def test_alerts_of_the_same_poll_do_not_count_as_a_fast_sequence(self):
        self.alert(5.5, 0.80, at=NOW)
        self.alert(6.5, 0.88, at=NOW)
        self.assertEqual(self.decisions(), ['REJECT_PRICE', 'EXECUTED'])

    def test_rearmed_repeat_is_ignored(self):
        self.alert(5.5, 0.84, at=NOW - 1000, token='same')
        self.alert(5.5, 0.84, at=NOW, token='same')
        self.assertEqual(self.decisions(), ['EXECUTED', 'REJECT_REPEAT'])

    def test_stale_alert_is_recorded_but_not_traded(self):
        self.alert(5.5, 0.84, at=NOW - 500, advance=False)
        self.assertEqual(self.decisions(), ['REJECT_STALE'])
        self.assertEqual(self.broker.calls, [])

    def test_a_book_that_moved_away_skips_the_trade_and_leaves_the_match_free(self):
        self.broker.book['tok5.5'] = make_book(0.85, 0.87)
        self.alerts.execute("INSERT INTO alert_log (token_id,condition_id,sent_at,title,league,line,ask,elapsed) VALUES ('tok5.5','c',?,?,'Premier League',5.5,0.84,'')", (NOW, TITLE))
        self.trader.handle_alerts()
        self.trader.process_pending()
        self.assertEqual(self.decisions(), ['SKIP_PRICE_MOVED'])
        self.assertEqual(self.store.match(rules.match_id_from_title(TITLE)), (None, 0))

    def test_a_suspended_book_is_retried_then_skipped(self):
        waits = []
        self.trader.sleep = waits.append
        self.broker.book['tok5.5'] = parse_book({'bids': [], 'asks': [{'price': '0.84', 'size': '500'}], 'tick_size': '0.01'})
        self.alerts.execute("INSERT INTO alert_log (token_id,condition_id,sent_at,title,league,line,ask,elapsed) VALUES ('tok5.5','c',?,?,'Premier League',5.5,0.84,'')", (NOW, TITLE))
        self.trader.handle_alerts()
        self.trader.process_pending()
        self.assertEqual(waits, [3] * 9)  # 10 reads, 9 waits in between
        self.assertEqual(self.decisions(), ['SKIP_MARKET_SUSPENDED'])

    def test_take_profit_fill_closes_with_the_net_profit(self):
        self.alert(5.5, 0.84)
        self.broker.orders['tp1'] = ('MATCHED', D('119.05'))
        self.now += 600
        self.trader.cycle_positions()
        row = self.store.db.execute('SELECT * FROM trades_log').fetchone()
        self.assertEqual(row['exit_type'], 'TP_95')
        position = self.store.position(row['position_id'])
        self.assertEqual(position['status'], 'TP_FILLED')
        self.assertGreater(D(row['net_pnl_usdc']), D('12'))
        self.assertEqual(self.store.open_count(), 0)

    def test_stop_loss_cancels_the_take_profit_first_and_sells_at_the_protected_price(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.40, 0.42)
        self.trader.cycle_positions()
        self.assertEqual([c[0] for c in self.broker.calls[-2:]], ['cancel', 'sell'])
        self.assertEqual(self.broker.calls[-1][3], D('0.39'))
        row = self.store.db.execute('SELECT * FROM trades_log').fetchone()
        self.assertEqual(row['exit_type'], 'SL_WINDOW')
        self.assertLess(D(row['net_pnl_usdc']), D(-50))
        self.assertGreater(D(row['net_pnl_usdc']), D(-60))

    def test_a_deep_gap_is_not_sold(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.20, 0.22)
        self.trader.cycle_positions()
        self.assertEqual([c[0] for c in self.broker.calls], ['buy', 'tp'])

    def test_after_an_hour_with_a_high_bid_the_position_is_held_up_to_98_not_to_the_end(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.90, 0.92)
        self.now += 3600
        self.trader.cycle_positions()
        self.assertEqual([c[0] for c in self.broker.calls][-2:], ['cancel', 'tp'])
        self.assertEqual(self.broker.calls[-1][3], D('0.980'))  # the new sell order rests at 98c
        held = self.store.positions('HOLD_SETTLEMENT')[0]
        self.assertEqual(held['position_id'], self.store.db.execute('SELECT position_id FROM positions').fetchone()[0])
        self.assertEqual(D(held['tp_target_price']), D('0.98'))
        self.assertTrue(held['tp_order_id'])
        self.assertTrue(any('98¢ at the latest' in n for n in self.notes.sent))
        self.trader.cycle_positions()  # the order rests: nothing more to do until it fills or the market resolves
        self.assertEqual([c[0] for c in self.broker.calls].count('cancel'), 1)
        self.assertEqual([c[0] for c in self.broker.calls].count('tp'), 2)

    def test_the_98_sell_order_filling_closes_the_held_position_as_a_take_profit(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.90, 0.92)
        self.now += 3600
        self.trader.cycle_positions()
        order_id = self.store.positions('HOLD_SETTLEMENT')[0]['tp_order_id']
        shares = D(self.store.positions('HOLD_SETTLEMENT')[0]['shares'])
        self.broker.orders[order_id] = ('MATCHED', shares)
        self.now += 11
        self.trader.cycle_positions()
        row = self.store.db.execute('SELECT * FROM trades_log').fetchone()
        self.assertEqual(row['exit_type'], 'TP_98')
        self.assertEqual(D(row['exit_price']), D('0.98'))
        self.assertEqual(self.store.positions('HOLD_SETTLEMENT'), [])
        self.assertEqual(self.store.open_count(), 0)

    def test_a_market_already_at_98_sells_at_once_when_the_hold_starts(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.98, 0.99)
        self.broker.cross = True
        self.now += 3600
        self.trader.cycle_positions()
        self.assertEqual(self.store.db.execute('SELECT exit_type FROM trades_log').fetchone()[0], 'TP_98')
        self.assertEqual(self.broker.calls[-1][0], 'sell')

    def test_a_refused_98_order_keeps_holding_and_retries_later(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.90, 0.92)
        self.now += 3600
        self.broker.reject_next_tp = True
        self.trader.cycle_positions()
        held = self.store.positions('HOLD_SETTLEMENT')[0]
        self.assertIsNone(held['tp_order_id'])
        self.assertTrue(any('not placed' in n for n in self.notes.sent))
        self.trader.cycle_positions()
        self.assertEqual([c[0] for c in self.broker.calls].count('tp'), 2, 'not retried before the back-off')
        self.now += 31
        self.trader.cycle_positions()
        self.assertTrue(self.store.positions('HOLD_SETTLEMENT')[0]['tp_order_id'])

    def test_a_won_settlement_sends_no_redeem_reminder(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.90, 0.92)
        self.now += 3600
        self.trader.cycle_positions()
        self.broker.outcomes['tok5.5'] = 'WON'
        self.trader.reconcile()
        self.assertEqual(self.store.db.execute('SELECT exit_type FROM trades_log').fetchone()[0], 'SETTLEMENT_WIN')
        self.assertFalse(any('redeem' in n.lower() or 'settled on Polymarket' in n for n in self.notes.sent))

    def test_resolution_cancels_the_98_order_of_a_held_position(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.90, 0.92)
        self.now += 3600
        self.trader.cycle_positions()
        order_id = self.store.positions('HOLD_SETTLEMENT')[0]['tp_order_id']
        self.broker.outcomes['tok5.5'] = 'WON'
        self.trader.reconcile()
        self.assertIn(('cancel', order_id), self.broker.calls)
        self.assertEqual(self.store.db.execute('SELECT exit_type FROM trades_log').fetchone()[0], 'SETTLEMENT_WIN')

    def test_resolution_books_the_final_result_and_frees_the_slot(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.90, 0.92)
        self.now += 3600
        self.trader.cycle_positions()
        self.broker.outcomes['tok5.5'] = 'WON'
        self.trader.reconcile()
        row = self.store.db.execute('SELECT * FROM trades_log').fetchone()
        self.assertEqual(row['exit_type'], 'SETTLEMENT_WIN')
        self.assertGreater(D(row['net_pnl_usdc']), D('17'))
        self.assertEqual(self.store.open_count(), 0)

    def test_post_only_cross_falls_back_to_an_immediate_sell(self):
        self.broker.cross = True
        self.alert(5.5, 0.84)
        self.assertEqual([c[0] for c in self.broker.calls], ['buy', 'tp', 'sell'])
        self.assertEqual(self.store.open_count(), 0)

    def test_a_vanished_take_profit_is_replaced_when_the_shares_are_still_held(self):
        self.alert(5.5, 0.84)
        self.broker.orders['tp1'] = ('GONE', None)
        self.broker.held = D('119.05')
        self.trader.cycle_positions()
        self.assertEqual(self.store.positions('OPEN')[0]['tp_order_id'], 'tp2')

    def test_a_forgotten_filled_take_profit_is_booked_as_a_win_not_re_placed(self):
        self.alert(5.5, 0.84)
        self.broker.orders['tp1'] = ('GONE', None)
        self.broker.held = D(0)
        self.trader.cycle_positions()
        self.assertEqual(self.store.open_count(), 1, 'one low reading is not enough: the RPC may lag')
        self.trader.cycle_positions()
        self.assertEqual(self.store.db.execute('SELECT exit_type FROM trades_log').fetchone()[0], 'TP_95')
        self.assertEqual([c[0] for c in self.broker.calls], ['buy', 'tp'])

    def test_an_entry_whose_answer_was_lost_is_recovered_from_the_chain_balance(self):
        self.store.create_position('pos_lost', type('A', (), dict(match_id='m2', title='B vs. C', condition_id='c', token_id='t2', line=6.5, price=D('0.88')))())
        self.broker.book['t2'] = make_book(0.87, 0.88)
        self.broker.held = D(100)
        self.trader.reconcile()
        self.assertEqual(self.store.position('pos_lost')['status'], 'OPEN')

    # ---- request economy -------------------------------------------------------------------------------
    def test_rejected_alerts_cost_no_balance_or_book_read(self):
        self.alert(5.5, 0.70)
        self.alert(4.5, 0.84, at=NOW + 1)
        self.alert(5.5, 0.84, at=NOW + 2, token='again', title='X vs. Y')
        self.alert(5.5, 0.84, at=NOW + 3, token='again', title='X vs. Y')
        # Only the one alert that passed every other rule reads the balance: once when it arrives, once when its wait ends.
        self.assertEqual(self.broker.reads['cash'], 2)
        self.assertEqual(self.broker.reads['books'], 1)

    def test_an_entry_reads_the_book_once_and_reuses_its_tick_for_the_take_profit(self):
        self.alert(5.5, 0.84)
        self.assertEqual(self.broker.reads['books'], 1)
        self.assertEqual(self.broker.reads['order'], 0)

    def test_open_positions_share_one_book_request_per_cycle(self):
        for line, title in ((5.5, 'A vs. B'), (6.5, 'C vs. D'), (7.5, 'E vs. F')):
            self.alert(line, 0.85, title=title)
        self.broker.reads.clear()
        self.trader.cycle_positions()
        self.assertEqual(self.broker.reads['books'], 1)

    def test_take_profit_orders_are_asked_about_every_ten_seconds_not_every_cycle(self):
        self.alert(5.5, 0.84)
        for _ in range(4):
            self.now += 2
            self.trader.cycle_positions()
        self.assertEqual(self.broker.reads['order'], 1)
        self.now += 10
        self.trader.cycle_positions()
        self.assertEqual(self.broker.reads['order'], 2)

    def test_an_idle_bot_only_reads_the_balance_once_a_minute(self):
        for _ in range(5):
            self.trader.run_once()
            self.now += 1
        self.assertEqual(self.broker.reads, Counter({'cash': 1}))

    # ---- menu settings ---------------------------------------------------------------------------------
    def test_bet_size_changes_the_buy_and_the_cash_check(self):
        self.trader.settings.set_stake(D(250))
        self.alert(5.5, 0.84)
        self.assertEqual(self.broker.calls[0][2], D(250))
        self.broker.cash_value = D(200)
        self.trader.settings.set_stake(D(250))
        self.alert(5.5, 0.84, title='X vs. Y', at=NOW + 1, token='other')
        self.assertEqual(self.decisions()[-1], 'REJECT_PORTFOLIO')

    def test_pause_stops_new_buys_but_keeps_managing_open_positions(self):
        self.alert(5.5, 0.84)
        self.trader.settings.set_paused(True)
        self.alert(6.5, 0.88, title='X vs. Y', at=NOW + 1)
        self.assertEqual(self.decisions(), ['EXECUTED', 'REJECT_PAUSED'])
        self.broker.book['tok5.5'] = make_book(0.40, 0.42)
        self.trader.cycle_positions()
        self.assertEqual(self.store.db.execute('SELECT exit_type FROM trades_log').fetchone()[0], 'SL_WINDOW')

    def test_a_paused_alert_does_not_use_up_the_matchs_one_shot(self):
        self.trader.settings.set_paused(True)
        self.alert(5.5, 0.84)
        self.trader.settings.set_paused(False)
        self.alert(6.5, 0.88, at=NOW + 400)
        self.assertEqual(self.decisions(), ['REJECT_PAUSED', 'EXECUTED'])

    def test_only_enabled_markets_are_traded(self):
        self.trader.settings.toggle_league('Premier League')
        self.alert(5.5, 0.84)
        self.assertEqual(self.decisions(), ['REJECT_LEAGUE'])
        self.assertEqual(self.broker.calls, [])

    # ---- trading hours ----------------------------------------------------------------------------------
    def test_outside_trading_hours_nothing_is_bought_but_positions_are_still_managed(self):
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        local = datetime.fromtimestamp(NOW, ZoneInfo('Asia/Jerusalem'))
        hour = (local.hour + 6) % 24  # a window that starts six hours from now
        self.trader.settings.set_hours(f'{hour:02d}:00', f'{(hour + 1) % 24:02d}:00')
        self.alert(5.5, 0.84)
        self.assertEqual(self.decisions(), ['REJECT_HOURS'])
        self.assertEqual(self.broker.calls, [])
        self.trader.settings.clear_hours()
        self.alert(6.5, 0.88, title='X vs. Y', at=NOW + 1)
        self.assertEqual(self.decisions()[-1], 'EXECUTED')

    # ---- Sell Now ----------------------------------------------------------------------------------------
    def position_id(self):
        return self.store.db.execute('SELECT position_id FROM positions').fetchone()[0]

    def test_sell_now_cancels_the_take_profit_then_sells_with_a_floor_under_the_bid(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.88, 0.89)
        done, text = self.trader.sell_now(self.position_id())
        self.assertTrue(done, text)
        self.assertEqual([c[0] for c in self.broker.calls[-2:]], ['cancel', 'sell'])
        self.assertEqual(self.broker.calls[-1][3], D('0.83'))  # bid 88c minus 5c
        row = self.store.db.execute('SELECT * FROM trades_log').fetchone()
        self.assertEqual(row['exit_type'], 'MANUAL')
        self.assertEqual(self.store.position(self.position_id())['status'], 'MANUAL_SOLD')
        self.assertIn('Manual sell', self.notes.sent[-1])
        self.assertEqual(self.store.open_count(), 0)

    def test_sell_now_with_nobody_bidding_does_nothing(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = parse_book({'bids': [], 'asks': [{'price': '0.9', 'size': '10'}], 'tick_size': '0.01'})
        calls = len(self.broker.calls)
        done, text = self.trader.sell_now(self.position_id())
        self.assertFalse(done)
        self.assertIn('Nobody is bidding', text)
        self.assertEqual(len(self.broker.calls), calls)

    def test_sell_now_never_sells_while_the_take_profit_could_still_fill(self):
        self.alert(5.5, 0.84)
        self.broker.cancel_ok = False
        done, text = self.trader.sell_now(self.position_id())
        self.assertFalse(done)
        self.assertNotIn('sell', [c[0] for c in self.broker.calls])
        self.assertEqual(self.store.positions('OPEN')[0]['status'], 'OPEN')

    def test_sell_now_after_a_partly_filled_take_profit_sells_only_the_rest(self):
        self.alert(5.5, 0.84)
        self.broker.orders['tp1'] = ('LIVE', D('19.05'))
        self.broker.book['tok5.5'] = make_book(0.88, 0.89)
        done, _ = self.trader.sell_now(self.position_id())
        self.assertTrue(done)
        self.assertEqual(self.broker.calls[-1][2], D('100.00'))

    def test_sell_now_on_a_closed_position_is_refused(self):
        self.alert(5.5, 0.84)
        self.broker.orders['tp1'] = ('MATCHED', D('119.05'))
        self.trader.cycle_positions()
        done, text = self.trader.sell_now(self.position_id())
        self.assertFalse(done)
        self.assertIn('no longer open', text)

    def test_sell_now_works_on_a_position_held_to_settlement(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.90, 0.92)
        self.now += 3600
        self.trader.cycle_positions()
        done, _ = self.trader.sell_now(self.position_id())
        self.assertTrue(done)
        self.assertEqual(self.store.db.execute('SELECT exit_type FROM trades_log').fetchone()[0], 'MANUAL')

    # ---- health ------------------------------------------------------------------------------------------
    def test_the_loop_and_the_alert_database_are_recorded_for_the_health_screen(self):
        self.trader.run_once()
        self.assertIn('✅ Trading loop', self.trader.health.line('Trading loop'))
        self.assertIn('✅ Alert database', self.trader.health.line('Alert database'))

    # ---- messages --------------------------------------------------------------------------------------
    def test_buy_message_has_the_details(self):
        self.alert(5.5, 0.84)
        text = self.notes.sent[0]
        for part in ('Bought', 'Premier League', 'Anderlecht vs. Hoffenheim', 'Under 5.5', 'Alert 84¢ → filled 84¢',
                     '119.05 shares', '$100.00', 'Sell order at 95¢'):
            self.assertIn(part, text)

    def test_sell_message_has_the_details(self):
        self.alert(5.5, 0.84)
        self.broker.orders['tp1'] = ('MATCHED', D('119.05'))
        self.now += 18 * 60
        self.trader.cycle_positions()
        text = self.notes.sent[-1]
        for part in ('Sold', 'Take profit', 'Bought 84¢ → sold 95¢', '$100.00 in', 'Net +$', 'held 18 min'):
            self.assertIn(part, text)

    def test_stop_loss_message_names_the_stop(self):
        self.alert(5.5, 0.84)
        self.broker.book['tok5.5'] = make_book(0.40, 0.42)
        self.trader.cycle_positions()
        self.assertIn('Stop loss', self.notes.sent[-1])
        self.assertIn('Net −$', self.notes.sent[-1])

    # ---- daily report ---------------------------------------------------------------------------------
    def test_daily_report_is_sent_once_from_nine_israel_time_for_the_previous_israel_day(self):
        from datetime import datetime, timezone
        self.alert(5.5, 0.84)
        self.broker.orders['tp1'] = ('MATCHED', D('119.05'))
        self.trader.cycle_positions()
        entered = datetime.fromtimestamp(NOW, timezone.utc)
        after = datetime.fromtimestamp(NOW + 86400, timezone.utc).replace(hour=7, minute=30)  # 09:30 in Israel (winter)
        for early in (after.replace(hour=0, minute=30), after.replace(hour=6, minute=59)):  # 02:30 and 08:59 in Israel
            self.assertFalse(self.trader.daily_report(early), 'not before 09:00 Israel time')
        self.assertTrue(self.trader.daily_report(after.replace(hour=7, minute=0)))
        self.assertIn('Under Trader report', self.notes.sent[-1])
        self.assertFalse(self.trader.daily_report(after), 'only once a day')

    def test_not_enough_cash_rejects_the_trade(self):
        self.broker.cash_value = D(50)
        self.alert(5.5, 0.84)
        self.assertEqual(self.decisions(), ['REJECT_PORTFOLIO'])

    # ---- audit follow-ups -----------------------------------------------------------------------------------
    def second_match(self, line=6.5, ask=0.87, title='Arsenal vs. Chelsea'):
        self.alert(line, ask, title=title)

    def test_a_partial_sale_that_leaves_less_than_the_minimum_order_is_held_to_settlement(self):
        self.alert(5.5, 0.84)
        position = self.store.positions('OPEN')[0]
        self.trader.sold(position, Fill('s', D('116'), D('100')), 'SL_WINDOW', taker=True)
        after = self.store.position(position['position_id'])
        self.assertEqual(after['status'], 'HOLD_SETTLEMENT')
        self.assertIsNone(after['tp_order_id'])
        self.assertIn('minimum order', self.notes.sent[-1])

    def refuse_take_profit(self):
        def refuse(token, shares, price, tick):
            self.broker.calls.append(('tp', token, shares, price))
            raise OrderRejected('HTTP 400 not enough balance / allowance', 'HTTP 400 not enough balance / allowance')
        self.broker.sell_post_only = refuse

    def test_a_balance_refusal_just_after_the_buy_waits_quietly_and_retries_later(self):
        self.refuse_take_profit()
        self.broker.held = D(0)
        self.alert(5.5, 0.84)
        position = self.store.positions('OPEN')[0]
        self.assertEqual(position['status'], 'OPEN')
        self.assertFalse([m for m in self.notes.sent if 'Take-profit not placed' in m])
        calls = len(self.broker.calls)
        self.trader.cycle_positions()  # inside the 30 s back-off: no new attempt
        self.assertEqual(len(self.broker.calls), calls)

    def test_a_position_with_no_shares_in_the_wallet_is_closed_once_instead_of_retried_forever(self):
        self.refuse_take_profit()
        self.broker.held = D(0)
        self.alert(5.5, 0.84)
        pid = self.store.positions('OPEN')[0]['position_id']
        self.now += 200
        self.trader.cycle_positions()
        self.assertEqual(self.store.position(pid)['status'], 'CLOSED')
        self.assertIn('no shares are in the wallet', self.notes.sent[-1])

    def test_fewer_shares_than_recorded_are_resized_to_the_wallet(self):
        self.refuse_take_profit()
        self.broker.held = D('40')
        self.alert(5.5, 0.84)
        pid = self.store.positions('OPEN')[0]['position_id']
        self.assertEqual(D(self.store.position(pid)['shares']), D('40'))

    def test_dust_is_never_offered_for_sale(self):
        self.alert(5.5, 0.84)
        position = self.store.positions('OPEN')[0]
        self.store.update_position(position['position_id'], shares=D('3'), tp_order_id=None)
        calls = len(self.broker.calls)
        self.trader.place_take_profit(self.store.position(position['position_id']))
        self.assertEqual(len(self.broker.calls), calls)
        self.assertEqual(self.store.position(position['position_id'])['status'], 'HOLD_SETTLEMENT')

    def test_a_stop_loss_after_a_partial_take_profit_fill_holds_the_dust(self):
        self.alert(5.5, 0.84)
        self.broker.orders['tp1'] = ('LIVE', D('116'))
        position = self.store.positions('OPEN')[0]
        self.assertTrue(self.trader.exit_at_market(position, make_book(0.50, 0.52), 'SL_WINDOW', D('0.49')))
        self.assertNotIn('sell', [c[0] for c in self.broker.calls])
        self.assertEqual(self.store.position(position['position_id'])['status'], 'HOLD_SETTLEMENT')

    def test_a_temporary_book_failure_is_retried_within_the_same_alert(self):
        real, failures = self.broker.books, [2]

        def flaky(tokens):
            if failures[0]:
                failures[0] -= 1
                raise httpx.ConnectError('down')
            return real(tokens)
        self.broker.books = flaky
        self.alert(5.5, 0.84)
        self.assertEqual(self.decisions(), ['EXECUTED'])

    def test_a_book_that_never_loads_is_logged_as_unavailable(self):
        def down(tokens):
            raise httpx.ConnectError('down')
        self.broker.books = down
        self.alert(5.5, 0.84)
        self.assertEqual(self.decisions(), ['SKIP_BOOK_UNAVAILABLE'])

    def test_an_unexpected_error_in_one_alert_does_not_block_the_next(self):
        real = self.trader.enter
        calls = []

        def broken(alert, waited=False):
            calls.append(alert.token_id)
            if len(calls) == 1:
                raise ValueError('boom')
            real(alert, waited)
        self.trader.enter = broken
        for token, title in (('a', TITLE), ('b', 'Arsenal vs. Chelsea')):
            self.alerts.execute('INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, elapsed)'
                                ' VALUES (?,?,?,?,?,?,?,?)', (token, 'c' + token, NOW, title, 'Premier League', 5.5, 0.84, ''))
            self.broker.book[token] = make_book(0.83, 0.84)
        with self.assertLogs('UnderBot', 'ERROR'):
            self.trader.handle_alerts()
            self.trader.process_pending()
        self.assertEqual(calls, ['a', 'b'])
        self.assertEqual(self.store.open_count(), 1)
        self.assertEqual(int(self.store.get('cursor')), 2)

    def test_two_alerts_on_one_token_in_one_batch_are_not_both_new(self):
        for _ in range(2):
            self.alerts.execute('INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, elapsed)'
                                ' VALUES (?,?,?,?,?,?,?,?)', ('t', 'c', NOW, TITLE, 'Premier League', 5.5, 0.84, ''))
        self.broker.book['t'] = make_book(0.83, 0.84)
        self.trader.handle_alerts()
        self.trader.process_pending()
        self.assertEqual(self.decisions(), ['REJECT_REPEAT', 'EXECUTED'])  # the repeat is judged at once, the buy after the wait

    def test_refused_credentials_pause_new_trades_and_say_so(self):
        class Refused(Exception):
            status = 401

        def refuse(tokens):
            raise Refused('unauthorized')
        self.broker.books = refuse
        self.alert(5.5, 0.84)
        self.assertTrue(self.trader.settings.paused)
        self.assertIn('refused the credentials', self.notes.sent[-1])
        self.assertEqual(len([n for n in self.notes.sent if 'refused' in n]), 1)

    def test_an_unconfirmed_entry_is_closed_only_after_five_minutes(self):
        def unknown(*args):
            raise OutcomeUnknown('lost')
        self.broker.buy_fak = unknown
        self.alert(5.5, 0.84)
        self.store.update_position(self.store.positions('ENTERING')[0]['position_id'], created=self.now)
        self.now += 200
        self.trader.reconcile()
        self.assertEqual(len(self.store.positions('ENTERING')), 1)
        self.now += 120
        self.trader.reconcile()
        self.assertEqual(self.store.positions('ENTERING'), [])
        self.assertIn('never confirmed', self.notes.sent[-1])

    def test_a_fill_the_response_missed_is_found_in_the_wallet_and_gets_its_take_profit(self):
        self.broker.buy_fak = lambda *args: Fill('buy1', D(0), D(0))  # accepted, "delayed", nothing reported
        self.broker.held = D('71.17')
        self.alert(5.5, 0.84)
        # 71.17 shares is ~$60 of the $100 bet: the rest is bought as the book allows, then the sell order rests.
        self.assertEqual(self.store.positions('OPEN'), [])
        self.assertEqual(len(self.store.positions('ACCUMULATING')), 1)
        self.broker.buy_fak = FakeBroker.buy_fak.__get__(self.broker)
        self.trader.cycle_positions()
        position = self.store.positions('OPEN')[0]
        self.assertGreater(D(position['shares']), D('71.17'))  # the rest was bought
        self.assertEqual(position['tp_order_id'], 'tp1')
        self.assertTrue(any('Bought' in n or '🟢' in n for n in self.notes.sent))
        self.assertEqual(self.decisions(), ['EXECUTED'])

    def test_a_truly_unfilled_entry_does_not_use_up_the_match(self):
        self.broker.buy_fak = lambda *args: Fill('', D(0), D(0))
        self.alert(5.5, 0.84, at=NOW - 1000)
        self.broker.buy_fak = FakeBroker.buy_fak.__get__(self.broker)
        self.alert(6.5, 0.88, at=NOW)
        self.assertEqual(self.decisions(), ['SKIP_NOT_FILLED', 'EXECUTED'])

    def test_an_accepted_order_with_no_shares_yet_stays_entering_and_is_recovered_later(self):
        self.broker.buy_fak = lambda *args: Fill('buy1', D(0), D(0))
        self.alert(5.5, 0.84)
        self.assertEqual(len(self.store.positions('ENTERING')), 1)
        self.broker.held = D('50')
        self.trader.reconcile()
        self.assertEqual(len(self.store.positions('OPEN')), 1)
        self.assertEqual(self.broker.calls[-1][0], 'tp')

    def test_an_entry_closed_as_not_filled_is_recovered_when_shares_show_up_in_the_wallet(self):
        self.broker.buy_fak = lambda *args: Fill('', D(0), D(0))
        self.alert(5.5, 0.84)
        self.assertEqual(self.store.positions('OPEN'), [])
        self.broker.held = D('71.17')
        self.trader.reconcile()
        position = self.store.positions('OPEN')[0]
        self.assertEqual(D(position['shares']), D('71.17'))
        self.assertEqual(position['tp_order_id'], 'tp1')
        self.assertEqual(self.store.match(position['match_id'])[1], 1)

    def test_a_failed_resolution_lookup_does_not_skip_the_other_positions(self):
        self.alert(5.5, 0.84)
        self.second_match()
        first, second = [p['token_id'] for p in self.store.positions('OPEN')]
        real = self.broker.outcome
        self.broker.outcomes[second] = 'LOST'

        def outcome(condition, token):
            if token == first:
                raise httpx.ConnectError('down')
            return real(condition, token)
        self.broker.outcome = outcome
        self.trader.reconcile()
        self.assertEqual([p['token_id'] for p in self.store.positions('OPEN')], [first])

    def test_each_resolution_is_looked_up_at_most_every_three_minutes(self):
        self.alert(5.5, 0.84)
        self.trader.reconcile()
        self.now += 60
        self.trader.reconcile()
        self.assertEqual(self.broker.reads['outcome'], 1)
        self.now += 130
        self.trader.reconcile()
        self.assertEqual(self.broker.reads['outcome'], 2)

    def test_a_take_profit_that_cannot_be_cancelled_at_settlement_is_reported(self):
        self.alert(5.5, 0.84)
        self.broker.cancel_ok = False
        self.broker.outcomes['tok5.5'] = 'WON'
        self.trader.reconcile()
        self.assertTrue(any('could not be confirmed cancelled' in n for n in self.notes.sent))

    def test_an_undelivered_daily_report_is_tried_again_not_lost(self):
        from datetime import datetime, timezone
        self.alert(5.5, 0.84)
        self.broker.orders['tp1'] = ('MATCHED', D('119.05'))
        self.trader.cycle_positions()
        after = datetime.fromtimestamp(NOW + 86400, timezone.utc).replace(hour=7, minute=30)
        self.notes.ok = False
        self.assertFalse(self.trader.daily_report(after))
        self.notes.ok = True
        self.assertFalse(self.trader.daily_report(after), 'not retried every second')
        self.now += 301
        self.assertTrue(self.trader.daily_report(after))

    def test_a_lasting_outage_is_announced_once_then_reminded_and_then_cleared(self):
        error = httpx.ConnectError('down')
        self.trader.cycle_failed(error)
        self.assertEqual(self.notes.sent, [])
        self.now += 61
        self.trader.cycle_failed(error)
        self.assertEqual(len(self.notes.sent), 1)
        self.now += 100
        self.trader.cycle_failed(error)
        self.assertEqual(len(self.notes.sent), 1)
        self.now += 250
        self.trader.cycle_failed(error)
        self.assertEqual(len(self.notes.sent), 2)
        self.trader.cycle_ok()
        self.assertIn('working again', self.notes.sent[-1])
        self.trader.cycle_ok()
        self.assertEqual(len(self.notes.sent), 3)

    def test_a_short_outage_is_never_announced(self):
        self.trader.cycle_failed(httpx.ConnectError('down'))
        self.trader.cycle_ok()
        self.assertEqual(self.notes.sent, [])


if __name__ == '__main__':
    unittest.main()
