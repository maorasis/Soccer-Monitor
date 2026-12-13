import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as NS

import copy_bot
from copy_bot import buy_amount, sell_shares, source_fills, SourceReader, Store, CopyBot, Halt

NOW = 1_800_000_000
WALLET = '0x' + '1' * 40

def fill(key='buy1', side='BUY', size='100', order='source-buy', timestamp=NOW + 1, price='.5', asset='123'):
    return NS(id=key, asset=asset, side=side, shares=D(size), price=D(price), order_id=order, timestamp=timestamp, source_before=D('100'))

def order(key='sell1', price='.8', size='100', matched='0', created=NOW + 1):
    return NS(id=key, asset_id='123', side='SELL', price=D(price), original_size=D(size),
              size_matched=D(matched), created_at=datetime.fromtimestamp(created, timezone.utc), expires_at=None,
              maker_address=WALLET, order_type='GTC')

class Broker:
    def __init__(self):
        self.sent = []
        self.cancelled = []
        self.confirmed = []
        self.cash = D('500')
        self.positions = {}
        self.equity = D('1000')
        self.fail = False
        self.rejected = False
        self.fee = None  # When set, a BUY needs amount + fee in cash, as on Polymarket.
        self.raise_on_post = None
        self.minimum = D('0')
        self.reserved = {}
        self.markets = {}
    def market(self, asset):
        return self.markets.get(asset, {'title': 'Hull City vs. Nottingham Forest: O/U 4.5', 'outcome': 'Under', 'sport': True})
    def min_order_size(self, asset):
        return self.minimum
    def snapshot(self):
        return NS(cash=self.cash, equity=self.equity, positions=self.positions)
    def summary(self):
        return NS(cash=self.cash, equity=self.equity)
    def fills(self, start):
        return self.confirmed
    def prepare(self, intent):
        return intent
    def post(self, intent):
        self.sent.append(intent)
        if self.fail:
            raise TimeoutError('ambiguous delivery')
        if self.raise_on_post is not None:
            raise self.raise_on_post
        if self.rejected:
            return NS(ok=False, code='not_enough_balance', message='not enough balance')
        if self.fee is not None and D(intent['amount']) + self.fee > self.cash:
            return NS(ok=False, code='HTTP 400 not enough balance / allowance: the balance is not enough to cover the fee '
                      f'estimate -> balance: {int(self.cash * 10**6)}, order amount: {int(D(intent["amount"]) * 10**6)}, '
                      f'fee estimate: {int(self.fee * 10**6)}, required ', message=None)
        return NS(ok=True, order_id='follower-' + str(len(self.sent)))
    def cancel(self, order_id):
        self.cancelled.append(order_id)
        return True
    def unsettled(self, order_ids, done=None, problems=None):
        return False
    def open_reservations(self):
        return self.reserved
    open_ids = None
    found = ()
    statuses = {}
    def open_order_ids(self):
        return self.open_ids
    def order_status(self, order_id):
        return self.statuses.get(order_id, 'LIVE')
    def placed(self, intent, since, owned):
        return list(self.found)

class CopyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Store(Path(self.tmp.name) / 'state.db', WALLET, '0x' + '2' * 40, NOW)
        self.broker = Broker()
        self.bot = CopyBot(self.db, self.broker)
        self.source = NS(cash=D('100'), equity=D('2000'), positions={'123': D('100')})
    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
    def buy(self):
        self.bot.cycle([fill()], [], self.source)
        self.broker.confirmed = [fill('follower-fill', order='follower-1', size='50')]
        self.broker.positions = {'123': D('50')}
        self.bot.cycle([fill()], [], self.source)
    def test_bets_up_to_50_are_copied_one_to_one_and_larger_bets_at_80_percent(self):
        from copy_bot import copy_factor
        self.assertEqual((copy_factor(D('50')), copy_factor(D('50.01'))), (D(1), D('0.8')))
        self.assertEqual(buy_amount(D('40'), copy_factor(D('40'))), D('40.00'))
        self.assertEqual(buy_amount(D('60'), copy_factor(D('60'))), D('48.00'))
        self.bot.cycle([fill()], [], self.source)  # $50 bet
        self.assertEqual(self.broker.sent[0]['amount'], '50.00')
        self.bot.cycle([fill(), fill('big', size='120', order='big-order', timestamp=NOW + 2)], [], self.source)  # $60 bet
        self.assertEqual(self.broker.sent[1]['amount'], '48.00')
    def test_sizing_text_names_the_order_tier(self):
        import messages
        self.assertEqual(messages.sizing(D('60'), D('0.8')), '👤 Source bet: $60.00 → 80% (over $50)')
        self.assertEqual(messages.sizing(D('60'), D('0.5')), '👤 Source bet: $60.00 → 50% (over $50)')  # stored older tier
        self.assertEqual(messages.sizing(D('40'), D(1)), '👤 Source bet: $40.00 → same amount (up to $50)')
    def test_split_fills_of_one_order_are_sized_and_bought_together(self):
        parts = [fill('part1', size='70', order='big-order'), fill('part2', size='50', order='big-order')]  # $35 + $25
        self.bot.cycle(parts, [], self.source)
        self.assertEqual([s['amount'] for s in self.broker.sent], ['48.00'])
        self.assertTrue(self.db.seen('part1') and self.db.seen('part2'))
    def test_small_fills_of_a_resting_order_are_collected_until_one_dollar(self):
        resting = NS(id='limit-buy', side='BUY', original_size=D('20'), price=D('.5'))  # a $10 order
        first = fill('first', size='1', order='limit-buy')  # $0.50
        self.bot.cycle([first], [resting], self.source)
        self.assertEqual((len(self.broker.sent), self.db.seen('first')), (0, False))
        second = fill('second', size='1.2', order='limit-buy', timestamp=NOW + 2)  # $0.60 more
        self.bot.cycle([first, second], [resting], self.source)
        self.assertEqual(self.broker.sent[0]['amount'], '1.10')
        self.assertTrue(self.db.seen('first') and self.db.seen('second'))
    def test_small_fill_of_a_finished_order_is_skipped(self):
        self.bot.cycle([fill('only', size='1', order='done-buy')], [], self.source)
        self.assertTrue(self.db.seen('only'))
        self.assertIn('$1 minimum', self.db.db.execute("SELECT text FROM notices WHERE id='skip:only'").fetchone()[0])
    def test_small_resting_fill_is_skipped_when_the_source_already_sells(self):
        resting = NS(id='limit-buy', side='BUY', original_size=D('20'), price=D('.5'))
        sale = fill('sale', 'SELL', '1', 'sell-order', NOW + 2)
        self.bot.cycle([fill('first', size='1', order='limit-buy'), sale], [resting], self.source)
        self.assertTrue(self.db.seen('first'))
    def test_dust_position_does_not_report_a_sell_order_below_minimum(self):
        self.buy()
        self.broker.positions['123'] = D('0.009')
        self.broker.confirmed.append(fill('fs', 'SELL', '49.991', 'manual', NOW + 2))
        self.bot.cycle([fill()], [order(key='late', size='40')], self.source)
        self.assertIsNone(self.db.db.execute("SELECT 1 FROM notices WHERE id='below-minimum:late'").fetchone())
    def test_later_fills_of_a_large_resting_order_keep_the_80_percent_rule(self):
        resting = NS(id='limit-buy', side='BUY', original_size=D('200'), price=D('.5'))  # a $100 order
        self.bot.cycle([fill('first', size='40', order='limit-buy')], [resting], self.source)  # $20 filled so far
        self.assertEqual(self.broker.sent[0]['amount'], '16.00')
    def test_low_cash_buys_with_what_is_left_or_skips_below_one_dollar(self):
        self.broker.cash = D('20.509')
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.broker.sent[0]['amount'], '20.30')  # $0.20 (1%) kept back for the fee
        note = self.db.db.execute('SELECT note FROM operations').fetchone()[0]
        self.assertIn('Not enough cash', note)
        self.broker.cash = D('0.50')
        self.bot.cycle([fill('next', order='next-order', timestamp=NOW + 2)], [], self.source)
        self.assertEqual(len(self.broker.sent), 1)
        self.assertTrue(self.db.seen('next'))
        self.assertIn('Not enough cash', self.db.db.execute("SELECT text FROM notices WHERE id='skip:next'").fetchone()[0])
    def test_cash_limited_buy_keeps_a_fee_reserve(self):
        self.broker.cash = D('67.812287')  # the balance in the Ipswich-Newcastle case
        self.broker.fee = D('0.0712')
        self.bot.cycle([fill(size='125', price='.8')], [], self.source)  # source $100 -> Reem wants $80
        self.assertEqual([i['amount'] for i in self.broker.sent], ['67.14'])  # $0.67 (1% of the cash) kept back for the fee
        self.assertEqual([o['state'] for o in self.db.operations()], ['accepted'])
    def test_buy_refused_for_the_fee_is_retried_with_a_larger_reserve_until_it_goes_through(self):
        self.broker.cash = D('67.812287')
        self.broker.fee = D('0.90')  # far more than the first reserve of 1% of the cash
        self.bot.cycle([fill(size='125', price='.8')], [], self.source)  # source $100 -> Reem wants $80
        amounts = [D(i['amount']) for i in self.broker.sent]
        self.assertGreater(len(amounts), 1)
        self.assertTrue(all(a > b for a, b in zip(amounts, amounts[1:])))
        self.assertEqual([o['state'] for o in self.db.operations()][-1], 'accepted')
        self.assertTrue(self.db.seen('buy1'))
        self.assertLessEqual(amounts[-1] + self.broker.fee, self.broker.cash)
        self.assertIsNone(self.db.db.execute("SELECT 1 FROM notices WHERE id='skip:buy1'").fetchone())
    def test_each_kind_of_buy_failure_has_its_own_text_and_error_type(self):
        import messages
        fee = ("HTTP 400 not enough balance / allowance: the balance is not enough to cover the fee estimate -> "
               "balance: 67812287, order amount: 67810000, fee estimate: 71200, required ")
        cases = [
            (fee, 'FEE_NOT_COVERED', ['$67.81', '$0.07', 'retried 5 times']),
            ('HTTP 400 not enough balance / allowance: the balance is not enough -> balance: 5000000, order amount: 20000000',
             'INSUFFICIENT_BALANCE', ['$5.00', '$20.00']),
            ('HTTP 400 not enough balance / allowance: the allowance is not enough -> allowance: 0', 'NO_ALLOWANCE', ['allowance']),
            ('HTTP 429 rate limit: try again', 'RATE_LIMITED', ['rate-limiting']),
            ("HTTP 400 order couldn't be fully filled. FOK orders are fully filled or killed.", 'NOT_FILLED', ['fill the whole bet']),
            ('HTTP 400 market_not_ready', 'MARKET_NOT_READY', ['not open']),
            ('HTTP 404 No orderbook exists for the requested token id', 'MARKET_CLOSED', ['closed or already resolved']),
            ('HTTP 400 invalid tick size', 'INVALID_PRICE', ['price steps']),
            ('HTTP 400 order size lower than the minimum: 5', 'BELOW_MINIMUM', ['minimum order size']),
            ('SigningError: could not sign', 'SIGNING_FAILED', ['signed']),
            ('HTTP 400 something nobody has seen before', 'UNRECOGNISED_REFUSAL', ['does not recognise']),
        ]
        seen = set()
        for raw, code, words in cases:
            reason = messages.buy_failure(raw, D('50'), 5)
            self.assertEqual(reason.code, code, raw)
            for word in words:
                self.assertIn(word, reason, raw)
            seen.add(str(reason))
            text = messages.buy_skipped({'title': 'A vs. B', 'outcome': 'Under'}, reason, D('50'))
            self.assertIn(f'<code>{code}</code>', text)
            self.assertIn('Polymarket said', text)
        self.assertEqual(len(seen), len(cases))  # no two kinds share a text
    def test_buy_that_stays_short_of_fee_cash_says_exactly_why(self):
        self.broker.cash = D('67.812287')
        self.broker.fee = D('500')
        self.bot.cycle([fill(size='125', price='.8')], [], self.source)
        text = self.db.db.execute("SELECT text FROM notices WHERE id='skip:buy1'").fetchone()[0]
        self.assertIn('FEE_NOT_COVERED', text)
        self.assertIn('retried 1 time ', text)
        self.assertIn('fee estimate: 500000000', text)
    def test_buy_the_whole_amount_cannot_fill_is_retried_as_a_partial_fill(self):
        calls=[]
        post=self.broker.post
        def post_fok_fails(intent):
            calls.append(dict(intent))
            if intent.get('order_type') != 'FAK':
                self.broker.sent.append(intent)
                return NS(ok=False, code="HTTP 400 order couldn't be fully filled. FOK orders are fully filled or killed.", message=None)
            return post(intent)
        self.broker.post=post_fok_fails
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual([c.get('order_type') for c in calls],[None,'FAK'])  # same amount and price limit
        self.assertEqual((calls[0]['amount'],calls[0]['max_price']),(calls[1]['amount'],calls[1]['max_price']))
        self.assertEqual([o['state'] for o in self.db.operations()],['rejected','accepted'])
        self.assertEqual(self.db.operations()[0]['error_code'],'NOT_FILLED')
        self.assertIn('only what was available',self.db.operations()[1]['note'])
        self.assertIsNone(self.db.db.execute("SELECT 1 FROM notices WHERE id='skip:buy1'").fetchone())
    def test_a_refused_order_keeps_its_error_type_in_the_operations_table(self):
        self.broker.cash = D('67.812287')
        self.broker.fee = D('500')
        self.bot.cycle([fill(size='125', price='.8')], [], self.source)
        self.assertEqual({o['error_code'] for o in self.db.operations()},{'FEE_NOT_COVERED'})
    def test_buy_gives_up_after_the_retries_when_it_is_still_refused_for_balance(self):
        self.broker.cash = D('67.812287')
        self.broker.fee = D('500')  # can never be covered
        self.bot.cycle([fill(size='125', price='.8')], [], self.source)
        self.assertLessEqual(len(self.broker.sent), copy_bot.FEE_RETRIES + 1)
        self.assertTrue(self.db.seen('buy1'))
        self.assertIn('FEE_NOT_COVERED', self.db.db.execute("SELECT text FROM notices WHERE id='skip:buy1'").fetchone()[0])
    def test_buy_carries_ten_percent_cap_from_source_fill(self):
        trade = fill()
        trade.price = D('.8')
        self.bot.cycle([trade], [], self.source)
        self.assertEqual(self.broker.sent[0].get('max_price'), '0.88')

    def test_overpriced_buy_is_permanently_skipped_without_submission(self):
        from copy_bot import SkipBuy
        from unittest.mock import patch
        with patch.object(self.broker, 'prepare', side_effect=SkipBuy('Ask exceeds source price + 10%')):
            self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.broker.sent, [])
        self.assertTrue(self.db.seen('buy1'))
        self.assertEqual(self.db.operations(), [])
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.broker.sent, [])
        self.assertIn('10%', self.db.db.execute("SELECT text FROM notices WHERE id='skip:buy1'").fetchone()[0])

    def test_nonfinite_or_zero_amounts_are_rejected(self):
        for value in [D('0'), D('-1'), D('NaN'), D('Infinity')]:
            with self.assertRaises(ValueError):
                buy_amount(value, D(1))
    def test_proportional_partial_and_full_sells(self):
        self.assertEqual(sell_shares(D('40'), D('100'), D('25')), D('10.00'))
        self.assertEqual(sell_shares(D('100'), D('100'), D('25')), D('25.00'))
        self.assertEqual(sell_shares(D('101'), D('100'), D('25')), D('25.00'))  # oversized sale sells everything
    def test_new_trade_once_across_restart_and_old_trades_ignored(self):
        self.bot.cycle([fill('old', timestamp=NOW - 1), fill()], [], self.source)
        self.db.close()
        self.db = Store(Path(self.tmp.name) / 'state.db', WALLET, '0x' + '2' * 40, NOW + 100)
        self.bot = CopyBot(self.db, self.broker)
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(len(self.broker.sent), 1)
        self.assertEqual(self.db.started, NOW)
    def test_partial_sell_uses_position_fraction_and_only_managed_shares(self):
        self.buy()
        self.broker.positions['123'] = D('1050')  # 1,000 unrelated shares must stay untouched.
        self.source.positions['123'] = D('60')
        self.bot.cycle([fill(), fill('sell', 'SELL', '40', 'market-sell', NOW + 2)], [], self.source)
        self.assertEqual(self.broker.sent[-1]['shares'], '20.00')
    def test_sell_fraction_uses_balance_at_sale_even_if_source_later_transferred_tokens(self):
        self.buy()
        self.source.positions['123'] = D('0')
        sale = fill('sell', 'SELL', '40', 'market-sell', NOW + 2)
        sale.source_before = D('100')
        self.bot.cycle([fill(), sale], [], self.source)
        self.assertEqual(self.broker.sent[-1]['shares'], '20.00')

    def test_unverifiable_source_sell_balance_cannot_use_a_later_snapshot(self):
        self.buy()
        sale = fill('sell', 'SELL', '40', 'market-sell', NOW + 2)
        sale.source_before=None
        with self.assertRaises(Halt):
            self.bot.cycle([fill(), sale], [], self.source)
        self.assertEqual(len(self.broker.sent),1)

    def test_same_timestamp_buy_and_sell_follow_chain_order_not_uuid_order(self):
        buy=fill('z-buy', 'BUY', '100', 'buy')
        buy.chain_sequence=(10,0)
        sale=fill('a-sell', 'SELL', '100', 'sale')
        sale.chain_sequence=(10,1)
        self.source.positions['123']=D('0')
        self.bot.cycle([sale,buy],[],self.source)
        self.assertEqual(self.broker.sent[0]['side'],'BUY')
        self.broker.confirmed=[fill('follower-buy',order='follower-1',size='50')]
        self.broker.positions['123']=D('50')
        self.bot.cycle([sale,buy],[],self.source)
        self.assertEqual(self.broker.sent[-1]['side'],'SELL')
        self.assertEqual(self.broker.sent[-1]['shares'],'50.00')

    def test_unordered_same_timestamp_opposite_sides_copy_the_buy_first(self):
        self.bot.cycle([fill('z-buy'), fill('a-sell', 'SELL')], [], self.source)
        self.assertEqual([i['side'] for i in self.broker.sent], ['BUY'])
        self.assertFalse(self.db.seen('a-sell'))
    def test_mirror_cancelled_by_the_bot_is_placed_again_after_restart(self):
        self.buy()
        self.bot.cycle([fill()], [order(size='40')], self.source)
        operation = [r for r in self.db.operations() if r['active']][0]
        self.bot.cancel(operation)  # what a normal stop does
        sent = len(self.broker.sent)
        self.bot.cycle([fill()], [order(size='40')], self.source)
        self.assertEqual(len(self.broker.sent), sent + 1)

    def test_same_timestamp_sell_funds_buy_of_another_asset(self):
        self.buy()
        self.broker.cash=D('0')
        sale=fill('z-sale','SELL','100','sale',NOW+2)
        sale.chain_sequence=(10,0)
        buy=fill('a-buy','BUY','100','new-buy',NOW+2)
        buy.asset='456'
        buy.chain_sequence=(10,1)
        self.source.positions={'123':D('0'),'456':D('100')}
        trades=[fill(),buy,sale]
        self.bot.cycle(trades,[],self.source)
        self.assertEqual(self.broker.sent[-1]['side'],'SELL')
        self.broker.confirmed.append(fill('follower-sale','SELL','50','follower-2',NOW+2))
        self.broker.positions['123']=D('0')
        self.broker.cash=D('25')
        self.bot.cycle(trades,[],self.source)
        self.assertEqual(self.broker.sent[-1]['asset_id'],'456')
        self.assertEqual(self.broker.sent[-1]['side'],'BUY')

    def test_unmanaged_existing_position_is_not_sold(self):
        self.broker.positions['123'] = D('200')
        self.source.positions['123'] = D('0')
        self.bot.cycle([fill('sell', 'SELL', '100')], [], self.source)
        self.assertEqual(self.broker.sent, [])
    def test_sell_limit_placement_and_cancellation(self):
        self.buy()
        self.bot.cycle([fill()], [order(size='40')], self.source)
        intent = self.broker.sent[-1]
        self.assertEqual((intent['kind'], intent['side'], intent['price'], intent['size']), ('limit', 'SELL', '0.8', '20.00'))
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.broker.cancelled, ['follower-2'])
    def test_source_order_changes_cancel_before_replacement(self):
        self.buy()
        self.bot.cycle([fill()], [order()], self.source)
        self.bot.cycle([fill()], [order(price='.9')], self.source)
        self.assertEqual(self.broker.cancelled, ['follower-2'])
        self.bot.cycle([fill()], [order(price='.9')], self.source)
        self.assertEqual(self.broker.sent[-1]['price'], '0.9')
    def test_limit_fill_is_not_copied_again_as_market_sell(self):
        self.buy()
        self.bot.cycle([fill()], [order()], self.source)
        sold = fill('source-sell-fill', 'SELL', '40', 'sell1', NOW + 2)
        self.source.positions['123'] = D('60')
        self.broker.confirmed.append(fill('follower-sell', 'SELL', '20', 'follower-2', NOW + 2))
        self.broker.positions['123'] = D('30')
        self.bot.cycle([fill(), sold], [order(matched='40')], self.source)
        self.assertEqual(len(self.broker.sent), 2)
    def test_source_fill_cancels_unfilled_mirror_then_catches_up(self):
        self.buy()
        self.bot.cycle([fill()], [order()], self.source)
        self.source.positions['123'] = D('60')
        trades = [fill(), fill('sell', 'SELL', '40', 'sell1', NOW + 2)]
        self.bot.cycle(trades, [order(matched='40')], self.source)
        self.assertEqual(self.broker.cancelled, ['follower-2'])
        self.bot.cycle(trades, [order(matched='40')], self.source)
        self.assertEqual(self.broker.sent[-1]['shares'], '20.00')

    def test_source_pending_fills_block_new_orders_but_not_cancellations(self):
        self.bot.cycle([fill()], [], self.source, source_pending=True)
        self.assertEqual(self.broker.sent, [])
        self.buy()
        self.bot.cycle([fill()], [order()], self.source)
        self.bot.cycle([fill()], [], self.source, source_pending=True)
        self.assertEqual(self.broker.cancelled, ['follower-2'])

    def test_follower_limit_filled_ahead_of_source_is_not_sold_twice(self):
        self.buy()
        self.bot.cycle([fill()], [order()], self.source)
        self.broker.confirmed.append(fill('follower-full-sell','SELL','50','follower-2',NOW+2))
        self.broker.positions['123']=D('0')
        self.source.positions['123']=D('60')
        first=fill('sell-first','SELL','40','sell1',NOW+2)
        self.bot.cycle([fill(),first],[order(matched='40')],self.source)
        self.source.positions['123']=D('0')
        second=fill('sell-rest','SELL','60','sell1',NOW+3)
        second.source_before=D('60')
        self.bot.cycle([fill(),first,second],[],self.source) # cancel the now closed source order
        self.bot.cycle([fill(),first,second],[],self.source)
        self.assertEqual(len(self.broker.sent),2)
        self.assertEqual(self.db.credit('123'),D('0'))

    def test_old_limit_orders_are_not_adopted(self):
        self.buy()
        self.bot.cycle([fill()], [order(created=NOW - 1)], self.source)
        self.assertEqual(len(self.broker.sent), 1)
    def non_sport(self):
        self.broker.markets['123'] = {'title': 'Xi Jinping out before 2027?', 'outcome': 'Yes', 'sport': False}
    def test_non_sports_buy_waits_for_approval_then_buys(self):
        self.non_sport()
        self.bot.cycle([fill()], [], self.source)
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.broker.sent, [])
        approval = self.db.db.execute('SELECT * FROM approvals').fetchone()
        self.assertEqual((approval['state'], approval['amount']), ('waiting', '50.00'))
        notice = self.db.db.execute("SELECT * FROM notices WHERE id='approval:1'").fetchone()
        self.assertIn('approve:1', notice['markup'])
        self.db.db.execute("UPDATE approvals SET state='approved'")
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.broker.sent[0]['amount'], '50.00')
        self.assertEqual(tuple(self.db.db.execute('SELECT state, settled FROM approvals').fetchone()), ('done', 1))
        self.assertIn('Approved by you', self.db.db.execute('SELECT note FROM operations').fetchone()[0])
    def test_declined_or_expired_approvals_skip_the_bet(self):
        self.non_sport()
        self.bot.cycle([fill()], [], self.source)
        self.db.db.execute("UPDATE approvals SET state='declined'")
        self.bot.cycle([fill()], [], self.source)
        self.assertTrue(self.db.seen('buy1'))
        self.bot.cycle([fill('late', order='other', timestamp=NOW + 2)], [], self.source)
        self.db.db.execute("UPDATE approvals SET deadline=0 WHERE order_id='other'")
        self.bot.cycle([fill('late', order='other', timestamp=NOW + 2)], [], self.source)
        self.assertTrue(self.db.seen('late'))
        self.assertEqual(self.broker.sent, [])
        states = [r[0] for r in self.db.db.execute('SELECT state FROM approvals ORDER BY id')]
        self.assertEqual(states, ['declined', 'expired'])
    def test_source_exit_cancels_a_waiting_approval(self):
        self.non_sport()
        self.bot.cycle([fill()], [], self.source)
        self.bot.cycle([fill(), fill('sell', 'SELL', '100', 'market-sell', NOW + 2)], [], self.source)
        self.assertEqual(self.broker.sent, [])
        self.assertEqual(self.db.db.execute('SELECT state FROM approvals').fetchone()[0], 'cancelled')
        self.assertTrue(self.db.seen('buy1') and self.db.seen('sell'))
    def test_sports_buys_never_wait_for_approval(self):
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(len(self.broker.sent), 1)
        self.assertEqual(self.db.db.execute('SELECT COUNT(*) FROM approvals').fetchone()[0], 0)
    def test_ambiguous_submission_is_never_resent_while_it_is_checked(self):
        self.broker.fail = True
        self.bot.cycle([fill()], [], self.source)
        self.broker.fail = False
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(len(self.broker.sent), 1)
        self.assertEqual(self.db.operations()[0]['state'], 'pending')
        self.assertFalse(self.db.seen('buy1'))
    def test_ambiguous_submission_found_in_history_is_adopted(self):
        self.broker.fail = True
        self.bot.cycle([fill()], [], self.source)
        self.broker.fail = False
        self.broker.found = [('real-order', False)]
        self.bot.cycle([fill()], [], self.source)
        row = self.db.operations()[0]
        self.assertEqual((row['state'], row['follower_id']), ('accepted', 'real-order'))
        self.assertTrue(self.db.seen('buy1'))
        self.assertIn('went through', self.db.db.execute("SELECT text FROM notices WHERE id='resolved:1'").fetchone()[0])
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(len(self.broker.sent), 1)
    def test_ambiguous_submission_missing_after_grace_is_retried(self):
        import copy_bot
        from unittest.mock import patch
        self.broker.fail = True
        self.bot.cycle([fill()], [], self.source)
        self.broker.fail = False
        with patch.object(copy_bot, 'PENDING_GRACE_SECONDS', 0):
            self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.db.operations()[0]['state'], 'rejected')
        self.assertIn('not placed', self.db.db.execute("SELECT text FROM notices WHERE id='resolved:1'").fetchone()[0])
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(len(self.broker.sent), 2)
        self.assertTrue(self.db.seen('buy1'))
    def test_ambiguous_submission_matching_several_orders_stops(self):
        self.broker.fail = True
        self.bot.cycle([fill()], [], self.source)
        self.broker.found = [('a', False), ('b', False)]
        with self.assertRaises(Halt):
            self.bot.cycle([fill()], [], self.source)
    def test_rate_limited_buy_is_retried_shortly_then_skipped(self):
        import copy_bot
        from unittest.mock import patch
        from polymarket.errors import RequestRejectedError
        self.broker.raise_on_post = RequestRejectedError('slow down', status=429)
        self.bot.cycle([fill()], [], self.source)
        self.assertFalse(self.db.seen('buy1'))
        with patch.object(copy_bot, 'BUY_RETRY_SECONDS', -10**10):
            self.bot.cycle([fill()], [], self.source)
        self.assertTrue(self.db.seen('buy1'))
        self.assertIn('RATE_LIMITED', self.db.db.execute("SELECT text FROM notices WHERE id='skip:buy1'").fetchone()[0])
        self.assertEqual(len(self.broker.sent), 2)
    def test_unknown_market_waits_before_asking_for_approval(self):
        import copy_bot
        from unittest.mock import patch
        self.broker.markets['123'] = {'title': None, 'outcome': None, 'sport': False, 'unknown': True}
        self.bot.cycle([fill()], [], self.source)
        self.assertIsNone(self.db.db.execute('SELECT 1 FROM approvals').fetchone())
        with patch.object(copy_bot, 'LOOKUP_GRACE_SECONDS', -10**10):
            self.bot.cycle([fill()], [], self.source)
        self.assertIsNotNone(self.db.db.execute('SELECT 1 FROM approvals').fetchone())
        self.assertEqual(len(self.broker.sent), 0)
    def test_mirror_closed_on_polymarket_is_retired_and_not_placed_again(self):
        self.buy()
        self.bot.cycle([fill()], [order(size='40')], self.source)
        mirror = [r for r in self.db.operations() if r['active']][0]['follower_id']
        sent = len(self.broker.sent)
        self.broker.open_ids = set()
        self.broker.statuses = {mirror: 'CANCELED'}
        for _ in range(2):
            self.bot.cycle([fill()], [order(size='40')], self.source)
        self.assertEqual([r for r in self.db.operations() if r['active']], [])
        self.assertEqual(len(self.broker.sent), sent)
        self.assertIsNotNone(self.db.db.execute("SELECT 1 FROM notices WHERE id LIKE 'mirror-closed:%'").fetchone())
    def test_mirror_not_yet_listed_but_live_is_kept(self):
        self.buy()
        self.bot.cycle([fill()], [order(size='40')], self.source)
        self.broker.open_ids = set()
        self.bot.cycle([fill()], [order(size='40')], self.source)
        self.assertEqual(len([r for r in self.db.operations() if r['active']]), 1)
    def test_filled_mirror_is_retired_silently(self):
        self.buy()
        self.bot.cycle([fill()], [order(size='40')], self.source)
        mirror = [r for r in self.db.operations() if r['active']][0]['follower_id']
        self.broker.open_ids = set()
        self.broker.statuses = {mirror: 'MATCHED'}
        self.bot.cycle([fill()], [order(size='40')], self.source)
        self.assertEqual([r for r in self.db.operations() if r['active']], [])
        self.assertIsNone(self.db.db.execute("SELECT 1 FROM notices WHERE id LIKE 'mirror-closed:%'").fetchone())
    def test_market_sell_killed_after_matching_delay_is_retried(self):
        self.buy()
        sale = fill('sell', 'SELL', '100', 'market-sell', NOW + 2)
        self.bot.cycle([fill(), sale], [], self.source)
        self.assertTrue(self.db.seen('sell'))
        killed = self.db.operations()[-1]['follower_id']
        self.broker.unsettled = lambda ids, done, problems: problems.append(('unfilled', killed)) or done.update(ids) or False
        self.bot.cycle([fill(), sale], [], self.source)
        self.assertFalse(self.db.seen('sell'))
        self.assertEqual(self.db.operations()[-1]['state'], 'rejected')
        self.assertIsNotNone(self.db.db.execute("SELECT 1 FROM notices WHERE id LIKE 'sell-retry:sell:%'").fetchone())
    def test_rejected_buy_is_skipped_with_a_reason_and_copying_continues(self):
        self.broker.rejected = True
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.db.operations()[0]['state'], 'rejected')
        self.assertTrue(self.db.seen('buy1'))
        self.assertIn('INSUFFICIENT_BALANCE', self.db.db.execute("SELECT text FROM notices WHERE id='skip:buy1'").fetchone()[0])
        self.broker.rejected = False
        self.assertEqual(len(self.broker.sent), copy_bot.FEE_RETRIES + 1)  # a balance refusal is retried with a bigger fee reserve
        self.bot.cycle([fill(), fill('next', order='next-order', timestamp=NOW + 2)], [], self.source)
        self.assertEqual(len(self.broker.sent), copy_bot.FEE_RETRIES + 2)
    def test_limit_mirror_below_market_minimum_is_skipped_then_exit_is_followed(self):
        self.buy()
        self.broker.minimum = D('25')
        self.bot.cycle([fill()], [order(size='40')], self.source)  # 20 shares < 25-share minimum
        self.assertEqual(len(self.broker.sent), 1)
        self.assertIn('minimum', self.db.db.execute("SELECT text FROM notices WHERE id='below-minimum:sell1'").fetchone()[0])
        self.bot.cycle([fill()], [order(size='40')], self.source)
        self.assertEqual(len(self.broker.sent), 1)
        sale = fill('sell', 'SELL', '40', 'sell1', NOW + 2)
        self.bot.cycle([fill(), sale], [], self.source)
        self.assertEqual((self.broker.sent[-1]['kind'], self.broker.sent[-1]['shares']), ('market', '20.00'))
    def test_exchange_rejected_limit_mirror_continues_and_is_not_retried(self):
        from polymarket.errors import RequestRejectedError
        self.buy()
        self.broker.raise_on_post = RequestRejectedError('size below minimum', status=400, code='INVALID_ORDER_MIN_SIZE')
        self.bot.cycle([fill()], [order(size='40')], self.source)
        operation = self.db.operations()[-1]
        self.assertEqual((operation['state'], operation['source_order']), ('rejected', 'sell1'))
        self.assertIn('INVALID_ORDER_MIN_SIZE', operation['error'])
        self.broker.raise_on_post = None
        self.bot.cycle([fill()], [order(size='40')], self.source)
        self.assertEqual(len(self.broker.sent), 2)
        sale = fill('sell', 'SELL', '40', 'sell1', NOW + 2)
        self.bot.cycle([fill(), sale], [], self.source)
        self.assertEqual((self.broker.sent[-1]['kind'], self.broker.sent[-1]['shares']), ('market', '20.00'))
    def test_http_rejected_buy_is_skipped_but_refused_credentials_stop(self):
        from polymarket.errors import RequestRejectedError
        self.broker.raise_on_post = RequestRejectedError('fok', status=400, code="order couldn't be fully filled. FOK orders are fully filled or killed.")
        self.bot.cycle([fill()], [], self.source)
        self.assertTrue(self.db.seen('buy1'))
        self.assertIn('NOT_FILLED', self.db.db.execute("SELECT text FROM notices WHERE id='skip:buy1'").fetchone()[0])
        self.broker.raise_on_post = RequestRejectedError('unauthorized', status=401)
        with self.assertRaises(Halt):
            self.bot.cycle([fill('next', order='next-order', timestamp=NOW + 2)], [], self.source)
    def sold_out(self):
        """Live case: Reem holds 31.979858 shares, its mirrored limit sold 31.97 and the source then sold out."""
        self.bot.cycle([fill('b', size='63.959716', price='.5', order='buy-order')], [], self.source)
        self.broker.confirmed = [fill('fb', size='31.979858', order='follower-1', price='.894')]
        self.broker.positions = {'123': D('31.979858')}
        self.source.positions['123'] = D('112.35')
        self.bot.cycle([fill('b', size='63.959716', order='buy-order')], [order('lim', price='.88', size='112.35')], self.source)
        self.assertEqual(self.broker.sent[-1]['size'], '31.97')  # two-decimal exchange size
        self.broker.confirmed.append(fill('fs', 'SELL', '31.97', 'follower-2', NOW + 3, price='.88'))
        self.broker.positions['123'] = D('0.009858')
        sale = fill('s', 'SELL', '112.35', 'lim', NOW + 3, price='.88')
        sale.source_before = D('112.35')
        return sale
    def test_dust_left_after_a_mirrored_sale_does_not_send_an_impossible_order(self):
        sale = self.sold_out()
        sent = len(self.broker.sent)
        for _ in range(2):  # the first cycle retires the finished mirror, the next handles the sale
            self.bot.cycle([fill('b', size='63.959716', order='buy-order'), sale], [], self.source)
        self.assertEqual(len(self.broker.sent), sent)
        self.assertTrue(self.db.seen('s'))
        # Reem's own sell order covered the sale: it was reported once, as Sold, and nothing else.
        self.assertIn('Sold', self.db.db.execute("SELECT text FROM notices WHERE id='fill:fs'").fetchone()[0])
        self.assertIsNone(self.db.db.execute("SELECT 1 FROM notices WHERE id='covered:s'").fetchone())
    def test_market_sell_is_rounded_to_exchange_size(self):
        self.buy()
        self.broker.positions['123'] = D('50.004')
        self.broker.confirmed[0].shares = D('50.004')
        sale = fill('sell', 'SELL', '100', 'market-sell', NOW + 2)
        self.bot.cycle([fill(), sale], [], self.source)
        self.assertEqual(self.broker.sent[-1]['shares'], '50.00')
    def test_sell_without_liquidity_is_retried_then_reported(self):
        import copy_bot
        from unittest.mock import patch
        self.buy()
        self.broker.rejected = True
        self.broker.post = lambda intent: (self.broker.sent.append(intent), NS(ok=False, code='fok_not_filled', message='no liquidity'))[1]
        sale = fill('sell', 'SELL', '100', 'market-sell', NOW + 2)
        with patch.object(copy_bot, 'SELL_RETRY_SECONDS', 0):
            for _ in range(copy_bot.SELL_ATTEMPTS - 1):
                self.bot.cycle([fill(), sale], [], self.source)
                self.assertFalse(self.db.seen('sell'))
            self.assertIn('trying again', self.db.db.execute("SELECT text FROM notices WHERE id='sell-retry:sell'").fetchone()[0])
            self.bot.cycle([fill(), sale], [], self.source)
        self.assertTrue(self.db.seen('sell'))
        self.assertEqual(len(self.broker.sent), 1 + copy_bot.SELL_ATTEMPTS)
        self.assertIn('Sell them on Polymarket', self.db.db.execute("SELECT text FROM notices WHERE id='sell-failed:sell'").fetchone()[0])
    def test_sell_retries_wait_between_attempts(self):
        self.buy()
        self.broker.post = lambda intent: (self.broker.sent.append(intent), NS(ok=False, code='fok_not_filled', message=''))[1]
        sale = fill('sell', 'SELL', '100', 'market-sell', NOW + 2)
        self.bot.cycle([fill(), sale], [], self.source)
        self.bot.cycle([fill(), sale], [], self.source)
        self.assertEqual(len(self.broker.sent), 2)  # buy + one sell attempt; the retry waits
    def test_permanent_sell_refusal_is_reported_at_once(self):
        from polymarket.errors import RequestRejectedError
        self.buy()
        self.broker.raise_on_post = RequestRejectedError('invalid maker amount', status=400)
        sale = fill('sell', 'SELL', '100', 'market-sell', NOW + 2)
        self.bot.cycle([fill(), sale], [], self.source)
        self.assertTrue(self.db.seen('sell'))
        self.assertIn('minimum', self.db.db.execute("SELECT text FROM notices WHERE id='sell-failed:sell'").fetchone()[0])
    def test_closed_market_sell_is_reported_without_stopping(self):
        from copy_bot import SkipBuy
        from unittest.mock import patch
        self.buy()
        sale = fill('sell', 'SELL', '100', 'market-sell', NOW + 2)
        with patch.object(self.broker, 'prepare', side_effect=SkipBuy('This market is closed for trading.')):
            self.bot.cycle([fill(), sale], [], self.source)
        self.assertTrue(self.db.seen('sell'))
        self.assertIn('closed', self.db.db.execute("SELECT text FROM notices WHERE id='sell-failed:sell'").fetchone()[0])
    def test_own_open_sell_order_blocks_the_copy_with_a_message(self):
        self.buy()
        self.broker.reserved = {'123': D('45')}
        sale = fill('sell', 'SELL', '100', 'market-sell', NOW + 2)
        self.bot.cycle([fill(), sale], [], self.source)
        self.assertTrue(self.db.seen('sell'))
        self.assertIsNotNone(self.db.db.execute("SELECT 1 FROM notices WHERE id='blocked:sell'").fetchone())
    def test_unconfirmed_cancel_keeps_the_mirror_and_retries(self):
        self.buy()
        self.bot.cycle([fill()], [order(size='40')], self.source)
        self.broker.cancel = lambda order_id: False
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(len([r for r in self.db.operations() if r['active']]), 1)
        self.assertIsNotNone(self.db.db.execute("SELECT 1 FROM notices WHERE id LIKE 'cancel-pending:%'").fetchone())
    def test_settlement_problems_are_reported_once_without_stopping(self):
        self.buy()
        self.broker.unsettled = lambda ids, done, problems: problems.extend([('failed', 'follower-1'), ('unfilled', 'follower-1')]) or False
        self.bot.cycle([fill(), fill('next', order='next-order', timestamp=NOW + 2)], [], self.source)
        self.bot.cycle([fill(), fill('next', order='next-order', timestamp=NOW + 2)], [], self.source)
        texts = [r[0] for r in self.db.db.execute("SELECT text FROM notices WHERE id LIKE 'failed:%' OR id LIKE 'unfilled:%'")]
        self.assertEqual(len(texts), 2)
        self.assertEqual(len(self.broker.sent), 2)
    def test_reconciled_orders_are_not_looked_up_again(self):
        self.buy()
        seen = []
        def unsettled(ids, done, problems):
            seen.append(set(ids))
            done.update(ids)
            return False
        self.broker.unsettled = unsettled
        self.bot.cycle([fill()], [], self.source)
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(seen, [{'follower-1'}, set()])
    def test_server_error_on_submission_stays_unknown(self):
        from polymarket.errors import RequestRejectedError
        self.broker.raise_on_post = RequestRejectedError('gateway timeout', status=504)
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.db.operations()[0]['state'], 'pending')
        self.broker.raise_on_post = None
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(len(self.broker.sent), 1)
    def test_different_wallets_cannot_reuse_state(self):
        with self.assertRaises(Halt):
            Store(Path(self.tmp.name) / 'state.db', '0x' + '3' * 40, '0x' + '2' * 40, NOW)
    def test_follower_unsettled_fills_delay_new_orders(self):
        self.broker.unsettled = lambda ids, *rest: True
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.broker.sent, [])
    def test_multiple_sells_use_source_position_before_each_fill(self):
        self.buy()
        self.source.positions['123'] = D('0')
        trades = [fill(), fill('s1', 'SELL', '40', 's1', NOW + 2), fill('s2', 'SELL', '60', 's2', NOW + 3)]
        self.bot.cycle(trades, [], self.source)
        self.assertEqual(self.broker.sent[-1]['shares'], '20.00')

