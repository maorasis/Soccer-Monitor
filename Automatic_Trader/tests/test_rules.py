import unittest
from decimal import Decimal as D

import rules
from rules import Alert, MatchView, parse_book


def alert(line=5.5, price='0.84', ts=1000.0, repeat=False, title='Anderlecht vs. Hoffenheim'):
    return Alert(1, 'tok', 'cond', ts, title, 'League', line, D(price), '', rules.match_id_from_title(title), repeat)


def book(bids, asks, tick='0.01'):
    return parse_book({'bids': [{'price': p, 'size': s} for p, s in bids],
                       'asks': [{'price': p, 'size': s} for p, s in asks], 'tick_size': tick})


FRESH = MatchView(None, 0)


class MatchIdTests(unittest.TestCase):
    def test_same_match_gets_the_same_id_for_every_line_and_for_more_markets(self):
        a = rules.match_id_from_title('RSC Anderlecht vs. TSG 1899 Hoffenheim')
        b = rules.match_id_from_title('RSC Anderlecht vs. TSG 1899 Hoffenheim - More Markets')
        self.assertEqual(a, b)
        self.assertEqual(a, 'rsc-anderlecht_vs_tsg-1899-hoffenheim')

    def test_noise_words_and_accents_are_dropped(self):
        self.assertEqual(rules.match_id_from_title('FC Köln vs. 1. FC Union'), 'koln_vs_union')


class GateTests(unittest.TestCase):
    def decide(self, a, match=FRESH, open_positions=0, cash='500', now=1010.0):
        return rules.gate(a, match, rules.blacklist_trigger(a), open_positions, D(cash), now)

    def test_price_ranges_per_line(self):
        cases = [(5.5, '0.825', 'PASS'), (5.5, '0.850', 'PASS'), (5.5, '0.824', 'REJECT_PRICE'), (5.5, '0.851', 'REJECT_PRICE'),
                 (6.5, '0.830', 'PASS'), (6.5, '0.910', 'PASS'), (6.5, '0.829', 'REJECT_PRICE'), (7.5, '0.911', 'REJECT_PRICE'),
                 (8.5, '0.900', 'PASS'), (4.5, '0.850', 'REJECT_LINE')]
        for line, price, expected in cases:
            with self.subTest(line=line, price=price):
                self.assertEqual(self.decide(alert(line, price)), expected)

    def test_repeat_alerts_are_never_traded(self):
        self.assertEqual(self.decide(alert(repeat=True)), 'REJECT_REPEAT')

    def test_early_collapse_blacklists_and_blocks_later_lines(self):
        collapse = alert(5.5, '0.770')
        self.assertEqual(rules.blacklist_trigger(collapse), 'EARLY_COLLAPSE')
        self.assertIsNone(rules.blacklist_trigger(alert(5.5, '0.771')))
        self.assertEqual(self.decide(alert(6.5, '0.88'), MatchView('EARLY_COLLAPSE', 0)), 'REJECT_BLACKLIST')

    def test_there_is_no_rapid_velocity_rule_any_more(self):
        # A higher line right after an earlier alert is the signal the U5.5 wait looks for, not a reason to skip it.
        fast = alert(6.5, '0.88', ts=1000 + 60)
        self.assertIsNone(rules.blacklist_trigger(fast))
        self.assertEqual(self.decide(fast, now=1100), 'PASS')

    def test_only_a_u55_alert_waits_for_a_higher_line(self):
        self.assertTrue(rules.needs_wait(alert(5.5)))
        for line in (6.5, 7.5, 8.5):
            self.assertFalse(rules.needs_wait(alert(line, '0.88')))
        self.assertEqual(rules.WAIT_SECONDS, 600)
        self.assertEqual(rules.WAIT_ENTRY_RANGE, (D('0.825'), D('0.860')))

    def test_the_stop_loss_is_switched_off(self):
        self.assertFalse(rules.STOP_LOSS_ENABLED)

    def test_one_position_per_match_and_portfolio_limits(self):
        self.assertEqual(self.decide(alert(), MatchView(None, 1)), 'REJECT_ALREADY_TRADED')
        self.assertEqual(self.decide(alert(), open_positions=10), 'REJECT_PORTFOLIO')
        self.assertEqual(self.decide(alert(), cash='99.99'), 'REJECT_PORTFOLIO')
        self.assertEqual(self.decide(alert(), open_positions=9, cash='100'), 'PASS')

    def test_stale_alert_is_not_traded(self):
        self.assertEqual(self.decide(alert(ts=1000), now=1000 + rules.MAX_ALERT_AGE_SECONDS + 1), 'REJECT_STALE')


