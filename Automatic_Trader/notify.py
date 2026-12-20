"""Admin messages over Telegram (Bot API sendMessage). Without a token or chat id they are only logged."""
from __future__ import annotations

import html
import logging
import time

import httpx

logger = logging.getLogger('UnderBot.notify')


class Notifier:
    def __init__(self, http, token, chat_id):
        self.http, self.token, self.chat_id = http, token, chat_id
        self._last = {}

    def send(self, text, key=None, every=0):
        """Send `text`; with `key` and `every` seconds, at most one message per key in that time."""
        logger.info('NOTIFY %s', text.replace('\n', ' | '))
        now = time.monotonic()
        if key is not None and now - self._last.get(key, -1e12) < every:
            return False
        if key is not None:
            self._last[key] = now
        if not self.token or not self.chat_id:
            return False
        try:
            response = self.http.post(f'https://api.telegram.org/bot{self.token}/sendMessage',
                                      json={'chat_id': self.chat_id, 'text': text, 'parse_mode': 'HTML',
                                            'disable_web_page_preview': True}, timeout=10)
            response.raise_for_status()
            return True
        except httpx.HTTPError as exc:
            logger.warning('Telegram send failed (%s)', type(exc).__name__)
            return False

    def call(self, method, **data):
        """Any Bot API method (menu messages and edits); returns the result or None when it failed or is not configured."""
        if not self.token:
            return None
        try:
            response = self.http.post(f'https://api.telegram.org/bot{self.token}/{method}', json=data, timeout=10)
            response.raise_for_status()
            return response.json().get('result')
        except (httpx.HTTPError, ValueError) as exc:
            # Never log the exception text: Telegram URLs contain the bot token.
            logger.warning('Telegram %s failed (%s)', method, type(exc).__name__)
            return None


class ErrorAlertHandler(logging.Handler):
    """Sends ERROR-level log records to Telegram, once per call site per cooldown (as football_monitor does)."""

    def __init__(self, notifier, cooldown=900):
        super().__init__(level=logging.ERROR)
        self.notifier, self.cooldown, self.last = notifier, cooldown, {}

    def emit(self, record):
        site = f'{record.pathname}:{record.lineno}'
        now = time.monotonic()
        if now - self.last.get(site, -1e12) < self.cooldown:
            return
        self.last[site] = now
        from broker import redact
        text = redact(record.getMessage())
        # The notifier logs at INFO/WARNING only, so this cannot loop back into the handler.
        self.notifier.send(f'⚠️ <b>UNDER TRADER ERROR</b>\n{html.escape(text[:600])}')
