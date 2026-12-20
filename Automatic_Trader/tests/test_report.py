import unittest
from datetime import date, datetime
from decimal import Decimal as D

import report
from store import Store

DAY = date(2026, 12, 10)
ZONE = report.ZONE


def at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZONE).timestamp()


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)

    def add(self, pid, day, hour, status, net=None, exit_price=None, line=5.5, entry='0.84', held=18, league='Europa League',
            title='RSC Anderlecht vs. TSG 1899 Hoffenheim - More Markets'):
        entry_ts = at(day, hour, 14)
        with self.store.db:
            self.store.db.execute(
                '''INSERT INTO positions (position_id, match_id, title, league, token_id, line, alert_price, status, entry_price,
                   shares, usdc_invested, entry_fee_usdc, entry_ts, exit_price, exit_ts, net_pnl_usdc, created)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (pid, 'm' + pid, title, league, 't' + pid, line, entry, status, entry, '100', '84', '0.5', entry_ts, exit_price,
                 None if net is None else entry_ts + held * 60, net, entry_ts))

    def test_day_report_lines_results_and_totals(self):
        self.add('a', DAY, 20, 'TP_FILLED', net='12.40', exit_price='0.95')
        self.add('b', DAY, 21, 'SL_FILLED', net='-51.20', exit_price='0.39', line=6.5, entry='0.88', held=30)
        self.add('c', DAY, 22, 'OPEN', line=7.5, entry='0.86')
        text = report.build_report(self.store, DAY)
        self.assertIn('Thu 10 Dec', text)
        self.assertIn('🏆 <b>Europa League</b>', text)
        self.assertIn('⚽ RSC Anderlecht vs. TSG 1899 Hoffenheim', text)
        self.assertNotIn('More Markets', text)
        self.assertIn('20:14 U5.5 @ 84¢ → ✅ +$12.40 · 🎯 95¢ (+18 min)', text)
        self.assertIn('21:14 U6.5 @ 88¢ → 🛡️ −$51.20 · stop 39¢ (+30 min)', text)
        self.assertIn('22:14 U7.5 @ 86¢ → ⏳', text)
        self.assertIn('\n1 won · 1 lost · 1 pending\n', text)
        self.assertNotIn('💵', text)  # no Net summary under the day's lines

    def test_settlement_results(self):
        self.add('w', DAY, 19, 'SETTLED_WIN', net='17.00', exit_price='1')
        self.add('l', DAY, 20, 'SETTLED_LOSS', net='-100.50', exit_price='0', line=6.5)
        text = report.build_report(self.store, DAY)
        self.assertIn('✅ +$17.00 · 🏁 settled', text)
        self.assertIn('❌ −$100.50', text)

    def test_seven_day_summary_lists_every_day_and_a_total(self):
        self.add('a', DAY, 20, 'TP_FILLED', net='12.00', exit_price='0.95')
        self.add('b', date(2026, 12, 8), 20, 'SL_FILLED', net='-50.00', exit_price='0.4')
        self.add('old', date(2026, 12, 3), 20, 'TP_FILLED', net='99.00', exit_price='0.95')  # outside the 7 days
        text = report.build_report(self.store, DAY)
        week = text.split('Last 7 days')[1]
        self.assertIn('Fri 04 Dec · no trades', week)
        self.assertIn('Tue 08 Dec · 1 trades · 0✅ 1❌ · −$50.00', week)
        self.assertIn('Thu 10 Dec · 1 trades · 1✅ 0❌ · +$12.00', week)
        self.assertIn('Total 2 trades · win rate 50% · net −$38.00', week)
        self.assertNotIn('Thu 03 Dec', week)

    def test_no_positions_no_report(self):
        self.assertIsNone(report.build_report(self.store, DAY))

    def test_failed_entries_are_not_positions(self):
        with self.store.db:
            self.store.db.execute("INSERT INTO positions (position_id, match_id, token_id, line, alert_price, status, created)"
                                  " VALUES ('x','m','t',5.5,'0.84','CLOSED',?)", (at(DAY, 20),))
        self.assertIsNone(report.build_report(self.store, DAY))

    def test_day_boundaries_are_israel_midnight(self):
        self.add('late', DAY, 23, 'TP_FILLED', net='5', exit_price='0.95')
        self.assertIsNotNone(report.build_report(self.store, DAY))
        self.assertIsNone(report.build_report(self.store, date(2026, 12, 11)))


if __name__ == '__main__':
    unittest.main()