class LazyReadTests(unittest.TestCase):
    """Balances are read from the chain only when a decision needs them, and a failed read changes nothing."""
    setUp = CopyTests.setUp
    tearDown = CopyTests.tearDown
    buy = CopyTests.buy
    def lazy(self):
        from copy_bot import Account, Balances
        self.reads, self.source_reads, self.position_error = [], [], None
        def cash():
            self.reads.append('cash')
            return self.broker.cash
        def position(asset):
            self.reads.append(asset)
            if self.position_error is not None:
                raise self.position_error
            return self.broker.positions.get(asset, D(0))
        def source_position(asset):
            self.source_reads.append(asset)
            return D('100')
        self.broker.snapshot = lambda: Account(cash, D(0), position)
        self.source = NS(positions=Balances(source_position))
    def test_idle_cycle_and_unowned_sell_order_read_no_balances(self):
        self.lazy()
        self.bot.cycle([], [], self.source)
        self.bot.cycle([], [order()], self.source)  # Nothing bought in this market: nothing to mirror.
        self.assertEqual((self.reads, self.source_reads, self.broker.sent), ([], [], []))
    def test_buy_reads_cash_once_and_no_share_balance(self):
        self.lazy()
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.broker.sent[0]['amount'], '50.00')
        self.assertEqual(self.reads, ['cash'])
    def test_buy_without_enough_cash_is_still_skipped(self):
        self.lazy()
        self.broker.cash = D('0.50')
        self.bot.cycle([fill()], [], self.source)
        self.assertEqual(self.broker.sent, [])
        self.assertTrue(self.db.seen('buy1'))
        self.assertIn('Not enough cash', self.db.db.execute("SELECT text FROM notices WHERE id='skip:buy1'").fetchone()[0])
    def test_sell_in_a_market_never_bought_reads_no_balance(self):
        self.lazy()
        self.bot.cycle([fill('sale', 'SELL', '10', 'source-sale', NOW + 2)], [], self.source)
        self.assertEqual(self.reads, [])
        self.assertTrue(self.db.seen('sale'))
        self.assertIn('nothing to sell', self.db.db.execute("SELECT text FROM notices WHERE id='skip:sale'").fetchone()[0])
    def test_failed_balance_read_leaves_sale_and_waiting_approval_untouched(self):
        from copy_bot import Retry
        self.lazy()
        self.buy()  # 50 copied shares
        self.broker.markets['123'] = {'title': 'Xi Jinping out before 2027?', 'outcome': 'Yes', 'sport': False}
        second = fill('buy2', order='second-buy', timestamp=NOW + 2)
        sale = fill('sale', 'SELL', '50', 'source-sale', NOW + 3)
        self.bot.cycle([fill(), second], [], self.source)
        self.assertEqual(self.db.db.execute('SELECT state FROM approvals').fetchone()[0], 'waiting')
        notices = self.db.db.execute('SELECT COUNT(*) FROM notices').fetchone()[0]
        self.position_error = Retry('Polygon eth_call failed')
        with self.assertRaises(Retry):
            self.bot.cycle([fill(), second, sale], [], self.source)
        self.assertEqual(self.db.db.execute('SELECT state, settled FROM approvals').fetchone()[:], ('waiting', 0))
        self.assertFalse(self.db.seen('sale') or self.db.seen('buy2'))
        self.assertEqual(self.db.db.execute('SELECT COUNT(*) FROM notices').fetchone()[0], notices)
        self.position_error = None
        self.bot.cycle([fill(), second, sale], [], self.source)
        self.assertEqual(self.db.db.execute('SELECT state FROM approvals').fetchone()[0], 'cancelled')
        self.assertEqual((self.broker.sent[-1]['side'], self.broker.sent[-1]['shares']), ('SELL', '25.00'))
        self.assertIsNone(self.db.db.execute("SELECT 1 FROM notices WHERE id='skip:sale'").fetchone())
    def test_sell_order_mirror_reads_each_balance_once(self):
        self.lazy()
        self.buy()
        self.reads.clear()
        self.bot.cycle([fill()], [order()], self.source)
        self.assertEqual(self.broker.sent[-1]['kind'], 'limit')
        self.assertEqual((self.reads, self.source_reads), (['123'], ['123']))
    def test_balances_are_read_once_per_cycle(self):
        from copy_bot import Balances
        calls = []
        balances = Balances(lambda asset: calls.append(asset) or D('5'))
        self.assertEqual((balances.get('7'), balances.get(7), balances.get('8', D(0))), (D('5'), D('5'), D('5')))
        self.assertEqual(calls, ['7', '8'])
    def test_refreshed_cycle_does_not_read_fills_again(self):
        calls = []
        self.broker.fills = lambda start: calls.append(start) or []
        self.bot.cycle([], [], self.source, refreshed=True)
        self.assertEqual(calls, [])
        self.bot.cycle([], [], self.source)
        self.assertEqual(calls, [NOW])


class SourceTests(unittest.TestCase):
    def test_maker_trade_uses_own_side_asset_and_size_not_taker_values(self):
        maker = NS(order_id='our-sell', asset_id='456', maker_address=WALLET, side='SELL', matched_amount=D('4'), price=D('.7'))
        other = NS(order_id='other', asset_id='123', maker_address='0x'+'9'*40, side='BUY', matched_amount=D('100'), price=D('.3'))
        trade = NS(id='trade', trader_side='MAKER', status='CONFIRMED', maker_orders=[maker, other],
                   asset_id='123', side='BUY', size=D('104'), price=D('.3'), matched_at=datetime.fromtimestamp(NOW, timezone.utc))
        rows = source_fills([trade], WALLET)
        self.assertEqual([(r.side, r.asset, r.shares, r.order_id) for r in rows], [('SELL', '456', D('4'), 'our-sell')])
        trade.status='FAILED'
        self.assertEqual(source_fills([trade], WALLET), [])

if __name__ == '__main__':
    unittest.main()
