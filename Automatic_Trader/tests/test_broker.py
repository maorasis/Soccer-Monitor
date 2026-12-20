import unittest
from decimal import Decimal as D
from types import SimpleNamespace as NS

import httpx

from broker import Broker, OrderRejected, OutcomeUnknown


class Client:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.signed = response, error, []

    def create_market_order(self, **kwargs):
        self.signed.append(('market', kwargs))
        return 'signed'

    def create_limit_order(self, **kwargs):
        self.signed.append(('limit', kwargs))
        return 'signed'

    def post_order(self, signed):
        if self.error:
            raise self.error
        return self.response


def accepted(order_id='o1', making='100', taking='119.05'):
    return NS(ok=True, order_id=order_id, making_amount=D(making), taking_amount=D(taking))


_open = []


def broker(client, handler=None):
    http = httpx.Client(transport=httpx.MockTransport(handler or (lambda r: httpx.Response(200, json=[]))))
    _open.append(http)
    return Broker(client, http, '0x' + '1' * 40, 'http://rpc')


class BrokerTests(unittest.TestCase):
    def tearDown(self):
        while _open:
            _open.pop().close()

    def test_buy_is_a_fak_market_order_capped_at_the_tick_below_the_price(self):
        client = Client(accepted())
        fill = broker(client).buy_fak('tok', D(100), D('0.8449'), D('0.001'))
        self.assertEqual(client.signed[0][1], dict(asset_id='tok', side='BUY', amount='100', max_price='0.844', order_type='FAK'))
        self.assertEqual((fill.shares, fill.usdc), (D('119.05'), D(100)))

    def test_an_unfilled_fak_is_a_zero_fill_not_an_error(self):
        client = Client(NS(ok=False, code='fak_not_filled'))
        self.assertEqual(broker(client).buy_fak('tok', D(100), D('0.84'), D('0.01')).shares, 0)

    def test_take_profit_is_post_only_and_rounded_up_to_the_tick(self):
        client = Client(accepted('tp1'))
        order_id, price = broker(client).sell_post_only('tok', D('119.058'), D('0.945'), D('0.01'))
        self.assertEqual((order_id, price), ('tp1', D('0.95')))
        self.assertEqual(client.signed[0][1], dict(asset_id='tok', price='0.95', size='119.05', side='SELL', post_only=True))

    def test_a_crossing_post_only_is_reported_with_its_code(self):
        client = Client(NS(ok=False, code='post_only_would_cross'))
        with self.assertRaises(OrderRejected) as caught:
            broker(client).sell_post_only('tok', D(10), D('0.95'), D('0.01'))
        self.assertEqual(caught.exception.code, 'post_only_would_cross')

    def test_a_lost_connection_while_posting_is_an_unknown_outcome(self):
        client = Client(error=TimeoutError('read timed out'))
        with self.assertRaises(OutcomeUnknown):
            broker(client).buy_fak('tok', D(100), D('0.84'), D('0.01'))

    def test_stop_loss_sell_is_fak_with_a_price_floor(self):
        client = Client(accepted('s1', making='119.05', taking='46.4'))
        fill = broker(client).sell_fak('tok', D('119.05'), D('0.385'), D('0.01'))
        self.assertEqual(client.signed[0][1]['min_price'], '0.39')
        self.assertEqual((fill.shares, fill.usdc), (D('119.05'), D('46.4')))

    def test_reads_are_recorded_for_the_health_screen(self):
        from health import Health
        health = Health()
        good = Broker(Client(), httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[]))), 'w', 'r', health)
        bad = Broker(Client(), httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))), 'w', 'r', health)
        _open.extend([good.http, bad.http])
        good.books(['t'])
        self.assertIn('✅', health.line('Polymarket order books'))
        with self.assertRaises(httpx.HTTPStatusError):
            bad.books(['t'])
        self.assertIn('❌', health.line('Polymarket order books'))
        self.assertIn('HTTPStatusError', health.line('Polymarket order books'))

    def test_books_are_parsed_from_one_batch_request(self):
        seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(200, json=[{'asset_id': 'tok', 'bids': [{'price': '0.83', 'size': '10'}],
                                              'asks': [{'price': '0.84', 'size': '10'}], 'tick_size': '0.01'}])
        books = broker(Client(), handler).books(['tok'])
        self.assertEqual(books['tok'].spread, D('0.01'))
        self.assertEqual(len(seen), 1)


if __name__ == '__main__':
    unittest.main()
