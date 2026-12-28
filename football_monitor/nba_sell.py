"""NBA sell orders: after you buy an NBA winner or spread, set the price; the order goes in when the game is live.

Polymarket cancels resting orders when a game starts, so a sell placed before tip-off does not survive, and NBA
games start at night in Israel. This module sells real shares, from the same wallet as the Auto Stop Loss
(SOCCER_SELL_WALLET_ADDRESS), and does nothing until config.nba_sell_enabled is switched on in the Telegram menu.

The path of one buy (the state column of nba_sells):
  settling  a new full-game moneyline or spread position, waiting until the fills stop (SETTLE_SECONDS)
  asking    the price was asked for; ANSWER_SECONDS to answer, then asked once more ("reminded")
  waiting   a price is set, waiting for the game to be live
  active    the game is on: every held share is kept offered at the price (see below)
  done, expired, skipped, missed, ignored: finished; a later, bigger buy of the same token starts over

While a row is active the bot compares what the wallet holds with what is offered for sale, every TEND_EARLY_SECONDS
and later every TEND_SECONDS. Shares with no sell order get one: after a wiped book, a failed or unanswered send, a
removed order or a later buy. It does not give up after a number of tries; it alerts and goes on. It ends when the
shares are gone, the game is over, you press "Stop selling", or END_SECONDS after the scheduled start. That last
limit is checked first in every cycle and closes any open row, so nothing is polled forever.

A game counts as live when Polymarket says live AND a point has been scored. With no such news FALLBACK_SECONDS
after the scheduled start, the order is placed anyway. The news comes from Polymarket's
public sports websocket, which is open only from LISTEN_BEFORE_SECONDS before a scheduled start that has an order
waiting on it. Polymarket's market API is asked too: every SCHEDULE_REFRESH_SECONDS for a moved start time, and
every BACKUP_POLL_SECONDS while the websocket is down or the start is overdue.

Logs: journalctl -u football_monitor, logger "NbaSell".
"""

import asyncio
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import aiohttp

from auto_sell import (FailureLog, OutcomeUnknown, Position, SellRejected, _clean, _h, describe, mask_wallet)
from market_discovery import GAMMA_URL

logger = logging.getLogger("NbaSell")

SPORTS_URL = "wss://sports-api.polymarket.com/ws"
MARKET_TYPES = ("moneyline", "spreads")  # full game only: halves, quarters, totals and player props are other types

CYCLE_SECONDS = 5
WALLET_SECONDS = 30  # how often the wallet is read for new buys
SETTLE_SECONDS = 60  # a buy is asked about once its size has not changed for this long
ANSWER_SECONDS = 300  # per question; asked twice
LISTEN_BEFORE_SECONDS = 600
SCHEDULE_REFRESH_SECONDS = 900
BACKUP_POLL_SECONDS = 30
OVERDUE_SECONDS = 300  # past the scheduled start by this much with no news: ask the market API as well
FALLBACK_SECONDS = 1200  # past the scheduled start by this much with no LIVE news: the order is placed anyway
END_SECONDS = 5 * 3600  # past the scheduled start by this much every open row is closed: the hard stop
EARLY_SECONDS = 600  # this long after going active the wallet and the book are compared more often
TEND_EARLY_SECONDS = 30
TEND_SECONDS = 60
GAME_OVER_CHECK_SECONDS = 300  # how often the market API is asked whether an active row's game has ended
RETRY_SECONDS = 30
SLOW_RETRY_SECONDS = 60  # between attempts after the third one
ALERT_AFTER_SECONDS = 60  # shares without an order for this long (their attempts failing) are reported
ALERT_EVERY_SECONDS = 600
GONE_SECONDS = 300  # a position must be missing this long before it counts as sold
MIN_SHARES = 5.0  # Polymarket's minimum order size
CALL_TIMEOUT_SECONDS = 25
UNREADABLE_SECONDS = 120
LOOKUP_ALERT_SECONDS = 180

PRICE_PATTERN = re.compile(r"^\s*(\d{1,3})\s*(?:¢|c|cents?)?\s*$", re.IGNORECASE)
REF_PATTERN = re.compile(r"\bRef NBA-(\d+)\b")  # the menu lists many bets and has no Ref

ASKING = ("asking", "reminded")
PENDING = ("settling", "asking", "reminded", "waiting")  # nothing has been sent yet
OPEN = (*PENDING, "active")
CLOSED = ("done", "expired", "skipped", "missed", "ignored")

SendText = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class Game:
    slug: str
    title: str
    start: float  # scheduled, epoch seconds
    game_id: int | None = None
    live: bool = False
    ended: bool = False
    score: str = ""
    period: str = ""

    @property
    def playing(self) -> bool:
        return is_playing(self.live, self.score, self.ended)


@dataclass(frozen=True)
class Bet:
    game: Game
    label: str  # "Raptors to win" or "Raptors -5.5"
    kind: str  # "Moneyline" or "Spread"


# ---- rules (pure) --------------------------------------------------------------------------------------------
def scored(score) -> bool:
    """True once the score shows a point: "0-0" and no score are not."""
    return any(int(number) > 0 for number in re.findall(r"\d+", str(score or "").split("|")[0]))


def is_playing(live, score, ended) -> bool:
    """The rule for placing: marked live, not over, and somebody has scored."""
    return live is True and not ended and scored(score)


def parse_time(text) -> float | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_game(event: dict) -> Game | None:
    start = parse_time(event.get("startTime"))
    slug = str(event.get("slug") or "")
    if not slug.startswith("nba-") or start is None:
        return None
    game_id = event.get("gameId")
    return Game(slug=slug, title=str(event.get("title") or slug), start=start,
                game_id=int(game_id) if game_id else None, live=event.get("live") is True,
                ended=event.get("ended") is True, score=str(event.get("score") or ""),
                period=str(event.get("period") or ""))


