"""Automatic stop loss for the user's own soccer Under positions. This module sells real shares.

It watches one wallet (SOCCER_SELL_WALLET_ADDRESS), separate from the Under trader's, and sells a position
once its best bid has fallen the configured percent (config.stop_loss_percent, 20-60) below the entry price,
which is the wallet's average buy price. Only soccer Under markets are touched: a held token must be one this
bot alerted on in the last 48 hours or one of the live Under markets it is polling. Nothing else in the wallet
is ever sold. It does nothing until config.auto_sell_enabled is switched on in the Telegram menu.

Guards, so a stale or thin book cannot fire a sale: the book must show both a bid and an ask, the spread must
be at most 5c, the best bid must hold at least 20 shares (or the whole position, if smaller), and the trigger
must hold without a break for DWELL_SECONDS (10 s): one read outside the range, or a book that is not a market,
restarts the count. While a stop is counting down the book is read every second instead of every 3, and right
before the sale a fresh book is read once more (the "last look"); if the price has come back, nothing is
cancelled and nothing is sold. There is no price floor: a bid that has collapsed after a goal is sold like
any other.

Logs (journalctl -u football_monitor, logger "AutoSell"): only what explains an outcome, never one line per check.
When it goes on or off duty; which positions it watches and which wallet positions it ignores (on change); a stop
that arms and why it disarms; the last look; each order sent and what came back; what the wallet showed afterwards;
every failure with its type, a redacted message and the file:line it came from, a repeating one logged once and
then every 5 minutes, and when it recovers. A quiet stretch writes nothing.

Self-check: check_logic() looks at every open Under in the wallet, covered or not, with no guard at all: a best
bid at or under the stop for LOGIC_ALERT_SECONDS (90 s) while the position is still held is a Telegram alarm
("problem in the stop logic") that says whether a guard, a failing sale or a missing cover is the likely cause.
Two more warnings: a wallet that never held a position ("may be watching the wrong wallet") and a soccer total
in the wallet that the stop does not cover.

Visibility: a Telegram message when it goes on duty ("Auto stop loss is on"), one for every early sale, and an
alert when it stops checking (the loop stalls, or the wallet cannot be read for 2 minutes) and when it recovers.
Every stop sale is stored in the stop_sales table; stop_history_text() compares each with what holding to the
end would have paid.

Orders: the wallet's resting orders on that token are cancelled first (a resting sell would lock the shares, a
resting buy would add to a position that is being cut), then one FAK market sell, no lower than the best bid
minus 5c. A partial fill is finished on the next cycle.
"""
from __future__ import annotations

import asyncio
import html
import logging
import math
import os
import re
import sqlite3
import time
import traceback
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any, Awaitable, Callable

from market_discovery import fetch_order_books
from wallet_check import derived_wallets, problems as wallet_setup_problems, under_trader_wallet

logger = logging.getLogger("AutoSell")

CYCLE_SECONDS = 3
POSITIONS_REFRESH_SECONDS = 20
DWELL_SECONDS = 10  # the trigger must hold without a break for this long (wall clock)
ARMED_CYCLE_SECONDS = 1  # book read interval while a stop is counting down
MAX_SPREAD = 0.05
MIN_BID_SIZE = 20.0
SELL_SLIPPAGE = 0.05  # the sell accepts a price down to the best bid minus this
MIN_SHARES = 5.0  # Polymarket's minimum order size: fewer shares cannot be sold
ALERT_LOOKBACK_SECONDS = 48 * 3600
SELL_COOLDOWN_SECONDS = 30  # between sell attempts on one token, and until the positions are re-read
NOTICE_REPEAT_SECONDS = 600  # the same failure for the same token is announced at most this often
STALL_SECONDS = 60  # no finished check for this long while on: the stop is not protecting you
POSITIONS_UNREADABLE_SECONDS = 120  # the wallet could not be read for this long while on
STALL_NOTICE_REPEAT_SECONDS = 1800
CALL_TIMEOUT_SECONDS = 20  # a wallet read or cancel that takes longer is abandoned
SELL_TIMEOUT_SECONDS = 25  # a sell with no answer after this long is treated as an unknown outcome
LATE_CHECKS = 3  # wallet reads, LATE_CHECK_SECONDS apart, after a sell that did not report a fill
LATE_CHECK_SECONDS = 3
FAILURE_REMINDER_SECONDS = 300  # a failure that keeps repeating is logged once, then at most this often
LOGIC_ALERT_SECONDS = 90  # an open Under whose bid sits at or under its stop this long without being sold is a bug
LOGIC_ALERT_REPEAT_SECONDS = 600
WALLET_NOTICE_REPEAT_SECONDS = 6 * 3600  # the same "wrong wallet / unprotected position" warning, at most this often
HISTORY_RECHECK_SECONDS = 3600  # while the wallet shows nothing, ask again whether it ever held anything

KEY_ENV = "SOCCER_SELL_PRIVATE_KEY"
WALLET_ENV = "SOCCER_SELL_WALLET_ADDRESS"

SendText = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class Position:
    token: str
    shares: float
    entry: float  # average buy price, a fraction of a dollar
    title: str = ""
    redeemable: bool = False
    outcome: str = ""


@dataclass(frozen=True)
class Sale:
    shares: float  # shares that were sold (0 when nothing matched)
    usdc: float  # money received for them
    order_id: str = ""


