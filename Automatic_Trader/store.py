"""SQLite state of the trader: alert cursor, per-match history, positions and the two audit logs.

Money and prices are stored as TEXT so Decimal values round-trip exactly.
"""
from __future__ import annotations

import sqlite3
import time
from decimal import Decimal

D = Decimal

SCHEMA = '''
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS matches (
    match_id TEXT PRIMARY KEY, blacklist_reason TEXT, positions_opened INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS match_alerts (
    id INTEGER PRIMARY KEY, match_id TEXT NOT NULL, token_id TEXT NOT NULL, line REAL NOT NULL,
    price TEXT NOT NULL, ts REAL NOT NULL, source_row INTEGER NOT NULL UNIQUE);
CREATE INDEX IF NOT EXISTS match_alerts_match ON match_alerts (match_id, ts);
CREATE INDEX IF NOT EXISTS match_alerts_token ON match_alerts (token_id);
CREATE TABLE IF NOT EXISTS positions (
    position_id TEXT PRIMARY KEY, match_id TEXT NOT NULL, title TEXT, league TEXT, condition_id TEXT, token_id TEXT NOT NULL,
    line REAL NOT NULL, alert_price TEXT NOT NULL, status TEXT NOT NULL,
    entry_price TEXT, shares TEXT, usdc_invested TEXT, entry_fee_usdc TEXT, entry_ts REAL,
    tp_order_id TEXT, tp_target_price TEXT,
    exit_type TEXT, exit_price TEXT, exit_ts REAL, net_pnl_usdc TEXT,
    latency_ms INTEGER, slippage_cents TEXT, realized_usdc TEXT NOT NULL DEFAULT '0', created REAL NOT NULL,
    target_usdc TEXT, cap_price TEXT);
CREATE TABLE IF NOT EXISTS alerts_log (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, alert_ts REAL, match_id TEXT, line REAL, alert_price TEXT,
    decision TEXT NOT NULL, best_ask TEXT, spread TEXT, title TEXT, league TEXT);
CREATE TABLE IF NOT EXISTS trades_log (
    position_id TEXT PRIMARY KEY, match_id TEXT, line REAL, alert_price TEXT, actual_entry_price TEXT,
    execution_latency_ms INTEGER, slippage_cents TEXT, shares TEXT, entry_fee_usdc TEXT, exit_type TEXT,
    exit_price TEXT, hold_duration_sec REAL, net_pnl_usdc TEXT, closed_ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS reports (day TEXT PRIMARY KEY);
-- U5.5 alerts that passed the rules and wait for a higher line (rules.WAIT_SECONDS) before they are bought.
CREATE TABLE IF NOT EXISTS pending_entries (
    row_id INTEGER PRIMARY KEY, match_id TEXT NOT NULL, token_id TEXT NOT NULL, condition_id TEXT, alert_ts REAL NOT NULL,
    title TEXT, league TEXT, line REAL NOT NULL, price TEXT NOT NULL, elapsed TEXT, due_ts REAL NOT NULL);
'''