def parse_bet(market: dict, token: str) -> Bet | None:
    """The bet a token stands for, or None when it is not a full-game NBA moneyline or spread."""
    kind = market.get("sportsMarketType")
    events = market.get("events") or []
    game = parse_game(events[0]) if events else None
    if kind not in MARKET_TYPES or game is None:
        return None
    try:
        tokens, outcomes = json.loads(market["clobTokenIds"]), json.loads(market["outcomes"])
        outcome = outcomes[tokens.index(token)]
        if kind == "moneyline":
            return Bet(game, f"{outcome} to win", "Moneyline")
        line = float(market["line"])  # the line belongs to the first outcome, the other side gets the opposite
        return Bet(game, f"{outcome} {line if outcome == outcomes[0] else -line:+g}", "Spread")
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def parse_price(text: str) -> int | None:
    """Whole cents typed by the user ("70", "70¢"), or None."""
    match = PRICE_PATTERN.match(text or "")
    return int(match.group(1)) if match else None


def lowest_cents(entry: float) -> int:
    """The lowest whole-cent price above the average buy price."""
    return int(entry * 100 + 1e-6) + 1


# ---- market API ----------------------------------------------------------------------------------------------
class PolymarketGames:
    """The two read-only Gamma lookups: what a token is, and how its game stands."""

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session

    async def _get(self, path: str, params: dict) -> list:
        async with self.session.get(f"{GAMMA_URL}/{path}", params=params) as response:
            response.raise_for_status()
            return await response.json()

    async def bet(self, token: str) -> Bet | None:
        found = await self._get("markets", {"clob_token_ids": token})
        return parse_bet(found[0], token) if found else None

    async def game(self, slug: str) -> Game | None:
        found = await self._get("events", {"slug": slug})
        return parse_game(found[0]) if found else None


