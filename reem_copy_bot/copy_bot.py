"""Copy confirmed Polymarket fills and mirror resting SELL orders for one account."""
from __future__ import annotations

import argparse
import base64
import dataclasses
import fcntl
import hashlib
import hmac
import json
import logging
import math
import os
import re
import signal
import sqlite3
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from pathlib import Path
from types import SimpleNamespace

import messages

logger = logging.getLogger('ReemTrading')
# The bot is put to sleep by the owner: main() does nothing, so no Telegram command (Resume included)
# is heard and nothing is read or traded. To wake it, set False, merge to main and deploy.
DORMANT = True
D = Decimal
ZERO = D(0)
CENT = D('.01')
SHARE = D('.000001')
LOT = D('.01')  # Polymarket order sizes have two decimals.
SELL_ATTEMPTS = 6
SELL_RETRY_SECONDS = 30
BUY_RETRY_SECONDS = 120  # A buy refused because Polymarket was busy is retried this long after the source fill.
PENDING_GRACE_SECONDS = 90  # How long a send with an unknown outcome is looked for before it counts as not placed.
LOOKUP_GRACE_SECONDS = 120  # How long a buy waits for market details before treating the market as non-sports.
STATUS_REFRESH_SECONDS = 60  # Cash and bet value shown in Status are re-read this often, and after any account activity.
HISTORY_LOOKBACK_SECONDS = 6 * 3600  # Trade history read on every poll, at least; older trades only while still unfinished.
FULL_SCAN_SECONDS = 3600  # The whole history since the bot started is re-read this often, to catch a late-listed trade.
FINAL_TRADE_STATES = ('CONFIRMED', 'FAILED')

class Halt(RuntimeError):
    """Stop copying until an execution or configuration problem is resolved."""


class SkipBuy(Halt):
    """Permanently skip a source BUY whose current ask exceeds its price cap."""
    def __init__(self, text, code=None, detail=None):
        super().__init__(text)
        self.code, self.detail = code, detail  # The error type and Polymarket's own words, for the notice.


class Retry(Exception):
    """A temporary problem (chain node, API glitch): skip this cycle and try again."""


class Balances:
    """Share balances read from the chain on first use and kept for the rest of one cycle.

    Most cycles copy nothing, so balances are only read for a decision that needs them.
    """
    def __init__(self, read):
        self._read, self._cache = read, {}
    def get(self, asset, default=ZERO):
        asset = str(asset)
        if asset not in self._cache:
            self._cache[asset] = self._read(asset)
        return self._cache[asset]


class Account:
    """Reem's cash (net of her open BUY orders) and share balances for one cycle, read on first use."""
    def __init__(self, cash_reader, reserved, position_reader):
        self._cash_reader, self._reserved, self._cash = cash_reader, reserved, None
        self.positions = Balances(position_reader)
    @property
    def cash(self):
        if self._cash is None:
            self._cash = valid_cash(self._cash_reader()) - self._reserved
        return self._cash


def valid_cash(value):
    cash = D(value)
    if not cash.is_finite() or cash < 0:
        raise Retry('Invalid collateral balance')
    return cash


def redact(text):
    """Remove credentials from text bound for logs: secret settings, and URL paths that can hold API keys."""
    text = re.sub(r'(https?://)(?:[^@/\s\'"]*@)?([^/\s\'"]+)[^\s\'"]*', r'\1\2/…', str(text))
    for name, value in os.environ.items():
        if value and len(value) >= 6 and (name == 'POLYGON_RPC_URL'
                                         or any(word in name for word in ('TOKEN', 'KEY', 'SECRET', 'PASSPHRASE'))):
            text = text.replace(value, '[REDACTED]')
    return text


def describe_failure(exc):
    """'Type (host, HTTP status): message' for a failed read, without URLs or credentials."""
    host = status = None
    for error in (exc, exc.__cause__, exc.__context__):
        if error is None:
            continue
        try:
            host = host or error.request.url.host
        except Exception:
            pass
        response = getattr(error, 'response', None)
        status = status or getattr(response, 'status_code', None) or getattr(error, 'status', None)
    where = ', '.join(str(part) for part in (host, status and f'HTTP {status}') if part)
    # An HTTP status error's text only repeats the status and the full URL.
    message = '' if status and hasattr(exc, 'response') else redact(str(exc))[:200]
    cause = exc.__cause__
    if cause is not None and not message:
        message = type(cause).__name__
    elif cause is not None:
        message += f' [{type(cause).__name__}]'
    return type(exc).__name__ + (f' ({where})' if where else '') + (f': {message}' if message else '')


def positive(value):
    value = D(value)
    if not value.is_finite() or value <= 0:
        raise ValueError('Amounts and account equity must be finite and positive')
    return value


def validate_source_wallet(signer, wallet):
    from polymarket.environments import PRODUCTION
    from polymarket._internal.wallet import try_classify_wallet_type
    if try_classify_wallet_type(signer=signer, wallet=wallet, config=PRODUCTION._config.wallet_derivation) is None:
        raise Halt('SOURCE_SIGNER_ADDRESS does not own SOURCE_WALLET_ADDRESS; regenerate credentials using the correct source account owner key')


MIN_BUY = D('1')  # Polymarket's minimum market BUY in dollars.
FEE_RESERVE_MIN = D('0.10')  # Cash kept back from a buy for the exchange fee: at least this much...
FEE_RESERVE_RATE = D('0.01')  # ...or this share of the cash.
FEE_RETRIES = 5  # A buy refused for balance is retried this many times, each with a larger fee reserve.
APPROVAL_SECONDS = float(os.getenv('APPROVAL_MINUTES', '30')) * 60


def copy_factor(source_order_total):
    """Bets up to $50 are copied 1:1; larger bets are copied at 80%."""
    return D(1) if positive(source_order_total) <= messages.SAME_AMOUNT_LIMIT else messages.LARGE_BET_FACTOR


def buy_amount(source_cost, factor):
    return (positive(source_cost) * D(factor)).quantize(CENT, rounding=ROUND_DOWN)


def sell_shares(source_sold, source_before, follower_before):
    sold, before = positive(source_sold), positive(source_before)
    # Rounding or a late transfer can make the sale look larger than the position: then everything was sold.
    sold = min(sold, before)
    return (sold / before * positive(follower_before)).quantize(SHARE, rounding=ROUND_DOWN)


@dataclasses.dataclass(frozen=True)
class Fill:
    id: str
    asset: str
    side: str
    shares: Decimal
    price: Decimal
    order_id: str
    timestamp: float
    tx_hash: str | None = None
    source_before: Decimal | None = None
    chain_sequence: tuple[int, int] | None = None


def source_fills(trades, wallet):
    """Maker fills can have a different side and asset from the enclosing taker trade."""
    fills = []
    for trade in trades:
        if trade.status != 'CONFIRMED':
            continue
        if trade.trader_side == 'TAKER':
            legs = [(trade.taker_order_id, trade.asset_id, trade.side, trade.size, trade.price)]
        else:
            legs = [(m.order_id, m.asset_id, m.side, m.matched_amount, m.price)
                    for m in trade.maker_orders if m.maker_address.lower() == wallet.lower()]
        for order, asset, side, shares, price in legs:
            if not D(shares).is_finite() or D(shares) <= 0:
                continue  # Empty maker legs carry nothing to copy.
            if not D(price).is_finite() or not ZERO < D(price) <= 1:
                logger.warning('Ignoring source fill with invalid price %s in trade %s', price, trade.id)
                continue
            fills.append(Fill(f'{trade.id}:{order}:{asset}', str(asset), side, shares, price,
                              order, trade.matched_at.timestamp(), getattr(trade, 'transaction_hash', None)))
    return sorted(fills, key=lambda f: (f.timestamp, f.id))


def source_unfinished(raw_trades, wallet, store):
    """(time, reason) of source trades still settling and source fills not handled yet."""
    items = [(t.matched_at.timestamp(), 'source trade not settled') for t in raw_trades if t.status not in FINAL_TRADE_STATES]
    items += [(f.timestamp, 'source fill not handled yet') for f in source_fills(raw_trades, wallet) if not store.seen(f.id)]
    return items


def follower_unfinished(raw_trades, store):
    """(time, reason) of Reem's trades still settling and of orders the bot sent that are not finished.

    An order's fills can't precede its creation, so reading from then covers every fill it needs.
    """
    items = [(t.matched_at.timestamp(), 'Reem trade not settled') for t in raw_trades if t.status not in FINAL_TRADE_STATES]
    for row in store.db.execute("SELECT state, follower_id, reconciled, created FROM operations "
                                "WHERE state='pending' OR (follower_id IS NOT NULL AND reconciled IS NULL)"):
        created = float(row['created']) - 5 if row['created'] else 0.0  # Unknown age (older state file): read everything.
        items.append((created, 'send with unknown outcome' if row['state'] == 'pending' else 'Reem order not finished'))
    return items


