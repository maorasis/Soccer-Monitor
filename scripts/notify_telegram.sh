#!/usr/bin/env bash
# Send a short host notice to the soccer bot's Telegram chat: notify_telegram.sh "text"
#
# Used by the deploy (scripts/deploy_oracle.sh) and by bot-failure-notify@.service.
# Reads only TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from football_monitor/.env and never
# prints them; the token goes to curl on stdin, so it doesn't show in the process list.
# A notice is best effort: a failure is reported on stderr and the exit code is still 0.
set -uo pipefail

ENV_FILE=${NOTIFY_ENV_FILE:-"$(dirname "$0")/../football_monitor/.env"}
text=${1:?usage: notify_telegram.sh TEXT}

env_value() {  # last NAME=value line, without quotes or a Windows line ending
    grep -E "^$1=" "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '\r' | sed -E 's/^["'\'']//; s/["'\'']$//'
}
token=$(env_value TELEGRAM_BOT_TOKEN)
chat=$(env_value TELEGRAM_CHAT_ID)
if [ -z "$token" ] || [ -z "$chat" ]; then
    echo "Telegram notice not sent: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing in football_monitor/.env" >&2
    exit 0
fi
status=$(printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$token" \
    | curl -sS -K - --max-time 20 -o /dev/null -w '%{http_code}' \
        --data-urlencode "chat_id=$chat" --data-urlencode "text=$text" \
        --data-urlencode "disable_web_page_preview=true" 2>/dev/null) || status=error
[ "$status" = 200 ] || echo "Telegram notice not sent (HTTP $status)." >&2
exit 0
