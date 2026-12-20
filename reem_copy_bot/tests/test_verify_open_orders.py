"""scripts/verify_open_orders.py: the read-only live check of the open-order shortcut, on simulated data."""
import importlib.util
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('verify_open_orders', Path(__file__).resolve().parent.parent / 'scripts' / 'verify_open_orders.py')
verify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify)

REEM = '0x' + '2' * 40


def order(order_id, status='LIVE', matched='0', size='30'):
    return NS(id=order_id, status=status, size_matched=D(matched), original_size=D(size), order_type='GTC',
              price=D('.8'), side='SELL', asset_id='123')


def taker(order_id, size):
    return NS(id='t-' + order_id, status='CONFIRMED', matched_at=datetime.now(timezone.utc), trader_side='TAKER',
              taker_order_id=order_id, asset_id='123', side='SELL', size=D(size), price=D('.8'), maker_orders=(),
              transaction_hash=None)


class VerifyScriptTests(unittest.TestCase):
    def check(self, listed, fetched, trades=()):
        lines = []
        client = NS(get_order=lambda order_id: fetched[order_id])
        reader = NS(trades=lambda start: ([], list(trades)), orders=lambda: list(listed))
        return verify.run(client, reader, REEM, out=lines.append), '\n'.join(lines)

    def test_matching_orders_pass(self):
        resting, partly = order('a' * 20), order('b' * 20, matched='10')
        code, text = self.check([resting, partly], {resting.id: resting, partly.id: partly}, [taker(partly.id, '10')])
        self.assertEqual(code, 0)
        self.assertIn('2 of 2 orders agree', text)
        self.assertIn('aaaaaa…aaaa', text)  # order IDs are shortened
        self.assertNotIn('a' * 20, text)

    def test_a_field_difference_fails(self):
        listed = order('a' * 20)
        code, text = self.check([listed], {listed.id: order('a' * 20, matched='5')})
        self.assertEqual(code, 1)
        self.assertIn('differ in size_matched', text)

    def test_a_decision_difference_fails(self):
        # The list says LIVE with nothing new, get_order says it is DELAYED: the shortcut would skip a wait.
        listed = order('a' * 20)
        code, text = self.check([listed], {listed.id: order('a' * 20, status='DELAYED')})
        self.assertEqual(code, 1)
        self.assertIn('list (False', text)

    def test_no_open_orders_is_not_a_failure(self):
        code, text = self.check([], {})
        self.assertEqual(code, 0)
        self.assertIn('Nothing to compare', text)

    def test_missing_keys_stop_before_connecting(self):
        with patch.dict('os.environ', {'REEM_WALLET_ADDRESS': '', 'REEM_PRIVATE_KEY': ''}), \
             patch('dotenv.load_dotenv'), patch('polymarket.SecureClient.create') as create:
            self.assertEqual(verify.main(['--env', __file__]), 2)
        create.assert_not_called()

    def test_missing_env_file_stops_before_connecting(self):
        with patch('polymarket.SecureClient.create') as create, patch('builtins.print') as printed:
            self.assertEqual(verify.main(['--env', '/no/such/.env']), 2)
        create.assert_not_called()
        self.assertIn('No .env at', str(printed.call_args_list))

    def test_connection_error_text_is_never_printed(self):
        with patch.dict('os.environ', {'REEM_WALLET_ADDRESS': REEM, 'REEM_PRIVATE_KEY': 'k'}), \
             patch('dotenv.load_dotenv'), \
             patch('polymarket.SecureClient.create', side_effect=RuntimeError('https://x/?secret=hunter2')), \
             patch('builtins.print') as printed:
            self.assertEqual(verify.main(['--env', __file__]), 2)
        self.assertNotIn('hunter2', str(printed.call_args_list))


if __name__ == '__main__':
    unittest.main()
