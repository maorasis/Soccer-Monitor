#!/usr/bin/env bash
# Run ON the server in a terminal: asks for the two secrets (hidden), saves them in .env (mode 600) and starts
# the bot. The first start is paused: nothing is bought until you press Resume in /menu.
set -euo pipefail
ENV=/home/ubuntu/soccer_monitor/Automatic_Trader/.env
read -rsp "Telegram bot token (from BotFather): " TOKEN; echo
read -rsp "Polymarket private key (0x...): " KEY; echo
[[ "$TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]{20,}$ ]] || { echo "That does not look like a bot token (123456:ABC...). Nothing saved."; exit 1; }
[[ "$KEY" =~ ^(0x)?[0-9a-fA-F]{64}$ ]] || { echo "That does not look like a private key (64 hex characters, optional 0x). Nothing saved."; exit 1; }
TOKEN="$TOKEN" KEY="$KEY" python3 - "$ENV" <<'PY'
import os, re, sys
path = sys.argv[1]
text = open(path).read()
for name in ('UNDER_TELEGRAM_BOT_TOKEN', 'UNDER_PRIVATE_KEY'):
    value = os.environ['TOKEN' if 'TOKEN' in name else 'KEY']
    text = re.sub(rf'^{name}=.*$', lambda m: f'{name}={value}', text, flags=re.M)
open(path, 'w').write(text)
PY
unset TOKEN KEY
chmod 600 "$ENV"
echo "Saved. Starting the bot (paused)..."
sudo systemctl restart automatic_trader
sleep 8
systemctl is-active automatic_trader
rm -f -- "$0"
