import unittest
from datetime import datetime
from decimal import Decimal as D

import views
from health import Health
from rules import parse_book
from report import ZONE
from store import Store


def book(bid, ask):
    return parse_book({'bids': [{'price': str(bid), 'size': '100'}], 'asks': [{'price': str(ask), 'size': '100'}], 'tick_size': '0.01'})


def trade(line, net, exit_type):
    return {'line': line, 'net_pnl_usdc': str(net), 'exit_type': exit_type}


class StatsTests(unittest.TestCase):
    def test_stats_totals_lines_and_exits(self):
        trades = [trade(5.5, '12', 'TP_95'), trade(5.5, '-50', 'SL_WINDOW'), trade(6.5, '17', 'SETTLEMENT_WIN'),
                  trade(6.5, '14', 'TP_945'), trade(7.5, '-100', 'SETTLEMENT_LOSS')]
        text = views.stats_text(trades, 'Last 7 days')
        self.assertIn('5 trades · 3 won · 2 lost · win rate 60%', text)
        self.assertIn('Net −$107.00', text)
        self.assertIn('Best +$17.00 · worst −$100.00', text)
        self.assertIn('U5.5 · 2 trades · 1✅ 1❌ · −$38.00', text)
        self.assertIn('🎯 Take profit · 2 · +$26.00', text, 'TP_95 and TP_945 are one line')
        self.assertIn('🛡️ Stop loss · 1 · −$50.00', text)

    def test_no_trades(self):
        self.assertIn('No closed trades', views.stats_text([], 'All time'))


class PositionsTests(unittest.TestCase):
    def position(self, **extra):
        row = dict(title='Anderlecht vs. Hoffenheim - More Markets', match_id='m', league='Europa League', line=5.5,
                   entry_price='0.84', shares='119.05', usdc_invested='100', status='OPEN', tp_target_price='0.950',
                   entry_ts=1000.0, token_id='t')
        row.update(extra)
        return row

    def test_live_bid_and_unrealized_result(self):
        text = views.positions_text([self.position()], {'t': book(0.88, 0.89)}, 1000 + 22 * 60)
        self.assertIn('Anderlecht vs. Hoffenheim · U5.5', text)
        self.assertIn('Bought 84¢ · bid 88¢ · +$4.76 unrealized', text)
        self.assertIn('🎯 sell order 95¢ · 22 min', text)

    def test_missing_book_and_settlement_hold(self):
        text = views.positions_text([self.position(status='HOLD_SETTLEMENT')], {}, 1000 + 3600)
        self.assertIn('bid unavailable', text)
        self.assertIn('holding to settlement', text)

    def test_no_positions(self):
        self.assertIn('No open positions', views.positions_text([], {}, 0))


class DecisionScreenTests(unittest.TestCase):
    def test_reasons_in_plain_language(self):
        store = Store(':memory:')
        self.addCleanup(store.close)
        alert = type('A', (), dict(ts=1_700_000_000.0, match_id='m', line=5.5, price=D('0.86'), title='A vs. B', league='L'))()
        store.log_alert(alert, 'REJECT_PRICE')
        store.log_alert(alert, 'SKIP_PRICE_MOVED', best_ask=D('0.88'))
        text = views.decisions_text(store.recent_decisions(15))
        self.assertIn('U5.5 @ 86¢ · A vs. B', text)
        self.assertIn('Alert price outside the allowed range', text)
        self.assertIn('(ask 88¢)', text)
        self.assertLess(text.index('already moved'), text.index('outside the allowed range'), 'newest first')


class HealthTests(unittest.TestCase):
    def test_states(self):
        clock = [1000.0]
        health = Health(lambda: clock[0])
        self.assertIn('⚪', health.line('Polymarket order books'))
        health.ok('Polymarket order books')
        clock[0] += 5
        self.assertIn('✅ Polymarket order books · OK 5 s ago', health.line('Polymarket order books'))
        health.fail('Polymarket order books', 'ReadTimeout')
        clock[0] += 70
        line = health.line('Polymarket order books')
        self.assertIn('❌', line)
        self.assertIn('ReadTimeout', line)
        self.assertIn('last OK 1 min ago', line)
        health.ok('Polymarket order books')
        self.assertIn('✅', health.line('Polymarket order books'))


class BalanceTests(unittest.TestCase):
    def test_balance_text(self):
        positions = [dict(usdc_invested='100'), dict(usdc_invested='50.5')]
        text = views.balance_text(D('842.10'), positions, 10, D('12.4'), D('-30'), D('57.2'))
        self.assertIn('USDC available: $842.10', text)
        self.assertIn('In open positions: $150.50 (2/10)', text)
        self.assertIn('Total: ≈ $992.60', text)
        self.assertIn('today +$12.40 · 7 days −$30.00 · all time +$57.20', text)

    def test_balance_unavailable(self):
        self.assertIn('unavailable', views.balance_text(None, [], 10, D(0), D(0), D(0)))


class HoursScreenTests(unittest.TestCase):
    def test_closed_window_shows_the_next_opening(self):
        now = datetime(2026, 12, 11, 9, 0, tzinfo=ZONE)
        text = views.hours_text(('14:00', '23:00'), now)
        self.assertIn('Status: Closed', text)
        self.assertIn('Next open: 2026-12-11 14:00', text)


if __name__ == '__main__':
    unittest.main()
