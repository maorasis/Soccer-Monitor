"""Private Telegram controls, buy approvals and durable operator notifications."""
import html
import json
import re
import logging
import time

import httpx

import messages

logger = logging.getLogger('ReemTrading.Operator')

KEYBOARD = {'keyboard': [['📊 Status', '⏸ Pause'], ['▶️ Resume']], 'resize_keyboard': True}
CONNECTION_ALERT_SECONDS = 60  # Failed checks are retried silently this long before Reem is alerted.
REMINDER_SECONDS = 300  # While the outage lasts, the alert is repeated this often.
BUTTONS = {'📊 status': '/status', '⏸ pause': '/pause', '▶️ resume': '/resume'}
RESUME_CONFIRM = {'inline_keyboard': [[{'text': '▶️ Yes, resume', 'callback_data': 'resume:confirm'}]]}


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
        self.started = time.time()
        self.last_contact = None
        self.last_reminder = 0

    def api(self, method, **data):
        # Never log HTTP exception text: Telegram URLs contain the bot token.
        response = self.http.post(f'https://api.telegram.org/bot{self.token}/{method}', json=data, timeout=5)
        response.raise_for_status()
        payload = response.json()
        if not payload.get('ok'):
            raise ValueError('Telegram request rejected')
        return payload['result']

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
                self.store.db.execute("INSERT OR REPLACE INTO controls VALUES ('paused','1')")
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
            self.store.db.execute("INSERT OR REPLACE INTO controls VALUES ('paused','0')")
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
        try:
            row = self.store.db.execute("SELECT value FROM controls WHERE name='telegram_offset'").fetchone()
            updates = self.api('getUpdates', offset=int(row[0]) if row else 0,
                               timeout=0, allowed_updates=['message', 'callback_query'])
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
                    self.store.db.execute("INSERT OR REPLACE INTO controls VALUES ('telegram_offset',?)",
                                          (str(update['update_id'] + 1),))
                if answer:
                    self.answer(query, answer)
            if self.last_contact is not None and not self.online:
                self.queue(f'telegram-recovered:{time.time_ns()}', messages.TELEGRAM_RESTORED)
            self.online = True
            self.last_contact = time.time()
            return True
        except Exception as exc:
            logger.warning('Telegram control unavailable (%s); no new trading actions', type(exc).__name__)
            if self.online:
                self.queue(f'telegram-lost:{time.time_ns()}', messages.TELEGRAM_LOST)
            self.online = False
            return False

    def flush(self):
        try:
            # Bound delivery work so notification bursts cannot starve Pause requests.
            for row in self.store.db.execute(
                    "SELECT * FROM notices WHERE sent=0 ORDER BY CASE WHEN id LIKE 'command:%' OR id LIKE 'halted:%' "
                    "OR id LIKE 'approval:%' THEN 0 WHEN id LIKE 'connection:%' THEN 1 ELSE 2 END, rowid LIMIT 5").fetchall():
                markup = json.loads(row['markup']) if row['markup'] else KEYBOARD
                try:
                    sent = self.api('sendMessage', chat_id=self.user_id, text=row['text'][:4000], parse_mode='HTML',
                                    disable_web_page_preview=True, reply_markup=markup)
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
                with self.store.db:
                    self.store.db.execute('UPDATE notices SET sent=1 WHERE id=?', (row['id'],))
                    if row['id'].startswith('approval:') and isinstance(sent, dict):
                        self.store.db.execute('UPDATE approvals SET message_id=?, shown=? WHERE id=?',
                                              (sent.get('message_id'), 'waiting', int(row['id'].split(':')[1])))
            self.refresh_approvals()
            return True
        except Exception as exc:
            logger.warning('Telegram notification pending (%s)', type(exc).__name__)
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