class SellRejected(Exception):
    """The exchange definitely did not place the sell order."""


class OutcomeUnknown(Exception):
    """The order was sent but the answer never arrived (timeout, dropped connection): it may have been filled."""


def rejection(exc: BaseException) -> str | None:
    """A reason when the order was definitely not placed (an HTTP 4xx, bad input, a signing or liquidity refusal),
    else None: the outcome is unknown. The same rule as Automatic_Trader/broker.py."""
    from polymarket.errors import (InsufficientAllowanceError, InsufficientLiquidityError, RateLimitError,
                                   RequestRejectedError, SigningError, UserInputError)
    if isinstance(exc, RateLimitError) or (isinstance(exc, RequestRejectedError) and exc.status == 429):
        return "HTTP 429 rate limit"
    if isinstance(exc, RequestRejectedError) and 400 <= exc.status < 500:
        return f"HTTP {exc.status} {exc.code or str(exc)[:160]}"
    if isinstance(exc, (UserInputError, InsufficientAllowanceError, InsufficientLiquidityError, SigningError)):
        return f"{type(exc).__name__}: {str(exc)[:160]}"
    return None


# ---- rules (pure) --------------------------------------------------------------------------------------------
def _levels(raw) -> list[tuple[float, float]]:
    levels = []
    for level in raw or []:
        try:
            price, size = float(level["price"]), float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(price) and math.isfinite(size) and 0 < price <= 1 and size > 0:
            levels.append((price, size))
    return levels


def read_book(book: dict) -> tuple[float | None, float, float | None, float]:
    """(best bid, size at the best bid, best ask, tick) of a CLOB book; None for an empty side."""
    bids, asks = _levels(book.get("bids")), _levels(book.get("asks"))
    bid = max((price for price, _ in bids), default=None)
    ask = min((price for price, _ in asks), default=None)
    size = sum(size for price, size in bids if price == bid)
    try:
        tick = float(book.get("tick_size") or 0.01)
    except (TypeError, ValueError):
        tick = 0.01
    return bid, size, ask, tick if 0 < tick < 1 else 0.01


def trigger_price(entry: float, percent: float) -> float:
    """The best bid at or below which the stop sells: entry 0.85 at 33% -> 0.5695."""
    return entry * (1 - percent / 100)


def stop_due(entry: float, book: dict, shares: float, percent: float) -> bool:
    bid, size, ask, _ = read_book(book)
    if bid is None or ask is None or ask - bid > MAX_SPREAD + 1e-9:
        return False  # no two-sided market: a suspended or empty book, wait for it to settle
    if size < min(MIN_BID_SIZE, shares):
        return False  # a thin bid is not a price
    return bid <= trigger_price(entry, percent) + 1e-9


def sell_floor(bid: float, tick: float) -> Decimal:
    return max(Decimal(str(bid)) - Decimal(str(SELL_SLIPPAGE)), Decimal(str(tick)))


def to_tick(price: Decimal, tick: Decimal, up: bool) -> Decimal:
    return (price / tick).to_integral_value(rounding=ROUND_UP if up else ROUND_DOWN) * tick


def why_not_due(entry: float, book: dict, shares: float, percent: float) -> str:
    """In words, why stop_due() is False for this book."""
    bid, size, ask, _ = read_book(book)
    if bid is None:
        return "nobody is bidding"
    if ask is None:
        return "nobody is asking"
    if ask - bid > MAX_SPREAD + 1e-9:
        return f"spread {ask - bid:.3f} is wider than {MAX_SPREAD}"
    if size < min(MIN_BID_SIZE, shares):
        return f"the best bid holds only {size:g} shares"
    return f"bid {bid:.3f} is above the trigger {trigger_price(entry, percent):.3f}"


def describe(exc: BaseException) -> str:
    """'Type: message at file.py:line' for a log line: the message has key-like strings hidden, and no traceback."""
    where = ""
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        where = f" at {os.path.basename(frames[-1].filename)}:{frames[-1].lineno}"
    message = _clean(str(exc))
    return f"{type(exc).__name__}{': ' + message if message else ''}{where}"


class FailureLog:
    """A failure that repeats is logged once, again every FAILURE_REMINDER_SECONDS, and when it ends."""

    def __init__(self, clock: Callable[[], float]):
        self.clock = clock
        self.open: dict[str, list] = {}  # key -> [first, last logged, count]

    def failed(self, key: str, message: str) -> None:
        now = self.clock()
        state = self.open.get(key)
        if state is None:
            self.open[key] = [now, now, 1]
            logger.warning("%s", message)
            return
        state[2] += 1
        if now - state[1] >= FAILURE_REMINDER_SECONDS:
            state[1] = now
            logger.warning("%s (still failing: %d times in %d s)", message, state[2], now - state[0])

    def ok(self, key: str, what: str) -> None:
        state = self.open.pop(key, None)
        if state is not None:
            logger.info("%s recovered after %d failures over %d s", what, state[2], self.clock() - state[0])


def below_trigger(entry: float, book: dict, percent: float) -> bool:
    """The best bid alone is at or below the trigger, whatever the guards (spread, size) say about the book."""
    bid = read_book(book)[0]
    return bid is not None and bid <= trigger_price(entry, percent) + 1e-9


def looks_like_soccer_total(position: Position) -> bool:
    """A held position that has the shape of the markets this bot alerts on: an Under on a match total."""
    title = position.title.lower()
    return " vs" in title and ("o/u" in title or "total" in title) and position.outcome.lower() in ("under", "")


