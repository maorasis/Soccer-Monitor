import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace as NS

from health import Health
from menu import Menu
from settings import Settings
from store import Store

CHAT = 777


class FakeNotifier:
    token = 'token'

    def __init__(self):
        self.calls = []
        self.sent = []
        self.delivered = True

    def send(self, text, key=None, every=0):
        self.sent.append(text)
        return self.delivered

    def call(self, method, **data):
        self.calls.append((method, data))
        return {}

    def last(self, method):
        return next(data for name, data in reversed(self.calls) if name == method)

    def texts(self):
        return [d['text'] for name, d in self.calls if name in ('sendMessage', 'editMessageText')]


def message(text, chat=CHAT, bot=False):
    return {'update_id': 1, 'message': {'chat': {'id': chat, 'type': 'private'}, 'from': {'id': chat, 'is_bot': bot}, 'text': text}}


def press(data, chat=CHAT):
    return {'update_id': 2, 'callback_query': {'id': 'q', 'data': data, 'from': {'id': chat},
                                               'message': {'message_id': 9, 'chat': {'id': chat}}}}


class MenuTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.settings = Settings(self.store)
        self.notifier = FakeNotifier()
        self.menu = Menu(self.notifier, self.settings, self.store, CHAT,
                         clock=lambda: datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc))
        self.menu.debounce = 0

    def buttons(self, data):
        return [b['text'] for row in data['reply_markup']['inline_keyboard'] for b in row]

    def test_the_commands_button_is_registered_for_the_chat(self):
        self.menu.register_commands()
        commands = self.notifier.last('setMyCommands')['commands']
        self.assertEqual([c['command'] for c in commands], ['menu', 'cancel'])
        self.assertEqual(self.notifier.last('setChatMenuButton'),
                         {'chat_id': CHAT, 'menu_button': {'type': 'commands'}})

    def test_menu_command_shows_every_entry(self):
        self.menu.handle(message('/menu'))
        labels = self.buttons(self.notifier.last('sendMessage'))
        for wanted in ('📂 Positions', '💰 Balance', '📈 Stats', '🔍 Why No Trade?',
                       '⏸ Pause Trading', '💵 Bet Size · $100', '⚙️ Settings', '❌ Close'):
            self.assertIn(wanted, labels)
        for moved in ('📊 Status', '📅 Daily Report', '🏆 Markets · 12/21', '🕒 Trading Hours', '🔌 Health', '🔔 Send Test Notification'):
            self.assertNotIn(moved, labels)

    def test_settings_menu_holds_the_moved_entries_and_their_screens_go_back_to_it(self):
        self.menu.handle(press('menu_settings'))
        shown = self.notifier.last('editMessageText')
        self.assertIn('Settings', shown['text'])
        labels = self.buttons(shown)
        for wanted in ('📊 Status', '📅 Daily Report', '🏆 Markets · 12/21', '🕒 Trading Hours', '🔌 Health',
                       '🔔 Send Test Notification', '⬅️ Back to Main Menu'):
            self.assertIn(wanted, labels)
        for data in ('menu_status', 'menu_report', 'menu_markets', 'menu_hours', 'menu_health'):
            self.menu.handle(press(data))
            back = self.notifier.last('editMessageText')['reply_markup']['inline_keyboard'][-1][0]
            self.assertEqual(back['callback_data'], 'menu_settings', data)

    def test_a_button_pressed_twice_at_once_runs_once(self):
        self.menu.debounce = 5
        self.menu.handle(press('toggle_pause'))
        self.menu.handle(press('toggle_pause'))
        self.assertTrue(self.settings.paused, 'the second press was dropped, not toggled back')

    def test_the_update_offset_is_saved_after_a_batch_is_handled(self):
        self.menu.inbox.put([{'update_id': 41}])
        self.menu.poll()
        self.assertEqual(int(self.store.get('telegram_offset')), 42)

    def test_strangers_and_bots_are_ignored(self):
        self.menu.handle(message('/menu', chat=1))
        self.menu.handle(message('/menu', bot=True))
        self.menu.handle(press('toggle_pause', chat=1))
        self.assertEqual(self.notifier.calls, [])
        self.assertFalse(self.settings.paused)

    def test_pause_and_resume(self):
        self.menu.handle(press('toggle_pause'))
        self.assertTrue(self.settings.paused)
        self.assertIn('▶️ Resume Trading', self.buttons(self.notifier.last('editMessageText')))
        self.menu.handle(press('toggle_pause'))
        self.assertFalse(self.settings.paused)

    def test_bet_size_flow(self):
        self.menu.handle(press('menu_stake'))
        self.menu.handle(message('250'))
        self.assertEqual(self.settings.stake, D(250))
        self.assertIn('$250', self.notifier.texts()[-1])
        self.assertIn('💵 Bet Size · $250', self.buttons(self.notifier.last('sendMessage')))

    def test_a_bad_amount_keeps_waiting_and_cancel_aborts(self):
        self.menu.handle(press('menu_stake'))
        self.menu.handle(message('lots'))
        self.assertEqual(self.settings.stake, D(100))
        self.assertIn('⚠️', self.notifier.texts()[-1])
        self.menu.handle(message('/cancel'))
        self.menu.handle(message('300'))
        self.assertEqual(self.settings.stake, D(100), 'after /cancel a number is just text')

    def test_markets_toggle(self):
        self.menu.handle(press('menu_markets'))
        self.assertIn('✅   La Liga 🇪🇸', self.buttons(self.notifier.last('editMessageText')))
        self.menu.handle(press('toggle_league:La Liga'))
        self.assertNotIn('La Liga', self.settings.leagues)
        self.assertIn('❌   La Liga 🇪🇸', self.buttons(self.notifier.last('editMessageText')))

    def test_status_shows_state_stake_and_open_positions(self):
        self.settings.set_paused(True)
        text = self.menu.status_text()
        self.assertIn('Paused', text)
        self.assertIn('$100', text)
        self.assertIn('Open positions: 0', text)

    def test_report_with_no_positions_says_so_instead_of_sending_nothing(self):
        self.menu.handle(press('report:yesterday'))
        answer = self.notifier.last('answerCallbackQuery')
        self.assertEqual(answer['text'], 'No positions that day')
        self.assertFalse([c for c in self.notifier.calls if c[0] == 'sendMessage'])


