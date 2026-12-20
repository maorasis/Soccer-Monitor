"""Telegram control panel (/menu), the same layout as the soccer bot's: inline buttons that edit one message.

A background thread long-polls Telegram and only queues updates; they are handled on the main thread, between
trading cycles, so the database is never touched from two threads (the pattern of reem_copy_bot/operator_ui.py).
Only the configured chat can use it.
"""
from __future__ import annotations

import html
import logging
import queue
import threading
import time
from datetime import datetime, timedelta

import httpx

import hours
import report
import views
from health import DEP_TELEGRAM, Health
from leagues import SUPPORTED_LEAGUES
from rules import MAX_OPEN_POSITIONS, MAX_STAKE, MIN_STAKE
from settings import parse_stake

logger = logging.getLogger('UnderBot.menu')
LONG_POLL_SECONDS = 10
LISTEN_RETRY_SECONDS = 2
TITLE = '🛠 <b>Under Trader Control Panel</b>'
SETTINGS_TITLE = '⚙️ <b>Settings</b>'
SETTINGS_BACK = ('menu_settings', '⬅️ Back to Settings')
BOT_COMMANDS = [{'command': 'menu', 'description': 'Open the control panel'},
                {'command': 'cancel', 'description': 'Cancel the current input'}]
STATS_PERIODS = {'7': ('Last 7 days', 7), '30': ('Last 30 days', 30), 'all': ('All time', None)}


def button(text, data):
    return {'text': text, 'callback_data': data}


def back_row(target='menu_main', text='⬅️ Back to Main Menu'):
    return [button(text, target)]


