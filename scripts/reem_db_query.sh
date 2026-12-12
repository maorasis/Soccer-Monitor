#!/usr/bin/env bash
# Read-only report on Reem's copy-bot database, to see why a source buy was or wasn't copied.
#
# Runs ON the server as ubuntu. A copy lives at /home/ubuntu/bin/reem-db-query: the
# "Reem DB query" GitHub workflow logs in with a key that can run only that command
# (authorized_keys "restrict,command=..."; see scripts/setup_db_query_access.sh). The search term
# arrives as the SSH command line ($SSH_ORIGINAL_COMMAND): letters, digits, spaces and . - _ only.
# The database is opened read-only (SQLite mode=ro): nothing is changed, no service is touched.
# The signed orders (operations.signed) and the identity wallets are never printed.
set -euo pipefail

DB=${REEM_DB:-/home/ubuntu/soccer_monitor/reem_trading/copy_state.sqlite3}
TERM_RAW=${1:-${SSH_ORIGINAL_COMMAND:-}}
LIMIT=${REEM_DB_LIMIT:-15}
if [[ ! "$TERM_RAW" =~ ^[A-Za-z0-9\ ._-]{0,60}$ ]]; then
    echo "Search term may only contain letters, digits, spaces and . - _ (max 60)."; exit 2
fi
[ -f "$DB" ] || { echo "Database not found: $DB"; exit 3; }

exec python3 -I - "$DB" "$TERM_RAW" "$LIMIT" <<'PY'
import sqlite3, sys, time
path, term, limit = sys.argv[1], sys.argv[2].strip(), int(sys.argv[3])
db = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
db.row_factory = sqlite3.Row
like = f'%{term}%'

def show(title, sql, args=()):
    print(f'\n=== {title} ===')
    rows = db.execute(sql, args).fetchall()
    if not rows:
        print('(none)')
    for r in rows:
        print(' | '.join(f'{k}={r[k]}' for k in r.keys() if r[k] is not None))

def when(col):
    return f"datetime({col},'unixepoch')"

show('controls', 'SELECT name, value FROM controls')
show(f'notices matching "{term}" (newest first; skip:<id> rows hold the reason a buy was not copied)',
     f'SELECT id, sent, {when("created")} AS created, text FROM notices WHERE text LIKE ? OR id LIKE ? '
     'ORDER BY rowid DESC LIMIT ?', (like, like, limit))
show(f'approvals matching "{term}"',
     f'SELECT id, state, reason, amount, source_cost, {when("created")} AS created, {when("deadline")} AS deadline, '
     'settled, text FROM approvals WHERE text LIKE ? OR asset LIKE ? ORDER BY id DESC LIMIT ?', (like, like, limit))
show(f'operations matching "{term}" (no signed payload)',
     f'SELECT id, state, error, note, intent, source_order, {when("created")} AS created '
     'FROM operations WHERE note LIKE ? OR intent LIKE ? OR error LIKE ? ORDER BY id DESC LIMIT ?',
     (like, like, like, limit))
show('latest notices overall', f'SELECT id, {when("created")} AS created, text FROM notices ORDER BY rowid DESC LIMIT ?', (limit,))
show('latest operations overall',
     f'SELECT id, state, error, note, {when("created")} AS created FROM operations ORDER BY id DESC LIMIT ?', (limit,))
PY
