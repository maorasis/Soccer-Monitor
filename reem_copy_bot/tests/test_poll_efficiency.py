"""Per-poll work stays small without changing what the bot decides.

- unsettled() skips get_order for a resting order this poll's open-order list shows unchanged.
- Store.ingest() builds a fill's message only the first time the fill is seen.
- The main loop ingests the follower fills that broker.fills() already parsed.
- A cycle reads the operations table once, and again only after retire() changed it.
"""
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from copy_bot import CopyBot, PolymarketBroker, SourceReader, Store, source_fills
from test_bot import Broker, NOW, WALLET, fill, order

REEM = '0x' + '2' * 40


class NotFound(Exception):
    pass


def taker(key, order_id, size, status='CONFIRMED', wallet=REEM):
    return NS(id=key, status=status, matched_at=datetime.fromtimestamp(NOW, timezone.utc), trader_side='TAKER',
              taker_order_id=order_id, asset_id='123', side='SELL', size=D(size), price=D('.8'), maker_orders=(),
              transaction_hash=None)


def maker(key, legs, status='CONFIRMED'):
    """A trade where the listed (order_id, size, wallet) maker legs were matched."""
    return NS(id=key, status=status, matched_at=datetime.fromtimestamp(NOW, timezone.utc), trader_side='MAKER',
              taker_order_id='someone-else', asset_id='999', side='BUY', size=D('100'), price=D('.2'),
              maker_orders=tuple(NS(order_id=o, asset_id='123', side='SELL', matched_amount=D(size), price=D('.8'),
                                    maker_address=wallet) for o, size, wallet in legs),
              transaction_hash=None)


def open_order(order_id, status='LIVE', matched='0', size='30', order_type='GTC'):
    return NS(id=order_id, status=status, size_matched=D(matched), original_size=D(size), order_type=order_type)


class RestingOrderLookupTests(unittest.TestCase):
    """unsettled(): a resting order shown unchanged in this poll's open-order list needs no get_order."""

    def broker(self, listed=(), trades=(), fetched=None):
        self.lookups = []
        fetched = {} if fetched is None else fetched

        def get_order(order_id):
            self.lookups.append(order_id)
            if order_id not in fetched:
                from polymarket.errors import RequestRejectedError
                raise RequestRejectedError('not found', status=404)
            return fetched[order_id]
        broker = PolymarketBroker(NS(get_order=get_order), None, None, REEM, None)
        broker._orders, broker._trades = list(listed), list(trades)
        return broker

    def run_unsettled(self, broker, owned):
        done, problems = set(), []
        return broker.unsettled(set(owned), done, problems), done, problems

    def test_resting_order_with_nothing_matched_is_not_looked_up(self):
        broker = self.broker(listed=[open_order('mirror')])
        self.assertEqual(self.run_unsettled(broker, {'mirror'}), (False, set(), []))
        self.assertEqual(self.lookups, [])

    def test_partly_filled_order_whose_fills_all_settled_is_not_looked_up(self):
        broker = self.broker(listed=[open_order('mirror', matched='10')],
                             trades=[taker('t1', 'mirror', '4'), maker('t2', [('mirror', '6', REEM)])])
        self.assertEqual(self.run_unsettled(broker, {'mirror'}), (False, set(), []))
        self.assertEqual(self.lookups, [])

    def test_lowercase_live_status_counts_as_resting(self):
        broker = self.broker(listed=[open_order('mirror', status='live')])
        self.assertFalse(self.run_unsettled(broker, {'mirror'})[0])
        self.assertEqual(self.lookups, [])

    def test_matched_more_than_settled_legs_is_looked_up_and_waits(self):
        # The list says 10 matched but only 4 settled legs are known: get_order decides, and the bot waits.
        resting = open_order('mirror', matched='10')
        broker = self.broker(listed=[resting], trades=[taker('t1', 'mirror', '4')], fetched={'mirror': resting})
        self.assertTrue(self.run_unsettled(broker, {'mirror'})[0])
        self.assertEqual(self.lookups, ['mirror'])

    def test_leg_still_settling_is_looked_up_and_waits(self):
        resting = open_order('mirror', matched='5')
        broker = self.broker(listed=[resting], trades=[taker('t1', 'mirror', '5', status='MATCHED')],
                             fetched={'mirror': resting})
        self.assertTrue(self.run_unsettled(broker, {'mirror'})[0])
        self.assertEqual(self.lookups, ['mirror'])

    def test_delayed_order_is_looked_up_and_waits(self):
        delayed = open_order('mirror', status='DELAYED')
        broker = self.broker(listed=[delayed], fetched={'mirror': delayed})
        self.assertTrue(self.run_unsettled(broker, {'mirror'})[0])
        self.assertEqual(self.lookups, ['mirror'])

    def test_order_missing_from_the_list_is_looked_up_and_finished(self):
        filled = open_order('mirror', status='MATCHED', matched='30')
        broker = self.broker(trades=[taker('t1', 'mirror', '30')], fetched={'mirror': filled})
        self.assertEqual(self.run_unsettled(broker, {'mirror'}), (False, {'mirror'}, []))
        self.assertEqual(self.lookups, ['mirror'])

    def test_order_gone_from_polymarket_is_still_finished_from_its_trades(self):
        broker = self.broker(trades=[taker('t1', 'mirror', '30')])
        self.assertEqual(self.run_unsettled(broker, {'mirror'}), (False, {'mirror'}, []))
        self.assertEqual(self.lookups, ['mirror'])

    def test_failed_settlement_is_reported_even_when_the_lookup_is_skipped(self):
        broker = self.broker(listed=[open_order('mirror', matched='5')], trades=[taker('t1', 'mirror', '5', status='FAILED')])
        self.assertEqual(self.run_unsettled(broker, {'mirror'}), (False, set(), [('failed', 'mirror')]))
        self.assertEqual(self.lookups, [])

    def test_another_wallets_maker_leg_does_not_count_as_settled(self):
        resting = open_order('mirror', matched='6')
        broker = self.broker(listed=[resting], trades=[maker('t1', [('mirror', '6', WALLET)])], fetched={'mirror': resting})
        self.assertTrue(self.run_unsettled(broker, {'mirror'})[0])
        self.assertEqual(self.lookups, ['mirror'])

    def test_only_the_orders_that_need_it_are_looked_up(self):
        filled = open_order('market-buy', status='MATCHED', matched='10', size='10', order_type='FOK')
        broker = self.broker(listed=[open_order('mirror-a'), open_order('mirror-b')],
                             trades=[taker('t1', 'market-buy', '10')], fetched={'market-buy': filled})
        self.assertEqual(self.run_unsettled(broker, {'mirror-a', 'mirror-b', 'market-buy'}), (False, {'market-buy'}, []))
        self.assertEqual(self.lookups, ['market-buy'])

    def test_skipping_gives_the_same_answer_as_looking_up(self):
        """For every case the skip covers, the result equals the one get_order of the same order gives."""
        cases = [
            (open_order('o'), []),
            (open_order('o', matched='10'), [taker('t1', 'o', '10')]),
            (open_order('o', matched='3'), [taker('t1', 'o', '2'), taker('t2', 'o', '2')]),  # matched below settled
            (open_order('o', matched='5'), [taker('t1', 'o', '5', status='FAILED')]),
            (open_order('o', order_type='FOK'), []),
            (open_order('o', status='Live'), []),
        ]
        for resting, trades in cases:
            with self.subTest(order=resting, trades=[t.id for t in trades]):
                skipped = self.run_unsettled(self.broker(listed=[resting], trades=trades), {'o'})
                self.assertEqual(self.lookups, [])
                looked_up = self.run_unsettled(self.broker(trades=trades, fetched={'o': resting}), {'o'})
                self.assertEqual(self.lookups, ['o'])
                self.assertEqual(skipped, looked_up)