class Menu:
    def __init__(self, notifier, settings, store, chat_id, clock=None, trader=None, health=None):
        self.notifier, self.settings, self.store = notifier, settings, store
        self.chat_id = int(chat_id) if str(chat_id or '').lstrip('-').isdigit() else None
        self.clock = clock or (lambda: datetime.now().astimezone())
        self.trader = trader
        self.health = health or (trader.health if trader else Health())
        self.last_press, self.last_press_at, self.debounce = None, 0.0, 0.7
        self.awaiting = None  # 'stake' or 'hours' while the next text message is that value
        self.inbox = queue.Queue()
        self.handled = threading.Event()
        self.stopping = threading.Event()
        self.offset = 0
        self.listener = None

    @property
    def enabled(self):
        return bool(self.notifier.token) and self.chat_id is not None

    def now(self):
        return self.clock().timestamp()

    # ---- screens ------------------------------------------------------------------------------------------
    def main_keyboard(self):
        paused = self.settings.paused
        return {'inline_keyboard': [
            [button('📂 Positions', 'menu_positions'), button('💰 Balance', 'menu_balance')],
            [button('📈 Stats', 'menu_stats'), button('🔍 Why No Trade?', 'menu_why')],
            [button('▶️ Resume Trading' if paused else '⏸ Pause Trading', 'toggle_pause')],
            [button(f'💵 Bet Size · ${self.settings.stake:f}', 'menu_stake')],
            [button('⚙️ Settings', 'menu_settings')],
            [button('❌ Close', 'menu_close')],
        ]}

    def settings_keyboard(self):
        return {'inline_keyboard': [
            [button('📊 Status', 'menu_status'), button('📅 Daily Report', 'menu_report')],
            [button(f'🏆 Markets · {len(self.settings.leagues)}/{len(SUPPORTED_LEAGUES)}', 'menu_markets')],
            [button('🕒 Trading Hours', 'menu_hours'), button('🔌 Health', 'menu_health')],
            [button('🔔 Send Test Notification', 'test_notification')],
            back_row(),
        ]}

    def hours_line(self):
        window = self.settings.hours
        return f'🕒 Trading hours: {window[0]}–{window[1]}' if window else '🕒 Trading hours: any hour'

    def status_text(self):
        paused = self.settings.paused
        open_positions = self.store.positions('OPEN', 'HOLD_SETTLEMENT', 'ENTERING', 'ACCUMULATING')
        state = '⏸ <b>Paused</b>: no new buys. Open positions are still managed (sell orders, stops).' if paused \
            else '▶️ <b>Trading</b>'
        text = ['📊 <b>Status</b>', '', state, f'💵 Bet size: ${self.settings.stake:f}', self.hours_line(),
                f'🏆 Markets enabled: {len(self.settings.leagues)}', f'📂 Open positions: {len(open_positions)}']
        for p in open_positions:
            text.append(f'  • {html.escape(report.clean_title(p["title"]) or p["match_id"])} U{p["line"]:g}'
                        + (' (holding to settlement)' if p['status'] == 'HOLD_SETTLEMENT' else ''))
        return '\n'.join(text)

    def markets_keyboard(self):
        enabled = set(self.settings.leagues)
        rows = [[button(f'{"✅" if name in enabled else "❌"}   {name} {flag}'.rstrip(), f'toggle_league:{name}')]
                for name, flag in SUPPORTED_LEAGUES.items()]
        return {'inline_keyboard': rows + [back_row(*SETTINGS_BACK)]}

    def report_keyboard(self):
        return {'inline_keyboard': [[button('Yesterday', 'report:yesterday'), button('Today (so far)', 'report:today')],
                                    back_row(*SETTINGS_BACK)]}

    def positions_screen(self):
        """(text, keyboard) with live bids: one batched book request, made only because the screen was opened."""
        positions = self.store.positions('OPEN', 'HOLD_SETTLEMENT')
        books = {}
        if positions and self.trader:
            try:
                books = self.trader.broker.books([p['token_id'] for p in positions])
            except Exception as exc:
                logger.warning('Positions screen: books not read (%s)', type(exc).__name__)
        text = views.positions_text(positions, books, self.now())
        rows = [[button(f'🚪 Sell {i} · {report.clean_title(p["title"])[:28]} U{p["line"]:g}', f'sellnow:{p["position_id"]}')]
                for i, p in enumerate(positions, 1)]
        return text, {'inline_keyboard': rows + [[button('🔄 Refresh', 'menu_positions')], back_row()]}

    def why_screen(self):
        keyboard = {'inline_keyboard': [[button('🔄 Refresh', 'menu_why')], back_row()]}
        return views.decisions_text(self.store.recent_decisions(15)), keyboard

    def hours_screen(self):
        keyboard = {'inline_keyboard': [[button('✏️ Change hours', 'edit_hours')],
                                        [button('♾ Any hour (no limit)', 'hours_clear')], back_row(*SETTINGS_BACK)]}
        return views.hours_text(self.settings.hours, self.clock()), keyboard

    def health_screen(self):
        newest = self.trader.newest_alert_ts() if self.trader else None
        failures = self.trader.failures if self.trader else 0
        open_count = len(self.store.positions('OPEN', 'HOLD_SETTLEMENT', 'ENTERING', 'ACCUMULATING'))
        text = views.health_text(self.health, self.hours_line(), newest, self.now(), open_count, failures)
        return text, {'inline_keyboard': [[button('🔄 Refresh', 'menu_health')], back_row(*SETTINGS_BACK)]}

    def balance_screen(self):
        cash = self.trader.cash_or_none() if self.trader else None
        active = self.store.positions('OPEN', 'HOLD_SETTLEMENT', 'ENTERING', 'ACCUMULATING')
        now = self.clock()
        midnight = now.astimezone(report.ZONE).replace(hour=0, minute=0, second=0, microsecond=0)
        net = lambda rows: sum((report.D(r['net_pnl_usdc']) for r in rows), report.D(0))
        text = views.balance_text(cash, active, MAX_OPEN_POSITIONS, net(self.store.trades_since(midnight.timestamp())),
                                  net(self.store.trades_since((now - timedelta(days=7)).timestamp())),
                                  net(self.store.trades_since()))
        return text, {'inline_keyboard': [[button('🔄 Refresh', 'menu_balance')], back_row()]}

    def stats_screen(self, key):
        label, days = STATS_PERIODS[key]
        since = None if days is None else (self.clock() - timedelta(days=days)).timestamp()
        keyboard = {'inline_keyboard': [[button(name, f'stats:{k}') for k, (name, _) in STATS_PERIODS.items()], back_row()]}
        return views.stats_text(self.store.trades_since(since), label), keyboard

    # ---- Telegram plumbing --------------------------------------------------------------------------------
    def send(self, text, markup=None):
        return self.notifier.call('sendMessage', chat_id=self.chat_id, text=text, parse_mode='HTML',
                                  disable_web_page_preview=True, **({'reply_markup': markup} if markup else {}))

    def show(self, query, text, markup):
        message = query['message']
        self.notifier.call('editMessageText', chat_id=message['chat']['id'], message_id=message['message_id'],
                           text=text, parse_mode='HTML', reply_markup=markup)

    def answer(self, query, text=None, alert=False):
        self.notifier.call('answerCallbackQuery', callback_query_id=query['id'],
                           **({'text': text} if text else {}), **({'show_alert': True} if alert else {}))

    # ---- updates --------------------------------------------------------------------------------------------
    def handle(self, update):
        message, query = update.get('message'), update.get('callback_query')
        if message:
            chat, sender = message.get('chat', {}), message.get('from', {})
            if chat.get('id') != self.chat_id or sender.get('is_bot', False):
                return
            self.on_text((message.get('text') or '').strip())
        elif query:
            origin = query.get('message', {}).get('chat', {}).get('id')
            if origin != self.chat_id or query.get('from', {}).get('is_bot', False):
                return
            # A button hammered repeatedly runs once: the same press within 0.7 s is dropped.
            now = time.monotonic()
            if self.last_press == (query.get('data'), query.get('message', {}).get('message_id')) \
                    and now - self.last_press_at < self.debounce:
                self.answer(query)
                return
            self.last_press, self.last_press_at = (query.get('data'), query.get('message', {}).get('message_id')), now
            self.on_button(query)

    def on_text(self, text):
        command = text.split('@')[0].lower()
        if command in ('/menu', '/start'):
            self.awaiting = None
            self.send(TITLE, self.main_keyboard())
        elif command == '/cancel':
            self.awaiting = None
            self.send('Cancelled.')
        elif self.awaiting == 'stake':
            stake = parse_stake(text)
            if stake is None:
                self.send(f'⚠️ Send an amount in dollars between {MIN_STAKE} and {MAX_STAKE}, with at most 2 decimals, '
                          'or /cancel.')
                return
            self.settings.set_stake(stake)
            self.awaiting = None
            self.send(f'✅ Bet size is now <b>${stake:f}</b>. It applies to the next buys; open positions are unchanged.',
                      self.main_keyboard())
        elif self.awaiting == 'hours':
            try:
                start, end = hours.parse(text)
            except ValueError:
                self.send('⚠️ Send two different 24-hour times as HH:MM-HH:MM, for example 13:00-23:30. Or /cancel.')
                return
            self.settings.set_hours(start, end)
            self.awaiting = None
            self.send('✅ Trading hours saved. They apply from the next alert.\n\n' + self.hours_screen()[0],
                      self.settings_keyboard())
        else:
            self.send('Send /menu to open the control panel.')

    def on_button(self, query):
        data = query.get('data') or ''
        if data == 'menu_main':
            self.awaiting = None
            self.show(query, TITLE, self.main_keyboard())
        elif data == 'menu_settings':
            self.awaiting = None
            self.show(query, SETTINGS_TITLE, self.settings_keyboard())
        elif data == 'menu_status':
            self.show(query, self.status_text(), {'inline_keyboard': [back_row(*SETTINGS_BACK)]})
        elif data == 'menu_positions':
            self.show(query, *self.positions_screen())
        elif data.startswith('sellnow:'):
            self.on_sell_confirm(query, data.split(':', 1)[1])
            return
        elif data.startswith('sellnow_yes:'):
            self.on_sell(query, data.split(':', 1)[1])
            return
        elif data == 'menu_balance':
            self.show(query, *self.balance_screen())
        elif data == 'menu_stats':
            self.show(query, *self.stats_screen('7'))
        elif data.startswith('stats:') and data[6:] in STATS_PERIODS:
            self.show(query, *self.stats_screen(data[6:]))
        elif data == 'menu_why':
            self.show(query, *self.why_screen())
        elif data == 'menu_report':
            self.awaiting = None
            self.show(query, '📅 <b>Daily Report</b>\nWhich day?', self.report_keyboard())
        elif data.startswith('report:'):
            day = self.clock().astimezone(report.ZONE).date()
            day = day - timedelta(days=1) if data == 'report:yesterday' else day
            text = report.build_report(self.store, day)
            if text is None:
                self.answer(query, 'No positions that day')
                return
            self.send(text)
        elif data == 'toggle_pause':
            self.settings.set_paused(not self.settings.paused)
            self.show(query, TITLE, self.main_keyboard())
            self.answer(query, 'Paused: no new buys' if self.settings.paused else 'Trading resumed')
            return
        elif data == 'menu_stake':
            self.awaiting = 'stake'
            self.show(query, f'💵 <b>Bet size</b>\nNow: ${self.settings.stake:f} per trade.\n\n'
                             f'Send the new amount in dollars ({MIN_STAKE}–{MAX_STAKE}). /cancel aborts.',
                      {'inline_keyboard': [back_row()]})
        elif data == 'menu_markets':
            self.awaiting = None
            self.show(query, '🏆 <b>Markets</b>\nTap to toggle trading:', self.markets_keyboard())
        elif data.startswith('toggle_league:'):
            name = data.split(':', 1)[1]
            on = self.settings.toggle_league(name)
            if on is None:
                self.answer(query)
                return
            self.show(query, '🏆 <b>Markets</b>\nTap to toggle trading:', self.markets_keyboard())
            self.answer(query, f'{name}: {"on" if on else "off"}')
            return
        elif data == 'menu_hours':
            self.awaiting = None
            self.show(query, *self.hours_screen())
        elif data == 'edit_hours':
            self.awaiting = 'hours'
            self.show(query, 'Send the start and end time as HH:MM-HH:MM (9:00 works too).\nExample: 13:00-23:30\n'
                             'Times are 24-hour, Asia/Jerusalem time. Overnight windows work. /cancel aborts.',
                      {'inline_keyboard': [back_row('menu_hours', '⬅️ Trading Hours')]})
        elif data == 'hours_clear':
            self.settings.clear_hours()
            self.show(query, *self.hours_screen())
            self.answer(query, 'Trading at any hour')
            return
        elif data == 'menu_health':
            self.show(query, *self.health_screen())
        elif data == 'test_notification':
            sent = self.notifier.send('🔔 <b>Test notification</b>\nYour Under Trader notification channel is working.')
            self.answer(query, 'Test notification sent.' if sent else 'Test notification failed. Check the Telegram settings.',
                        alert=True)
            return
        elif data == 'menu_close':
            self.notifier.call('deleteMessage', chat_id=query['message']['chat']['id'],
                               message_id=query['message']['message_id'])
        self.answer(query)

    # ---- Sell Now -------------------------------------------------------------------------------------------
    def on_sell_confirm(self, query, position_id):
        position = self.store.position(position_id)
        if position is None or position['status'] not in ('OPEN', 'HOLD_SETTLEMENT') or not self.trader:
            self.answer(query, 'This position is no longer open.', alert=True)
            return
        try:
            book = self.trader.broker.books([position['token_id']]).get(position['token_id'])
        except Exception:
            book = None
        keyboard = {'inline_keyboard': [[button('✅ Yes, sell now', f'sellnow_yes:{position_id}')],
                                        [button('⬅️ Positions', 'menu_positions')]]}
        self.show(query, views.sell_confirmation(position, book), keyboard)
        self.answer(query)

    def on_sell(self, query, position_id):
        done, text = self.trader.sell_now(position_id) if self.trader else (False, 'Selling is unavailable.')
        keyboard = {'inline_keyboard': [[button('📂 Positions', 'menu_positions')], back_row()]}
        self.show(query, ('✅ ' if done else '⚠️ ') + html.escape(text), keyboard)
        self.answer(query)

    # ---- listener thread ------------------------------------------------------------------------------------
    def start_listener(self, http):
        self.offset = int(self.store.get('telegram_offset', 0))
        self.handled.set()
        self.listener = threading.Thread(target=self._listen, args=(http,), name='telegram-menu', daemon=True)
        self.listener.start()

    def register_commands(self):
        """Show the "/" commands button next to the text box (as the soccer bot has) and list the commands in it."""
        self.notifier.call('setMyCommands', commands=BOT_COMMANDS)
        self.notifier.call('setChatMenuButton', chat_id=self.chat_id, menu_button={'type': 'commands'})

    def stop(self):
        self.stopping.set()
        self.handled.set()

    def _listen(self, http):
        url = f'https://api.telegram.org/bot{self.notifier.token}/getUpdates'
        while not self.stopping.is_set():
            self.handled.wait()  # until the last batch is handled and its offset saved: a crash cannot lose a command
            if self.stopping.is_set():
                break
            try:
                response = http.post(url, timeout=LONG_POLL_SECONDS + 5, json={
                    'offset': self.offset, 'timeout': LONG_POLL_SECONDS, 'allowed_updates': ['message', 'callback_query']})
                response.raise_for_status()
                updates = response.json()['result']
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                logger.warning('Telegram listener request failed (%s)', type(exc).__name__)
                self.health.fail(DEP_TELEGRAM, type(exc).__name__)
                self.stopping.wait(LISTEN_RETRY_SECONDS)
                continue
            self.health.ok(DEP_TELEGRAM)
            if updates:
                self.handled.clear()
                self.inbox.put(updates)

    def poll(self, wait=0.0):
        """Handle queued updates; waits up to `wait` seconds for the first one (the trading loop's pause)."""
        try:
            updates = self.inbox.get(timeout=wait) if wait else self.inbox.get_nowait()
        except queue.Empty:
            return
        for update in updates:
            try:
                self.handle(update)
            except Exception:
                logger.exception('Menu update failed')
            self.offset = update['update_id'] + 1
            self.store.put('telegram_offset', self.offset)
        self.handled.set()