class BookTests(unittest.TestCase):
    def test_a_good_book_passes(self):
        check = rules.check_book(book([('0.83', 500)], [('0.84', 200), ('0.85', 100)]), alert(5.5, '0.84'))
        self.assertEqual((check.decision, check.best_ask, check.spread), ('OK', D('0.84'), D('0.01')))

    def test_empty_or_wide_book_is_suspended(self):
        self.assertEqual(rules.check_book(book([], [('0.84', 500)]), alert()).decision, 'SUSPENDED')
        self.assertEqual(rules.check_book(book([('0.70', 500)], [('0.84', 500)]), alert()).decision, 'SUSPENDED')

    def test_a_spread_up_to_five_cents_is_accepted_and_wider_is_suspended(self):
        self.assertEqual(rules.check_book(book([('0.79', 500)], [('0.84', 500)]), alert()).decision, 'OK')
        self.assertEqual(rules.check_book(book([('0.78', 500)], [('0.84', 500)]), alert()).decision, 'SUSPENDED')

    def test_ask_above_alert_plus_one_cent_or_line_maximum_is_skipped(self):
        self.assertEqual(rules.check_book(book([('0.85', 500)], [('0.86', 500)]), alert(5.5, '0.84')).decision, 'SKIP_PRICE_MOVED')
        # U5.5 never pays more than 85c even when the alert was at the top of the range.
        self.assertEqual(rules.max_entry_price(alert(5.5, '0.85')), D('0.850'))
        self.assertEqual(rules.max_entry_price(alert(6.5, '0.90')), D('0.910'))

    def test_a_waited_entry_needs_the_ask_inside_a_floor_and_a_cap(self):
        low, high = rules.WAIT_ENTRY_RANGE
        for ask, expected in (('0.824', 'SKIP_PRICE_MOVED'), ('0.825', 'OK'), ('0.860', 'OK'), ('0.870', 'SKIP_PRICE_MOVED')):
            with self.subTest(ask=ask):
                bk = book([(str(D(ask) - D('0.01')), 500)], [(ask, 500)])
                self.assertEqual(rules.check_book_at(bk, high, low).decision, expected)

    def test_there_is_no_depth_requirement(self):
        thin = book([('0.83', 500)], [('0.84', 1)])
        self.assertEqual(rules.check_book(thin, alert(5.5, '0.84')).decision, 'OK')


class ExitTests(unittest.TestCase):
    def test_take_profit_price_depends_on_entry(self):
        self.assertEqual(rules.tp_price_for(D('0.885')), D('0.950'))
        self.assertEqual(rules.tp_price_for(D('0.886')), D('0.945'))

    def test_stop_loss_window_and_guards(self):
        self.assertEqual(rules.sl_window(D('0.85')), (D('0.298'), D('0.468')))
        entry = D('0.85')
        self.assertTrue(rules.stop_loss_due(book([('0.40', 100)], [('0.43', 100)]), entry))
        self.assertFalse(rules.stop_loss_due(book([('0.60', 100)], [('0.62', 100)]), entry), 'above the window')
        self.assertFalse(rules.stop_loss_due(book([('0.25', 100)], [('0.27', 100)]), entry), 'deep gap: no panic sale')
        self.assertFalse(rules.stop_loss_due(book([('0.40', 100)], [('0.50', 100)]), entry), 'spread over 5c')
        self.assertFalse(rules.stop_loss_due(book([('0.40', 19)], [('0.42', 100)]), entry), 'thin bid')
        self.assertEqual(rules.stop_loss_sell_price(book([('0.40', 100)], [('0.42', 100)]), entry), D('0.39'))
        self.assertEqual(rules.stop_loss_sell_price(book([('0.30', 100)], [('0.32', 100)]), entry), D('0.298'))

    def test_settlement_hold_needs_an_hour_and_a_high_bid(self):
        high, low = book([('0.90', 100)], [('0.92', 100)]), book([('0.80', 100)], [('0.82', 100)])
        self.assertTrue(rules.settlement_hold_due(high, 3600))
        self.assertFalse(rules.settlement_hold_due(high, 3599))
        self.assertFalse(rules.settlement_hold_due(low, 4000))


if __name__ == '__main__':
    unittest.main()
