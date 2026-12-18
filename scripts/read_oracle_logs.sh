#!/usr/bin/env bash
# Read-only look at the bots' logs and trades on the Oracle server.
#
# Runs ON the server as ubuntu. A copy lives at /home/ubuntu/bin/soccer-logs: the "Read Oracle
# logs" GitHub workflow logs in with a key that can run only that command (authorized_keys
# "restrict,command=..."; see scripts/setup_logs_access.sh). It changes nothing: no restart, no
# git, no writes. It never prints .env files or keys.
#
# The request arrives as SSH_ORIGINAL_COMMAND = "<search term>|<hours>" (or as $1 when run by hand).
#   term   text to look for (case-insensitive, plain text, not a regex), letters/digits/space . _ -, max 40;
#          empty = no filter (the last lines only)
#   hours  how far back to read, 1-168 (default 24)
# Prints: matching journal lines of each bot service, then Reem's operations, fills and notices
# that match the term (read-only sqlite).
set -uo pipefail

REPO=${LOGS_REPO:-/home/ubuntu/soccer_monitor}
SERVICES=(soccer_monitor reem_trading under_trader sma_crossover_bot)
MAX_LINES=400

req=${SSH_ORIGINAL_COMMAND:-${1:-|24}}
term=${req%|*}
hours=${req##*|}
[ "$term" = "$req" ] && hours=24
term=$(printf '%s' "$term" | sed 's/^ *//; s/ *$//')
[[ "$hours" =~ ^[0-9]+$ ]] && [ "$hours" -ge 1 ] && [ "$hours" -le 168 ] || hours=24
if ! [[ "$term" =~ ^[A-Za-z0-9\ ._-]{0,40}$ ]]; then
    echo "STOP: the search term may only hold letters, digits, space . _ - (max 40)."; exit 2
fi

echo "Search: '${term:-<none>}' | last ${hours}h | $(date -u '+%Y-%m-%d %H:%M UTC')"

journal() {
    journalctl -u "$1" --since "-${hours}h" --no-pager -o short-iso 2>/dev/null \
        || sudo -n journalctl -u "$1" --since "-${hours}h" --no-pager -o short-iso 2>/dev/null
}

for svc in "${SERVICES[@]}"; do
    printf '\n==> journal: %s\n' "$svc"
    if ! systemctl cat "$svc" >/dev/null 2>&1; then echo "(service not installed)"; continue; fi
    if [ -n "$term" ]; then out=$(journal "$svc" | grep -iF -- "$term" | tail -n "$MAX_LINES")
    else out=$(journal "$svc" | tail -n 60); fi
    printf '%s\n' "${out:-(nothing found)}"
done

DB="$REPO/reem_trading/copy_state.sqlite3"
printf '\n==> Reem database (operations, fills, notices)\n'
if [ -f "$DB" ]; then
    python3 - "$DB" "$term" <<'PY'
import sqlite3, sys
path, term = sys.argv[1], sys.argv[2]
db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
like = f"%{term}%"
def show(title, sql, args):
    try:
        rows = db.execute(sql, args).fetchall()
    except sqlite3.Error as e:
        print(f"-- {title}: {e}"); return
    print(f"-- {title}: {len(rows)}")
    for r in rows:
        print("   ", " | ".join("" if v is None else str(v)[:300] for v in r))
show("operations", "SELECT id, state, intent, event, events, note, error, created FROM operations "
     "WHERE ? = '' OR intent LIKE ? OR event LIKE ? OR events LIKE ? OR note LIKE ? ORDER BY id DESC LIMIT 60",
     (term, like, like, like, like))
show("fills", "SELECT id, order_id, side, shares, price, asset FROM fills "
     "WHERE ? = '' OR asset LIKE ? OR order_id LIKE ? ORDER BY rowid DESC LIMIT 60", (term, like, like))
show("notices (Telegram texts)", "SELECT id, text FROM notices WHERE ? = '' OR text LIKE ? ORDER BY rowid DESC LIMIT 60",
     (term, like))
PY
else
    echo "(no database at $DB)"
fi