class HistoryWindow:
    """Where each poll starts reading trade history, so it stays small as the history grows.

    A read covers the last HISTORY_LOOKBACK_SECONDS and reaches further back only to the oldest item that is still
    unfinished: a trade not settled, a source fill not handled yet, or an order the bot sent that isn't finished.
    Everything finished is already in the state file. The full history is read at startup, every FULL_SCAN_SECONDS,
    and whenever the window can't be worked out.
    """
    def __init__(self, store, source_wallet):
        self.store, self.source_wallet = store, source_wallet
        self.source_trades = self.follower_trades = None
        self.next_full = 0.0
        self.logged = {}
    def starts(self):
        """(source_start, follower_start, full) for the next read."""
        started = self.store.started
        if self.source_trades is None or self.follower_trades is None or time.monotonic() >= self.next_full:
            return started, started, True
        try:
            now = time.time()
            return (self._start('source', now, source_unfinished(self.source_trades, self.source_wallet, self.store)),
                    self._start('Reem', now, follower_unfinished(self.follower_trades, self.store)), False)
        except Exception as exc:
            logger.warning('Trade history window unavailable (%s); reading the full history', type(exc).__name__)
            return started, started, True
    def _start(self, who, now, items):
        start = now - HISTORY_LOOKBACK_SECONDS
        oldest = min(items, default=None)
        if oldest is not None and oldest[0] < start:
            start = oldest[0]
            if self.logged.get(who) != oldest:
                logger.info('Reading %s trade history from %s: %s', who,
                            datetime.fromtimestamp(max(start, self.store.started), timezone.utc).strftime('%Y-%m-%d %H:%M UTC'),
                            oldest[1])
        self.logged[who] = oldest if oldest is not None and oldest[0] < now - HISTORY_LOOKBACK_SECONDS else None
        return max(self.store.started, start)
    def read(self, source_trades, follower_trades, full):
        """Record a successful read; the next window is worked out from it."""
        self.source_trades, self.follower_trades = list(source_trades), list(follower_trades)
        if full:
            self.next_full = time.monotonic() + FULL_SCAN_SECONDS
            logger.info('Full trade history read: %d source trades, %d of Reem\'s', len(self.source_trades), len(self.follower_trades))