# ---- storage -------------------------------------------------------------------------------------------------
def prepare_tables(db: sqlite3.Connection) -> None:
    with db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS nba_sells (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL,
                shares REAL NOT NULL,
                entry REAL NOT NULL,
                slug TEXT NOT NULL DEFAULT '',
                game_id INTEGER,
                title TEXT NOT NULL DEFAULT '',
                label TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT '',
                start REAL NOT NULL DEFAULT 0,
                changed REAL NOT NULL DEFAULT 0,
                deadline REAL NOT NULL DEFAULT 0,
                cents INTEGER,
                orders TEXT NOT NULL DEFAULT '[]',  -- sell orders sent or adopted: id, shares, cents, matched, open...
                seen REAL NOT NULL DEFAULT 0,  -- shares the closed orders had sold when the wallet was last read
                since REAL NOT NULL DEFAULT 0,  -- when the row became active
                attempts INTEGER NOT NULL DEFAULT 0,
                failing REAL NOT NULL DEFAULT 0,  -- since when sending has been failing
                alerted REAL NOT NULL DEFAULT 0,
                missing REAL NOT NULL DEFAULT 0,  -- since when the position has not been in the wallet
                noted TEXT NOT NULL DEFAULT '',  -- one-time messages already sent
                next_at REAL NOT NULL DEFAULT 0
            )
        """)


class NbaSeller:
    def __init__(self, config, db: sqlite3.Connection, broker, games, send_text: SendText, wallet: str = "",
                 clock: Callable[[], float] = time.time,
                 feed: Callable[["NbaSeller"], Awaitable[Any]] | None = None, setup_problems: list[str] | None = None):
        self.setup_problems = setup_problems or []  # the key does not match the wallet, or is the Under trader's
        self.config, self.db, self.broker, self.games, self.send_text = config, db, broker, games, send_text
        self.wallet, self.clock = wallet, clock
        self.feed = feed or listen_to_sports
        prepare_tables(db)
        self.failures = FailureLog(clock)
        self.wake = asyncio.Event()  # set when something should be handled without waiting for the next cycle
        self.feed_task: asyncio.Task | None = None
        self.feed_connected = False
        self.wallet_at = -1e12
        self.wallet_ok_at: float | None = None
        self.unreadable_since: float | None = None
        self.unreadable_told = False
        self.lookup_since: float | None = None
        self.lookup_told = False
        self.checked_at: dict[str, float] = {}  # slug -> when the market API was last asked about it
        self.over: dict[str, tuple[float, bool]] = {}  # slug -> when it was asked whether the game ended, and the answer
        self.last_cycle_ok: float | None = None

    # -- storage helpers ---------------------------------------------------------------------------------------
    def rows(self, *states: str) -> list[dict]:
        marks = ",".join("?" * len(states))
        cursor = self.db.execute(f"SELECT * FROM nba_sells WHERE state IN ({marks}) ORDER BY id", states)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    def row(self, row_id: int) -> dict | None:
        cursor = self.db.execute("SELECT * FROM nba_sells WHERE id = ?", (row_id,))
        found = cursor.fetchone()
        return dict(zip([column[0] for column in cursor.description], found)) if found else None

    def update(self, row_id: int, only: tuple[str, ...] = (), **values) -> bool:
        """Change a row; with `only`, just while it is still in one of those states. True when it changed."""
        assignments = ", ".join(f"{name} = ?" for name in values)
        where = f" AND state IN ({','.join('?' * len(only))})" if only else ""
        with self.db:
            return self.db.execute(f"UPDATE nba_sells SET {assignments} WHERE id = ?{where}",
                                   (*values.values(), row_id, *only)).rowcount > 0

    def current(self, row_id: int, *states: str) -> dict | None:
        """The row as it is now, if it is still in one of `states`: every send lets the user act in between."""
        row = self.row(row_id)
        return row if row is not None and row["state"] in states else None

    def forget(self) -> None:
        """Switched off: nothing is remembered, so switching on again asks about what is held then."""
        with self.db:
            self.db.execute("DELETE FROM nba_sells")
        self.checked_at.clear()
        self.over.clear()
        self.wallet_at, self.wallet_ok_at = -1e12, None
        self.unreadable_since, self.unreadable_told = None, False
        self.lookup_since, self.lookup_told = None, False
        self.wake.set()

    # -- what the menu and the replies do ----------------------------------------------------------------------
    def set_price(self, row_id: int, text: str) -> str:
        """Handle a price typed for question `row_id`; returns the reply to show."""
        row = self.row(row_id)
        if not self.config.nba_sell_enabled:
            return "NBA sell orders are off (Settings → NBA Sell Orders)."
        repricing = (row is not None and row["state"] == "active"
                     and (not self.open_orders(row) or row["entry"] * 100 >= row["cents"]))
        if row is None or (row["state"] not in (*ASKING, "waiting") and not repricing):
            return f"NBA-{row_id} is no longer waiting for a price, so nothing changed."
        cents, low = parse_price(text), lowest_cents(row["entry"])
        if low > 99:
            return f"You bought at {row['entry'] * 100:.1f}¢: there is no price above it and under 100¢."
        if cents is None or not low <= cents <= 99:
            return (f"NBA-{row_id}: send a whole number of cents from {low} to 99 "
                    f"(you bought at {row['entry'] * 100:.1f}¢).\nRef NBA-{row_id}")
        if repricing:  # used at the next look, for the shares not offered yet
            self.update(row_id, cents=cents, next_at=self.clock(), noted="", attempts=0, failing=0)
        else:
            self.update(row_id, state="waiting", cents=cents, deadline=0, noted="")
        self.checked_at.pop(row["slug"], None)  # look at the game now: it may already be live
        self.wake.set()
        logger.info("NBA-%d: price set, %s %d¢", row_id, row["label"], cents)
        if repricing:
            return f"✅ NBA-{row_id}: shares not offered yet will be offered at <b>{cents}¢</b>.\nRef NBA-{row_id}"
        return (f"✅ NBA-{row_id}: <b>{_h(row['label'])}</b> will be offered at <b>{cents}¢</b> "
                f"once the game is live and a point is scored.\nReply again to change the price.\nRef NBA-{row_id}")

    def cancel(self, row_id: int) -> str:
        """"No order": nothing has been sent yet."""
        row = self.row(row_id)
        if row is None or row["state"] not in PENDING:
            return f"NBA-{row_id} is not waiting any more."
        self.update(row_id, state="skipped")
        self.wake.set()
        logger.info("NBA-%d: cancelled from Telegram", row_id)
        return f"NBA-{row_id}: no sell order will be placed for {row['label']}."

    async def stop(self, row_id: int) -> str:
        """"Stop selling": no more orders, and the resting ones on this outcome are cancelled."""
        row = self.row(row_id)
        if row is None or row["state"] != "active":
            return self.cancel(row_id)
        self.update(row_id, state="skipped")  # first, so the loop sends nothing more
        self.wake.set()
        logger.info("NBA-%d: stopped from Telegram", row_id)
        cancelled, refused = await self.cancel_sells(row)
        if refused:
            return f"NBA-{row_id} is stopped, but a sell order could NOT be cancelled. Check Polymarket."
        return f"NBA-{row_id} is stopped. {cancelled} sell order(s) of this bet were cancelled."

    async def cancel_sells(self, row: dict) -> tuple[int, int]:
        """Cancel this bet's sell orders, the followed ones and any other at its price: (cancelled, refused)."""
        orders = json.loads(row["orders"])
        ids = {order["id"] for order in orders if order["open"]}
        prices = {Decimal(cents) / 100 for cents in (row["cents"], *(order["cents"] for order in orders))}
        unread = 0
        try:
            resting = await self.call(self.broker.open_sells, row["token"])
        except Exception as exc:
            logger.warning("NBA-%d: open orders not read: %s", row["id"], describe(exc))
            unread = 1
        else:
            ids |= {order_id for order_id, price, _ in resting if price in prices}
        if not ids:
            return 0, unread
        try:
            cancelled, refused = await self.call(self.broker.cancel_sells, sorted(ids))
        except Exception as exc:
            logger.warning("NBA-%d: orders not cancelled: %s", row["id"], describe(exc))
            return 0, len(ids)
        return cancelled, refused + unread

    def open_orders(self, row: dict) -> list[dict]:
        return [order for order in json.loads(row["orders"]) if order["open"]]

    def until(self, row: dict) -> str:
        return self.local(row["start"] + END_SECONDS)

    def asked(self) -> list[dict]:
        return self.rows(*ASKING)

    def status(self) -> str:
        if not self.config.nba_sell_enabled:
            return "Off"
        fresh = self.last_cycle_ok is not None and self.clock() - self.last_cycle_ok < 60
        readable = self.wallet_ok_at is not None and self.clock() - self.wallet_ok_at < UNREADABLE_SECONDS
        return "On" if fresh and readable else "On · not checking right now"

    # -- messages ----------------------------------------------------------------------------------------------
    def local(self, timestamp: float) -> str:
        return datetime.fromtimestamp(timestamp, ZoneInfo(self.config.monitor_timezone)).strftime("%d/%m %H:%M")

    def question(self, row: dict, reminder: bool) -> str:
        head = "⏰ <b>Reminder · set your sell price</b>" if reminder else "🏀 <b>NBA bet · set your sell price</b>"
        last = "You have 5 more minutes, then no order is placed." if reminder else "You have 5 minutes."
        return (f"{head}\n{_h(row['title'])}\n"
                f"Bet: <b>{_h(row['label'])}</b> ({row['kind']})\n"
                f"Shares: {row['shares']:.2f} · average {row['entry'] * 100:.1f}¢ · cost ${row['shares'] * row['entry']:.2f}\n"
                f"Tip-off: {self.local(row['start'])} (Israel)\n\n"
                f"Reply with a price in cents, from {lowest_cents(row['entry'])} to 99. {last}\n"
                + "".join(f"⚠️ {_h(problem)}\n" for problem in self.setup_problems)
                + f"Ref NBA-{row['id']}")

    async def ask(self, row: dict, reminder: bool) -> bool:
        """False only when Telegram certainly did not get the question."""
        button = {"inline_keyboard": [[{"text": "✖️ No order", "callback_data": f"nba_skip:{row['id']}"}]]}
        return await self.send_text(self.question(row, reminder), reply_markup=button) is not False

    async def tell(self, row: dict, text: str, stop: bool = False) -> None:
        markup = {"inline_keyboard": [[{"text": "✖️ Stop selling", "callback_data": f"nba_stop:{row['id']}"}]]}
        await self.send_text(f"{text}\n🏀 {_h(row['title'])} · {_h(row['label'])}\nRef NBA-{row['id']}",
                             **({"reply_markup": markup} if stop else {}))

    async def note(self, row: dict, key: str, text: str, stop: bool = False) -> None:
        """A message said once per row."""
        noted = [name for name in row["noted"].split(",") if name]
        if key in noted:
            return
        row["noted"] = ",".join((*noted, key))
        self.update(row["id"], noted=row["noted"])
        await self.tell(row, text, stop=stop)

    def sold_text(self, row: dict, sales: list[tuple[float, int]]) -> str:
        """What sold, from (shares, sell price in cents) pairs."""
        shares = sum(part for part, _ in sales)
        value = sum(part * cents for part, cents in sales) / 100
        gain = value - shares * row["entry"]
        return (f"{shares:.2f} shares at {round(value * 100 / shares, 1):g}¢ or better: at least ${value:.2f}, "
                f"{'+' if gain >= 0 else '−'}${abs(gain):.2f} on your {row['entry'] * 100:.1f}¢ buy (before fees)")

    # -- the wallet --------------------------------------------------------------------------------------------
    async def call(self, func, *args):
        return await asyncio.wait_for(asyncio.to_thread(func, *args), CALL_TIMEOUT_SECONDS)

    async def positions(self) -> dict[str, Position] | None:
        """The wallet's open positions by token, or None when it could not be read."""
        try:
            found = await self.call(self.broker.positions)
        except Exception as exc:
            self.failures.failed("wallet", f"Wallet positions not read: {describe(exc)}")
            return None
        self.failures.ok("wallet", "Reading the wallet's positions")
        self.wallet_ok_at = self.clock()
        self.unreadable_since, self.unreadable_told = None, False
        return {p.token: p for p in found if not p.redeemable and p.shares > 0 and p.entry > 0}

    async def watch_wallet(self) -> None:
        """Find new buys, and follow the size of the ones already known."""
        self.wallet_at = started = self.clock()
        held = await self.positions()
        if held is None:
            self.unreadable_since = started if self.unreadable_since is None else self.unreadable_since
            if self.clock() - self.unreadable_since >= UNREADABLE_SECONDS and not self.unreadable_told:
                self.unreadable_told = True
                await self.send_text("🛑 <b>NBA sell orders cannot read your wallet</b>. New buys are not seen. "
                                     "Check the server log.")
            return
        if not self.config.nba_sell_enabled:
            return  # switched off while the wallet was being read
        known = {row["token"]: row for row in self.rows(*OPEN, *CLOSED)}
        unread = False
        for token, position in held.items():
            row = known.get(token)
            if row is None or (row["state"] in CLOSED and position.shares >= row["shares"] + 1):
                unread = not await self.new_position(position, row) or unread
                continue
            changes = {}
            if row["shares"] != position.shares or row["entry"] != position.entry:
                changes = {"shares": position.shares, "entry": position.entry}
                if row["state"] == "settling":
                    changes["changed"] = self.clock()
            if row["missing"]:
                changes["missing"] = 0
            if not changes:
                continue
            self.update(row["id"], **changes)
            row = self.row(row["id"])
            if row["state"] == "waiting" and position.entry * 100 >= row["cents"]:
                await self.note(row, "above", f"⚠️ Your average buy price is now {position.entry * 100:.1f}¢, not below "
                                              f"your sell price of {row['cents']}¢. Reply with a higher price, or "
                                              "no order will be placed.")
        for token, row in known.items():
            # An active row looks after itself; one missing read is not proof that a position is gone.
            if token in held or row["state"] == "active" or (row["state"] in CLOSED and not row["shares"]):
                continue
            if not row["missing"]:
                self.update(row["id"], missing=self.clock())
            elif self.clock() - row["missing"] >= GONE_SECONDS:
                if row["state"] in CLOSED:
                    self.update(row["id"], shares=0)  # sold: buying it again is a new buy
                elif row["state"] == "waiting":  # priced: kept, in case the shares are listed again
                    await self.note(row, "gone", self.gone_text(row), stop=True)
                else:
                    self.update(row["id"], state="skipped", shares=0)
        await self.report_unread(unread)

    def gone_text(self, row: dict) -> str:
        return (f"⚠️ These shares are not in your wallet. If they show up again, they are offered at {row['cents']}¢. "
                "Stop if you do not want that.")

    async def report_unread(self, unread: bool) -> None:
        if not unread:
            self.lookup_since, self.lookup_told = None, False
            return
        self.lookup_since = self.clock() if self.lookup_since is None else self.lookup_since
        if self.clock() - self.lookup_since >= LOOKUP_ALERT_SECONDS and not self.lookup_told:
            self.lookup_told = True
            await self.send_text("🛑 <b>NBA sell orders cannot read the market of a position in your wallet</b>. "
                                 "If it is a new NBA bet, you are not asked about it until this works again.")

    async def new_position(self, position: Position, row: dict | None) -> bool:
        """Record a position not seen before (or grown since it was finished). False: look again next time."""
        try:
            bet = await self.games.bet(position.token)
        except Exception as exc:
            self.failures.failed("market", f"Market of a new position not read: {describe(exc)}")
            return False
        self.failures.ok("market", "Reading markets")
        state = "settling"
        if bet is None or bet.game.ended or self.clock() >= bet.game.start + END_SECONDS:
            state = "ignored"  # not an NBA winner or spread, or its game is over
        values = {"state": state, "shares": position.shares, "entry": position.entry, "changed": self.clock(),
                  "cents": None, "orders": "[]", "seen": 0, "since": 0, "attempts": 0, "failing": 0, "alerted": 0,
                  "missing": 0, "noted": ""}
        if bet is not None:
            values.update(slug=bet.game.slug, game_id=bet.game.game_id, title=bet.game.title, label=bet.label,
                          kind=bet.kind, start=bet.game.start)
        if row is None:
            names = ", ".join(("token", *values))
            with self.db:
                self.db.execute(f"INSERT INTO nba_sells ({names}) VALUES ({','.join('?' * (len(values) + 1))})",
                                (position.token, *values.values()))
        else:
            self.update(row["id"], **values)
        if state == "settling":
            logger.info("New NBA buy: %s, %.2f shares at %.3f", bet.label, position.shares, position.entry)
        return True

    # -- the questions -----------------------------------------------------------------------------------------
    async def run_questions(self) -> None:
        now = self.clock()
        for row_id in [row["id"] for row in self.rows("settling")]:
            row = self.current(row_id, "settling")
            if row is None or row["missing"] or now - row["changed"] < SETTLE_SECONDS:
                continue
            if row["shares"] < MIN_SHARES:
                self.update(row_id, state="skipped")
                await self.tell(row, f"ℹ️ No sell order is possible: {row['shares']:.2f} shares is below Polymarket's "
                                     f"{MIN_SHARES:g}-share minimum.")
                continue
            if lowest_cents(row["entry"]) > 99:
                self.update(row_id, state="skipped")
                await self.tell(row, f"ℹ️ No sell order is possible: you bought at {row['entry'] * 100:.1f}¢.")
                continue
            self.update(row_id, state="asking", deadline=now + ANSWER_SECONDS)
            if not await self.ask(self.row(row_id), reminder=False):  # the 5 minutes must not run unseen
                self.update(row_id, only=("asking",), state="settling", changed=now - SETTLE_SECONDS + RETRY_SECONDS)
        for row_id in [row["id"] for row in self.rows(*ASKING)]:
            row = self.current(row_id, *ASKING)
            if row is None or now < row["deadline"] or row["deadline"] == 0:
                continue
            if row["state"] == "asking":
                self.update(row_id, state="reminded", deadline=now + ANSWER_SECONDS)
                if not await self.ask(self.row(row_id), reminder=True):
                    self.update(row_id, only=("reminded",), state="asking", deadline=now + RETRY_SECONDS)
            else:
                self.update(row_id, state="expired")
                logger.info("NBA-%d: no answer, no order", row_id)
                await self.tell(row, "⌛ No price was set, so no sell order will be placed.")

    # -- the games ---------------------------------------------------------------------------------------------
    def listening_needed(self) -> bool:
        return self.config.nba_sell_enabled and any(
            self.clock() >= row["start"] - LISTEN_BEFORE_SECONDS for row in self.rows("waiting"))

    def game_update(self, data: dict) -> None:
        """One message of the sports websocket: mark the orders of a game that is now being played."""
        if not is_playing(data.get("live"), data.get("score"), data.get("ended")):
            return
        nba = str(data.get("leagueAbbreviation") or "nba").lower() == "nba"  # game ids are only unique per sport
        for row in self.rows("waiting"):
            same_id = nba and row["game_id"] is not None and str(data.get("gameId")) == str(row["game_id"])
            if same_id or str(data.get("slug") or "") in (row["slug"], row["slug"].removeprefix("nba-")):
                self.go_live(row, "sports feed", data.get("score"))

    def go_live(self, row: dict, source: str, score) -> None:
        logger.info("NBA-%d: selling %s now (%s, score %s)", row["id"], row["title"], source, score)
        if self.update(row["id"], only=("waiting",), state="active", since=self.clock(), next_at=self.clock(),
                       missing=0):
            self.wake.set()

    async def check_games(self) -> None:
        """Ask the market API about games with an order waiting: moved start, or live news the websocket missed."""
        now = self.clock()
        by_slug: dict[str, list[dict]] = {}
        for row in self.rows("waiting"):
            by_slug.setdefault(row["slug"], []).append(row)
        for slug, waiting in by_slug.items():
            last = self.checked_at.get(slug)
            if last is not None and now - last < self.check_delay(min(row["start"] for row in waiting), last):
                continue
            self.checked_at[slug] = now
            try:
                game = await self.games.game(slug)
            except Exception as exc:
                self.failures.failed("game", f"Game status not read: {describe(exc)}")
                game = None  # the start time already known still counts
            else:
                self.failures.ok("game", "Reading game status")
            for row in [row for row in self.rows("waiting") if row["slug"] == slug]:
                start = row["start"] if game is None else game.start
                if game is not None:
                    self.update(row["id"], start=game.start, game_id=game.game_id or row["game_id"])
                if game is not None and game.playing:
                    self.go_live(row, "market API", game.score)
                elif game is not None and game.ended:
                    if self.update(row["id"], only=("waiting",), state="missed"):
                        await self.tell(row, "⚠️ No sell order was placed: the game is already over.")
                elif now >= start + FALLBACK_SECONDS:
                    self.go_live(row, "no LIVE news", None)
                    if self.current(row["id"], "active"):
                        await self.tell(row, f"⚠️ Polymarket has not shown the game as live "
                                             f"{FALLBACK_SECONDS // 60} minutes after its start time. Placing the order "
                                             "anyway; it is put back if the start removes it.", stop=True)

    def check_delay(self, start: float, last: float) -> float:
        """Seconds between two market API reads of a game: short only while the websocket cannot be relied on."""
        now = self.clock()
        if now >= start - LISTEN_BEFORE_SECONDS and (not self.feed_connected or now >= start + OVERDUE_SECONDS):
            return BACKUP_POLL_SECONDS
        # A read is due when the window opens, however recently the game was looked at before it.
        opens = start - LISTEN_BEFORE_SECONDS
        return min(SCHEDULE_REFRESH_SECONDS, opens - last) if last < opens else SCHEDULE_REFRESH_SECONDS

    def run_feed(self) -> None:
        """Start the websocket when a waiting game is about to begin, stop it when none is."""
        if self.listening_needed():
            if self.feed_task is None or self.feed_task.done():
                self.feed_task = asyncio.create_task(self.feed(self))
        elif self.feed_task is not None:
            self.feed_task.cancel()
            self.feed_task, self.feed_connected = None, False

    # -- the orders --------------------------------------------------------------------------------------------
    async def tend_due(self) -> None:
        for row in self.rows("active"):
            if self.clock() >= row["next_at"]:
                try:
                    await self.tend(row["id"])
                except Exception as exc:  # one broken row must not leave the others without their orders
                    self.failures.failed(f"row{row['id']}", f"NBA-{row['id']} not handled: {describe(exc)}")

    async def tend(self, row_id: int) -> None:
        """Compare what is held with what is offered for sale, and offer the difference."""
        row = self.current(row_id, "active")
        if row is None:
            return
        if await self.game_over(row):
            await self.close(row, "🏁 Game over")
            return
        held = await self.positions()
        row = self.current(row_id, "active")
        if row is None or not self.config.nba_sell_enabled:
            return
        try:
            resting = await self.call(self.broker.open_sells, row["token"])
        except Exception as exc:
            self.failures.failed("book", f"Open orders not read: {describe(exc)}")
            resting = None
        else:
            self.failures.ok("book", "Reading open orders")
        row = self.current(row_id, "active")
        if row is None or not self.config.nba_sell_enabled:
            return
        orders = json.loads(row["orders"])
        sold_before = self.sold_by_closed(orders)
        listed = {order_id: float(left) for order_id, _, left in resting or ()}
        for order_id, resting_price, left in resting or ():
            known = next((order for order in orders if order["id"] == order_id), None)
            if known is not None:
                known.update(open=True, fails=0, matched=max(0.0, known["shares"] - float(left)))
            elif resting_price == Decimal(row["cents"]) / 100:  # sent but not answered, or yours at the same price
                orders.append(self.new_order(order_id, float(left), row["cents"]))
                if len(orders) == 1:
                    await self.tell(row, f"📤 <b>Sell order on the book</b>: {float(left):.2f} shares at {row['cents']}¢.",
                                    stop=True)
        filled = []
        for order in orders:
            if not order["open"] or order["id"] in listed:
                continue
            try:
                state, matched = await self.call(self.broker.order_state, order["id"])
            except Exception as exc:
                self.failures.failed("order", f"Sell order not checked: {describe(exc)}")
                order["fails"] += 1
                continue
            self.failures.ok("order", "Checking sell orders")
            order["fails"] = 0
            if state == "live":
                order["matched"] = matched
                continue
            order["open"], order["matched"] = False, matched
            if state == "filled":
                order["said"] = True
                filled.append((order["shares"] if matched is None else matched, order["cents"]))
        if not self.update(row_id, only=("active",), orders=json.dumps(orders)):
            return
        for sale in filled:
            await self.tell(row, f"💰 <b>Sold</b> {self.sold_text(row, [sale])}.")
        row = self.current(row_id, "active")  # the price may have been changed during the sends
        if row is None or not self.config.nba_sell_enabled:
            return

        # An order the book does not list and that cannot be read three times over is not counted as offered:
        # if it is there after all, the exchange refuses a second one.
        offered = sum(listed.values())
        offered += sum(order["shares"] - (order["matched"] or 0) for order in orders
                       if order["open"] and order["id"] not in listed and (resting is None or order["fails"] < 3))
        if held is None:  # go by the last size seen, less what has sold since; the exchange refuses more than you have
            shares = max(0.0, row["shares"] - max(0.0, self.sold_by_closed(orders) - row["seen"]))
            position = Position(row["token"], shares, row["entry"], row["title"])
        else:
            position = held.get(row["token"])
        free = (position.shares if position else 0.0) - offered
        wait = TEND_EARLY_SECONDS if self.clock() - row["since"] < EARLY_SECONDS else TEND_SECONDS
        if position is None:
            await self.position_gone(row, orders, offered, wait)
            return
        if held is not None:
            self.update(row_id, missing=0, seen=sold_before, shares=position.shares, entry=position.entry)
        if free >= MIN_SHARES and position.entry * 100 >= row["cents"]:
            await self.note(row, "above", f"⚠️ {free:.2f} shares have no sell order: your average buy price is "
                                          f"{position.entry * 100:.1f}¢, not below {row['cents']}¢. Reply with a higher "
                                          "price, or sell them by hand.")
        elif free >= MIN_SHARES:
            await self.offer(row, orders, free, wait)
            return
        elif offered and not orders:
            await self.note(row, "elsewhere", f"ℹ️ {offered:.2f} of your shares are already offered in another sell "
                                              "order, so no new order was sent. If that order is removed, yours is "
                                              f"placed at {row['cents']}¢.", stop=True)
        elif free >= 0.01 and not offered:
            await self.note(row, "dust", f"ℹ️ {free:.2f} shares are left with no sell order: below Polymarket's "
                                         f"{MIN_SHARES:g}-share minimum.")
        if held is None:
            await self.not_offered(row, "the wallet could not be read")
            return
        self.update(row_id, next_at=self.clock() + wait, attempts=0, failing=0)

    @staticmethod
    def new_order(order_id: str, shares: float, cents: int) -> dict:
        return {"id": order_id, "shares": shares, "cents": cents, "matched": None, "open": True, "said": False,
                "fails": 0}

    @staticmethod
    def sold_by_closed(orders: list[dict]) -> float:
        return sum(order["matched"] or 0 for order in orders if not order["open"])

    async def position_gone(self, row: dict, orders: list[dict], offered: float, wait: float) -> None:
        """The wallet does not list the shares. Closed only once our own fills account for them."""
        if not row["missing"]:
            self.update(row["id"], missing=self.clock(), next_at=self.clock() + wait)
            return
        self.update(row["id"], next_at=self.clock() + wait)
        if self.clock() - row["missing"] < GONE_SECONDS or offered:
            return
        if self.sold_by_closed(orders) >= row["shares"] - 0.01:
            await self.close(row, "ℹ️ The position is no longer in your wallet")
        else:  # the list may be wrong: stay, until the game ends, so that shares listed again are offered
            await self.note(row, "gone", self.gone_text(row), stop=True)

    async def offer(self, row: dict, orders: list[dict], shares: float, wait: float) -> None:
        try:
            order_id, status = await self.call(self.broker.limit_sell, row["token"], shares, Decimal(row["cents"]) / 100)
        except (OutcomeUnknown, asyncio.TimeoutError) as exc:  # if it did arrive, the next look finds it
            if not await self.stopped_while_sending(row):
                await self.not_offered(row, f"no answer from the exchange ({type(exc).__name__})")
            return
        except Exception as exc:
            reason = str(exc) if isinstance(exc, SellRejected) else type(exc).__name__
            # Refused for balance right after an order of ours: most likely sold, and the wallet not yet up to date.
            patience = GONE_SECONDS if orders and "balance" in reason.lower() else ALERT_AFTER_SECONDS
            if not await self.stopped_while_sending(row):
                await self.not_offered(row, reason, patience)
            return
        orders.append(self.new_order(order_id, shares, row["cents"]))
        if not self.update(row["id"], only=("active",), orders=json.dumps(orders), next_at=self.clock() + wait,
                           attempts=0, failing=0, alerted=0):
            current = self.row(row["id"])
            if current is not None:
                self.update(row["id"], orders=json.dumps(orders))
                await self.stopped_while_sending(row)
            return
        matched = str(status).upper() == "MATCHED"
        logger.info("NBA-%d: sell order %s, %.2f shares of %s at %d¢%s", row["id"], order_id, shares, row["label"],
                    row["cents"], ", matched at once" if matched else "")
        if len(orders) == 1:
            head = "📤 <b>Sell order placed</b>"
        elif any(order["open"] for order in orders[:-1]):
            head = "📤 <b>Another sell order placed</b>, for shares not offered yet"
        else:
            head = "📤 <b>Sell order placed again</b> (the earlier one is off the book)"
        await self.tell(row, f"{head}: {shares:.2f} shares at {row['cents']}¢"
                             + (" · it filled right away, at your price or better." if matched else "."), stop=True)

    async def stopped_while_sending(self, row: dict) -> bool:
        """"Stop selling" pressed while an order was on its way: cancel whatever arrived, and say to look."""
        current = self.row(row["id"])
        if current is None or current["state"] != "skipped":
            return False
        cancelled, refused = await self.cancel_sells(current)
        if refused or not cancelled:  # an unanswered send may still arrive later
            await self.tell(row, "⚠️ An order was being sent when you stopped. Check on Polymarket that none is left.")
        return True

    async def not_offered(self, row: dict, reason: str, patience: float = ALERT_AFTER_SECONDS) -> None:
        """Sending failed: try again, and say so while it lasts. Only the hard stop ends the trying."""
        now = self.clock()
        attempts, failing, alerted = row["attempts"] + 1, row["failing"] or now, row["alerted"]
        logger.warning("NBA-%d: sell order not placed (attempt %d): %s", row["id"], attempts, _clean(reason))
        if now - failing >= patience and now - alerted >= ALERT_EVERY_SECONDS:
            alerted = now
            await self.tell(row, f"🛑 <b>Shares may be without a sell order</b>: {_h(_clean(reason))}. Still trying, "
                                 f"until {self.until(row)} at the latest. Check Polymarket, or sell by hand.", stop=True)
        self.update(row["id"], only=("active",), attempts=attempts, failing=failing, alerted=alerted,
                    next_at=now + (RETRY_SECONDS if attempts < 3 else SLOW_RETRY_SECONDS))

    async def game_over(self, row: dict) -> bool:
        asked, ended = self.over.get(row["slug"], (-1e12, False))
        if ended or self.clock() - asked < GAME_OVER_CHECK_SECONDS:
            return ended
        try:
            game = await self.games.game(row["slug"])
        except Exception as exc:
            self.failures.failed("game", f"Game status not read: {describe(exc)}")
            game = None
        if game is not None:  # a moved start moves the hard stop with it
            with self.db:
                self.db.execute("UPDATE nba_sells SET start = ? WHERE slug = ? AND state = 'active'",
                                (game.start, row["slug"]))
        ended = game is not None and game.ended
        self.over[row["slug"]] = (self.clock(), ended)
        return ended

    async def close(self, row: dict, why: str) -> None:
        """The last word on an active row: what sold and what is still held. Each thing is read once."""
        if not self.update(row["id"], only=("active",), state="done"):
            return
        orders = json.loads(row["orders"])
        for order in orders:
            if order["open"]:
                try:
                    _, order["matched"] = await self.call(self.broker.order_state, order["id"])
                except Exception:
                    order["matched"] = None
        self.update(row["id"], orders=json.dumps(orders))
        sales = [(order["matched"], order["cents"]) for order in orders if order["matched"]]
        unsaid = [(order["matched"], order["cents"]) for order in orders if order["matched"] and not order["said"]]
        sold = sum(shares for shares, _ in sales)
        try:  # not self.positions(): after the game the shares may be listed as redeemable
            left = sum(p.shares for p in await self.call(self.broker.positions) if p.token == row["token"])
        except Exception:
            left = None
        if left is not None:  # a later buy counts as new against what is held now, not what was once offered
            self.update(row["id"], shares=left, missing=0)
        logger.info("NBA-%d: closed (%s), %.2f shares sold", row["id"], why, sold)
        if left is None:
            await self.tell(row, f"{why}. Your position could not be read: check it on Polymarket.")
        elif left >= 0.01:
            part = f"sold {self.sold_text(row, sales)}. " if sold >= 0.01 else ""
            await self.tell(row, f"{why}: {part}<b>{left:.2f} shares were not sold</b> (your price: {row['cents']}¢).")
        elif sum(shares for shares, _ in unsaid) >= 0.01:
            await self.tell(row, f"💰 <b>Sold</b> {self.sold_text(row, unsaid)}.")
        elif sold < 0.01:
            await self.tell(row, "ℹ️ The shares are no longer in your wallet. Check Polymarket for how they went.")

    # -- the loop ----------------------------------------------------------------------------------------------
    async def expire(self) -> None:
        """The hard stop: END_SECONDS after the start nothing is left open, whatever else fails."""
        for row in self.rows(*OPEN):
            if not row["start"] or self.clock() < row["start"] + END_SECONDS:
                continue
            why = f"🏁 {END_SECONDS // 3600} hours after the start, no longer following"
            if row["state"] == "active":
                await self.close(row, why)
            elif self.update(row["id"], only=PENDING, state="missed") and row["state"] == "waiting":
                await self.tell(row, f"{why}. No sell order was placed.")

    async def step(self, name: str, part: Callable[[], Awaitable[Any]]) -> None:
        """One part of a cycle; its failure must not stop the parts after it."""
        try:
            await part()
        except Exception as exc:
            self.failures.failed(name, f"NBA sell {name} failed: {describe(exc)}")
        else:
            self.failures.ok(name, f"NBA sell {name}")

    async def cycle(self) -> None:
        if not self.config.nba_sell_enabled:
            if self.rows(*OPEN, *CLOSED):
                self.forget()
            self.run_feed()
            return
        await self.step("expiry", self.expire)  # before anything that reads the network
        if self.clock() - self.wallet_at >= WALLET_SECONDS:
            await self.step("wallet watch", self.watch_wallet)
        await self.step("questions", self.run_questions)
        await self.step("game watch", self.check_games)
        self.run_feed()
        await self.step("orders", self.tend_due)
        self.last_cycle_ok = self.clock()