# Statuses that still hold shares or an order and need watching.
ACTIVE = ('ENTERING', 'ACCUMULATING', 'OPEN', 'HOLD_SETTLEMENT')


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        for table, column in (('positions', 'league'), ('positions', 'target_usdc'), ('positions', 'cap_price'),
                              ('alerts_log', 'title'), ('alerts_log', 'league'), ('alerts_log', 'elapsed')):
            if column not in {r[1] for r in self.db.execute(f'PRAGMA table_info({table})')}:
                with self.db:
                    self.db.execute(f'ALTER TABLE {table} ADD COLUMN {column} TEXT')

    def close(self):
        self.db.close()

    # meta
    def get(self, key, default=None):
        row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row['value'] if row else default

    def put(self, key, value):
        with self.db:
            self.db.execute('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            (key, str(value)))

    # matches
    def match(self, match_id):
        row = self.db.execute('SELECT * FROM matches WHERE match_id=?', (match_id,)).fetchone()
        return (row['blacklist_reason'], row['positions_opened']) if row else (None, 0)

    def blacklist(self, match_id, reason):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO matches (match_id) VALUES (?)', (match_id,))
            self.db.execute('UPDATE matches SET blacklist_reason=COALESCE(blacklist_reason, ?) WHERE match_id=?',
                            (reason, match_id))

    def count_opened(self, match_id):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO matches (match_id) VALUES (?)', (match_id,))
            self.db.execute('UPDATE matches SET positions_opened=positions_opened+1 WHERE match_id=?', (match_id,))

    def release_match(self, match_id):
        """An entry that bought nothing does not use up the match's one position."""
        with self.db:
            self.db.execute('UPDATE matches SET positions_opened=MAX(positions_opened-1, 0) WHERE match_id=?', (match_id,))

    def ensure_counted(self, match_id):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO matches (match_id) VALUES (?)', (match_id,))
            self.db.execute('UPDATE matches SET positions_opened=MAX(positions_opened, 1) WHERE match_id=?', (match_id,))

    # alert history (rule 0: every parsed alert is recorded, traded or not)
    def token_seen(self, token_id):
        return self.db.execute('SELECT 1 FROM match_alerts WHERE token_id=?', (token_id,)).fetchone() is not None

    def add_alert(self, alert):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO match_alerts (match_id,token_id,line,price,ts,source_row) VALUES (?,?,?,?,?,?)',
                            (alert.match_id, alert.token_id, alert.line, str(alert.price), alert.ts, alert.row_id))

    def log_alert(self, alert, decision, best_ask=None, spread=None):
        with self.db:
            self.db.execute('''INSERT INTO alerts_log (ts,alert_ts,match_id,line,alert_price,decision,best_ask,spread,title,league,elapsed)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                            (time.time(), alert.ts, alert.match_id, alert.line, str(alert.price), decision,
                             None if best_ask is None else str(best_ask), None if spread is None else str(spread),
                             alert.title, alert.league, getattr(alert, 'elapsed', None) or None))

    # alerts waiting for a higher line
    def add_pending(self, alert, due_ts):
        with self.db:
            self.db.execute('''INSERT OR IGNORE INTO pending_entries
                               (row_id,match_id,token_id,condition_id,alert_ts,title,league,line,price,elapsed,due_ts)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                            (alert.row_id, alert.match_id, alert.token_id, alert.condition_id, alert.ts, alert.title,
                             alert.league, alert.line, str(alert.price), alert.elapsed, due_ts))

    def pending_due(self, now):
        return self.db.execute('SELECT * FROM pending_entries WHERE due_ts<=? ORDER BY due_ts', (now,)).fetchall()

    def has_pending(self, match_id):
        return self.db.execute('SELECT 1 FROM pending_entries WHERE match_id=?', (match_id,)).fetchone() is not None

    def drop_pending(self, row_id):
        with self.db:
            self.db.execute('DELETE FROM pending_entries WHERE row_id=?', (row_id,))

    def recent_decisions(self, count=15):
        return self.db.execute('SELECT * FROM alerts_log ORDER BY id DESC LIMIT ?', (count,)).fetchall()

    # positions
    def open_count(self):
        return self.db.execute(f"SELECT COUNT(*) FROM positions WHERE status IN ({','.join('?' * len(ACTIVE))})",
                               ACTIVE).fetchone()[0]

    def create_position(self, position_id, alert):
        with self.db:
            self.db.execute('''INSERT INTO positions (position_id,match_id,title,league,condition_id,token_id,line,alert_price,status,created)
                               VALUES (?,?,?,?,?,?,?,?,'ENTERING',?)''',
                            (position_id, alert.match_id, alert.title, getattr(alert, 'league', ''), alert.condition_id,
                             alert.token_id, alert.line, str(alert.price), time.time()))
        self.count_opened(alert.match_id)

    def update_position(self, position_id, **fields):
        names = ', '.join(f'{k}=?' for k in fields)
        values = [str(v) if isinstance(v, Decimal) else v for v in fields.values()]
        with self.db:
            self.db.execute(f'UPDATE positions SET {names} WHERE position_id=?', (*values, position_id))

    def positions(self, *statuses):
        marks = ','.join('?' * len(statuses))
        return self.db.execute(f'SELECT * FROM positions WHERE status IN ({marks}) ORDER BY created', statuses).fetchall()

    def position(self, position_id):
        return self.db.execute('SELECT * FROM positions WHERE position_id=?', (position_id,)).fetchone()

    def close_position(self, position_id, status, exit_type, exit_price, net_pnl, now=None):
        now = time.time() if now is None else now
        self.update_position(position_id, status=status, exit_type=exit_type, exit_price=exit_price,
                             exit_ts=now, net_pnl_usdc=net_pnl)
        row = self.position(position_id)
        entry_ts = row['entry_ts'] or row['created']
        with self.db:
            self.db.execute('''INSERT OR REPLACE INTO trades_log VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                            (position_id, row['match_id'], row['line'], row['alert_price'], row['entry_price'],
                             row['latency_ms'], row['slippage_cents'], row['shares'], row['entry_fee_usdc'], exit_type,
                             None if exit_price is None else str(exit_price), now - entry_ts, str(net_pnl), now))

    def positions_entered_between(self, start, end):
        """Every position that was really bought in [start, end), whatever its state now."""
        return self.db.execute('SELECT * FROM positions WHERE entry_price IS NOT NULL AND entry_ts>=? AND entry_ts<? ORDER BY entry_ts',
                               (start, end)).fetchall()

    # reports
    def trades_since(self, start=None):
        if start is None:
            return self.db.execute('SELECT * FROM trades_log ORDER BY closed_ts').fetchall()
        return self.db.execute('SELECT * FROM trades_log WHERE closed_ts>=? ORDER BY closed_ts', (start,)).fetchall()

    def trades_between(self, start, end):
        return self.db.execute('SELECT * FROM trades_log WHERE closed_ts>=? AND closed_ts<? ORDER BY closed_ts',
                               (start, end)).fetchall()

    def all_pnl(self):
        return sum((D(r['net_pnl_usdc']) for r in self.db.execute('SELECT net_pnl_usdc FROM trades_log')), D(0))

    def report_sent(self, day):
        return self.db.execute('SELECT 1 FROM reports WHERE day=?', (day,)).fetchone() is not None

    def mark_report(self, day):
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO reports VALUES (?)', (day,))