class Store:
    def __init__(self, path, source_wallet, follower_wallet, started=None):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS identity (source TEXT, follower TEXT, started REAL);
            CREATE TABLE IF NOT EXISTS controls (name TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS notices (id TEXT PRIMARY KEY, text TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, credit TEXT NOT NULL DEFAULT '0', asset TEXT);
            CREATE TABLE IF NOT EXISTS operations (
                id INTEGER PRIMARY KEY, intent TEXT NOT NULL, signed TEXT, state TEXT NOT NULL,
                follower_id TEXT UNIQUE, source_order TEXT, fingerprint TEXT, active INTEGER DEFAULT 0,
                error TEXT
            );
            CREATE TABLE IF NOT EXISTS fills (id TEXT PRIMARY KEY, order_id TEXT, asset TEXT, side TEXT, shares TEXT, price TEXT);
            CREATE TABLE IF NOT EXISTS order_tiers (order_id TEXT PRIMARY KEY, total TEXT NOT NULL, factor TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS approvals (
                id INTEGER PRIMARY KEY, order_id TEXT NOT NULL, asset TEXT NOT NULL, events TEXT NOT NULL,
                amount TEXT NOT NULL, source_cost TEXT NOT NULL, created REAL NOT NULL, deadline REAL NOT NULL,
                state TEXT NOT NULL, reason TEXT, text TEXT, message_id INTEGER, shown TEXT, settled INTEGER NOT NULL DEFAULT 0
            );
        ''')
        if 'price' not in {r[1] for r in self.db.execute('PRAGMA table_info(fills)')}:
            self.db.execute('ALTER TABLE fills ADD COLUMN price TEXT')
        for table, column in (('notices', 'markup'), ('notices', 'created'), ('operations', 'note'), ('operations', 'event'),
                              ('operations', 'created'), ('operations', 'reconciled'),
                              ('operations', 'events'), ('operations', 'credit'), ('operations', 'error_code')):
            if column not in {r[1] for r in self.db.execute(f'PRAGMA table_info({table})')}:
                self.db.execute(f'ALTER TABLE {table} ADD COLUMN {column} TEXT')
        identity = self.db.execute('SELECT * FROM identity').fetchone()
        if identity is None:
            with self.db:
                self.db.execute('INSERT INTO identity VALUES (?,?,?)',
                                (source_wallet.lower(), follower_wallet.lower(), started if started is not None else math.ceil(time.time())))
            identity = self.db.execute('SELECT * FROM identity').fetchone()
        if (identity['source'], identity['follower']) != (source_wallet.lower(), follower_wallet.lower()):
            self.db.close()
            raise Halt('State belongs to different wallets; use a separate state file')
        self.started = identity['started']
    @property
    def paused(self):
        return self.control('paused') == '1'
    def control(self, name):
        row = self.db.execute('SELECT value FROM controls WHERE name=?', (name,)).fetchone()
        return None if row is None else row[0]
    def set_control(self, name, value):
        self.db.execute('INSERT OR REPLACE INTO controls VALUES (?,?)', (name, value))
    def notice(self, key, text, markup=None):
        self.db.execute('INSERT OR IGNORE INTO notices (id,text,markup,created) VALUES (?,?,?,?)',
                        (key, text, json.dumps(markup) if markup else None, datetime.now(timezone.utc).isoformat()))
    def order_factor(self, order_id, total):
        """The 50$ tier is fixed the first time a source order is seen, so later partial fills follow it."""
        row = self.db.execute('SELECT factor FROM order_tiers WHERE order_id=?', (order_id,)).fetchone()
        if row:
            return D(row[0])
        factor = copy_factor(total)
        with self.db:
            self.db.execute('INSERT INTO order_tiers VALUES (?,?,?)', (order_id, str(total), str(factor)))
        return factor
    def open_approval(self, order_id):
        return self.db.execute('SELECT * FROM approvals WHERE order_id=? AND settled=0 ORDER BY id DESC', (order_id,)).fetchone()
    def average_cost(self, asset):
        rows = list(self.db.execute("SELECT shares,price FROM fills WHERE asset=? AND side='BUY' AND price IS NOT NULL", (asset,)))
        count = sum((D(r['shares']) for r in rows), ZERO)
        return sum((D(r['shares']) * D(r['price']) for r in rows), ZERO) / count if count else None
    def close(self):
        self.db.close()
    def seen(self, event):
        return self.db.execute('SELECT 1 FROM seen WHERE id=?', (event,)).fetchone() is not None
    def mark(self, event, asset=None, credit=ZERO):
        self.db.execute('INSERT OR IGNORE INTO seen VALUES (?,?,?)', (event, str(credit), asset))
    def operations(self):
        return list(self.db.execute('SELECT * FROM operations ORDER BY id'))
    def owned(self):
        return {r['follower_id'] for r in self.operations() if r['follower_id']}
    def ingest(self, fills, describe=None, owned=None):
        """Record Reem's new fills of orders the bot sent, with a notice for each.

        Most fills in the read window were recorded on an earlier poll; they are skipped before
        their message is built, since building it can look the market up on Polymarket.
        """
        owned = self.owned() if owned is None else owned
        with self.db:
            for fill in fills:
                if fill.order_id not in owned:
                    continue
                if self.db.execute('SELECT 1 FROM fills WHERE id=?', (fill.id,)).fetchone():
                    continue
                # The text is built before inserting, so a SELL's result uses the buy cost before this sale.
                text = describe(fill) if describe else f'Confirmed fill: {fill.side} {fill.shares} shares at ${fill.price} per share.'
                self.db.execute('INSERT OR IGNORE INTO fills (id,order_id,asset,side,shares,price) VALUES (?,?,?,?,?,?)',
                                (fill.id, fill.order_id, fill.asset, fill.side, str(fill.shares), str(fill.price)))
                self.notice('fill:' + fill.id, text)
    def inventory(self, asset):
        return sum((D(r['shares']) * (1 if r['side'] == 'BUY' else -1)
                    for r in self.db.execute('SELECT side,shares FROM fills WHERE asset=?', (asset,))), ZERO)
    def credit(self, asset):
        limits = {r['follower_id'] for r in self.operations() if json.loads(r['intent'])['kind'] == 'limit'}
        sold = sum((D(r['shares']) for r in self.db.execute("SELECT * FROM fills WHERE asset=? AND side='SELL'", (asset,))
                    if r['order_id'] in limits), ZERO)
        used = sum((D(r['credit']) for r in self.db.execute('SELECT credit FROM seen WHERE asset=?', (asset,))), ZERO)
        return max(ZERO, sold - used)



def balance_rejection(reason):
    text = str(reason or '').lower()
    return 'not enough balance' in text or 'not_enough_balance' in text


def balance_and_fee(reason):
    """The account balance and fee estimate (dollars) quoted in a 'not enough balance' refusal; None if absent."""
    text = str(reason or '').lower()
    found = []
    for name in ('balance', 'fee estimate'):
        match = re.search(name + r': (\d+)', text)
        found.append(D(match.group(1)) / 1000000 if match else None)
    return found[0], found[1]


def rejection(exc):
    """(status, reason) when the order was definitely not placed, else None (outcome unknown)."""
    from polymarket.errors import (RequestRejectedError, RateLimitError, UserInputError, InsufficientAllowanceError,
                                   InsufficientLiquidityError, SigningError)
    if isinstance(exc, RateLimitError) or (isinstance(exc, RequestRejectedError) and exc.status == 429):
        return 429, 'HTTP 429 rate limit: try again'
    if isinstance(exc, RequestRejectedError) and 400 <= exc.status < 500:
        return exc.status, f'HTTP {exc.status} {exc.code or str(exc)[:160]}'
    if isinstance(exc, (UserInputError, InsufficientAllowanceError, InsufficientLiquidityError, SigningError)):
        return 400, f'{type(exc).__name__}: {str(exc)[:160]}'  # Raised before anything was sent.
    return None


def transient(exc):
    """Read failures that should be retried rather than stop copying."""
    from polymarket.errors import (RequestRejectedError, UnexpectedResponseError, RateLimitError, TransportError,
                                   TimeoutError as SdkTimeout, ConnectionLostError)
    from pydantic import ValidationError
    if isinstance(exc, (Retry, UnexpectedResponseError, RateLimitError, TransportError, SdkTimeout, ConnectionLostError,
                        json.JSONDecodeError, ValidationError)):
        return True  # A non-JSON error page or an unexpected row shape: read again next cycle.
    if isinstance(exc, sqlite3.OperationalError) and 'locked' in str(exc):
        return True
    return isinstance(exc, RequestRejectedError) and (exc.status == 429 or exc.status >= 500)


def own_legs(trades, wallet, order_id):
    """(status, shares) of every leg of `order_id` in `trades`, whatever its settlement status."""
    legs = []
    for trade in trades:
        if trade.trader_side == 'TAKER' and trade.taker_order_id == order_id:
            legs.append((trade.status, trade.size))
        elif trade.trader_side != 'TAKER':
            legs += [(trade.status, m.matched_amount) for m in trade.maker_orders
                     if m.order_id == order_id and m.maker_address.lower() == wallet.lower()]
    return legs


def fingerprint(order):
    return json.dumps([str(order.price), str(order.original_size),
                       order.expires_at.isoformat() if order.expires_at else None])


class CopyBot:
    def __init__(self, store, broker, sale_position_reader=None):
        self.store, self.broker = store, broker
        self.sale_position_reader = sale_position_reader
    def info(self, asset):
        return self.broker.market(asset)
    def managed(self, follower, asset):
        """Shares of `asset` this bot bought that Reem still holds. Her balance is read only when the bot bought some."""
        inventory = self.store.inventory(asset)
        return min(inventory, follower.positions.get(asset, ZERO)) if inventory > 0 else ZERO
    def describe(self, fill):
        """Telegram text for one of Reem's own confirmed fills."""
        info = self.info(fill.asset)
        if fill.side == 'BUY':
            row = self.store.db.execute('SELECT note FROM operations WHERE follower_id=?', (fill.order_id,)).fetchone()
            return messages.bought(info, fill.shares, fill.price, row['note'] if row else None)
        return messages.sold(info, fill.shares, fill.price, self.store.average_cost(fill.asset))
    def cancel(self, operation):
        """Cancel a mirrored sell order. Returns False while the exchange has not confirmed it (retried next cycle)."""
        if self.store.paused:
            return False
        asset = json.loads(operation['intent'])['asset_id'] if 'intent' in operation.keys() else None
        if not self.broker.cancel(operation['follower_id']):
            with self.store.db:
                self.store.notice(f"cancel-pending:{operation['id']}", messages.cancel_pending(self.info(asset) if asset else {}))
            return False
        with self.store.db:
            self.store.db.execute('UPDATE operations SET active=0 WHERE id=?', (operation['id'],))
            self.store.notice(f"cancel:{operation['id']}", messages.sell_order_cancelled(self.info(asset) if asset else {}))
        return True
    def submit(self, intent, *, events=(), credit=ZERO, source_order=None, order_fingerprint=None, source=None,
               note=None, info=None):
        """Returns (status, reason). status is 'submitted', 'unplaceable' (the order could not be built, e.g. the
        price moved or the market closed), 'rejected' (the exchange refused it) or 'unknown' (the connection failed
        mid-send; resolved from Reem's history in later cycles); None while paused. Only refused credentials stop."""
        if self.store.paused:
            return None, None
        events = [events] if isinstance(events, str) else list(events)
        event = events[0] if events else None
        info = info if info is not None else self.info(intent['asset_id'])
        try:
            signed = self.broker.prepare(intent)
        except SkipBuy as exc:
            if not (intent['kind'] == 'market' and intent['side'] == 'BUY'):
                # Recorded so the same source order or sale is not rebuilt every cycle.
                with self.store.db:
                    self.store.db.execute('''INSERT INTO operations (intent,state,source_order,fingerprint,error,error_code,event,created)
                        VALUES (?,'rejected',?,?,?,?,?,?)''', (json.dumps(intent), source_order, order_fingerprint, str(exc),
                                                           getattr(exc, 'code', None) or messages.buy_failure(getattr(exc, 'detail', None) or str(exc)).code,
                                                           event, time.time()))
            return 'unplaceable', messages.Reason(str(exc), exc.code, exc.detail)
        payload = dataclasses.asdict(signed) if dataclasses.is_dataclass(signed) else signed
        # The durable claim precedes POST. Unknown outcomes are never blindly replayed.
        with self.store.db:
            cursor = self.store.db.execute('''INSERT INTO operations
                (intent,signed,state,source_order,fingerprint,note,event,created,events,credit)
                VALUES (?,?,'pending',?,?,?,?,?,?,?)''',
                (json.dumps(intent), json.dumps(payload), source_order, order_fingerprint, note, event, time.time(),
                 json.dumps(events), str(credit)))
            operation_id = cursor.lastrowid
        try:
            response = self.broker.post(signed)
        except Exception as exc:
            found = rejection(exc)
            if found is None:
                # Never resent blindly: the next cycles look for it in Reem's orders and trades.
                logger.warning('Submission outcome unknown for operation %s (%s); checking Reem\'s history',
                               operation_id, type(exc).__name__)
                return 'unknown', None
            status, reason = found
            response = SimpleNamespace(ok=False, code=reason)
            if status in (401, 403):
                with self.store.db:
                    self.store.db.execute("UPDATE operations SET state='rejected',error=?,error_code=? WHERE id=?",
                                      (reason, messages.buy_failure(reason).code, operation_id))
                raise Halt('Polymarket refused the account credentials; check them before restarting')
        if not response.ok:
            reason = str(response.code) + (f": {response.message}" if getattr(response, 'message', None) else '')
            with self.store.db:
                self.store.db.execute("UPDATE operations SET state='rejected',error=?,error_code=? WHERE id=?",
                                      (reason, messages.buy_failure(reason).code, operation_id))
            logger.warning('Copy rejected (%s); operation %s; source %s', reason, operation_id, source)
            return 'rejected', reason
        with self.store.db:
            self.store.db.execute("UPDATE operations SET state='accepted',follower_id=?,active=? WHERE id=?",
                                  (str(response.order_id), int(intent['kind'] == 'limit'), operation_id))
            for each in events:
                self.store.mark(each, intent['asset_id'], credit)
            if intent['kind'] == 'limit':
                self.store.notice(f'submitted:{operation_id}', messages.sell_order_placed(info, D(intent['size']), D(intent['price'])))
        # Market orders are reported once their fill is confirmed.
        logger.info('Copied %s %s; order %s; source %s', intent['kind'], intent['side'], response.order_id, source)
        return 'submitted', None
    def buy(self, trade, trades, source_orders, follower):
        """Copy one source BUY order (all its new fills together). Returns True when an order was attempted."""
        approval = self.store.open_approval(trade.order_id)
        batch = [f for f in trades if f.side == 'BUY' and f.order_id == trade.order_id and not self.store.seen(f.id)]
        if approval is not None:
            covered = set(json.loads(approval['events']))
            if trade.id not in covered:
                return False  # Later fills of this order wait until the open request is resolved.
            batch = [f for f in batch if f.id in covered]
        events = [f.id for f in batch]
        info = self.info(trade.asset)
        cost = sum((f.shares * f.price for f in batch), ZERO)
        count = sum((f.shares for f in batch), ZERO)
        resting = next((o for o in source_orders if o.id == trade.order_id and o.side == 'BUY'), None)
        total = (resting.original_size * resting.price if resting is not None else
                 sum((f.shares * f.price for f in trades if f.side == 'BUY' and f.order_id == trade.order_id), ZERO))
        factor = self.store.order_factor(trade.order_id, total)
        wanted = buy_amount(cost, factor)
        price = cost / count
        cap = price * D('1.10')

        if info.get('unknown') and approval is None and time.time() - trade.timestamp < LOOKUP_GRACE_SECONDS:
            logger.info('Market details for %s unavailable; waiting before deciding on approval', trade.asset)
            return True  # Retry next cycle; later fills keep their order.
        if (wanted < MIN_BUY and resting is not None and approval is None
                and not any(f.side == 'SELL' and f.asset == trade.asset for f in trades)):
            # A resting source order filling in small pieces: collect them until they reach Polymarket's $1 minimum.
            logger.info('Source order %s filled %s so far; waiting for more before copying', trade.order_id, cost)
            return False

        def settle(state, reason=None, notify=True):
            with self.store.db:
                for event in events:
                    self.store.mark(event, trade.asset)
                if approval is not None:
                    self.store.db.execute('UPDATE approvals SET state=?, reason=?, settled=1 WHERE id=?',
                                          (state, reason, approval['id']))
                if notify and reason:
                    self.store.notice('skip:' + trade.id, messages.buy_skipped(info, reason, cost))

        if not info.get('sport'):
            if approval is None:
                deadline = time.time() + APPROVAL_SECONDS
                text = messages.approval_request(info, cost, factor, wanted, price, cap, deadline)
                with self.store.db:
                    cursor = self.store.db.execute(
                        "INSERT INTO approvals (order_id,asset,events,amount,source_cost,created,deadline,state,text) "
                        "VALUES (?,?,?,?,?,?,?,'waiting',?)",
                        (trade.order_id, trade.asset, json.dumps(events), str(wanted), str(cost), time.time(), deadline, text))
                    self.store.notice(f'approval:{cursor.lastrowid}', text, messages.approval_buttons(cursor.lastrowid, wanted))
                return False
            if approval['state'] == 'waiting':
                if time.time() >= approval['deadline']:
                    settle('expired', notify=False)
                return False
            if approval['state'] == 'declined':
                settle('declined', notify=False)
                return False
        cash = max(ZERO, D(follower.cash))
        reserve = max(FEE_RESERVE_MIN, (cash * FEE_RESERVE_RATE).quantize(CENT, rounding=ROUND_DOWN))
        attempt, order_type = 0, 'FOK'
        while True:
            # Cash is never spent down to the last cent: the exchange charges its fee on top of the amount.
            amount = min(wanted, (cash - reserve).quantize(CENT, rounding=ROUND_DOWN))
            if amount < MIN_BUY:
                if attempt:  # Polymarket already refused for balance: say that, not only that little cash is left.
                    settle('skipped', messages.buy_failure(reason, amount, attempt))
                    return False
                reason = (f'Not enough cash: {messages.usd(follower.cash)} available.' if wanted >= MIN_BUY else
                          f'Your bet would be {messages.usd(wanted)}, below Polymarket\'s $1 minimum.')
                settle('skipped', messages.Reason(reason, 'NOT_ENOUGH_CASH' if wanted >= MIN_BUY else 'BET_BELOW_MINIMUM'))
                return False
            intent = dict(kind='market', asset_id=trade.asset, side='BUY', amount=str(amount), max_price=str(cap.normalize()))
            note = messages.bought_note(cost, factor, approval is not None, wanted, amount, info.get('sport'))
            if order_type == 'FAK':
                intent['order_type'] = 'FAK'
                note += '\n' + messages.PARTIAL_FILL_NOTE
            status, reason = self.submit(intent, events=events, info=info, note=note,
                                         source=f'BUY {count} shares at ${price.normalize()}; order {trade.order_id}')
            if (status == 'rejected' and order_type == 'FOK'
                    and messages.buy_failure(reason).code == 'NOT_FILLED'):
                # Not enough sellers for the whole amount at the allowed price: buy what is there, up to the same
                # amount and price limit, rather than nothing.
                order_type = 'FAK'
                logger.warning('Buy not fully fillable at the limit price; retrying as a partial fill')
                continue
            if not (status == 'rejected' and attempt < FEE_RETRIES and balance_rejection(reason)):
                break
            # The fee reserve was too small: set aside more (at least double, and twice the fee the exchange
            # quoted) from the balance the exchange reported, and buy again with the rest.
            attempt += 1
            balance, fee = balance_and_fee(reason)
            if balance is not None:
                cash = min(cash, balance)
            reserve = max(reserve * 2, (fee or ZERO) * 2).quantize(CENT, rounding=ROUND_UP)
            logger.warning('Buy refused for balance; retrying with $%s set aside for the fee (attempt %s)', reserve, attempt)
        if status is None:
            return False
        if status == 'unknown':
            return True
        if (status == 'rejected' and ('rate limit' in reason or 'market_not_ready' in reason.lower())
                and time.time() - trade.timestamp < BUY_RETRY_SECONDS):
            return True  # Busy or not open yet: retry shortly, still within the price cap.
        if status != 'submitted':
            # A refused buy is skipped, not retried later at a different price.
            if status == 'unplaceable' and getattr(reason, 'code', None):
                why = reason
            else:  # The exact cause, from Polymarket's own refusal text.
                why = messages.buy_failure(getattr(reason, 'detail', None) or reason, amount, attempt)
            settle('skipped', why)
            return True
        if approval is not None:
            with self.store.db:
                self.store.db.execute("UPDATE approvals SET state='done', settled=1 WHERE id=?", (approval['id'],))
        return True
    def sell(self, trade, follower, active, own):
        """Copy one source SELL fill. Returns True when the cycle must stop and refresh."""
        info = self.info(trade.asset)
        # Read balances before changing anything: a failed read must leave this sale untouched for the next cycle.
        managed = self.managed(follower, trade.asset)
        credit = self.store.credit(trade.asset)
        # A source exit cancels any buy of this market that is still waiting for Reem.
        waiting = self.store.db.execute('SELECT * FROM approvals WHERE asset=? AND settled=0', (trade.asset,)).fetchall()
        if waiting:
            with self.store.db:
                for approval in waiting:
                    for event in json.loads(approval['events']):
                        self.store.mark(event, trade.asset)
                    self.store.db.execute("UPDATE approvals SET state='cancelled', settled=1 WHERE id=?", (approval['id'],))
        if managed + credit == 0:
            with self.store.db:
                self.store.mark(trade.id)
                if not waiting:
                    self.store.notice('skip:' + trade.id, messages.sell_nothing_to_sell(info, trade.shares, trade.price))
            return False
        source_before = getattr(trade, 'source_before', None)
        if source_before is None and self.sale_position_reader is not None:
            source_before = self.sale_position_reader(trade)
        if source_before is None:
            raise Halt('Missing historical source balance for SELL; copying is paused')
        desired = sell_shares(trade.shares, source_before, managed + credit)
        credit_used = min(credit, desired)
        # Exchange sizes have two decimals; a remainder below that cannot be sold.
        shares = (desired - credit_used).quantize(LOT, rounding=ROUND_DOWN)
        if shares == 0:
            with self.store.db:
                self.store.mark(trade.id, trade.asset, credit_used)
                # Fully covered by Reem's own sell order: its fills were already reported as 🔴 Sold,
                # so there is nothing new to tell her.
                if credit_used == 0:
                    self.store.notice('skip:' + trade.id, messages.sell_too_small(info))
            return False
        # Release copied sell reservations before a market catch-up sale.
        for operation in active:
            if json.loads(operation['intent'])['asset_id'] == trade.asset:
                self.cancel(operation)
                return True
        reserved = self.broker.open_reservations().get(trade.asset, ZERO)
        if shares > managed - reserved:
            with self.store.db:
                self.store.mark(trade.id, trade.asset, credit_used)
                self.store.notice('blocked:' + trade.id, messages.sell_blocked_by_own_order(info))
            return False
        attempts = self.store.db.execute("SELECT created FROM operations WHERE event=? AND state='rejected' ORDER BY id",
                                         (trade.id,)).fetchall()
        if attempts and time.time() - float(attempts[-1][0] or 0) < SELL_RETRY_SECONDS:
            return True  # Wait before retrying; later fills keep their order.
        intent = dict(kind='market', asset_id=trade.asset, side='SELL', shares=str(shares))
        status, reason = self.submit(intent, events=[trade.id], credit=credit_used, info=info,
                                     source=f'SELL {trade.shares} shares at ${trade.price}; order {trade.order_id}')
        if status in (None, 'submitted', 'unknown'):
            return True
        explanation = reason if status == 'unplaceable' else messages.friendly(reason)
        if status == 'rejected' and messages.retryable(reason) and len(attempts) + 1 < SELL_ATTEMPTS:
            with self.store.db:
                self.store.notice('sell-retry:' + trade.id, messages.sell_retrying(info, explanation))
            return True
        with self.store.db:
            self.store.mark(trade.id, trade.asset, credit_used)
            self.store.notice('sell-failed:' + trade.id, messages.sell_failed(info, shares, explanation))
        return True
    def resolve(self, operation, owned):
        """Settle a send whose outcome is unknown, from Reem's own orders and trades. Never resends by itself."""
        intent = json.loads(operation['intent'])
        info = self.info(intent['asset_id'])
        created = float(operation['created'] or 0)
        found = self.broker.placed(intent, created, owned)
        events = json.loads(operation['events']) if operation['events'] else ([operation['event']] if operation['event'] else [])
        if len(found) > 1:
            raise Halt(f'Operation {operation["id"]} matches several of Reem\'s orders; check her account')
        with self.store.db:
            if found:
                order_id, still_open = found[0]
                self.store.db.execute("UPDATE operations SET state='accepted', follower_id=?, active=? WHERE id=?",
                                      (order_id, int(intent['kind'] == 'limit' and still_open), operation['id']))
                for event in events:
                    self.store.mark(event, intent['asset_id'], D(operation['credit'] or 0))
                self.store.notice(f'resolved:{operation["id"]}', messages.send_resolved(info, intent['side'], True))
                logger.info('Operation %s was placed as %s', operation['id'], order_id)
            elif time.time() - created >= PENDING_GRACE_SECONDS:
                self.store.db.execute("UPDATE operations SET state='rejected', error=? WHERE id=?",
                                      ('not placed (connection problem); try again', operation['id']))
                self.store.notice(f'resolved:{operation["id"]}', messages.send_resolved(info, intent['side'], False))
                logger.info('Operation %s was not placed', operation['id'])
    def retire(self, operations):
        """Stop tracking mirrors that are no longer open on Polymarket (filled, expired, or cancelled by Reem).

        Returns whether any operation changed, so the caller reads the table again only then.
        """
        active = [r for r in operations if r['active']]
        open_ids = self.broker.open_order_ids() if active else None
        if open_ids is None:
            return False
        changed = False
        for operation in active:
            if operation['follower_id'] in open_ids:
                continue
            status = self.broker.order_status(operation['follower_id'])
            if status in ('LIVE', 'DELAYED'):
                continue  # Not in the open-order list yet.
            changed = True
            with self.store.db:
                self.store.db.execute('UPDATE operations SET active=0, error=? WHERE id=?',
                                      ('filled' if status == 'MATCHED' else 'closed on Polymarket', operation['id']))
                if status != 'MATCHED':  # Fills are reported separately.
                    asset = json.loads(operation['intent'])['asset_id']
                    self.store.notice(f'mirror-closed:{operation["id"]}', messages.mirror_closed(self.info(asset)))
        return changed
    def reconcile(self, operations):
        """Wait for Reem's own fills to settle; report failed or unfilled orders once instead of stopping."""
        unreconciled = {r['follower_id'] for r in operations if r['follower_id'] and not r['reconciled']}
        done, problems = set(), []
        pending = self.broker.unsettled(unreconciled, done, problems)
        # Decoded only when there is something to report, which is rare.
        sides = {r['follower_id']: json.loads(r['intent']) for r in operations if r['follower_id']} if problems else {}
        with self.store.db:
            for order_id in done:
                self.store.db.execute('UPDATE operations SET reconciled=1 WHERE follower_id=?', (order_id,))
            for kind, order_id in problems:
                intent = sides.get(order_id, {})
                info = self.info(intent['asset_id']) if intent.get('asset_id') else {}
                row = next((r for r in operations if r['follower_id'] == order_id), None)
                if (kind == 'unfilled' and intent.get('kind') == 'market' and intent.get('side') == 'SELL'
                        and row is not None and row['event']):
                    # Nothing sold: put the source sale back so it is retried like any refused sell.
                    self.store.db.execute('DELETE FROM seen WHERE id=?', (row['event'],))
                    self.store.db.execute("UPDATE operations SET state='rejected', error=? WHERE id=?",
                                          ('fok_not_filled: not filled after the matching delay', row['id']))
                    self.store.notice(f'sell-retry:{row["event"]}:{order_id}', messages.sell_retrying(
                        info, messages.friendly('fok_not_filled')))
                    continue
                text = (messages.settlement_failed if kind == 'failed' else messages.market_order_unfilled)(info, intent.get('side', 'order'))
                self.store.notice(f'{kind}:{order_id}', text)
        return pending
    def cycle(self, source_trades, source_orders, source, *, source_pending=False, refreshed=False):
        """One copy pass. `refreshed` means the caller has just read and stored Reem's fills and orders."""
        if self.store.paused:
            return
        # Read once; ingest only adds fills, so it doesn't change the operations.
        operations = self.store.operations()
        own = {r['follower_id'] for r in operations if r['follower_id']}
        if not refreshed:
            self.store.ingest(self.broker.fills(self.store.started), self.describe, own)
        pending = [r for r in operations if r['state'] == 'pending']
        if pending:
            for operation in pending:
                self.resolve(operation, own)
            return  # Refresh everything before trading again.
        if self.retire(operations):
            operations = self.store.operations()
        rejected_sources = {r['source_order'] for r in operations if r['state'] == 'rejected' and r['source_order']}
        # A mirror that already ran (filled, or closed on Polymarket) is not placed again for the same source order.
        mirrored = {(r['source_order'], r['fingerprint']) for r in operations if r['state'] == 'accepted' and r['source_order']
                    and (r['active'] or r['error'] in ('filled', 'closed on Polymarket'))}
        orders = {o.id: o for o in source_orders if o.side == 'SELL'}
        active = [r for r in operations if r['active']]
        # Only a complete successful source scan is allowed to drive cancellations.
        for operation in active:
            current = orders.get(operation['source_order'])
            if current is None or fingerprint(current) != operation['fingerprint']:
                self.cancel(operation)
                return
        if source_pending:
            logger.info("Waiting for source fills to settle")
            return
        if self.reconcile(operations):
            logger.info('Waiting for follower fills to settle')
            return
        follower = self.broker.snapshot()
        trades = [f for f in source_trades if f.timestamp >= self.store.started and not self.store.seen(f.id)]
        groups = {}
        for fill in trades:
            groups.setdefault(fill.timestamp, []).append(fill)
        for group in groups.values():
            if len({f.side for f in group}) > 1:
                sequences = [getattr(f, 'chain_sequence', None) for f in group]
                if None in sequences or len(set(sequences)) != len(sequences):
                    logger.warning('Tied BUY/SELL source fills without chain order; copying BUYs first')
        # A position must be bought before it can be sold, so an unresolved tie puts the BUY first.
        trades.sort(key=lambda f: (f.timestamp, getattr(f, 'chain_sequence', None) or (0, 0), f.side != 'BUY', f.id))
        for trade in trades:
            if self.store.seen(trade.id):
                continue
            if trade.side == 'BUY':
                if self.buy(trade, trades, source_orders, follower):
                    return  # Refresh fills and balances before deciding the next order.
                continue
            if self.sell(trade, follower, active, own):
                return
        reserved = self.broker.open_reservations()
        for order in sorted(orders.values(), key=lambda o: (o.created_at, o.id)):
            if (order.created_at.timestamp() < self.store.started or order.id in rejected_sources
                    or (order.id, fingerprint(order)) in mirrored):
                continue
            asset = str(order.asset_id)
            remaining = order.original_size - order.size_matched
            if remaining <= 0:
                continue
            # Cheapest checks first: chain balances are read only for an order that could be mirrored.
            managed = self.managed(follower, asset)
            available = max(ZERO, managed - reserved.get(asset, ZERO))
            if not available:
                continue
            source_shares = source.positions.get(asset, ZERO)
            if not source_shares:
                continue
            if order.expires_at and order.expires_at.timestamp() < time.time() + 185:
                with self.store.db:
                    self.store.notice('expiry:' + order.id, f'ℹ️ <b>Sell order not copied</b>\n\n{messages.market(self.info(asset))}\n'
                                      '💬 The source\'s order expires in under 3 minutes, too soon to copy.')
                logger.warning('Source GTD order %s is too close to expiry to recreate', order.id)
                continue
            size = min(available, sell_shares(min(remaining, source_shares), source_shares, managed)).quantize(LOT, rounding=ROUND_DOWN)
            minimum = self.broker.min_order_size(asset)
            if minimum is None:
                continue  # Order book unavailable right now; try again next cycle.
            if size <= 0:
                continue  # Only a sub-0.01 remainder is held: nothing to place, nothing worth reporting.
            if size < minimum:
                # A resting copy is optional: when the source order actually fills, its SELL is followed by a market sale.
                with self.store.db:
                    self.store.notice('below-minimum:' + order.id, messages.sell_order_too_small(self.info(asset), size, minimum))
                continue
            intent = dict(kind='limit', asset_id=asset, side='SELL', price=str(order.price), size=str(size))
            if order.expires_at:
                intent['expiration'] = int(order.expires_at.timestamp())
            status, reason = self.submit(intent, source_order=order.id, order_fingerprint=fingerprint(order),
                                         source=f'SELL limit {remaining} shares at ${order.price}; order {order.id}')
            if status == 'unknown':
                return
            if status in ('rejected', 'unplaceable'):
                with self.store.db:
                    self.store.notice(f'mirror-failed:{order.id}', messages.order_rejected(self.info(asset), 'SELL', reason))
            return


class SourceReader:
    """Authenticated GET requests only; source private keys are never needed."""
    def __init__(self, http, *, wallet, signer, key, secret, passphrase):
        self.http, self.wallet, self.signer = http, wallet, signer
        self.key, self.secret, self.passphrase = key, secret, passphrase
    def get(self, path, params=None):
        timestamp = str(int(time.time()))
        secret = base64.urlsafe_b64decode(self.secret + '=' * (-len(self.secret) % 4))
        signature = base64.urlsafe_b64encode(hmac.new(secret, f'{timestamp}GET{path}'.encode(), hashlib.sha256).digest()).decode()
        response = self.http.get('https://clob.polymarket.com' + path, params=params, headers={
            'POLY_ADDRESS': self.signer, 'POLY_API_KEY': self.key, 'POLY_PASSPHRASE': self.passphrase,
            'POLY_TIMESTAMP': timestamp, 'POLY_SIGNATURE': signature,
        })
        response.raise_for_status()
        return response.json()
    def pages(self, path, params=None):
        params = dict(params or {})
        rows, visited = [], set()
        while True:
            payload = self.get(path, params)
            if not isinstance(payload.get('data'), list):
                raise Retry('Malformed authenticated source response')
            rows.extend(payload['data'])
            cursor = payload.get('next_cursor')
            if not cursor or cursor == 'LTE=':
                return rows
            if cursor in visited:
                raise Retry('Repeated source pagination cursor')
            visited.add(cursor)
            params['next_cursor'] = cursor
    def orders(self):
        from polymarket.models.clob import OpenOrder
        orders = [OpenOrder.model_validate(row) for row in self.pages('/data/orders')]
        if any(o.maker_address.lower() != self.wallet.lower() for o in orders):
            raise Halt('Source credentials returned orders for a different wallet')
        return orders
    def trades(self, start):
        """Confirmed fills and raw trades matched from `start` on (see HistoryWindow)."""
        from polymarket.models.clob import ClobTrade
        trades = [ClobTrade.model_validate(row) for row in self.pages('/data/trades', {'after': str(int(start) - 1)})]
        return source_fills(trades, self.wallet), trades


class PolymarketBroker:
    def __init__(self, client, reader, public, wallet, cash_reader, position_reader=None):
        self.client, self.reader, self.public = client, reader, public
        self.wallet, self.cash_reader = wallet, cash_reader
        self.position_reader = position_reader
        self._trades, self._orders = [], []
        self._minimums = {}
        self._markets = {}
    def market(self, asset):
        """Market title, picked outcome and whether it is a sports market. Unknown markets count as non-sports."""
        if asset in self._markets:
            return self._markets[asset]
        try:
            page = next(iter(self.public.list_markets(clob_token_ids=[asset], include_tag=True)))
            market = page.items[0]
            outcome = next((o.label for o in (market.outcomes.yes, market.outcomes.no) if str(o.token_id) == asset), None)
            tags = {str(value).lower() for tag in market.tags for value in (getattr(tag, 'slug', None), getattr(tag, 'label', None)) if value}
            sports = getattr(market, 'sports', None)
            sport = 'sports' in tags or bool(sports is not None and getattr(sports, 'sports_market_type', None))
            self._markets[asset] = {'title': market.question, 'outcome': outcome, 'sport': sport}
        except Exception as exc:
            logger.warning('Market lookup failed for %s (%s)', asset, type(exc).__name__)
            return {'title': None, 'outcome': None, 'sport': False, 'unknown': True}
        return self._markets[asset]
    def fills(self, start):
        fills, self._trades = self.reader.trades(start)
        self._orders = self.reader.orders()
        return fills
    def buy_reserved(self):
        """Cash held by Reem's open BUY orders."""
        return sum(((o.original_size - o.size_matched) * o.price for o in self._orders if o.side == 'BUY'), ZERO)
    def snapshot(self):
        """Reem's account for trading decisions; cash and each share balance are read from the chain on first use."""
        return Account(self.cash_reader, self.buy_reserved(), self.position_reader)
    def summary(self):
        """Cash (net of open BUY orders) and total equity, for the Status message only."""
        cash = valid_cash(self.cash_reader())
        value = positions_value(self.public, self.wallet)
        return SimpleNamespace(cash=cash - self.buy_reserved(), equity=cash + value)
    def unsettled(self, owned, done=None, problems=None):
        """True while any of `owned` still has unsettled fills. Fully settled orders are added to `done` so they are
        not looked up again; failed settlements and unfilled market orders are reported in `problems` instead of
        stopping."""
        from polymarket.errors import RequestRejectedError
        done = set() if done is None else done
        problems = [] if problems is None else problems
        pending = False
        # This cycle's open-order list (GET /data/orders). It holds the same OpenOrder fields as get_order.
        listed = {o.id: o for o in self._orders}
        for order_id in owned:
            legs = own_legs(self._trades, self.wallet, order_id)
            if any(status == 'FAILED' for status, _ in legs):
                problems.append(('failed', order_id))
            open_legs = any(status not in FINAL_TRADE_STATES for status, _ in legs)
            resolved = sum((size for status, size in legs if status in FINAL_TRADE_STATES), ZERO)
            resting = listed.get(order_id)
            if (resting is not None and not open_legs and str(resting.status).upper() == 'LIVE'
                    and resting.size_matched <= resolved):
                # Still resting with nothing matched beyond its settled legs: get_order would only say the same
                # (not settling, not finished), so a mirror resting for days costs no request per cycle.
                continue
            try:
                order = self.client.get_order(order_id=order_id)
            except RequestRejectedError as exc:
                if exc.status == 404:
                    # The exchange stops returning finished orders after a while; their fills are in the trade history.
                    pending = pending or open_legs
                    if not open_legs:
                        done.add(order_id)
                    continue
                if transient(exc):
                    raise
                if exc.status in (401, 403):
                    raise Halt(f'Polymarket refused reading follower order {order_id}; check the credentials') from exc
                raise Retry(f'Cannot read follower order {order_id} (HTTP {exc.status})') from exc
            status = str(order.status).upper()
            # A resting (LIVE) limit order is not "settling": only matched shares that haven't settled are.
            waiting = open_legs or status == 'DELAYED' or order.size_matched > resolved
            if order.order_type in ('FAK', 'FOK') and status not in ('LIVE', 'DELAYED') and order.size_matched < order.original_size:
                problems.append(('unfilled' if order.size_matched == 0 else 'partial', order_id))
            if waiting:
                pending = True
            elif status != 'LIVE':
                done.add(order_id)
        return pending
    def open_order_ids(self):
        return {o.id for o in self._orders}
    def order_status(self, order_id):
        """Upper-case order status, or 'GONE' when Polymarket no longer knows the order."""
        from polymarket.errors import RequestRejectedError
        try:
            return str(self.client.get_order(order_id=order_id).status).upper()
        except RequestRejectedError as exc:
            if exc.status == 404:
                return 'GONE'
            raise
    def placed(self, intent, since, owned):
        """[(order_id, still_open)] of Reem's orders that match an intent sent at `since` and aren't tracked yet."""
        asset, side, start = str(intent['asset_id']), intent['side'], since - 5
        taken = {}
        for trade in self._trades:
            if trade.matched_at.timestamp() < start:
                continue
            if trade.trader_side == 'TAKER':
                if str(trade.asset_id) == asset and trade.side == side and trade.taker_order_id not in owned:
                    taken.setdefault(trade.taker_order_id, []).append((trade.size, trade.price))
            elif intent['kind'] == 'limit':
                for m in trade.maker_orders:
                    if (m.maker_address.lower() == self.wallet.lower() and str(m.asset_id) == asset and m.side == side
                            and m.order_id not in owned):
                        taken.setdefault(m.order_id, []).append((m.matched_amount, m.price))
        found = []
        for order_id, legs in taken.items():
            shares = sum((size for size, _ in legs), ZERO)
            spent = sum((size * price for size, price in legs), ZERO)
            if intent['kind'] == 'market' and side == 'BUY' and abs(spent - D(intent['amount'])) > max(D('0.05'), D(intent['amount']) / 50):
                continue
            if intent['kind'] == 'market' and side == 'SELL' and shares != D(intent['shares']):
                continue
            found.append((order_id, False))
        if intent['kind'] == 'limit':
            for o in self._orders:
                if (o.id not in owned and o.id not in taken and str(o.asset_id) == asset and o.side == side
                        and D(o.price) == D(intent['price']) and D(o.original_size) == D(intent['size'])
                        and o.created_at.timestamp() >= start):
                    found.append((o.id, True))
            found = [(i, any(o.id == i for o in self._orders)) for i, _ in found]
        return found
    def open_reservations(self):
        reservations = {}
        for order in self._orders:
            if order.side == 'SELL':
                asset = str(order.asset_id)
                reservations[asset] = reservations.get(asset, ZERO) + order.original_size - order.size_matched
        return reservations
    def prepare(self, intent):
        """Build and sign an order. Raises SkipBuy (with a plain-language reason) when it cannot be placed now."""
        from polymarket.errors import RequestRejectedError, UserInputError
        args = {k: v for k, v in intent.items() if k not in ('kind', 'order_type')}
        order_type = intent.get('order_type', 'FOK')
        try:
            if intent['kind'] == 'market':
                if intent['side'] == 'BUY':
                    book = self.client.get_order_book(asset_id=intent['asset_id'])
                    tick = D(book.tick_size)
                    if not tick.is_finite() or not 0 < tick < 1:
                        raise SkipBuy(messages.NO_PRICE_GRID, 'NO_PRICE_GRID')
                    cap = (min(positive(intent['max_price']), 1 - tick) / tick).to_integral_value(rounding=ROUND_DOWN) * tick
                    asks = [D(level.price) for level in book.asks if D(level.size) > 0]
                    if not asks:
                        raise SkipBuy(messages.NO_SELLERS, 'NO_SELLERS')
                    if min(asks) > cap:
                        raise SkipBuy(messages.price_moved(min(asks), cap), 'PRICE_MOVED')
                    # The signed bound still protects the BUY if prices move after this read.
                    args['max_price'] = str(cap)
                return self.client.create_market_order(**args, order_type=order_type)
            return self.client.create_limit_order(**args)
        except RequestRejectedError as exc:
            if transient(exc) or exc.status in (401, 403):
                raise
            # e.g. 404 "No orderbook exists": the market closed or resolved.
            raise SkipBuy(messages.friendly(f'{exc.code or ""} {exc}'), detail=f'{exc.code or ""} {exc}'.strip()) from exc
        except UserInputError as exc:
            raise SkipBuy(messages.friendly(str(exc)), detail=str(exc)) from exc
    def min_order_size(self, asset):
        """Minimum limit-order size, or None when the order book cannot be read right now."""
        from polymarket.errors import PolymarketError
        if asset not in self._minimums:
            try:
                self._minimums[asset] = D(self.client.get_order_book(asset_id=asset).min_order_size or 0)
            except PolymarketError as exc:
                logger.warning('Order book unavailable for %s (%s)', asset, type(exc).__name__)
                return None
        return self._minimums[asset]
    def post(self, signed):
        return self.client.post_order(signed)
    def cancel(self, order_id):
        """True once the order is no longer open (cancelled, filled, expired or gone); False if still unconfirmed."""
        from polymarket.errors import RequestRejectedError
        try:
            result = self.client.cancel_order(order_id=order_id)
            if order_id in result.canceled:
                return True
        except RequestRejectedError as exc:
            if transient(exc):
                raise
            logger.warning('Cancel of %s refused (%s); checking its status', order_id, exc.status)
        try:
            order = self.client.get_order(order_id=order_id)
        except RequestRejectedError as exc:
            if exc.status == 404:
                return True  # Unknown to the exchange: nothing left to cancel.
            raise
        status = str(order.status).upper()
        if status.startswith('CANCEL') or status in ('MATCHED', 'EXPIRED', 'UNMATCHED'):
            return True
        logger.warning('Cancellation of %s not confirmed yet (status %s)', order_id, status)
        return False


def account_snapshot(public, wallet, cash):
    cash = valid_cash(cash)
    positions = {str(p.asset_id): p.current_size for page in public.list_positions(user=wallet, full_history=True)
                 for p in page.items if p.current_size > 0}
    return SimpleNamespace(cash=cash, equity=cash + positions_value(public, wallet), positions=positions)


def positions_value(public, wallet):
    value = public.get_portfolio_value(user=wallet).value
    if not value.is_finite() or value < 0:
        raise Retry('Invalid positions value')
    return value


def collateral_balance(http, wallet, rpc_url):
    # pUSD on Polygon, from the official production SDK's environment configuration.
    result = rpc_call(http, rpc_url, 'eth_call', [{
        'to': '0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB',
        'data': '0x70a08231' + address_word(wallet),
    }, 'latest'])
    if not isinstance(result, str):
        raise Retry('Could not read the on-chain account collateral balance')
    return D(int(result, 16)) / 1_000_000


def address_word(wallet):
    """A wallet address as one 32-byte ABI word (hex, no 0x)."""
    return wallet[2:].lower().zfill(64)


def position_contract(asset):
    # The pinned SDK defines the V2 identifier namespace used by the exchange.
    from polymarket._internal.protocol import is_v2_position_id
    return ('0x006F54F7f9A22e0000CC2AB60031000000ae9fEF' if is_v2_position_id(asset)
            else '0x4D97DCd97eC945f40cF65F87097ACe5EA0476045')


def rpc_call(http, rpc_url, method, params):
    response = http.post(rpc_url, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
    response.raise_for_status()
    payload = response.json()
    if 'error' in payload or 'result' not in payload:
        raise Retry(f'Polygon {method} failed; no trade will be sized from missing chain data' + rpc_error(payload))
    return payload['result']


def rpc_error(payload):
    """The node's own error text (often a rate limit), for the log."""
    error = payload.get('error') if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return f" ({error.get('code')}: {str(error.get('message'))[:120]})"
    return f' ({str(error)[:120]})' if error else ''


def asset_number(asset):
    number = int(asset, 0) if asset[:2].lower() in ('0x', '0b', '0o') else int(asset)
    if not 0 <= number < 2**256:
        raise Halt('Invalid source asset identifier')
    return number


def token_balance(http, wallet, asset, rpc_url, block='latest'):
    result = rpc_call(http, rpc_url, 'eth_call', [{
        'to': position_contract(asset),
        'data': '0x00fdd58e' + address_word(wallet) + f'{asset_number(asset):064x}',
    }, block])
    return D(int(result, 16)) / 1_000_000


def source_sale_before(http, wallet, sale, rpc_url):
    """Reconstruct the source balance immediately before its actual share transfer.

    Later transfers, merges or redemptions cannot change the original sell ratio.
    Ambiguous same-transaction fills stop copying rather than guessing a log match.
    """
    from eth_abi import decode
    from eth_utils import keccak
    if not sale.tx_hash:
        raise Halt('A confirmed source SELL has no settlement hash')
    receipt = rpc_call(http, rpc_url, 'eth_getTransactionReceipt', [sale.tx_hash])
    if not receipt or receipt.get('status') != '0x1':
        raise Retry('Source SELL settlement is not available on this Polygon node')
    block = receipt['blockNumber']
    single = '0x' + keccak(text='TransferSingle(address,address,address,uint256,uint256)').hex()
    batch = '0x' + keccak(text='TransferBatch(address,address,address,uint256[],uint256[])').hex()
    logs = rpc_call(http, rpc_url, 'eth_getLogs', [{
        'address': position_contract(sale.asset), 'fromBlock': block, 'toBlock': block,
        'topics': [[single, batch]],
    }])
    wallet_topic = '0x' + address_word(wallet)
    asset = asset_number(sale.asset)
    movements = []
    for log in logs:
        topics = [t.lower() for t in log['topics']]
        if len(topics) != 4 or wallet_topic not in (topics[2], topics[3]):
            continue
        if log.get('removed'):
            raise Retry('Source SELL block was reorganized; wait for a stable chain snapshot')
        raw = bytes.fromhex(log['data'][2:])
        if topics[0] == single.lower():
            token, quantity = decode(['uint256', 'uint256'], raw)
            amount = quantity if token == asset else 0
        elif topics[0] == batch.lower():
            tokens, quantities = decode(['uint256[]', 'uint256[]'], raw)
            amount = sum(q for t, q in zip(tokens, quantities, strict=True) if t == asset)
        else:
            continue
        if amount and topics[2] != topics[3]:
            movements.append((int(log['logIndex'], 16), log['transactionHash'].lower(),
                              topics[2] == wallet_topic, D(amount) / 1_000_000))
    matches = [m for m in movements if m[1] == sale.tx_hash.lower() and m[2] and m[3] == sale.shares]
    if len(matches) != 1:
        raise Halt('Cannot uniquely match a source SELL to its share transfer; manual reconciliation is required')
    target_index = matches[0][0]
    before = token_balance(http, wallet, sale.asset, rpc_url, hex(int(block, 16) - 1))
    for index, _, outgoing, quantity in movements:
        if index < target_index:
            before += -quantity if outgoing else quantity
    if before < sale.shares or before <= 0:
        raise Halt('Historical source position does not cover its confirmed SELL')
    return before


def resolve_fill_order(http, fills, rpc_url):
    """Use chain transaction order when mixed-side match times have equal precision."""
    groups = {}
    for fill in fills:
        groups.setdefault(fill.timestamp, []).append(fill)
    sequences = {}
    for group in groups.values():
        if len({f.side for f in group}) < 2 or not all(f.tx_hash for f in group):
            continue  # Without settlement hashes the copy falls back to BUY first.
        for fill in group:
            if fill.tx_hash not in sequences:
                receipt = rpc_call(http, rpc_url, 'eth_getTransactionReceipt', [fill.tx_hash])
                if not receipt or receipt.get('status') != '0x1':
                    raise Retry('Tied source fills do not have stable settlement receipts')
                sequences[fill.tx_hash] = (int(receipt['blockNumber'], 16), int(receipt['transactionIndex'], 16))
    return [dataclasses.replace(f, chain_sequence=sequences[f.tx_hash]) if f.tx_hash in sequences else f for f in fills]


def code_version(folder):
    """A fingerprint of the bot's own code, to tell an upgrade from a plain restart."""
    digest = hashlib.sha256()
    for path in sorted(Path(folder).glob('*.py')):
        digest.update(path.name.encode() + b'\0' + path.read_bytes())
    return digest.hexdigest()[:16]


def main():
    if DORMANT:
        logger.warning('The bot is dormant (DORMANT = True in copy_bot.py): nothing was read, sent or traded')
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Enable real trading; default only checks read access and balances')
    args = parser.parse_args()
    from dotenv import load_dotenv
    from eth_utils import is_address
    from polymarket import PublicClient, SecureClient
    from polymarket.errors import TransportError, RateLimitError
    import httpx
    folder = Path(__file__).resolve().parent
    load_dotenv(folder / '.env')
    def required(name):
        value = os.getenv(name, '').strip()
        if not value:
            raise Halt(f'Missing {name}; configure reem_copy_bot/.env first')
        return value
    source_wallet, follower_wallet = required('SOURCE_WALLET_ADDRESS'), required('REEM_WALLET_ADDRESS')
    signer = required('SOURCE_SIGNER_ADDRESS')
    if not all(is_address(a) for a in (source_wallet, follower_wallet, signer)) or source_wallet.lower() == follower_wallet.lower():
        raise Halt('Configure valid, different source and Reem wallet addresses, and the source signer address')
    validate_source_wallet(signer, source_wallet)
    stopped = keep_orders = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    def restart_for_upgrade(*_):
        """SIGUSR1, sent by the deploy before restarting on new code: stop like systemctl stop, but
        leave Reem's open orders on Polymarket for the new code to keep managing, as a paused stop does."""
        nonlocal stopped, keep_orders
        stopped = keep_orders = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if hasattr(signal, 'SIGUSR1'):  # not on Windows
        signal.signal(signal.SIGUSR1, restart_for_upgrade)
    os.umask(0o077)
    with ExitStack() as stack:
        http = stack.enter_context(httpx.Client(timeout=15))
        public = stack.enter_context(PublicClient())
        source_reader = SourceReader(http, wallet=source_wallet, signer=signer, key=required('SOURCE_API_KEY'),
                                     secret=required('SOURCE_API_SECRET'), passphrase=required('SOURCE_API_PASSPHRASE'))
        rpc = os.getenv('POLYGON_RPC_URL', 'https://polygon.drpc.org')
        source_cash = lambda: collateral_balance(http, source_wallet, rpc)
        follower_cash = lambda: collateral_balance(http, follower_wallet, rpc)
        if not args.live:
            if int(rpc_call(http, rpc, 'eth_chainId', []), 16) != 137:
                raise Halt('POLYGON_RPC_URL must point to Polygon mainnet, chain 137')
            orders = source_reader.orders()
            source = account_snapshot(public, source_wallet, source_cash())
            follower = account_snapshot(public, follower_wallet, follower_cash())
            logger.info('Source total equity: %s; Reem total equity: %s; source sell orders: %d', source.equity, follower.equity,
                        sum(o.side == 'SELL' for o in orders))
            logger.info('Read-only check finished; no orders signed, submitted, or cancelled')
            return
        lock = stack.enter_context(open(folder / 'copy_bot.lock', 'a'))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Halt('Another copy bot already owns this state directory') from exc
        from operator_ui import Operator
        store = Store(folder / 'copy_state.sqlite3', source_wallet, follower_wallet)
        stack.callback(store.close)
        ui = Operator(store, http, required('REEM_TELEGRAM_BOT_TOKEN'), required('REEM_TELEGRAM_USER_ID'))
        # One message for the restart: "upgraded" when the code changed since the last run, else "online".
        version, previous = code_version(folder), store.control('code_version')
        if previous is not None and previous != version:
            ui.queue(f'start:{time.time_ns()}', messages.UPGRADED_PAUSED if store.paused else messages.UPGRADED)
        else:
            ui.queue(f'start:{time.time_ns()}', messages.STARTED_PAUSED if store.paused else messages.STARTED)
        with store.db:
            store.set_control('code_version', version)
        # Its own connection: a long-poll request held open must not hold up order traffic.
        ui.start_listener(stack.enter_context(httpx.Client()))
        stack.callback(ui.stop_listener)
        try:
            client = stack.enter_context(SecureClient.create(private_key=required('REEM_PRIVATE_KEY'), wallet=follower_wallet))
        except Exception as exc:
            ui.halt('Signing client startup failed (' + type(exc).__name__ + ')')
            ui.flush()
            raise Halt('Signing client startup failed; check local credentials and connectivity') from None
        credentials = client.credentials
        follower_reader = SourceReader(http, wallet=follower_wallet, signer=str(client.signer),
                                       key=credentials.key, secret=credentials.secret, passphrase=credentials.passphrase)
        broker = PolymarketBroker(client, follower_reader, public, follower_wallet, follower_cash,
                                  position_reader=lambda asset: token_balance(http, follower_wallet, asset, rpc))
        def sale_before(sale):
            try:
                return source_sale_before(http, source_wallet, sale, rpc)
            except Halt as exc:
                # Exact when nothing moved since the sale; otherwise a slightly smaller share is sold.
                logger.warning('%s; estimating from the current source balance', exc)
                return token_balance(http, source_wallet, sale.asset, rpc) + sale.shares
        bot = CopyBot(store, broker, sale_position_reader=sale_before)
        interval = float(os.getenv('POLL_SECONDS', '2'))
        if not 0.25 <= interval <= 60:
            raise Halt('POLL_SECONDS must be between 0.25 and 60')
        chain_verified = False
        source_balance = lambda asset: token_balance(http, source_wallet, asset, rpc)
        history = HistoryWindow(store, source_wallet)
        account, next_summary, last_activity = None, 0.0, None
        failing_since, failures = None, 0

        def connection_failed(exc):
            nonlocal failing_since, failures
            ui.connection_failed(type(exc).__name__)
            failing_since = time.monotonic() if failing_since is None else failing_since
            failures += 1
        try:
            while not stopped:
                if ui.trading_ok(ui.poll() and ui.flush()) and ui.error is None:
                    try:
                        if not chain_verified:
                            if int(rpc_call(http, rpc, 'eth_chainId', []), 16) != 137:
                                raise Halt('POLYGON_RPC_URL must point to Polygon mainnet, chain 137')
                            chain_verified = True
                        source_start, follower_start, full = history.starts()
                        trades, raw_trades = source_reader.trades(source_start)
                        orders = source_reader.orders()
                        # The source's share balances are read from the chain only for a sell order about to be mirrored.
                        source = SimpleNamespace(positions=Balances(source_balance))
                        follower_fills = broker.fills(follower_start)
                        history.read(raw_trades, broker._trades, full)
                        store.ingest(follower_fills, bot.describe)
                        pending_source = any(t.status not in FINAL_TRADE_STATES for t in raw_trades)
                        ready_for_copy = not store.paused
                        if not pending_source and ready_for_copy:
                            trades = resolve_fill_order(http, [f for f in trades if f.timestamp >= store.started and not store.seen(f.id)], rpc)
                        # Drain Pause commands after slow reads, before any trading action.
                        if ui.trading_ok(ui.poll() and ui.flush()):
                            if ready_for_copy and not store.paused and not stopped:
                                bot.cycle(trades, orders, source, source_pending=pending_source, refreshed=True)
                            # Status figures need two extra reads, so they are refreshed once a minute or after activity.
                            # Reem's newest trade, her recorded fills and her open orders: unchanged by the moving read window.
                            activity = (max(((t.matched_at, t.id) for t in broker._trades), default=None),
                                        store.db.execute('SELECT COUNT(*) FROM fills').fetchone()[0],
                                        sorted((o.id, o.size_matched) for o in broker._orders))
                            if time.monotonic() >= next_summary or activity != last_activity:
                                try:
                                    account = broker.summary()
                                    next_summary, last_activity = time.monotonic() + STATUS_REFRESH_SECONDS, activity
                                except Exception as exc:  # Status only: never blocks copying.
                                    logger.warning('Status balances not refreshed (%s)', describe_failure(exc))
                            if failing_since is not None:
                                logger.info('Connection back after %.0fs (%d failed checks)', time.monotonic() - failing_since, failures)
                                failing_since, failures = None, 0
                            ui.checked(len(broker._orders), account)
                    except (httpx.HTTPError, TransportError, RateLimitError) as exc:
                        if (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403)
                                and exc.request.url.host.endswith('polymarket.com')):
                            ui.halt('Account authentication failed; check local API credentials')
                        else:
                            connection_failed(exc)
                        logger.warning('Read failed (%s); retaining state', describe_failure(exc))
                    except Exception as exc:
                        if transient(exc):
                            connection_failed(exc)
                            logger.warning('Temporary problem (%s); retrying', describe_failure(exc))
                        else:
                            detail = redact(str(exc)) if isinstance(exc, (Halt, ValueError)) else type(exc).__name__
                            ui.halt(detail)
                            logger.error('Copying stopped (%s: %s); review saved operations', type(exc).__name__, detail)
                ui.flush()
                deadline = time.monotonic() + interval
                while not stopped and time.monotonic() < deadline:
                    time.sleep(min(.25, max(0, deadline - time.monotonic())))
        finally:
            # A paused account must not submit even cleanup cancellations. A restart for an upgrade
            # keeps the orders too: the new code picks them up from the saved operations.
            if keep_orders:
                logger.info('Restarting for an upgrade: open orders stay on Polymarket for the new code')
            elif not store.paused and ui.online and ui.error is None:
                for operation in store.operations():
                    if operation['active']:
                        try:
                            bot.cancel(operation)
                        except Exception:
                            logger.error('Could not cancel tracked order %s; check it in Reem’s account', operation['follower_id'])
            if not stopped:
                # An unexpected exit. A planned stop (systemctl stop/restart, e.g. for an upgrade) is
                # announced by the start message instead, so a restart is one message, not two.
                ui.queue(f'stop:{time.time_ns()}', messages.STOPPED)
            ui.flush()

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    try:
        main()
    except (Halt, ValueError) as exc:
        logger.error('%s', exc)
        raise SystemExit(1)