class FakeBroker:
    def __init__(self):
        self.book = None

    def books(self, tokens):
        return {t: self.book for t in tokens if self.book}


class FakeTrader:
    def __init__(self, store):
        self.store = store
        self.broker = FakeBroker()
        self.health = Health()
        self.failures = 2
        self.sold = []
        self.result = (True, 'Sold. The details are in the Sold message.')
        self.cash = D('500')

    def cash_or_none(self):
        return self.cash

    def newest_alert_ts(self):
        return 1_700_000_000.0

    def sell_now(self, position_id):
        self.sold.append(position_id)
        return self.result


def add_position(store, pid='pos_1', status='OPEN'):
    with store.db:
        store.db.execute(
            """INSERT INTO positions (position_id, match_id, title, league, token_id, line, alert_price, status, entry_price,
               shares, usdc_invested, entry_fee_usdc, entry_ts, tp_target_price, created)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pid, 'm', 'Anderlecht vs. Hoffenheim', 'Europa League', 'tok', 5.5, '0.84', status, '0.84', '119.05', '100', '0.5',
             1_000.0, '0.950', 1_000.0))


class MenuScreensTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.close)
        self.settings = Settings(self.store)
        self.notifier = FakeNotifier()
        self.trader = FakeTrader(self.store)
        self.menu = Menu(self.notifier, self.settings, self.store, CHAT, trader=self.trader,
                         clock=lambda: datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc))
        self.menu.debounce = 0

    def buttons(self, data):
        return [b['text'] for row in data['reply_markup']['inline_keyboard'] for b in row]

    def callbacks(self, data):
        return [b['callback_data'] for row in data['reply_markup']['inline_keyboard'] for b in row]

    def test_positions_screen_lists_positions_with_a_sell_button_each(self):
        add_position(self.store)
        self.trader.broker.book = NS(best_bid=D('0.88'), tick=D('0.01'))
        self.menu.handle(press('menu_positions'))
        edit = self.notifier.last('editMessageText')
        self.assertIn('Anderlecht vs. Hoffenheim', edit['text'])
        self.assertIn('sellnow:pos_1', self.callbacks(edit))

    def test_sell_asks_for_confirmation_before_selling(self):
        add_position(self.store)
        self.trader.broker.book = NS(best_bid=D('0.88'), tick=D('0.01'))
        self.menu.handle(press('sellnow:pos_1'))
        self.assertEqual(self.trader.sold, [], 'the first tap only asks')
        self.assertIn('Sell now?', self.notifier.last('editMessageText')['text'])
        self.assertIn('sellnow_yes:pos_1', self.callbacks(self.notifier.last('editMessageText')))
        self.menu.handle(press('sellnow_yes:pos_1'))
        self.assertEqual(self.trader.sold, ['pos_1'])
        self.assertIn('✅', self.notifier.last('editMessageText')['text'])

    def test_a_failed_sale_is_reported_as_a_warning(self):
        add_position(self.store)
        self.trader.result = (False, 'Nobody is bidding right now.')
        self.menu.handle(press('sellnow_yes:pos_1'))
        self.assertIn('⚠️ Nobody is bidding', self.notifier.last('editMessageText')['text'])

    def test_selling_a_closed_position_is_refused(self):
        add_position(self.store, status='TP_FILLED')
        self.menu.handle(press('sellnow:pos_1'))
        self.assertIn('no longer open', self.notifier.last('answerCallbackQuery')['text'])

    def test_balance_stats_why_and_health_screens(self):
        for data, expected in (('menu_balance', 'USDC available: $500.00'), ('menu_stats', 'No closed trades'),
                               ('menu_why', 'No alerts seen yet'), ('menu_health', 'Trading loop')):
            with self.subTest(data=data):
                self.menu.handle(press(data))
                self.assertIn(expected, self.notifier.last('editMessageText')['text'])
        self.assertIn('Failed cycles in a row: 2', self.notifier.last('editMessageText')['text'])

    def test_stats_periods(self):
        self.menu.handle(press('menu_stats'))
        self.assertEqual(self.callbacks(self.notifier.last('editMessageText'))[:3], ['stats:7', 'stats:30', 'stats:all'])
        self.menu.handle(press('stats:all'))
        self.assertIn('All time', self.notifier.last('editMessageText')['text'])

    def test_trading_hours_flow(self):
        self.menu.handle(press('edit_hours'))
        self.menu.handle(message('nonsense'))
        self.assertIsNone(self.settings.hours)
        self.assertIn('⚠️', self.notifier.texts()[-1])
        self.menu.handle(message('14:00-23:00'))
        self.assertEqual(self.settings.hours, ('14:00', '23:00'))
        self.assertIn('14:00–23:00', self.menu.status_text())
        self.menu.handle(press('hours_clear'))
        self.assertIsNone(self.settings.hours)

    def test_test_notification_reports_whether_it_arrived(self):
        self.menu.handle(press('test_notification'))
        self.assertEqual(self.notifier.sent[-1].split('\n')[0], '🔔 <b>Test notification</b>')
        answer = self.notifier.last('answerCallbackQuery')
        self.assertEqual((answer['text'], answer['show_alert']), ('Test notification sent.', True))
        self.notifier.delivered = False
        self.menu.handle(press('test_notification'))
        self.assertIn('failed', self.notifier.last('answerCallbackQuery')['text'])


if __name__ == '__main__':
    unittest.main()
