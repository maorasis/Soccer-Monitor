"""Private Telegram controls, buy approvals and durable operator notifications."""
import html
import json
import re
import logging
import queue
import threading
import time

import httpx

import messages

logger = logging.getLogger('ReemTrading.Operator')

KEYBOARD = {'keyboard': [['📊 Status', '⏸ Pause'], ['▶️ Resume']], 'resize_keyboard': True}
SEND_TIMEOUT_SECONDS = 15  # Telegram can answer slowly during its own outages; waiting longer avoids resending a delivered message.
UNSURE_RETRY_SECONDS = 30  # After a send timed out without an answer (it may have been delivered), wait this long, doubling...
UNSURE_TRIES = 3  # ...and after this many such timeouts treat the notice as delivered instead of sending it again.
TELEGRAM_ALERT_SECONDS = 180  # Telegram must stay unreachable this long before Reem is told; trading goes on until then.
CONNECTION_ALERT_SECONDS = 60  # Failed checks are retried silently this long before Reem is alerted.
REMINDER_SECONDS = 300  # While the outage lasts, the alert is repeated this often.
# The listener's getUpdates waits this long for a button press before Telegram answers empty.
# A press is still received at once; this only bounds how long a silently dropped request goes unnoticed.
LONG_POLL_SECONDS = 10
LISTEN_RETRY_SECONDS = 2  # Pause between listener requests after a failed one.
BUTTONS = {'📊 status': '/status', '⏸ pause': '/pause', '▶️ resume': '/resume'}
RESUME_CONFIRM = {'inline_keyboard': [[{'text': '▶️ Yes, resume', 'callback_data': 'resume:confirm'}]]}


def telegram_result(response):
    """The result of a Telegram Bot API call, raising on an HTTP error or a rejected request."""
    response.raise_for_status()
    payload = response.json()
    if not payload.get('ok'):
        raise ValueError('Telegram request rejected')
    return payload['result']


