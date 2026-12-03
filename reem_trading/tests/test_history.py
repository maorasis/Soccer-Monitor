"""Each poll reads only recent and still-unfinished trade history (HistoryWindow)."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import copy_bot
from copy_bot import HistoryWindow, PolymarketBroker, Store, CopyBot, HISTORY_LOOKBACK_SECONDS, FULL_SCAN_SECONDS
from test_bot import Broker, fill, NOW

SOURCE = '0x' + '1' * 40
REEM = '0x' + '2' * 40
DAY = 86400
TODAY = NOW + 30 * DAY  # the bot has been running for a month
WEEK_AGO = TODAY - 7 * DAY


def trade(key, when, status='CONFIRMED', order='source-buy', side='BUY', size='10', price='.5', wallet=SOURCE):
    """A CLOB trade in which `wallet` was the taker."""
    return NS(id=key, status=status, matched_at=datetime.fromtimestamp(when, timezone.utc), trader_side='TAKER',
              taker_order_id=order, asset_id='123', side=side, size=D(size), price=D(price), maker_orders=(),
              transaction_hash=None)


class HistoryWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'state.db', SOURCE, REEM, NOW)
        self.window = HistoryWindow(self.store, SOURCE)
        self.clock = TODAY
        self.mono = 0.0
        for name, value in (('time', lambda: self.clock), ('monotonic', lambda: self.mono)):
            patcher = patch(f'copy_bot.time.{name}', side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)
    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()
    def read(self, source=(), reem=()):
        start = self.window.starts()
        self.window.read(source, reem, start[2])
        return start
    def operation(self, created, state='accepted', follower_id='mirror-1', reconciled=None):
        with self.store.db:
            self.store.db.execute('INSERT INTO operations (intent,state,follower_id,created,reconciled) VALUES (?,?,?,?,?)',
                                  (json.dumps({'kind': 'limit', 'asset_id': '123', 'side': 'SELL'}), state, follower_id,
                                   created, reconciled))
    def recent(self):
        return TODAY - HISTORY_LOOKBACK_SECONDS

    def test_full_read_at_startup_then_six_hours_then_full_every_hour(self):
        self.assertEqual(self.read(), (NOW, NOW, True))
        self.assertEqual(self.read(), (self.recent(), self.recent(), False))
        self.mono += FULL_SCAN_SECONDS - 1
        self.assertFalse(self.read()[2])
        self.mono += 1
        self.assertEqual(self.read(), (NOW, NOW, True))  # catches a trade Polymarket listed late
        self.assertFalse(self.read()[2])

    def test_failed_read_keeps_asking_for_the_full_history(self):
        self.assertTrue(self.window.starts()[2])
        self.assertTrue(self.window.starts()[2])  # nothing was recorded: still a full read

    def test_window_never_starts_before_the_bot(self):
        self.store.started = TODAY - 3600
        self.read()
        self.assertEqual(self.read()[:2], (TODAY - 3600, TODAY - 3600))

    def test_week_old_fill_not_handled_yet_stays_in_the_window(self):
        # Scenario 2/4: a small fill waiting to reach $1, or a fill waiting while the bot is paused.
        old = trade('small', WEEK_AGO)
        self.read([old])
        self.assertEqual(self.read([old])[0], WEEK_AGO)
        with self.store.db:
            self.store.mark(f'small:source-buy:123')
        self.read([old])
        self.assertEqual(self.read()[0], self.recent())

    def test_trade_still_settling_stays_in_the_window_until_final(self):
        settling = trade('slow', TODAY - 3 * DAY, status='MATCHED')
        self.read([settling], [trade('mine', TODAY - 2 * DAY, status='MINED', wallet=REEM)])
        self.assertEqual(self.window.starts()[:2], (TODAY - 3 * DAY, TODAY - 2 * DAY))
        self.window.read([trade('slow', TODAY - 3 * DAY, status='FAILED')],
                         [trade('mine', TODAY - 2 * DAY, wallet=REEM)], False)
        self.store.mark('mine:source-buy:123')
        self.assertEqual(self.window.starts()[:2], (self.recent(), self.recent()))

    def test_week_old_mirror_keeps_reem_history_until_it_is_finished(self):
        # Scenario 3: a mirrored sell order resting for a week.
        self.operation(WEEK_AGO)
        self.read()
        self.assertEqual(self.read()[1], WEEK_AGO - 5)
        with self.store.db:
            self.store.db.execute('UPDATE operations SET reconciled=1')
        self.assertEqual(self.read()[1], self.recent())

    def test_send_with_unknown_outcome_is_searched_from_when_it_was_sent(self):
        self.operation(TODAY - 8 * 3600, state='pending', follower_id=None)
        self.read()
        self.assertEqual(self.read()[1], TODAY - 8 * 3600 - 5)

    def test_order_of_unknown_age_reads_everything(self):
        self.operation(None)
        self.read()
        self.assertEqual(self.read()[1], NOW)

    def test_finished_and_refused_orders_do_not_widen_the_window(self):
        self.operation(WEEK_AGO, reconciled='1')
        self.operation(WEEK_AGO, state='rejected', follower_id=None)
        self.read()
        self.assertEqual(self.read()[1], self.recent())

    def test_unreadable_history_falls_back_to_a_full_read(self):
        self.read([NS(status='MATCHED', matched_at=None)])
        with self.assertLogs('ReemTrading', 'WARNING'):
            self.assertEqual(self.window.starts(), (NOW, NOW, True))

    def test_long_window_is_logged_once_with_its_reason(self):
        self.operation(WEEK_AGO)
        self.read()
        with self.assertLogs('ReemTrading', 'INFO') as logs:
            self.read()
            self.read()
        lines = [line for line in logs.output if 'Reem trade history from' in line]
        self.assertEqual(len(lines), 1)
        self.assertIn('Reem order not finished', lines[0])

    def test_source_reader_asks_only_for_the_window(self):
        reader = copy_bot.SourceReader(None, wallet=SOURCE, signer=SOURCE, key='k', secret='c2VjcmV0', passphrase='p')
        with patch.object(reader, 'pages', return_value=[]) as pages:
            reader.trades(self.recent())
        self.assertEqual(pages.call_args.args, ('/data/trades', {'after': str(int(self.recent()) - 1)}))


class WeekOldTradeTests(unittest.TestCase):
    """Copy decisions about week-old trades need nothing outside the read window."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Store(Path(self.tmp.name) / 'state.db', SOURCE, REEM, NOW)
        self.broker = Broker()
        self.bot = CopyBot(self.db, self.broker)
        self.source = NS(positions={'123': D('100')})
    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_sale_today_of_a_week_old_non_sports_position(self):
        # Scenario 1: bought a week ago after Reem approved; today only the sale is in the window.
        self.broker.markets['123'] = {'title': 'Xi Jinping out before 2027?', 'outcome': 'Yes', 'sport': False}
        bought = fill('old-buy', timestamp=WEEK_AGO)
        self.bot.cycle([bought], [], self.source)
        self.db.db.execute("UPDATE approvals SET state='approved'")
        self.bot.cycle([bought], [], self.source)
        self.broker.confirmed = [fill('reem-fill', order='follower-1', size='50', timestamp=WEEK_AGO)]
        self.broker.positions = {'123': D('50')}
        self.bot.cycle([bought], [], self.source)
        self.broker.confirmed = []  # Reem's week-old fill is outside today's window
        sale = fill('sale', 'SELL', '40', 'source-sale', TODAY)  # 40 of the source's 100 shares
        self.bot.cycle([sale], [], self.source, refreshed=True)
        self.assertEqual((self.broker.sent[-1]['side'], self.broker.sent[-1]['shares']), ('SELL', '20.00'))

    def test_resting_order_open_a_week_combines_old_and_new_small_fills(self):
        # Scenario 2: the week-old $0.50 fill is still unhandled, so it is in the window next to today's.
        resting = NS(id='limit-buy', side='BUY', original_size=D('20'), price=D('.5'))
        old = fill('old-part', size='1', order='limit-buy', timestamp=WEEK_AGO)
        self.bot.cycle([old], [resting], self.source)
        self.assertEqual(self.broker.sent, [])
        new = fill('new-part', size='1.2', order='limit-buy', timestamp=TODAY)
        self.bot.cycle([old, new], [resting], self.source)
        self.assertEqual(self.broker.sent[0]['amount'], '1.10')

    def test_week_old_mirror_fills_in_the_window_do_not_block_trading(self):
        # Scenario 3: a mirror resting a week, 10 shares filled a week ago.
        order = NS(status='LIVE', size_matched=D('10'), original_size=D('30'), order_type='GTC')
        broker = PolymarketBroker(NS(get_order=lambda order_id: order), None, None, REEM, None)
        week_old_leg = trade('t1', WEEK_AGO, order='mirror-1', wallet=REEM)
        week_old_leg.size = D('10')
        broker._trades = [week_old_leg]
        self.assertFalse(broker.unsettled({'mirror-1'}))
        broker._trades = []  # had the window dropped it, the bot would wait for a settlement forever
        self.assertTrue(broker.unsettled({'mirror-1'}))


if __name__ == '__main__':
    unittest.main()