class IngestTests(unittest.TestCase):
    """Store.ingest(): a fill's message is built once, when the fill is first seen."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'state.db', WALLET, REEM, NOW)
        with self.store.db:
            self.store.db.execute("INSERT INTO operations (event,intent,state,follower_id,created) VALUES "
                                  "('e1','{}','accepted','follower-1',?)", (NOW,))
        self.described = []

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def describe(self, fill):
        self.described.append(fill.id)
        return f'text {fill.id}'

    def notices(self):
        return [row[0] for row in self.store.db.execute("SELECT id FROM notices WHERE id LIKE 'fill:%' ORDER BY id")]

    def test_new_fill_is_described_recorded_and_announced_once(self):
        self.store.ingest([fill('f1', order='follower-1')], self.describe)
        self.assertEqual((self.described, self.notices()), (['f1'], ['fill:f1']))

    def test_fill_recorded_on_an_earlier_poll_is_not_described_again(self):
        for _ in range(3):
            self.store.ingest([fill('f1', order='follower-1')], self.describe)
        self.assertEqual((self.described, self.notices()), (['f1'], ['fill:f1']))

    def test_only_the_new_fill_in_a_window_is_described(self):
        self.store.ingest([fill('f1', order='follower-1')], self.describe)
        self.store.ingest([fill('f1', order='follower-1'), fill('f2', order='follower-1')], self.describe)
        self.assertEqual((self.described, self.notices()), (['f1', 'f2'], ['fill:f1', 'fill:f2']))

    def test_same_fill_twice_in_one_read_is_recorded_once(self):
        self.store.ingest([fill('f1', order='follower-1'), fill('f1', order='follower-1')], self.describe)
        self.assertEqual((self.described, self.notices()), (['f1'], ['fill:f1']))
        self.assertEqual(self.store.inventory('123'), D('100'))

    def test_fill_of_an_order_the_bot_did_not_send_is_ignored(self):
        self.store.ingest([fill('manual', order='placed-by-hand')], self.describe)
        self.assertEqual((self.described, self.notices()), ([], []))
        self.assertEqual(self.store.inventory('123'), D('0'))

    def test_message_is_built_before_the_fill_is_recorded(self):
        # A SELL's result must use the position as it was before this sale.
        seen = []
        self.store.ingest([fill('f1', order='follower-1')],
                          lambda f: seen.append(self.store.db.execute('SELECT 1 FROM fills WHERE id=?', (f.id,)).fetchone()) or 'x')
        self.assertEqual(seen, [None])

    def test_given_owned_orders_skip_reading_the_operations_table(self):
        with patch.object(self.store, 'operations', side_effect=AssertionError('read operations')):
            self.store.ingest([fill('f1', order='follower-1')], self.describe, owned={'follower-1'})
        self.assertEqual(self.described, ['f1'])

    def test_failed_market_lookup_is_not_repeated_on_every_poll(self):
        lookups = []
        broker = Broker()
        broker.market = lambda asset: lookups.append(asset) or {'title': None, 'outcome': None, 'sport': False, 'unknown': True}
        bot = CopyBot(self.store, broker)
        for _ in range(3):
            self.store.ingest([fill('f1', order='follower-1')], bot.describe)
        self.assertEqual(lookups, ['123'])


class FollowerFillsTests(unittest.TestCase):
    """broker.fills() returns exactly the follower fills the main loop used to recompute from broker._trades."""

    def fills(self, trades, wallet=REEM):
        reader = SourceReader(None, wallet=wallet, signer=wallet, key='k', secret='c2VjcmV0', passphrase='p')
        reader.pages = lambda path, params=None: list(trades)
        reader.orders = lambda: []
        broker = PolymarketBroker(None, reader, None, wallet, None)
        with patch('polymarket.models.clob.ClobTrade.model_validate', side_effect=lambda row: row):
            parsed = broker.fills(NOW)
        return parsed, broker

    def test_returned_fills_match_the_trades_kept_for_the_poll(self):
        cases = {
            'no trades': [],
            'Reem as taker': [taker('t1', 'follower-1', '10')],
            'Reem as one of several makers': [maker('t1', [('follower-1', '4', REEM), ('other', '6', WALLET)])],
            'settling trade is left out': [taker('t1', 'follower-1', '10', status='MATCHED')],
            'failed trade is left out': [taker('t1', 'follower-1', '10', status='FAILED')],
            'empty maker leg is left out': [maker('t1', [('follower-1', '0', REEM)])],
            'upper-case wallet in the maker leg': [maker('t1', [('follower-1', '4', REEM.upper().replace('0X', '0x'))])],
            'mixed': [taker('t1', 'follower-1', '10'), taker('t2', 'follower-2', '3', status='MATCHED'),
                      maker('t3', [('follower-3', '4', REEM)])],
        }
        for name, trades in cases.items():
            with self.subTest(name):
                parsed, broker = self.fills(trades)
                self.assertEqual(parsed, source_fills(broker._trades, REEM))
                self.assertEqual(broker._trades, trades)  # unsettled trades stay available to history and unsettled()


class OperationsReadTests(unittest.TestCase):
    """A cycle reads the operations table once, and again only when retire() changed it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'state.db', WALLET, REEM, NOW)
        self.broker = Broker()
        self.bot = CopyBot(self.store, self.broker)
        self.source = NS(cash=D('100'), equity=D('2000'), positions={'123': D('100')})
        # Buy, then mirror the source's resting sell order.
        self.bot.cycle([fill()], [], self.source)
        self.broker.confirmed = [fill('follower-fill', order='follower-1', size='50')]
        self.broker.positions = {'123': D('50')}
        self.bot.cycle([fill()], [order(size='40')], self.source)
        self.mirror = [r for r in self.store.operations() if r['active']][0]['follower_id']
        self.reads = 0
        real = self.store.operations

        def counted():
            self.reads += 1
            return real()
        self.store.operations = counted

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_quiet_cycle_reads_the_table_once(self):
        self.broker.open_ids = {self.mirror}
        sent = len(self.broker.sent)
        self.bot.cycle([fill()], [order(size='40')], self.source)
        self.assertEqual(self.reads, 1)
        self.assertEqual((len(self.broker.sent), self.broker.cancelled), (sent, []))

    def test_retired_mirror_is_read_again_and_not_cancelled(self):
        self.broker.open_ids = set()
        self.broker.statuses = {self.mirror: 'MATCHED'}
        self.bot.cycle([fill()], [], self.source)  # the source order is gone too: a stale read would cancel the mirror
        self.assertEqual(self.reads, 2)
        self.assertEqual(self.broker.cancelled, [])
        self.assertEqual([r for r in self.store.operations() if r['active']], [])

    def test_retire_reports_no_change_while_the_mirror_rests(self):
        operations = self.store.operations()
        self.broker.open_ids = {self.mirror}
        self.assertFalse(self.bot.retire(operations))
        self.broker.open_ids = set()  # not listed yet, but Polymarket says it is live
        self.broker.statuses = {self.mirror: 'LIVE'}
        self.assertFalse(self.bot.retire(operations))
        self.broker.open_ids = None  # the open-order list could not be read
        self.assertFalse(self.bot.retire(operations))

    def test_retire_reports_a_change_when_a_mirror_closes(self):
        self.broker.open_ids = set()
        self.broker.statuses = {self.mirror: 'CANCELED'}
        self.assertTrue(self.bot.retire(self.store.operations()))


if __name__ == '__main__':
    unittest.main()
