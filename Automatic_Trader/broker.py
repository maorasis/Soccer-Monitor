"""Polymarket access for the trader: order books, balances and the four order actions it needs.

The chain reads, the failure classification and the cancel handling are copied from reem_copy_bot/copy_bot.py,
whose behaviour against Polymarket is the reference. The SDK is imported lazily so the rules and the tests
run without it.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN

import httpx

from health import DEP_BOOKS, DEP_ORDERS, DEP_RESULTS, DEP_RPC
from rules import Book, parse_book, to_tick

logger = logging.getLogger('UnderBot.broker')
D = Decimal
BOOKS_URL = 'https://clob.polymarket.com/books'
CLOB_MARKET_URL = 'https://clob.polymarket.com/markets/{}'
# pUSD on Polygon and the conditional-token contracts, as in reem_copy_bot.
COLLATERAL_TOKEN = '0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB'


class OrderRejected(Exception):
    """The exchange definitely did not place the order (safe to treat as nothing happened)."""
    def __init__(self, reason, code=None):
        super().__init__(reason)
        self.reason, self.code = reason, code


class OutcomeUnknown(Exception):
    """The connection failed while sending: the order may or may not exist. Reconcile from the chain."""


class Retry(Exception):
    pass


@dataclass(frozen=True)
class Fill:
    order_id: str
    shares: Decimal
    usdc: Decimal

    @property
    def price(self):
        return self.usdc / self.shares if self.shares else None


def address_word(wallet):
    return wallet[2:].lower().zfill(64)


def position_contract(asset):
    from polymarket._internal.protocol import is_v2_position_id
    return ('0x006F54F7f9A22e0000CC2AB60031000000ae9fEF' if is_v2_position_id(asset)
            else '0x4D97DCd97eC945f40cF65F87097ACe5EA0476045')


def rpc_call(http, rpc_url, method, params):
    response = http.post(rpc_url, json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
    response.raise_for_status()
    payload = response.json()
    if 'error' in payload or 'result' not in payload:
        raise Retry(f'Polygon {method} failed')
    return payload['result']


def collateral_balance(http, wallet, rpc_url):
    result = rpc_call(http, rpc_url, 'eth_call', [{'to': COLLATERAL_TOKEN, 'data': '0x70a08231' + address_word(wallet)}, 'latest'])
    if not isinstance(result, str):
        raise Retry('Could not read the on-chain collateral balance')
    return D(int(result, 16)) / 1_000_000


def token_balance(http, wallet, asset, rpc_url):
    number = int(asset, 0) if asset[:2].lower() in ('0x', '0b', '0o') else int(asset)
    result = rpc_call(http, rpc_url, 'eth_call', [{
        'to': position_contract(asset), 'data': '0x00fdd58e' + address_word(wallet) + f'{number:064x}'}, 'latest'])
    return D(int(result, 16)) / 1_000_000


def rejection(exc):
    """(status, reason) when the order was definitely not placed, else None (outcome unknown)."""
    from polymarket.errors import (RequestRejectedError, RateLimitError, UserInputError, InsufficientAllowanceError,
                                   InsufficientLiquidityError, SigningError)
    if isinstance(exc, RateLimitError) or (isinstance(exc, RequestRejectedError) and exc.status == 429):
        return 429, 'HTTP 429 rate limit'
    if isinstance(exc, RequestRejectedError) and 400 <= exc.status < 500:
        return exc.status, f'HTTP {exc.status} {exc.code or str(exc)[:160]}'
    if isinstance(exc, (UserInputError, InsufficientAllowanceError, InsufficientLiquidityError, SigningError)):
        return 400, f'{type(exc).__name__}: {str(exc)[:160]}'
    return None


def redact(text):
    """Remove credentials from text bound for logs or Telegram: URL paths (RPC keys) and secret settings."""
    text = re.sub(r'(https?://)(?:[^@/\s\'"]*@)?([^/\s\'"]+)[^\s\'"]*', r'\1\2/…', str(text))
    for name, value in os.environ.items():
        if value and len(value) >= 6 and (name == 'POLYGON_RPC_URL'
                                         or any(word in name for word in ('TOKEN', 'KEY', 'SECRET', 'PASSPHRASE'))):
            text = text.replace(value, '[REDACTED]')
    return text


def describe_failure(exc):
    """'Type (host, HTTP status): message' for a failed call, without URLs or credentials (as in reem_copy_bot)."""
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
    message = '' if status and hasattr(exc, 'response') else redact(str(exc))[:200]
    return type(exc).__name__ + (f' ({where})' if where else '') + (f': {message}' if message else '')


def auth_failure(exc):
    """True when the exchange refused our credentials (HTTP 401/403): retrying cannot help."""
    for error in (exc, exc.__cause__, exc.__context__):
        if error is None:
            continue
        status = getattr(error, 'status', None) or getattr(getattr(error, 'response', None), 'status_code', None)
        if status in (401, 403):
            return True
    return False


def transient(exc):
    from polymarket.errors import (RequestRejectedError, UnexpectedResponseError, RateLimitError, TransportError,
                                   TimeoutError as SdkTimeout, ConnectionLostError)
    from pydantic import ValidationError
    if isinstance(exc, (Retry, UnexpectedResponseError, RateLimitError, TransportError, SdkTimeout, ConnectionLostError,
                        json.JSONDecodeError, ValidationError, httpx.TransportError)):
        return True
    if isinstance(exc, sqlite3.OperationalError) and 'locked' in str(exc):
        return True
    return isinstance(exc, RequestRejectedError) and (exc.status == 429 or exc.status >= 500)


def whole_shares(shares):
    return D(shares).quantize(D('0.01'), rounding=ROUND_DOWN)


class Broker:
    def __init__(self, client, http, wallet, rpc_url, health=None):
        self.client, self.http, self.wallet, self.rpc_url = client, http, wallet, rpc_url
        self.health = health

    def _track(self, dependency, call):
        """Run a read and record whether it worked, for the Health screen."""
        try:
            result = call()
        except Exception as exc:
            if self.health:
                self.health.fail(dependency, type(exc).__name__)
            raise
        if self.health:
            self.health.ok(dependency)
        return result

    # reads
    def books(self, tokens):
        """{token_id: Book} for the tokens the exchange returned a book for."""
        def read():
            books = {}
            tokens_list = list(tokens)
            for start in range(0, len(tokens_list), 100):
                response = self.http.post(BOOKS_URL, json=[{'token_id': t} for t in tokens_list[start:start + 100]])
                response.raise_for_status()
                books.update((str(b['asset_id']), parse_book(b)) for b in response.json())
            return books
        return self._track(DEP_BOOKS, read)

    def cash(self):
        return self._track(DEP_RPC, lambda: collateral_balance(self.http, self.wallet, self.rpc_url))

    def shares_held(self, token):
        return token_balance(self.http, self.wallet, token, self.rpc_url)

    def outcome(self, condition_id, token):
        """'WON' / 'LOST' once the market has a winner, else None."""
        def read():
            response = self.http.get(CLOB_MARKET_URL.format(condition_id))
            response.raise_for_status()
            return response.json().get('tokens') or []
        tokens = self._track(DEP_RESULTS, read)
        if not any(t.get('winner') is True for t in tokens):
            return None
        ours = next((t for t in tokens if str(t.get('token_id')) == token), None)
        if ours is None:
            raise ValueError('Resolved market does not list our token')
        return 'WON' if ours.get('winner') is True else 'LOST'

    def order(self, order_id):
        """(status, size_matched); ('GONE', None) when the exchange no longer knows the order."""
        from polymarket.errors import RequestRejectedError

        def read():
            try:
                order = self.client.get_order(order_id=order_id)
            except RequestRejectedError as exc:
                if exc.status == 404:
                    return 'GONE', None
                raise
            return str(order.status).upper(), D(order.size_matched)
        return self._track(DEP_ORDERS, read)

    # writes
    def _post(self, signed):
        try:
            return self.client.post_order(signed)
        except Exception as exc:
            if rejection(exc) is None:
                raise OutcomeUnknown(type(exc).__name__) from exc
            raise OrderRejected(rejection(exc)[1]) from exc

    def _sign(self, build):
        from polymarket.errors import InsufficientLiquidityError
        try:
            return build()
        except InsufficientLiquidityError:
            return None
        except Exception as exc:
            found = rejection(exc)
            if found is None:
                raise
            raise OrderRejected(found[1]) from exc

    def buy_fak(self, token, amount, max_price, tick):
        """Fill-and-kill buy of `amount` USDC at no more than max_price. Fill.shares == 0 when nothing matched."""
        cap = to_tick(D(max_price), tick, up=False)
        signed = self._sign(lambda: self.client.create_market_order(
            asset_id=token, side='BUY', amount=str(amount), max_price=str(cap), order_type='FAK'))
        if signed is None:
            return Fill('', D(0), D(0))
        response = self._post(signed)
        if not response.ok:
            logger.warning('Buy not accepted: code=%s message=%s', response.code, getattr(response, 'message', ''))
            if str(response.code) in ('fak_not_filled', 'unmatched'):
                return Fill('', D(0), D(0))
            raise OrderRejected(f'{response.code}: {getattr(response, "message", "")}', str(response.code))
        logger.info('Buy accepted: status=%s taking=%s making=%s', getattr(response, 'status', '?'),
                    response.taking_amount, response.making_amount)
        return Fill(str(response.order_id), D(response.taking_amount), D(response.making_amount))

    def sell_post_only(self, token, shares, price, tick):
        """Resting GTC sell that is never taker. Raises OrderRejected(code='post_only_would_cross') on a cross."""
        price = to_tick(D(price), tick, up=True)
        signed = self._sign(lambda: self.client.create_limit_order(
            asset_id=token, price=str(price), size=str(whole_shares(shares)), side='SELL', post_only=True))
        response = self._post(signed)
        if not response.ok:
            raise OrderRejected(f'{response.code}', str(response.code))
        return str(response.order_id), price

    def sell_fak(self, token, shares, min_price, tick):
        floor = to_tick(D(min_price), tick, up=True)
        signed = self._sign(lambda: self.client.create_market_order(
            asset_id=token, side='SELL', shares=str(whole_shares(shares)), min_price=str(floor), order_type='FAK'))
        if signed is None:
            return Fill('', D(0), D(0))
        response = self._post(signed)
        if not response.ok:
            if str(response.code) in ('fak_not_filled', 'unmatched'):
                return Fill('', D(0), D(0))
            raise OrderRejected(f'{response.code}', str(response.code))
        return Fill(str(response.order_id), D(response.making_amount), D(response.taking_amount))

    def cancel(self, order_id):
        """True once the order is no longer open (cancelled, filled, expired or gone); False while unconfirmed."""
        from polymarket.errors import RequestRejectedError
        try:
            result = self.client.cancel_order(order_id=order_id)
            if order_id in result.canceled:
                return True
        except RequestRejectedError as exc:
            if transient(exc):
                raise
            logger.warning('Cancel of %s refused (%s); checking its status', order_id, exc.status)
        status, _ = self.order(order_id)
        if status == 'GONE' or status.startswith('CANCEL') or status in ('MATCHED', 'EXPIRED', 'UNMATCHED'):
            return True
        logger.warning('Cancellation of %s not confirmed yet (status %s)', order_id, status)
        return False
