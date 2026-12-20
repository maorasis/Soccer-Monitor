"""One-time Telegram setup: finds your chat id and writes it to .env, so you only paste the bot token.

1. Create a bot with @BotFather (/newbot) and copy its token.
2. Put it in .env as UNDER_TELEGRAM_BOT_TOKEN=... (this script creates .env from .env.example if needed).
3. Open the new bot in Telegram and press Start (or send any message).
4. Run: uv run python setup_telegram.py
"""
import re
import shutil
import sys
import time
from pathlib import Path

import httpx
from dotenv import dotenv_values

FOLDER = Path(__file__).resolve().parent
ENV = FOLDER / '.env'


def main():
    if not ENV.exists():
        shutil.copy(FOLDER / '.env.example', ENV)
        print(f'Created {ENV.name}. Put UNDER_TELEGRAM_BOT_TOKEN=<token from @BotFather> in it, then run this again.')
        return 1
    token = (dotenv_values(ENV).get('UNDER_TELEGRAM_BOT_TOKEN') or '').strip()
    if not token:
        print('UNDER_TELEGRAM_BOT_TOKEN is empty in .env. Paste the token from @BotFather there, then run this again.')
        return 1
    api = f'https://api.telegram.org/bot{token}/'
    try:
        me = httpx.get(api + 'getMe', timeout=15).json()
    except httpx.HTTPError as exc:
        cause = repr(exc.__cause__ or exc)
        print(f'Could not reach Telegram ({type(exc).__name__}).')
        if 'CERTIFICATE_VERIFY_FAILED' in cause:
            print('The network is replacing Telegram\'s certificate (a company proxy). Switch to another network, e.g. a phone hotspot.')
        else:
            print('The connection was refused or reset. This network may block Telegram: try a phone hotspot.')
        return 1
    if not me.get('ok'):
        print('Telegram rejected the token. Copy it again from @BotFather.')
        return 1
    username = me['result']['username']
    print(f'Bot found: @{username}. Waiting up to 2 minutes for you to press Start in it...')
    chat = None
    deadline = time.time() + 120
    while chat is None and time.time() < deadline:
        updates = httpx.get(api + 'getUpdates', params={'timeout': 10}, timeout=20).json().get('result', [])
        for update in updates:
            message = update.get('message')
            if message and message['chat']['type'] == 'private':
                chat = message['chat']['id']
    if chat is None:
        print(f'No message received. Open https://t.me/{username}, press Start, and run this again.')
        return 1
    text = ENV.read_text(encoding='utf-8')
    if re.search(r'^UNDER_TELEGRAM_CHAT_ID=.*$', text, re.M):
        text = re.sub(r'^UNDER_TELEGRAM_CHAT_ID=.*$', f'UNDER_TELEGRAM_CHAT_ID={chat}', text, flags=re.M)
    else:
        text += f'\nUNDER_TELEGRAM_CHAT_ID={chat}\n'
    ENV.write_text(text, encoding='utf-8')
    httpx.post(api + 'sendMessage', json={'chat_id': chat, 'text': '✅ Under trader: Telegram is connected.'}, timeout=15)
    print('Done: chat id saved to .env and a confirmation message was sent.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