class Operator:
    def __init__(self, store, http, token, user_id):
        self.store, self.http = store, http
        self.token, self.user_id = token, int(user_id)
        if self.user_id <= 0:
            raise ValueError('REEM_TELEGRAM_USER_ID must be a positive private-chat user ID')
        self.online = False
        self.error = None
        self.open_orders = None
        self.account = None
        self.last_check = None
        self.failed = False  # True once a connection alert was sent, until a check succeeds.
        self.failing_since = None
        self.last_reminder = 0
        self.telegram_down_since = None  # First failed Telegram poll of the current outage.
        self.telegram_alerted = False  # True once TELEGRAM_LOST was queued, until a poll succeeds.
        self.unsure = {}  # notice id -> (timeouts without an answer, earliest next attempt); see flush().
        # Background listener (start_listener). Without it, poll() asks Telegram itself every time.
        self.listener = None
        self.inbox = queue.Queue()  # Batches of updates received by the listener, handled by poll().
        self.handled = threading.Event()  # Set by poll() once a batch is handled and its offset saved.
        self.stopping = threading.Event()
        self.listen_ok = False  # Whether the listener's last request worked.
        self.listen_offset = 0

    def get_updates(self, http, offset, wait):
        return telegram_result(http.post(
            f'https://api.telegram.org/bot{self.token}/getUpdates', timeout=wait + 5,
            json={'offset': offset, 'timeout': wait, 'allowed_updates': ['message', 'callback_query']}))

    def saved_offset(self):
        return int(self.store.control('telegram_offset') or 0)

    def start_listener(self, http):
        """Wait for Reem's button presses in a background thread, with Telegram long polling.

        Telegram holds each request open until a press arrives or LONG_POLL_SECONDS pass, so a
        press is seen at once with a few requests a minute instead of two every trading cycle.
        The thread only does network reads: updates are handled, and their offset saved, by
        poll() on the main thread, and the next request (which confirms them to Telegram) waits
        until then, so a crash cannot lose a Pause.
        """
        self.listen_offset = self.saved_offset()
        self.handled.set()
        # The first request answers at once, here, so the first poll() already knows whether Telegram is reachable.
        self._listen_once(http, 0)
        self.listener = threading.Thread(target=self._listen, args=(http,), name='telegram-listener', daemon=True)
        self.listener.start()

    def stop_listener(self):
        self.stopping.set()
        self.handled.set()

    def _listen_once(self, http, wait):
        try:
            updates = self.get_updates(http, self.listen_offset, wait)
        except Exception as exc:
            # Never log HTTP exception text: Telegram URLs contain the bot token.
            logger.warning('Telegram listener request failed (%s)', type(exc).__name__)
            self.listen_ok = False
            return False
        self.listen_ok = True
        if updates:
            self.handled.clear()
            self.inbox.put(updates)
        return True

    def _listen(self, http):
        while not self.stopping.is_set():
            self.handled.wait()  # Until poll() has handled the last batch and saved its offset.
            if self.stopping.is_set():
                break
            if not self._listen_once(http, LONG_POLL_SECONDS):
                self.stopping.wait(LISTEN_RETRY_SECONDS)

    def handle_updates(self, updates):
        for update in updates:
            message = update.get('message', {})
            chat, sender = message.get('chat', {}), message.get('from', {})
            query = update.get('callback_query')
            answer = None
            with self.store.db:
                if (chat.get('type') == 'private' and chat.get('id') == self.user_id
                        and sender.get('id') == self.user_id and not sender.get('is_bot', False)):
                    self.command(message.get('text', ''), update['update_id'])
                elif (query and query.get('from', {}).get('id') == self.user_id
                      and query.get('message', {}).get('chat', {}).get('id') == self.user_id):
                    answer = self.button(query, update['update_id'])
                self.store.set_control('telegram_offset', str(update['update_id'] + 1))
            if answer:
                self.answer(query, answer)

    def api(self, method, timeout=5, **data):
        # Never log HTTP exception text: Telegram URLs contain the bot token.
        return telegram_result(self.http.post(f'https://api.telegram.org/bot{self.token}/{method}', json=data, timeout=timeout))

    def queue(self, key, text, markup=None):
        with self.store.db:
            self.store.notice(key, text, markup)

    def status(self):
        state = 'error' if self.error else 'paused' if self.store.paused else 'running'
        waiting = self.store.db.execute("SELECT COUNT(*) FROM approvals WHERE state='waiting' AND settled=0").fetchone()[0]
        cash = getattr(self.account, 'cash', None)
        equity = getattr(self.account, 'equity', None)
        return messages.status(state, self.last_check, cash, equity, self.open_orders, waiting, self.error,
                               connection_ok=self.online and not self.failed)

    def command(self, text, update_id):
        text = text.strip()
        text = BUTTONS.get(text.lower(), text).lower()
        markup = None
        if text == '/pause':
            with self.store.db:
                self.store.set_control('paused', '1')
            reply = messages.PAUSED
        elif text == '/resume confirm':
            reply = self.resume()
        elif text.startswith('/resume'):
            if self.error:
                reply = messages.RESUME_BLOCKED
            elif not self.store.paused:
                reply = '🟢 Copying is already ON.'
            else:
                reply, markup = messages.RESUME_ASK, RESUME_CONFIRM
        else:
            reply = self.status() + messages.MENU
        self.store.notice(f'command:{update_id}', reply, markup)

    def resume(self):
        if self.error:
            return messages.RESUME_BLOCKED
        with self.store.db:
            self.store.set_control('paused', '0')
        return messages.RESUMED

    def answer(self, query, text):
        try:
            self.api('answerCallbackQuery', callback_query_id=query['id'], text=text)
        except Exception as exc:
            logger.warning('Could not answer Telegram button (%s)', type(exc).__name__)

    def button(self, query, update_id):
        data = query.get('data') or ''
        if data == 'resume:confirm':
            reply = self.resume()
            self.store.notice(f'command:{update_id}', reply)
            return '▶️ Resumed' if reply == messages.RESUMED else '🛑 Blocked'
        action, _, number = data.partition(':')
        if action not in ('approve', 'skip') or not number.isdigit():
            return 'Unknown button'
        state = 'approved' if action == 'approve' else 'declined'
        changed = self.store.db.execute(
            "UPDATE approvals SET state=? WHERE id=? AND state='waiting' AND settled=0 AND deadline>?",
            (state, int(number), time.time())).rowcount
        if not changed:
            return '⌛ This request is no longer open'
        if state == 'declined':
            return '❌ Skipped'
        return '✅ Approved — buying now' if not self.store.paused else '✅ Approved — buys when you resume'

    def poll(self):
        """Handle Reem's new commands; return whether Telegram is reachable (trading waits while it is not).

        With the listener running this only drains what it received, without a network request,
        so it is cheap to call twice a cycle. Without it, Telegram is asked directly.
        """
        try:
            if self.listener is None:
                self.handle_updates(self.get_updates(self.http, self.saved_offset(), 0))
            else:
                try:
                    updates = self.inbox.get_nowait()
                except queue.Empty:
                    updates = None
                if updates is not None:
                    try:
                        self.handle_updates(updates)
                    finally:
                        # Requested next from what was saved, so anything not handled is fetched again.
                        self.listen_offset = self.saved_offset()
                        self.handled.set()
                if not self.listen_ok:
                    raise ConnectionError('Telegram listener requests are failing')
            if self.telegram_alerted:  # Recovery is announced only after an outage was announced.
                self.queue(f'telegram-recovered:{time.time_ns()}', messages.TELEGRAM_RESTORED)
            self.telegram_alerted = False
            self.telegram_down_since = None
            self.online = True
            return True
        except Exception as exc:
            logger.warning('Telegram control unavailable (%s); no new trading actions', type(exc).__name__)
            # Trading still waits from the first failed poll. Reem is only told once Telegram has
            # stayed unreachable for CONNECTION_ALERT_SECONDS, like the account checks: a one-off
            # timeout is retried silently instead of sending a lost/back pair seconds apart.
            now = time.time()
            if self.telegram_down_since is None:
                self.telegram_down_since = now
            if not self.telegram_alerted and now - self.telegram_down_since >= TELEGRAM_ALERT_SECONDS:
                self.queue(f'telegram-lost:{time.time_ns()}', messages.TELEGRAM_LOST)
                self.telegram_alerted = True
            self.online = False
            return False

    def trading_ok(self, telegram_ok):
        """May the bot trade this cycle? Yes while Telegram works, and also through a short outage (under
        TELEGRAM_ALERT_SECONDS): Telegram's own nightly hiccups last about two minutes. Only a Pause sent during
        that time is not heard until it ends. A longer outage stops trading, as Reem is told it does."""
        if telegram_ok:
            return True
        return self.telegram_down_since is not None and time.time() - self.telegram_down_since < TELEGRAM_ALERT_SECONDS

    def flush(self):
        try:
            # Bound delivery work so notification bursts cannot starve Pause requests.
            now = time.time()
            waiting = [key for key, (_, until) in self.unsure.items() if until > now]
            for row in self.store.db.execute(
                    "SELECT * FROM notices WHERE sent=0 " + f"AND id NOT IN ({','.join('?' * len(waiting))}) " +
                    "ORDER BY CASE WHEN id LIKE 'command:%' OR id LIKE 'halted:%' "
                    "OR id LIKE 'approval:%' THEN 0 WHEN id LIKE 'connection:%' THEN 1 ELSE 2 END, rowid LIMIT 5",
                    waiting).fetchall():
                markup = json.loads(row['markup']) if row['markup'] else KEYBOARD
                try:
                    try:
                        sent = self.api('sendMessage', timeout=SEND_TIMEOUT_SECONDS, chat_id=self.user_id,
                                        text=row['text'][:4000], parse_mode='HTML',
                                        disable_web_page_preview=True, reply_markup=markup)
                    except httpx.ReadTimeout:
                        # The request went out but no answer came: Telegram may have delivered it anyway, and
                        # sending again right away would repeat it (one night it did, seven times in a row).
                        tries = self.unsure.get(row['id'], (0, 0))[0] + 1
                        if tries < UNSURE_TRIES:
                            self.unsure[row['id']] = (tries, time.time() + UNSURE_RETRY_SECONDS * 2 ** (tries - 1))
                            raise
                        logger.warning('Telegram never answered for notice %s; treated as delivered', row['id'])
                        sent = None
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 400:
                        raise
                    # Telegram refused this message (formatting or length): send it as plain text, else drop it.
                    plain = html.unescape(re.sub(r'<[^>]+>', '', row['text']))[:4000]
                    try:
                        sent = self.api('sendMessage', chat_id=self.user_id, text=plain, reply_markup=markup)
                    except httpx.HTTPStatusError as again:
                        if again.response.status_code != 400:
                            raise
                        logger.warning('Telegram refused notice %s; dropped', row['id'])
                        sent = None
                self.unsure.pop(row['id'], None)
                with self.store.db:
                    self.store.db.execute('UPDATE notices SET sent=1 WHERE id=?', (row['id'],))
                    if row['id'].startswith('approval:') and isinstance(sent, dict):
                        self.store.db.execute('UPDATE approvals SET message_id=?, shown=? WHERE id=?',
                                              (sent.get('message_id'), 'waiting', int(row['id'].split(':')[1])))
            self.refresh_approvals()
            return True
        except Exception as exc:
            logger.warning('Telegram notification pending (%s)', type(exc).__name__)
            if self.telegram_down_since is None:
                self.telegram_down_since = time.time()
            self.online = False
            return False

    def refresh_approvals(self):
        """Replace the buttons of answered or expired requests with their result."""
        now = time.time()
        rows = self.store.db.execute('SELECT * FROM approvals WHERE message_id IS NOT NULL AND '
                                     "(shown IS NOT state OR (state='waiting' AND deadline<=?))", (now,)).fetchall()
        for row in rows:
            state = row['state']
            if state == 'waiting':
                state = 'expired'  # Shown as soon as it lapses, even before the next trade scan settles it.
                if row['shown'] == state:
                    continue
            try:
                self.api('editMessageText', chat_id=self.user_id, message_id=row['message_id'], parse_mode='HTML',
                         text=messages.approval_closed(row['text'], state, row['reason'])[:4000])
            except (ValueError, httpx.HTTPStatusError) as exc:
                # Telegram refused the edit (e.g. the message is too old); network errors are retried by flush.
                logger.warning('Could not update approval message (%s)', type(exc).__name__)
            with self.store.db:
                self.store.db.execute('UPDATE approvals SET shown=? WHERE id=?', (state, row['id']))

    def connection_failed(self, reason):
        """Alert only when checks keep failing for CONNECTION_ALERT_SECONDS; a one-off failed check is retried silently."""
        now = time.time()
        if self.failing_since is None:
            self.failing_since = now
        if now - self.failing_since < CONNECTION_ALERT_SECONDS:
            return
        if not self.failed or now - self.last_reminder >= REMINDER_SECONDS:
            self.queue(f'connection:{time.time_ns()}', messages.CONNECTION_LOST)
            self.last_reminder = now
        self.failed = True

    def checked(self, open_orders, account=None):
        if self.failed:  # Recovery is announced only after an outage was announced.
            self.queue(f'recovered:{time.time_ns()}', messages.CONNECTION_RESTORED)
        self.failed = False
        self.failing_since = None
        self.last_check = time.time()
        self.open_orders = open_orders
        if account is not None:
            self.account = account

    def halt(self, reason):
        # Detailed exceptions remain in local logs, never send SDK credentials or URLs.
        self.error = reason
        self.queue(f'halted:{time.time_ns()}', messages.halted(reason))