def mask_wallet(wallet: str) -> str:
    return f"{wallet[:6]}…{wallet[-4:]}" if len(wallet) > 12 else wallet


# ---- exchange (sync SDK, called through asyncio.to_thread) ----------------------------------------------------
class PolymarketBroker:
    """The wallet's positions and orders through the official SDK. The private key never leaves the SDK client."""

    def __init__(self, client):
        self.client = client

    @classmethod
    def create(cls, private_key: str, wallet: str) -> "PolymarketBroker":
        from polymarket import SecureClient  # the SDK needs Python 3.11+; imported only when selling is configured
        return cls(SecureClient.create(private_key=private_key, wallet=wallet))

    def positions(self) -> list[Position]:
        found = []
        for item in self.client.list_positions(status="OPEN", page_size=100).iter_items():
            found.append(Position(token=str(item.asset_id), shares=float(item.current_size), entry=float(item.avg_price),
                                  title=item.title or "", redeemable=bool(item.redeemable),
                                  outcome=str(getattr(item, "outcome", "") or "")))
        return found

    def has_history(self) -> bool:
        """True when the wallet ever held a position (open or closed). A wallet that never did is not the one in use."""
        return any(True for _ in self.client.list_positions(status="CLOSED", page_size=1).iter_items())

    def cancel_orders(self, token: str) -> int:
        """Cancels the wallet's resting orders on the token; returns how many were cancelled."""
        return len(self.client.cancel_market_orders(asset_id=token).canceled)

    def limit_sell(self, token: str, shares: float, price: Decimal) -> tuple[str, str]:
        """A resting sell at `price` (it fills at once when the bid is already there): (order id, status)."""
        whole = Decimal(str(shares)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        try:
            signed = self.client.create_limit_order(asset_id=token, price=str(price), size=str(whole), side="SELL")
        except Exception as exc:  # nothing was sent yet
            raise SellRejected(rejection(exc) or type(exc).__name__) from exc
        try:
            response = self.client.post_order(signed)
        except Exception as exc:
            reason = rejection(exc)
            if reason is None:
                raise OutcomeUnknown(type(exc).__name__) from exc
            raise SellRejected(reason) from exc
        if not response.ok:
            raise SellRejected(f"{response.code}: {getattr(response, 'message', '')}".strip(": "))
        return str(response.order_id), str(getattr(response, "status", "") or "")

    def open_sells(self, token: str) -> list[tuple[str, Decimal, Decimal]]:
        """(order id, price, shares not yet filled) of the wallet's resting sell orders on the token."""
        orders = None
        if getattr(self.client, "wallet_type", "") == "DEPOSIT_WALLET":  # also the ones placed on the website
            try:
                orders = list(self.client.list_wallet_open_orders(asset_id=token).iter_items())
            except Exception as exc:
                logger.warning("Wallet-wide open orders not read: %s", describe(exc))
        if orders is None:
            orders = self.client.list_open_orders().iter_items()
        return [(str(order.id), Decimal(order.price), Decimal(order.original_size) - Decimal(order.size_matched))
                for order in orders if str(order.asset_id) == token and str(order.side).upper() == "SELL"]

    def cancel_sells(self, order_ids: list[str]) -> tuple[int, int]:
        """Cancels exactly these orders: (cancelled, refused)."""
        response = self.client.cancel_orders(order_ids=order_ids)
        return len(response.canceled), len(response.not_canceled)

    def order_state(self, order_id: str) -> tuple[str, float | None]:
        """("live", "filled" or "gone", shares matched); gone with None when the exchange no longer knows the order."""
        from polymarket.errors import RequestRejectedError
        try:
            order = self.client.get_order(order_id=order_id)
        except RequestRejectedError as exc:
            if exc.status == 404:
                return "gone", None
            raise
        status, matched = str(order.status).upper(), float(order.size_matched)
        if status.endswith("MATCHED") and not status.endswith("UNMATCHED"):
            return "filled", matched
        if "CANCEL" in status or status.endswith(("UNMATCHED", "EXPIRED", "INVALID")):
            return "gone", matched
        return "live", matched

    def sell(self, token: str, shares: float, floor: Decimal, tick: float) -> Sale:
        from polymarket.errors import InsufficientLiquidityError
        whole = Decimal(str(shares)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        minimum = to_tick(floor, Decimal(str(tick)), up=True)
        try:
            signed = self.client.create_market_order(asset_id=token, side="SELL", shares=str(whole),
                                                     min_price=str(minimum), order_type="FAK")
        except InsufficientLiquidityError:
            return Sale(0.0, 0.0)
        except Exception as exc:  # nothing was sent yet, so whatever it is, nothing was sold
            raise SellRejected(rejection(exc) or type(exc).__name__) from exc
        try:
            response = self.client.post_order(signed)
        except Exception as exc:
            reason = rejection(exc)
            if reason is None:
                raise OutcomeUnknown(type(exc).__name__) from exc
            raise SellRejected(reason) from exc
        if not response.ok:
            if str(response.code) in ("fak_not_filled", "unmatched"):
                return Sale(0.0, 0.0)
            raise SellRejected(f"{response.code}: {getattr(response, 'message', '')}".strip(": "))
        return Sale(float(response.making_amount), float(response.taking_amount), str(getattr(response, "order_id", "") or ""))


# ---- history -------------------------------------------------------------------------------------------------
def prepare_stop_table(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS stop_sales (
            id INTEGER PRIMARY KEY,
            sold_at REAL NOT NULL,
            token_id TEXT NOT NULL,
            title TEXT NOT NULL,
            entry REAL NOT NULL,
            percent REAL NOT NULL,
            trigger_price REAL NOT NULL,
            bid REAL NOT NULL,
            shares REAL NOT NULL,
            usdc REAL NOT NULL,
            estimated INTEGER NOT NULL DEFAULT 0
        )
    """)


WEEK_SECONDS = 7 * 24 * 3600


def _stop_effect(rows) -> tuple[float, float, int, int, float | None]:
    """What stopping did compared with holding to the end, over the sales whose market has a final result.

    Returns (saved on losers, cost on winners, winners, losers, net), net being None with no result known.
    """
    saved = cost = 0.0
    went_up = went_down = 0
    for _, _, _, shares, usdc, _, outcome in rows:
        if outcome not in ("won", "lost"):
            continue
        difference = usdc - shares * (1.0 if outcome == "won" else 0.0)  # sold minus what holding would have paid
        if outcome == "won":
            cost += -difference
            went_up += 1
        else:
            saved += difference
            went_down += 1
    return saved, cost, went_up, went_down, (saved - cost) if went_up + went_down else None


def stop_history_text(db: sqlite3.Connection, limit: int = 8, now: float | None = None) -> str:
    """Recent stop sales and what each would have paid had the position been held to the end.

    The final result of a market comes from alert_log.outcome, which the bot fills in after the match;
    a sale whose market has no result yet is listed but left out of the comparison. A line for the last
    7 days comes first, so the recent effect is not buried in the all-time totals.
    """
    now = time.time() if now is None else now
    rows = db.execute("""
        SELECT s.sold_at, s.title, s.entry, s.shares, s.usdc, s.estimated,
               (SELECT o.outcome FROM alert_log o WHERE o.token_id = s.token_id AND o.outcome IS NOT NULL
                ORDER BY o.sent_at DESC LIMIT 1)
        FROM stop_sales s ORDER BY s.sold_at DESC, s.id DESC
    """).fetchall()
    if not rows:
        return "📊 <b>Stop history</b>\n\nNo stop-loss sale yet."
    lines = ["📊 <b>Stop history</b>", ""]
    actual = sum(usdc - shares * entry for _, _, entry, shares, usdc, _, _ in rows)
    lines.append(f"{len(rows)} sale{'s' if len(rows) != 1 else ''} · result {'+' if actual >= 0 else '−'}${abs(actual):.2f} "
                 "(before fees)")
    recent = [row for row in rows if row[0] >= now - WEEK_SECONDS]
    if recent:
        week_result = sum(usdc - shares * entry for _, _, entry, shares, usdc, _, _ in recent)
        week_net = _stop_effect(recent)[4]
        week = (f"📅 Last 7 days: {len(recent)} sale{'s' if len(recent) != 1 else ''} · result "
                f"{'+' if week_result >= 0 else '−'}${abs(week_result):.2f}")
        if week_net is not None:
            week += f" · net effect of stopping {'+' if week_net >= 0 else '−'}${abs(week_net):.2f}"
        lines.append(week)
    else:
        lines.append("📅 Last 7 days: no stop-loss sale")
    saved, cost, went_up, went_down, net = _stop_effect(rows)
    resolved = went_up + went_down
    if resolved:
        lines += [f"With a known result ({resolved}): the stop saved ${saved:.2f} on {went_down} that lost, "
                  f"and cost ${cost:.2f} on {went_up} that went on to win.",
                  f"<b>Net effect of stopping: {'+' if net >= 0 else '−'}${abs(net):.2f}</b> compared with holding to the end."]
    else:
        lines.append("No result is known yet for these markets, so there is nothing to compare with holding.")
    lines.append("")
    for sold_at, title, entry, shares, usdc, estimated, outcome in rows[:limit]:
        price = usdc / shares if shares else 0
        verdict = {"won": " · later WON", "lost": " · later LOST"}.get(outcome, "")
        lines.append(f"• {_h(title)}: {entry * 100:.0f}¢ → {price * 100:.0f}¢{' (est.)' if estimated else ''}{verdict}")
    return "\n".join(lines)


# ---- the loop ------------------------------------------------------------------------------------------------
class AutoSeller:
    def __init__(self, config, db: sqlite3.Connection, broker, fetch_books: Callable[[list[str]], Awaitable[dict]],
                 send_text: SendText, wallet: str = "", clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep):
        self.config, self.db, self.broker, self.fetch_books, self.send_text = config, db, broker, fetch_books, send_text
        self.wallet, self.clock, self.sleep = wallet, clock, sleep
        prepare_stop_table(db)
        self.failures = FailureLog(clock)
        self.watching_signature: tuple | None = None
        self.ignored_count = 0
        self.enabled_since: float | None = None
        self.positions_ok_at: float | None = None
        self.announced_on = False
        self.stalled = False
        self.live_tokens: set[str] = set()
        self.positions: list[Position] = []
        self.positions_at = -1e12
        self.armed_since: dict[str, float] = {}  # token -> when its trigger started holding without a break
        self.attempted: dict[str, float] = {}
        self.noticed: dict[tuple, float] = {}
        self.last_cycle_ok: float | None = None
        self.sold_count = 0
        self.breach_since: dict[str, float] = {}  # token -> when the bid first sat at or under the stop and it was still held
        self.unwatched: list[Position] = []  # open Under positions the stop does not cover (never alerted, not live)
        self.wallet_has_history: bool | None = None
        self.history_checked_at = -1e12
        self.setup_problems: list[str] = []  # the key does not match the wallet, or is the Under trader's: see wallet_check.py

    def note_markets(self, markets) -> None:
        """The poller's live Under markets: tokens bought on a market that has not alerted yet are covered too."""
        self.live_tokens = set(markets)

    def eligible_tokens(self) -> set[str]:
        rows = self.db.execute("SELECT DISTINCT token_id FROM alert_log WHERE sent_at >= ?",
                               (self.clock() - ALERT_LOOKBACK_SECONDS,))
        return {str(token) for (token,) in rows} | self.live_tokens

    async def notice(self, key: tuple, text: str, every: float = NOTICE_REPEAT_SECONDS) -> None:
        """Send `text` unless the same notice went out recently."""
        now = self.clock()
        if now - self.noticed.get(key, -1e12) < every:
            return
        self.noticed[key] = now
        await self.send_text(text)

    async def call(self, func, *args, timeout: float = CALL_TIMEOUT_SECONDS):
        """A blocking SDK call on a worker thread, abandoned (asyncio.TimeoutError) after `timeout` seconds."""
        return await asyncio.wait_for(asyncio.to_thread(func, *args), timeout)

    async def refresh_positions(self) -> None:
        now = self.clock()
        try:
            found = await self.call(self.broker.positions)
        except Exception as exc:
            # Not announced here: check_stall() does that once the wallet has been unreadable for 2 minutes.
            self.failures.failed("positions", f"Wallet positions not read: {describe(exc)}")
            self.positions_at = now - POSITIONS_REFRESH_SECONDS + CYCLE_SECONDS * 4  # try again soon
            return
        self.failures.ok("positions", "Reading the wallet's positions")
        eligible = self.eligible_tokens()
        self.positions = [p for p in found if p.token in eligible and not p.redeemable and p.entry > 0 and p.shares > 0]
        self.unwatched = [p for p in found if p.token not in eligible and not p.redeemable and p.entry > 0 and p.shares > 0
                          and p.outcome.lower() == "under"]
        self.positions_at = self.positions_ok_at = now
        self.log_watching(len(found) - len(self.positions))
        await self.warn_unprotected(found, eligible)
        await self.check_wallet(found)

    async def warn_unprotected(self, found: list[Position], eligible: set[str]) -> None:
        """A soccer total held in the wallet that the stop will not touch: say it, once in a while, per position."""
        for p in found:
            if p.token in eligible or p.redeemable or p.shares <= 0 or not looks_like_soccer_total(p):
                continue
            logger.warning("Not protected: %s (%.2f shares) is not an alerted or live Under market", p.title or p.token, p.shares)
            await self.notice(("unprotected", p.token),
                              f"⚠️ <b>Auto stop loss does NOT cover</b> {_h(p.title or p.token)} ({p.shares:.2f} shares): "
                              "this market never alerted and is not live in the bot. Sell it by hand if it falls.",
                              WALLET_NOTICE_REPEAT_SECONDS)

    async def check_wallet(self, found: list[Position]) -> None:
        """A wallet that shows no position and never held one is almost certainly not the wallet you buy from."""
        if found:
            self.wallet_has_history = True
            return
        if self.wallet_has_history:
            return
        now = self.clock()
        if now - self.history_checked_at < HISTORY_RECHECK_SECONDS:
            return
        self.history_checked_at = now
        try:
            self.wallet_has_history = bool(await self.call(self.broker.has_history))
        except Exception as exc:
            logger.warning("Wallet history not read: %s", describe(exc))
            return
        if not self.wallet_has_history:
            logger.warning("The wallet %s has no open or closed position, ever: is it the wallet you buy from?",
                           mask_wallet(self.wallet))
            await self.notice(("empty-wallet",),
                              f"⚠️ <b>Auto stop loss may be watching the wrong wallet</b>\nThe wallet {mask_wallet(self.wallet)} "
                              "has never held a position, so a position you buy from another account is NOT protected. "
                              "Check SOCCER_SELL_WALLET_ADDRESS on the server.", WALLET_NOTICE_REPEAT_SECONDS)

    def log_watching(self, ignored: int) -> None:
        """Logs which positions are watched when that changes: the answer to 'why was this one not protected?'."""
        signature = tuple(sorted((p.token, round(p.shares, 2), round(p.entry, 3)) for p in self.positions))
        if signature != self.watching_signature:
            self.watching_signature = signature
            listing = "; ".join(f"{p.title or p.token} {p.shares:.2f} sh @ {p.entry:.3f}" for p in self.positions) or "none"
            logger.info("Watching %d soccer Under position(s): %s", len(self.positions), listing)
        if ignored != self.ignored_count:
            self.ignored_count = ignored
            logger.info("Ignoring %d other wallet position(s): not an alerted or live soccer Under market, "
                        "redeemable, or without a usable entry price", ignored)

    async def cycle(self) -> None:
        if not self.config.auto_sell_enabled:
            if self.enabled_since is not None:
                logger.info("Auto stop loss switched off")
            self.armed_since.clear()
            self.enabled_since = None
            self.announced_on = False
            return
        for number, text in enumerate(self.setup_problems):
            await self.notice(("setup", number), f"⚠️ <b>Auto stop loss setup problem</b>\n{_h(text)}", WALLET_NOTICE_REPEAT_SECONDS)
        if self.enabled_since is None:
            logger.info("Auto stop loss switched on: wallet %s, stop at %g%% under the entry, %d s dwell",
                        mask_wallet(self.wallet), self.config.stop_loss_percent, DWELL_SECONDS)
            self.enabled_since = self.clock()
            self.positions_at = -1e12  # going on duty: read the wallet now, not up to 20 s from now
        if self.clock() - self.positions_at >= POSITIONS_REFRESH_SECONDS:
            await self.refresh_positions()
        if not self.positions and not self.unwatched:
            self.armed_since.clear()
            self.breach_since.clear()
            await self.finish_cycle()
            return
        books = await self.fetch_books([p.token for p in self.positions + self.unwatched])
        percent = self.config.stop_loss_percent
        for position in list(self.positions):
            book = books.get(position.token)
            title = position.title or position.token
            if book is None or not stop_due(position.entry, book, position.shares, percent):
                since = self.armed_since.pop(position.token, None)  # any read outside the range starts the count over
                if since is not None:
                    reason = "no book came back" if book is None else why_not_due(position.entry, book, position.shares, percent)
                    logger.info("Stop disarmed after %.1f s: %s: %s", self.clock() - since, title, reason)
                continue
            if position.token not in self.armed_since:
                self.armed_since[position.token] = self.clock()
                bid = read_book(book)[0]
                logger.info("Stop armed: %s: bid %.3f is at or below the trigger %.3f (entry %.3f, %g%%); sells if it holds %d s",
                            title, bid, trigger_price(position.entry, percent), position.entry, percent, DWELL_SECONDS)
            since = self.armed_since[position.token]
            if self.clock() - since < DWELL_SECONDS:
                continue
            if self.clock() - self.attempted.get(position.token, -1e12) < SELL_COOLDOWN_SECONDS:
                continue
            await self.sell(position)
        for token in set(self.armed_since) - {p.token for p in self.positions}:
            del self.armed_since[token]  # a position that is gone (sold, redeemed) leaves no countdown behind
        await self.check_logic(books, percent)
        await self.finish_cycle()

    async def check_logic(self, books: dict, percent: float) -> None:
        """A second, independent check of the stop itself, over every open Under in the wallet.

        Looks only at the raw best bid against the stop price, with none of the guards (spread, thin bid, dwell,
        eligibility). If a position stays held while its bid sits at or under the stop for LOGIC_ALERT_SECONDS,
        the logic above did not do its job, whatever the reason: a Telegram alert says which one it looks like.
        """
        everything = self.positions + self.unwatched
        for token in set(self.breach_since) - {p.token for p in everything}:
            del self.breach_since[token]  # sold or redeemed: nothing is wrong any more
        for position in everything:
            book = books.get(position.token)
            if book is None or not below_trigger(position.entry, book, percent):
                self.breach_since.pop(position.token, None)
                continue
            since = self.breach_since.setdefault(position.token, self.clock())
            waited = self.clock() - since
            if waited < LOGIC_ALERT_SECONDS:
                continue
            title = position.title or position.token
            bid = read_book(book)[0]
            trigger = trigger_price(position.entry, percent)
            if position in self.unwatched:
                why = "the market is not covered by the stop (it never alerted and is not live in the bot)"
            elif position.token in self.armed_since:
                why = "the stop armed but the sale did not complete (see the sell errors above and the server log)"
            else:
                why = f"a guard kept it from selling: {why_not_due(position.entry, book, position.shares, percent)}"
            logger.error("Stop logic problem: %s held %d s with the bid %.3f at or under the stop %.3f: %s", title, waited,
                         bid, trigger, why)
            await self.notice(("logic", position.token),
                              f"🚨 <b>Auto stop loss: problem in the stop logic</b>\n⚽ {_h(title)}\n"
                              f"The bid is {bid * 100:.1f}¢, at or under the stop ({trigger * 100:.1f}¢ = {percent:g}% under "
                              f"the entry {position.entry * 100:.1f}¢) for {int(waited)} s and the position is still held.\n"
                              f"Looks like: {_h(why)}.\nSell it by hand now.", LOGIC_ALERT_REPEAT_SECONDS)

    async def finish_cycle(self) -> None:
        self.last_cycle_ok = self.clock()
        if not self.announced_on and self.positions_ok_at is not None and self.positions_ok_at >= (self.enabled_since or 0):
            self.announced_on = True  # once per time it goes on duty (after a restart or after it is switched on)
            watching = len(self.positions)
            await self.send_text(f"🛡️ <b>Auto stop loss is on</b> · watching {watching} position{'s' if watching != 1 else ''}"
                                 f" · sells at {self.config.stop_loss_percent:g}% under the entry after {DWELL_SECONDS} s")

    async def check_stall(self) -> None:
        """Runs beside the loop: says so when the stop has stopped checking, and when it is back."""
        if not self.config.auto_sell_enabled:
            self.stalled = False
            return
        now = self.clock()
        since = self.enabled_since if self.enabled_since is not None else now
        loop_silent = now - max(self.last_cycle_ok or 0.0, since)
        wallet_silent = now - max(self.positions_ok_at or 0.0, since)
        if loop_silent >= STALL_SECONDS or wallet_silent >= POSITIONS_UNREADABLE_SECONDS:
            what = ("the wallet's positions could not be read" if wallet_silent >= POSITIONS_UNREADABLE_SECONDS
                    else "the checks have stopped running")
            if not self.stalled:
                logger.warning("Auto stop loss is not protecting: %s (loop silent %d s, wallet unread %d s)",
                               what, loop_silent, wallet_silent)
            self.stalled = True
            await self.notice(("stall",), f"🛑 <b>Auto stop loss is NOT protecting you</b>: {what} "
                              f"for {int(max(loop_silent, wallet_silent))} s. Sell by hand if a position is falling. "
                              "Check Status → API Health and the server log.", STALL_NOTICE_REPEAT_SECONDS)
        elif self.stalled:
            logger.info("Auto stop loss is checking again")
            self.stalled = False
            self.noticed.pop(("stall",), None)
            await self.send_text("✅ <b>Auto stop loss is checking again.</b>")

    def next_delay(self) -> float:
        return ARMED_CYCLE_SECONDS if self.armed_since else CYCLE_SECONDS

    async def sell(self, position: Position) -> None:
        title = position.title or position.token
        if position.shares < MIN_SHARES:
            await self.notice(("small", position.token),
                              f"🧩 <b>Auto stop loss</b>: {_h(title)} is down but only {position.shares:.2f} shares are held, "
                              f"below Polymarket's {MIN_SHARES:g}-share minimum order. It cannot be sold.", 6 * 3600)
            return
        # Last look: a fresh book right before anything is cancelled or sold. A price that came back cancels the sale.
        fresh = (await self.fetch_books([position.token])).get(position.token)
        if fresh is None or not stop_due(position.entry, fresh, position.shares, self.config.stop_loss_percent):
            self.armed_since.pop(position.token, None)
            reason = "no book came back" if fresh is None else why_not_due(
                position.entry, fresh, position.shares, self.config.stop_loss_percent)
            logger.info("Last look cancelled the sale of %s: %s", title, reason)
            return
        bid, _, _, tick = read_book(fresh)
        floor = sell_floor(bid, tick)
        self.attempted[position.token] = self.clock()
        logger.info("Selling %s: %.2f shares, entry %.3f, best bid %.3f (trigger %.3f), accepting down to %s; the stop held %.1f s",
                    title, position.shares, position.entry, bid,
                    trigger_price(position.entry, self.config.stop_loss_percent), floor,
                    self.clock() - self.armed_since.get(position.token, self.clock()))
        sale: Sale | None = None
        try:
            try:
                cancelled = await self.call(self.broker.cancel_orders, position.token)
                if cancelled:
                    logger.info("Cancelled %d resting order(s) on %s before selling", cancelled, title)
            except Exception as exc:  # no resting orders is the normal case; a failed cancel must not stop the sale
                logger.warning("Resting orders on %s not cancelled, selling anyway: %s", title, describe(exc))
            try:
                sale = await self.call(self.broker.sell, position.token, position.shares, floor, tick,
                                       timeout=SELL_TIMEOUT_SECONDS)
            except asyncio.TimeoutError as exc:
                raise OutcomeUnknown("Timeout") from exc
        except OutcomeUnknown as exc:
            logger.warning("Sell of %s got no answer (%s); the order may have filled, the wallet decides", title, describe(exc))
            reason = f"got no answer ({_h(str(exc))})"
        except Exception as exc:
            logger.warning("Sell of %s failed, nothing was sold: %s", title, describe(exc))
            await self.notice(("failed", position.token),
                              f"🛑 <b>Auto stop loss could not sell</b>\n⚽ {_h(title)}\n"
                              f"Reason: {_h(_clean(str(exc)) or type(exc).__name__)}\n"
                              f"It will try again. Sell it by hand if you do not want to wait.")
            return
        else:
            reason = "found no buyer" if sale.shares <= 0 else ""
            logger.info("Sell answer for %s: filled %.2f of %.2f shares for $%.2f (order %s)", title, sale.shares,
                        position.shares, sale.usdc, sale.order_id or "?")
        estimated = False
        if sale is None or sale.shares <= 0:
            # No fill was reported. Sports markets can match a moment later, so the wallet decides, not the reply.
            self.positions_at = -1e12
            late = await self.sold_per_wallet(position)
            logger.info("Wallet check after the unfilled sell of %s: %s", title,
                        f"{late:.2f} of {position.shares:.2f} shares left the wallet" if late > 0
                        else f"still holds the {position.shares:.2f} shares after {LATE_CHECKS} reads")
            if late <= 0:
                await self.notice(("nofill", position.token),
                                  f"⚠️ <b>Auto stop loss</b>: the sell of {_h(title)} {reason} and the wallet still shows "
                                  f"the shares after {LATE_CHECKS * LATE_CHECK_SECONDS} s. It will check again and retry "
                                  f"in {SELL_COOLDOWN_SECONDS} s.")
                return
            sale, estimated = Sale(late, late * bid), True  # the wallet gave the shares but not the price: the bid stands in
        await self.report_sale(position, sale, bid, estimated)

    async def sold_per_wallet(self, position: Position) -> float:
        """Shares of the position that left the wallet, looking for LATE_CHECKS x LATE_CHECK_SECONDS; 0 if none did."""
        for _ in range(LATE_CHECKS):
            await self.sleep(LATE_CHECK_SECONDS)
            try:
                found = await self.call(self.broker.positions)
            except Exception as exc:
                logger.warning("Wallet not read while confirming a sale: %s", describe(exc))
                continue
            held = next((p.shares for p in found if p.token == position.token), 0.0)
            if held < position.shares - 0.01:
                return position.shares - held
        return 0.0

    async def report_sale(self, position: Position, sale: Sale, bid: float, estimated: bool) -> None:
        percent = self.config.stop_loss_percent
        trigger = trigger_price(position.entry, percent)
        self.sold_count += 1
        self.positions_at = -1e12  # read the wallet again before anything else is decided
        self.armed_since.pop(position.token, None)
        price = sale.usdc / sale.shares
        pnl = sale.usdc - sale.shares * position.entry
        rest = position.shares - sale.shares
        try:
            with self.db:
                self.db.execute("""INSERT INTO stop_sales (sold_at, token_id, title, entry, percent, trigger_price, bid, shares,
                                   usdc, estimated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (self.clock(), position.token, position.title or position.token, position.entry, percent,
                                 trigger, bid, sale.shares, sale.usdc, int(estimated)))
        except sqlite3.Error as exc:  # the history is a record; failing to write it must not hide the sale
            logger.error("Stop sale not recorded: %s", describe(exc))
        logger.info("Early sale of %s: %.2f shares at %.3f (entry %.3f), result %+.2f USDC%s", position.title or position.token,
                    sale.shares, price, position.entry, pnl, ", price estimated from the bid" if estimated else "")
        await self.send_text(
            f"🚪 <b>Early sale · Auto stop loss</b>\n⚽ {_h(position.title or position.token)}\n"
            f"📉 Bid fell to {bid * 100:.1f}¢, {percent:g}% under the entry (trigger {trigger * 100:.1f}¢)\n"
            f"📈 Bought {position.entry * 100:.1f}¢ → {'≈ ' if estimated else ''}sold {price * 100:.1f}¢ ({sale.shares:.2f} shares)"
            + ("\nℹ️ Confirmed from the wallet; the price is the bid, not the exact fill." if estimated else "")
            + f"\n💵 {'+' if pnl >= 0 else '−'}${abs(pnl):.2f} (before fees)"
            + (f"\n⏳ {rest:.2f} shares are still held; it will keep trying." if rest >= 0.01 else ""))

    def status(self) -> str:
        if not self.config.auto_sell_enabled:
            return "Off"
        age = None if self.last_cycle_ok is None else int(self.clock() - self.last_cycle_ok)
        watching = len(self.positions)
        return f"On · watching {watching} position{'s' if watching != 1 else ''}" + \
            ("" if age is not None and age < 30 else " · not checking right now")


def _h(text: str) -> str:
    return html.escape(text)


def _clean(text: str) -> str:
    """An error text without anything key-like (long hex runs) before it goes to Telegram."""
    return re.sub(r"0x[0-9a-fA-F]{16,}|[0-9a-fA-F]{40,}", "[hidden]", text)[:200]


async def run_auto_sell_watchdog(seller: AutoSeller, interval: float = 15) -> None:
    """Separate from the loop on purpose: it still runs when the loop is hung."""
    while True:
        try:
            await seller.check_stall()
            seller.failures.ok("watchdog", "The Auto stop loss watchdog")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            seller.failures.failed("watchdog", f"Auto stop loss watchdog failed: {describe(exc)}")
        await asyncio.sleep(interval)


async def run_auto_sell(seller: AutoSeller) -> None:
    while True:
        try:
            await seller.cycle()
            seller.failures.ok("cycle", "The Auto stop loss checks")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            seller.failures.failed("cycle", f"Auto stop loss check failed: {describe(exc)}")
        await asyncio.sleep(seller.next_delay())


async def create_auto_seller(config, db, session, send_text: SendText) -> AutoSeller | None:
    """The seller when both environment variables are set and the SDK can sign for the wallet, else None.

    Nothing is sold by the object that comes back until auto sell is switched on in the menu.
    """
    key, wallet = os.getenv(KEY_ENV, "").strip(), os.getenv(WALLET_ENV, "").strip()
    if not key and not wallet:
        logger.info("Auto stop loss is not configured (%s and %s are unset)", KEY_ENV, WALLET_ENV)
        return None
    if not key or not wallet:
        logger.error("Auto stop loss needs both %s and %s; neither is used until both are set", KEY_ENV, WALLET_ENV)
        return None
    try:
        broker = await asyncio.to_thread(PolymarketBroker.create, key, wallet)
    except Exception as exc:  # also an ImportError on Python 3.10; never include the exception text (it can echo input)
        logger.error("Auto stop loss could not start: %s. Selling is unavailable.", describe(exc))
        return None
    logger.info("Auto stop loss ready for wallet %s; it is currently switched %s", mask_wallet(wallet),
                "on" if config.auto_sell_enabled else "off")
    seller = AutoSeller(config, db, broker, lambda tokens: fetch_order_books(session, tokens), send_text, wallet=wallet)
    seller.setup_problems = wallet_setup_problems(wallet, derived_wallets(key), under_trader_wallet(os.path.dirname(__file__)))
    for text in seller.setup_problems:
        logger.error("Auto stop loss setup problem: %s", text)
    return seller