async def listen_to_sports(seller: NbaSeller) -> None:
    """Polymarket's sports websocket: every live game's news is pushed. Reconnects until cancelled or not needed."""
    while seller.listening_needed():
        try:
            # Its own session: the daemon's has a total timeout, which would cut a long-lived connection.
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
            async with aiohttp.ClientSession(timeout=timeout) as session, session.ws_connect(SPORTS_URL) as ws:
                logger.info("Listening to Polymarket's sports feed")
                seller.failures.ok("feed", "The sports feed")
                seller.feed_connected = True
                while seller.listening_needed():
                    message = await ws.receive(timeout=30)  # the server pings every 5 s
                    if message.type != aiohttp.WSMsgType.TEXT:
                        break
                    if message.data.strip().lower() == "ping":
                        await ws.send_str("pong")
                        continue
                    try:
                        data = json.loads(message.data)
                    except ValueError:
                        continue
                    if isinstance(data, dict):
                        seller.game_update(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            seller.failures.failed("feed", f"Sports feed connection failed: {describe(exc)}")
        finally:
            seller.feed_connected = False
        if seller.listening_needed():
            await asyncio.sleep(3)
    logger.info("Stopped listening to the sports feed")


async def run_nba_sell(seller: NbaSeller) -> None:
    try:
        while True:
            seller.wake.clear()
            try:
                await seller.cycle()
                seller.failures.ok("cycle", "The NBA sell loop")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                seller.failures.failed("cycle", f"NBA sell cycle failed: {describe(exc)}")
            try:
                await asyncio.wait_for(seller.wake.wait(), CYCLE_SECONDS)
            except asyncio.TimeoutError:
                pass
    finally:
        if seller.feed_task is not None:
            seller.feed_task.cancel()
