"""NBA sell orders: the rules, the questions, the game start and the order, with a fake wallet and a fake Polymarket."""
import asyncio
import importlib.util
import json
import random
import sqlite3
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import bot_ui
import nba_sell
from auto_sell import OutcomeUnknown, PolymarketBroker, Position, SellRejected
from config_manager import RuntimeConfig
from nba_sell import Game, NbaSeller, is_playing, lowest_cents, parse_bet, parse_game, parse_price

NOW = 1_800_000_000.0
START = NOW + 4 * 3600
SLUG = "nba-nop-tor-2027-01-15"
needs_sdk = unittest.skipUnless(importlib.util.find_spec("polymarket"), "the SDK needs Python 3.11+")


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def event(**changes):
    return {"slug": SLUG, "title": "Pelicans vs. Raptors", "startTime": iso(START), "gameId": 20024335,
            "live": None, "ended": None, "score": None, "period": "NS"} | changes


def market(kind="spreads", line=-5.5, **game):
    return {"sportsMarketType": kind, "line": line, "clobTokenIds": json.dumps(["home", "away"]),
            "outcomes": json.dumps(["Raptors", "Pelicans"]), "events": [event(**game)]}


class Wallet:
    """A small exchange: what the wallet holds, the orders on the book, and what can go wrong with them."""

    def __init__(self):
        self.held: dict[str, Position] = {}
        self.book: dict[str, dict] = {}  # order id -> token, price, size, matched, status
        self.orders: list[tuple[str, float, Decimal]] = []  # every order accepted, in order
        self.errors: list[Exception] = []  # raised by the next sends
        self.lost: list[Exception] = []  # raised by the next sends, which still arrive
        self.status = "LIVE"
        self.down: set[str] = set()  # names of the calls that fail
        self.hidden = False  # the positions list answers, without the shares
        self.calls = 0

    def check(self, name):
        self.calls += 1
        if name in self.down:
            raise ConnectionError("down")

    def buy(self, token="home", shares=100.0, entry=0.55):
        self.held[token] = Position(token, shares, entry, "Pelicans vs. Raptors")

    def resting(self, token="home"):
        return sum(o["size"] - o["matched"] for o in self.book.values() if o["token"] == token and o["status"] == "live")

    def add(self, order_id, token, shares, price):
        self.book[order_id] = {"token": token, "price": price, "size": shares, "matched": 0.0, "status": "live"}

    def fill(self, order_id, shares=None):
        order = self.book[order_id]
        shares = order["size"] - order["matched"] if shares is None else shares
        order["matched"] += shares
        if order["matched"] >= order["size"] - 1e-9:
            order["status"] = "filled"
        position = self.held[order["token"]]
        left = position.shares - shares
        if left < 0.01:
            del self.held[order["token"]]
        else:
            self.buy(order["token"], left, position.entry)

    def wipe(self):
        """The start of the game: the book is emptied."""
        for order in self.book.values():
            if order["status"] == "live":
                order["status"] = "gone"

    def positions(self):
        self.check("positions")
        return [] if self.hidden else list(self.held.values())

    def limit_sell(self, token, shares, price):
        self.check("limit_sell")
        if self.errors:
            raise self.errors.pop(0)
        free = (self.held[token].shares if token in self.held else 0.0) - self.resting(token)
        if shares > free + 0.01:
            raise SellRejected("not enough balance")
        order_id = f"order-{len(self.orders) + 1}"
        self.orders.append((token, shares, price))
        self.add(order_id, token, shares, price)
        if self.lost:
            raise self.lost.pop(0)
        return order_id, self.status

    def open_sells(self, token):
        self.check("open_sells")
        return [(order_id, o["price"], Decimal(str(o["size"] - o["matched"])))
                for order_id, o in self.book.items() if o["token"] == token and o["status"] == "live"]

    def order_state(self, order_id):
        self.check("order_state")
        order = self.book[order_id]
        return order["status"], order["matched"]

    def cancel_sells(self, order_ids):
        self.check("cancel_sells")
        live = [self.book[i] for i in order_ids if self.book.get(i, {}).get("status") == "live"]
        for order in live:
            order["status"] = "gone"
        return len(live), len(order_ids) - len(live)


class Games:
    def __init__(self):
        self.markets = {"home": market(), "away": market()}
        self.event = event()
        self.asked = 0
        self.broken = False

    async def bet(self, token):
        if self.broken:
            raise ConnectionError("down")
        found = self.markets.get(token)
        return None if found is None else parse_bet(found, token)

    async def game(self, slug):
        self.asked += 1
        if self.broken:
            raise ConnectionError("down")
        return parse_game(self.event)


class NbaCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = RuntimeConfig(str(Path(folder.name) / "config.json"))
        self.config.set_nba_sell(True)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.now = NOW
        self.sent: list[tuple[str, dict | None]] = []
        self.delivers = True
        self.wallet, self.games = Wallet(), Games()
        self.listening = 0
        self.seller = self.new_seller()
        await self.run_cycle()  # switched on with an empty wallet

    def new_seller(self):
        async def send(text, reply_markup=None):
            if self.delivers:
                self.sent.append((text, reply_markup))
            return self.delivers

        async def feed(seller):
            self.listening += 1
            await asyncio.Event().wait()

        seller = NbaSeller(self.config, self.db, self.wallet, self.games, send, wallet="0x" + "1" * 40,
                           clock=lambda: self.now, feed=feed)
        self.addCleanup(lambda: seller.feed_task and seller.feed_task.cancel())
        return seller

    async def run_cycle(self, after=0.0):
        self.now += after
        await self.seller.cycle()

    def state(self, row_id=1):
        row = self.seller.row(row_id)
        return None if row is None else row["state"]

    def texts(self):
        return "\n".join(text for text, _ in self.sent)

    async def bought(self, **position):
        """A new buy that has settled: the question is out."""
        self.wallet.buy(**position)
        await self.run_cycle(nba_sell.WALLET_SECONDS)
        await self.run_cycle(nba_sell.SETTLE_SECONDS)

    async def priced(self, cents=70, **position):
        await self.bought(**position)
        self.seller.set_price(self.seller.asked()[-1]["id"], str(cents))

    def live(self, score="2-0", **changes):
        return {"gameId": 20024335, "leagueAbbreviation": "nba", "slug": "nop-tor-2027-01-15", "live": True,
                "ended": False, "score": score, "period": "Q1"} | changes

    def button(self, index=-1):
        return self.sent[index][1]["inline_keyboard"][0][0]["callback_data"]

    async def selling(self, **position):
        """Priced, the game is live and the order is on the book."""
        await self.priced(**position)
        await self.tip_off()
        self.sent.clear()

    async def tip_off(self, **changes):
        self.now = START + 60
        self.seller.game_update(self.live(**changes))
        await self.run_cycle()


class RuleTests(unittest.TestCase):
    def test_a_game_is_playing_only_when_live_and_a_point_was_scored(self):
        self.assertTrue(is_playing(True, "0-2", False))
        for live, score, ended in ((True, "0-0", False), (True, None, False), (True, "", False),
                                   (False, "10-8", False), (None, "10-8", False), (True, "99-101", True)):
            with self.subTest(live=live, score=score, ended=ended):
                self.assertFalse(is_playing(live, score, ended))

    def test_only_full_game_winners_and_spreads_are_bets(self):
        self.assertEqual(parse_bet(market("moneyline", None), "away").label, "Pelicans to win")
        self.assertEqual(parse_bet(market(), "home").label, "Raptors -5.5")
        self.assertEqual(parse_bet(market(), "away").label, "Pelicans +5.5", "the other side of the line")
        for kind in ("totals", "points", "first_half_spreads", "first_half_moneyline", None):
            with self.subTest(kind=kind):
                self.assertIsNone(parse_bet(market(kind), "home"))

    def test_other_sports_and_broken_markets_are_not_bets(self):
        self.assertIsNone(parse_bet(market(slug="epl-ars-che-2027-01-15"), "home"))
        self.assertIsNone(parse_bet(market(), "somebody-else"))
        self.assertIsNone(parse_bet(market() | {"events": []}, "home"))
        self.assertIsNone(parse_bet(market(startTime=None), "home"))

    def test_a_price_is_whole_cents(self):
        self.assertEqual([parse_price(t) for t in ("70", " 70¢ ", "70c", "70 cents")], [70] * 4)
        for text in ("0.7", "70.5", "-70", "seventy", "", "1000", "/menu"):
            with self.subTest(text=text):
                self.assertIsNone(parse_price(text))

    def test_the_lowest_price_is_strictly_above_the_buy_price(self):
        self.assertEqual(lowest_cents(0.55), 56)
        self.assertEqual(lowest_cents(0.5525), 56)
        self.assertEqual(lowest_cents(0.29), 30, "0.29 * 100 is 28.999… in floating point")
        self.assertEqual(lowest_cents(0.99), 100, "nothing is left under 100")


class DetectionTests(NbaCase):
    async def test_a_new_buy_is_asked_about_once_the_fills_stop(self):
        self.wallet.buy(shares=40)
        await self.run_cycle(nba_sell.WALLET_SECONDS)
        self.wallet.buy(shares=100)  # a second fill
        await self.run_cycle(nba_sell.WALLET_SECONDS)
        await self.run_cycle(nba_sell.SETTLE_SECONDS - 1)
        self.assertEqual(self.sent, [])
        await self.run_cycle(1)
        self.assertEqual(len(self.sent), 1)
        text, markup = self.sent[0]
        for part in ("Raptors -5.5", "Shares: 100.00", "average 55.0¢", "cost $55.00", "from 56 to 99", "Ref NBA-1"):
            self.assertIn(part, text)
        self.assertEqual(markup["inline_keyboard"][0][0]["callback_data"], "nba_skip:1")

    async def test_positions_held_when_switched_on_are_asked_about(self):
        self.seller.forget()
        self.wallet.buy()
        await self.run_cycle()
        await self.run_cycle(nba_sell.SETTLE_SECONDS)
        self.assertEqual(len(self.seller.asked()), 1)

    async def test_a_bet_made_during_the_game_is_asked_about_and_placed_at_once(self):
        self.games.event = event(live=True, period="Q2", score="40-38")
        self.games.markets = {"home": market(live=True, period="Q2", score="40-38")}
        self.now = START + 1800
        await self.priced()
        await self.run_cycle()
        self.assertEqual(self.wallet.orders, [("home", 100.0, Decimal("0.7"))])

    async def test_other_markets_and_finished_games_are_left_alone(self):
        self.games.markets = {"home": market(ended=True), "away": market("totals")}
        self.wallet.buy("home")
        self.wallet.buy("away")
        self.wallet.buy("soccer")
        await self.run_cycle(nba_sell.WALLET_SECONDS)
        await self.run_cycle(nba_sell.SETTLE_SECONDS)
        self.assertEqual(self.sent, [])

    async def test_a_market_that_cannot_be_read_for_long_is_reported_once(self):
        self.games.broken = True
        self.wallet.buy()
        for _ in range(12):
            await self.run_cycle(nba_sell.WALLET_SECONDS)
        self.assertEqual(self.texts().count("cannot read the market"), 1)

    async def test_one_empty_read_of_the_wallet_drops_nothing(self):
        await self.priced()
        held = dict(self.wallet.held)
        self.wallet.held.clear()
        await self.run_cycle(nba_sell.WALLET_SECONDS)
        self.wallet.held.update(held)
        await self.run_cycle(nba_sell.GONE_SECONDS)
        self.assertEqual(self.state(), "waiting")

    async def test_a_market_that_could_not_be_read_is_looked_at_again(self):
        self.games.broken = True
        self.wallet.buy()
        await self.run_cycle(nba_sell.WALLET_SECONDS)
        self.games.broken = False
        await self.run_cycle(nba_sell.WALLET_SECONDS)
        await self.run_cycle(nba_sell.SETTLE_SECONDS)
        self.assertEqual(self.state(), "asking")

    async def test_a_bet_under_the_minimum_order_is_explained_not_asked(self):
        await self.bought(shares=4.9)
        self.assertEqual(self.state(), "skipped")
        self.assertIn("below Polymarket's 5-share minimum", self.texts())

    async def test_buying_more_after_saying_no_asks_again(self):
        await self.bought()
        self.seller.cancel(1)
        await self.run_cycle(nba_sell.WALLET_SECONDS + nba_sell.SETTLE_SECONDS)
        self.assertEqual(len(self.sent), 1)
        await self.bought(shares=150)
        self.assertEqual((self.state(), len(self.sent)), ("asking", 2))

    async def test_selling_and_buying_again_is_a_new_bet(self):
        await self.bought()
        self.seller.cancel(1)
        self.wallet.held.clear()
        await self.run_cycle(nba_sell.WALLET_SECONDS)
        await self.run_cycle(nba_sell.GONE_SECONDS)
        await self.bought(shares=30)
        self.assertEqual((self.state(), len(self.sent)), ("asking", 2))

    async def test_an_unreadable_wallet_is_reported_once(self):
        self.wallet.down = {"positions"}
        for _ in range(8):
            await self.run_cycle(nba_sell.WALLET_SECONDS)
        self.assertEqual(self.texts().count("cannot read your wallet"), 1)


class QuestionTests(NbaCase):
    async def test_no_answer_gets_one_reminder_and_then_no_order(self):
        await self.bought()
        await self.run_cycle(nba_sell.ANSWER_SECONDS - 1)
        self.assertEqual(len(self.sent), 1)
        await self.run_cycle(1)
        self.assertIn("Reminder", self.sent[-1][0])
        await self.run_cycle(nba_sell.ANSWER_SECONDS)
        self.assertEqual(self.state(), "expired")
        self.assertIn("no sell order will be placed", self.sent[-1][0])
        self.assertIn("no longer waiting", self.seller.set_price(1, "70"))
        await self.tip_off()
        self.assertEqual(self.wallet.orders, [])

    async def test_the_price_must_be_above_the_buy_price_and_under_100(self):
        await self.bought()
        for text in ("55", "40", "100", "0.7", "abc"):
            with self.subTest(text=text):
                self.assertIn("from 56 to 99", self.seller.set_price(1, text))
                self.assertEqual(self.state(), "asking")
        self.assertIn("✅", self.seller.set_price(1, "56"))
        self.assertIn("✅", self.seller.set_price(1, "99"), "and it can be changed while waiting")
        self.assertEqual(self.seller.row(1)["cents"], 99)

    async def test_a_question_telegram_refused_is_asked_again_with_its_full_time(self):
        self.delivers = False
        await self.bought()
        await self.run_cycle(nba_sell.ANSWER_SECONDS * 3)
        self.assertEqual(self.state(), "settling")
        self.delivers = True
        await self.run_cycle(nba_sell.RETRY_SECONDS)
        self.assertEqual((self.state(), len(self.sent)), ("asking", 1))

    async def test_two_bets_are_asked_and_answered_apart(self):
        self.wallet.buy("home")
        await self.bought(token="away", entry=0.45)
        self.assertEqual(len(self.sent), 2)
        away = next(row for row in self.seller.asked() if row["token"] == "away")
        self.seller.set_price(away["id"], "60")
        self.assertEqual([row["token"] for row in self.seller.asked()], ["home"])
        await self.run_cycle(nba_sell.ANSWER_SECONDS)
        await self.run_cycle(nba_sell.ANSWER_SECONDS)
        await self.tip_off()
        self.assertEqual([(token, price) for token, _, price in self.wallet.orders], [("away", Decimal("0.6"))])

    async def test_shares_missing_while_waiting_keep_their_price(self):
        await self.priced()
        held = dict(self.wallet.held)
        self.wallet.held.clear()
        await self.run_cycle(nba_sell.WALLET_SECONDS)
        await self.run_cycle(nba_sell.GONE_SECONDS)
        await self.run_cycle(nba_sell.GONE_SECONDS)
        self.assertEqual((self.state(), self.texts().count("not in your wallet")), ("waiting", 1))
        self.wallet.held.update(held)
        await self.tip_off()
        self.assertEqual(self.wallet.resting(), 100.0)


class GameStartTests(NbaCase):
    async def test_the_websocket_is_open_only_near_a_game_with_an_order_waiting(self):
        await self.bought()
        self.now = START - 60
        self.assertFalse(self.seller.listening_needed(), "no price, nothing to listen for")
        self.now = NOW + 120
        self.seller.set_price(1, "70")
        self.assertFalse(self.seller.listening_needed(), "hours before the game")
        self.now = START - nba_sell.LISTEN_BEFORE_SECONDS
        await self.run_cycle()
        await asyncio.sleep(0)
        self.assertEqual(self.listening, 1)
        await self.tip_off()
        self.assertIsNone(self.seller.feed_task, "closed once nothing waits")

    async def test_the_order_waits_for_live_and_the_first_point(self):
        await self.priced()
        self.now = START + 30
        for update in (self.live(score="0-0"), self.live(live=False), self.live(gameId=1, slug="lal-gsw-2027-01-15"),
                       self.live(leagueAbbreviation="cs2", slug="other")):
            self.seller.game_update(update)
        await self.run_cycle()
        self.assertEqual(self.wallet.orders, [])
        self.seller.game_update(self.live(score="0-2"))
        await self.run_cycle()
        self.assertEqual(self.wallet.orders, [("home", 100.0, Decimal("0.7"))])
        self.assertIn("Sell order placed", self.texts())

    async def test_a_message_without_a_game_id_matches_by_slug(self):
        await self.priced()
        await self.tip_off(gameId=None)
        self.assertEqual(len(self.wallet.orders), 1)

    async def test_the_market_api_covers_for_a_silent_websocket(self):
        await self.priced()
        self.games.event = event(live=True, score="12-9", period="Q1")
        self.seller.feed_connected = True
        self.now = START + nba_sell.OVERDUE_SECONDS
        await self.run_cycle()
        self.assertEqual(len(self.wallet.orders), 1)

    async def test_the_api_is_read_rarely_before_the_game_and_often_when_the_websocket_is_down(self):
        await self.priced()
        self.games.asked = 0
        for _ in range(12):
            await self.run_cycle(60)
        self.assertEqual(self.games.asked, 1, "one read in 12 minutes, hours before the game")
        self.now = START - 60
        await self.run_cycle()
        self.games.asked = 0
        self.seller.feed_connected = True
        await self.run_cycle(nba_sell.BACKUP_POLL_SECONDS)
        self.assertEqual(self.games.asked, 0, "the websocket is up")
        self.seller.feed_connected = False
        await self.run_cycle(nba_sell.BACKUP_POLL_SECONDS)
        self.assertEqual(self.games.asked, 1)

    async def test_a_price_given_after_tip_off_is_placed_at_once(self):
        await self.bought()
        self.games.event = event(live=True, score="20-18", period="Q1")
        self.now += 60
        self.seller.set_price(1, "70")
        await self.run_cycle()
        self.assertEqual(len(self.wallet.orders), 1)

    async def test_a_moved_start_time_is_followed(self):
        await self.priced()
        self.games.event = event(startTime=iso(START + 86400))
        await self.run_cycle(nba_sell.SCHEDULE_REFRESH_SECONDS)
        self.now = START + nba_sell.FALLBACK_SECONDS
        await self.run_cycle()
        self.assertEqual(self.state(), "waiting")
        self.assertFalse(self.seller.listening_needed())

    async def test_with_no_live_news_the_order_is_placed_20_minutes_after_the_start(self):
        for broken in (False, True):
            with self.subTest(api_down=broken):
                self.seller.forget()
                self.wallet.__init__()
                self.now, self.games.broken = NOW, False
                await self.priced()
                self.games.broken = broken
                self.now = START + nba_sell.FALLBACK_SECONDS - 1
                await self.run_cycle()
                self.assertEqual(self.wallet.orders, [])
                await self.run_cycle(nba_sell.BACKUP_POLL_SECONDS)
                self.assertEqual(len(self.wallet.orders), 1)
                self.assertIn("has not shown the game as live", self.texts())

    async def test_a_game_that_is_already_over_gets_no_order(self):
        await self.priced()
        self.games.event = event(ended=True)
        self.now = START + 60
        await self.run_cycle()
        self.assertEqual((self.state(), self.wallet.orders), ("missed", []))
        self.assertIn("already over", self.texts())


class OrderTests(NbaCase):
    async def test_all_shares_held_at_the_start_are_offered(self):
        await self.priced()
        self.wallet.buy(shares=180.5, entry=0.57)
        await self.tip_off()
        self.assertEqual(self.wallet.orders, [("home", 180.5, Decimal("0.7"))])
        self.assertEqual(self.button(), "nba_stop:1")

    async def test_a_price_below_the_new_average_is_said_and_can_be_raised(self):
        await self.priced()
        self.wallet.buy(shares=300, entry=0.72)
        await self.run_cycle(nba_sell.WALLET_SECONDS)
        self.assertIn("Reply with a higher price", self.texts())
        await self.tip_off()
        self.assertEqual((self.wallet.orders, self.state()), ([], "active"))
        self.assertIn("✅", self.seller.set_price(1, "80"))
        await self.run_cycle()
        self.assertEqual(self.wallet.orders, [("home", 300.0, Decimal("0.8"))])

    async def test_a_fill_at_once_is_said(self):
        self.wallet.status = "matched"
        await self.priced()
        await self.tip_off()
        self.assertIn("filled right away", self.texts())

    async def test_a_refused_order_is_tried_again_until_it_is_accepted(self):
        self.wallet.errors = [SellRejected("HTTP 425 market not ready")] * 20
        await self.priced()
        await self.tip_off()
        for _ in range(25):
            await self.run_cycle(nba_sell.SLOW_RETRY_SECONDS)
        self.assertEqual(self.wallet.orders, [("home", 100.0, Decimal("0.7"))])
        self.assertEqual(self.texts().count("may be without a sell order"), 2, "again after 10 minutes, not each try")

    async def test_an_unreadable_wallet_does_not_delay_the_order(self):
        await self.priced()
        self.wallet.down = {"positions"}
        await self.tip_off()
        self.assertEqual(self.wallet.resting(), 100.0, "by the size last seen")
        self.wallet.wipe()
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual((len(self.wallet.orders), self.wallet.resting()), (2, 100.0))

    async def test_with_an_unreadable_wallet_a_partial_fill_is_taken_off(self):
        await self.selling()
        self.wallet.fill("order-1", 30)
        self.wallet.wipe()
        self.wallet.down = {"positions"}
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual([shares for _, shares, _ in self.wallet.orders], [100.0, 70.0])

    async def test_an_order_that_cannot_be_read_and_is_off_the_book_is_replaced_and_no_silence(self):
        await self.selling()
        self.wallet.wipe()
        self.wallet.down = {"order_state"}
        for _ in range(4):
            await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual((len(self.wallet.orders), self.wallet.resting()), (2, 100.0))

    async def test_shares_dropped_from_the_wallet_list_are_offered_when_back(self):
        await self.selling()
        self.wallet.wipe()
        held = dict(self.wallet.held)
        self.wallet.held.clear()
        for _ in range(12):
            await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(self.state(), "active")
        self.wallet.held.update(held)
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(self.wallet.resting(), 100.0)

    async def test_a_higher_price_can_be_given_when_more_was_bought_above_the_first(self):
        await self.selling()
        self.wallet.buy(shares=500, entry=0.72)
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertIn("Reply with a higher price", self.texts())
        self.assertIn("✅", self.seller.set_price(1, "80"))
        await self.run_cycle()
        self.assertEqual(self.wallet.orders[-1], ("home", 400.0, Decimal("0.8")))
        self.sent.clear()
        self.wallet.fill("order-1")
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertIn("100.00 shares at 70¢", self.texts(), "the first order keeps its own price")

    async def test_stop_during_a_send_that_is_not_answered(self):
        await self.selling()
        self.wallet.wipe()
        self.wallet.lost = [OutcomeUnknown("Timeout")]
        send = self.wallet.limit_sell

        def stopped_meanwhile(*order):
            self.seller.db.execute("UPDATE nba_sells SET state = 'skipped'")
            return send(*order)

        self.wallet.limit_sell = stopped_meanwhile
        self.seller.call = AsyncMock(side_effect=lambda func, *args: func(*args))
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(self.wallet.resting(), 0)

    async def test_stop_leaves_your_other_orders_alone(self):
        await self.priced()
        self.wallet.add("by-hand", "home", 20.0, Decimal("0.90"))
        await self.tip_off()
        await self.seller.stop(1)
        self.assertEqual(self.wallet.resting(), 20.0)

    async def test_a_start_moved_during_the_game_moves_the_hard_stop(self):
        await self.selling()
        self.games.event = event(startTime=iso(START + 3600))
        await self.run_cycle(nba_sell.GAME_OVER_CHECK_SECONDS)
        self.now = START + nba_sell.END_SECONDS
        await self.run_cycle()
        self.assertEqual(self.state(), "active")

    async def test_an_unanswered_send_that_arrived_is_followed_not_repeated(self):
        self.wallet.lost = [OutcomeUnknown("Timeout")]
        await self.priced()
        await self.tip_off()
        await self.run_cycle(nba_sell.RETRY_SECONDS)
        self.assertEqual((len(self.wallet.orders), len(self.seller.open_orders(self.seller.row(1)))), (1, 1))
        self.assertIn("Sell order on the book", self.texts())

    async def test_a_wiped_order_is_put_back_every_time(self):
        await self.selling()
        for count in (2, 3, 4):
            self.wallet.wipe()
            await self.run_cycle(nba_sell.TEND_SECONDS)
            self.assertEqual((len(self.wallet.orders), self.wallet.resting()), (count, 100.0))
        self.assertIn("placed again", self.texts())

    async def test_an_order_removed_late_in_the_game_is_put_back(self):
        await self.selling()
        await self.run_cycle(2 * 3600)
        self.wallet.wipe()
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(self.wallet.resting(), 100.0)

    async def test_what_a_partial_fill_left_is_offered_after_a_wipe(self):
        await self.selling()
        self.wallet.fill("order-1", 10)
        self.wallet.wipe()
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual([shares for _, shares, _ in self.wallet.orders], [100.0, 90.0])

    async def test_shares_bought_after_the_order_are_offered_too(self):
        await self.selling()
        self.wallet.buy(shares=160)
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(self.wallet.resting(), 160.0)
        self.assertIn("Another sell order", self.texts())

    async def test_a_smaller_order_of_your_own_is_not_taken_for_the_whole(self):
        await self.priced()
        self.wallet.buy()
        self.wallet.add("by-hand", "home", 20.0, Decimal("0.90"))
        await self.tip_off()
        self.assertEqual([shares for _, shares, _ in self.wallet.orders], [80.0], "only what is not offered yet")

    async def test_shares_offered_elsewhere_are_taken_over_when_that_order_goes(self):
        await self.priced()
        self.wallet.add("by-hand", "home", 100.0, Decimal("0.90"))
        await self.tip_off()
        self.assertEqual((self.wallet.orders, self.state()), ([], "active"))
        self.assertIn("already offered", self.texts())
        self.wallet.wipe()
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(self.wallet.resting(), 100.0)

    async def test_no_second_order_while_the_first_cannot_be_checked(self):
        await self.selling()
        self.wallet.down = {"open_sells", "order_state"}
        for _ in range(10):
            await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(len(self.wallet.orders), 1)

    async def test_a_wiped_order_is_put_back_while_the_order_list_cannot_be_read(self):
        await self.selling()
        self.wallet.wipe()
        self.wallet.down = {"open_sells"}
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(self.wallet.resting(), 100.0)

    async def test_leftover_under_the_minimum_is_said_once(self):
        await self.selling()
        self.wallet.fill("order-1", 97)
        self.wallet.wipe()
        await self.run_cycle(nba_sell.TEND_SECONDS)
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(self.texts().count("below Polymarket's 5-share minimum"), 1)

    async def test_stop_selling_cancels_and_places_nothing_more(self):
        await self.selling()
        self.assertIn("1 sell order(s)", await self.seller.stop(1))
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual((self.state(), self.wallet.resting(), len(self.wallet.orders)), ("skipped", 0, 1))

    async def test_stop_pressed_while_an_order_is_being_sent_cancels_it(self):
        await self.selling()
        self.wallet.wipe()
        send = self.wallet.limit_sell

        def stopped_meanwhile(*order):
            result = send(*order)
            self.seller.db.execute("UPDATE nba_sells SET state = 'skipped'")
            return result

        self.wallet.limit_sell = stopped_meanwhile
        self.seller.call = AsyncMock(side_effect=lambda func, *args: func(*args))  # same thread as the database
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(self.wallet.resting(), 0)

    async def test_an_answer_given_while_another_question_is_being_sent_is_kept(self):
        self.wallet.buy("home")
        await self.bought(token="away")
        first, second = [row["id"] for row in self.seller.asked()]
        send = self.seller.send_text

        async def answer_meanwhile(text, reply_markup=None):
            self.seller.set_price(second, "70")
            return await send(text, reply_markup=reply_markup)

        self.seller.send_text = answer_meanwhile
        await self.run_cycle(nba_sell.ANSWER_SECONDS)  # both deadlines fall now
        self.assertEqual((self.state(first), self.state(second)), ("reminded", "waiting"))

    async def test_one_broken_bet_does_not_stop_the_others(self):
        self.wallet.buy("home")
        await self.bought(token="away", entry=0.45)
        for row in self.seller.asked():
            self.seller.set_price(row["id"], "70")
        self.db.execute("UPDATE nba_sells SET orders = 'broken' WHERE token = 'home'")
        await self.tip_off()
        self.assertEqual([token for token, _, _ in self.wallet.orders], ["away"])

    async def test_a_restart_keeps_the_questions_and_the_orders(self):
        await self.priced()
        self.seller = self.new_seller()
        await self.tip_off()
        self.assertEqual(len(self.wallet.orders), 1)
        self.seller = self.new_seller()
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(len(self.wallet.orders), 1, "not sent twice")

    async def test_switching_off_forgets_everything_and_sends_nothing(self):
        await self.priced()
        self.config.set_nba_sell(False)
        await self.tip_off()
        self.assertEqual((self.wallet.orders, self.state()), ([], None))
        self.assertFalse(self.seller.listening_needed())


class EndTests(NbaCase):
    async def test_a_fill_is_reported_once_and_the_row_is_closed(self):
        await self.selling()
        self.wallet.fill("order-1", 40)
        await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual(self.sent, [], "a partial fill waits for the end")
        self.wallet.fill("order-1")
        for _ in range(12):
            await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertEqual((self.state(), len(self.sent)), ("done", 1))
        for part in ("💰 <b>Sold</b> 100.00 shares at 70¢ or better", "at least $70.00", "+$15.00 on your 55.0¢ buy"):
            self.assertIn(part, self.texts())

    async def test_a_smaller_buy_right_after_everything_sold_is_a_new_bet(self):
        await self.selling()
        self.wallet.fill("order-1")
        for _ in range(8):
            await self.run_cycle(nba_sell.TEND_SECONDS)
        self.sent.clear()
        await self.bought(shares=25)
        self.assertIn("set your sell price", self.texts())

    async def test_a_wallet_that_lags_behind_a_fill_raises_no_alarm(self):
        await self.selling()
        stale = dict(self.wallet.held)
        self.wallet.fill("order-1")
        self.wallet.held.update(stale)
        for _ in range(4):
            await self.run_cycle(nba_sell.TEND_SECONDS)
        self.assertNotIn("without a sell order", self.texts())

    async def test_the_end_of_the_game_says_what_was_not_sold(self):
        for matched, expected in ((0, "<b>100.00 shares were not sold</b>"), (30, "sold 30.00 shares")):
            with self.subTest(matched=matched):
                self.seller.forget()
                self.wallet.__init__()
                self.now, self.games.event = NOW, event()
                await self.selling()
                if matched:
                    self.wallet.fill("order-1", matched)
                self.games.event = event(ended=True)
                await self.run_cycle(nba_sell.GAME_OVER_CHECK_SECONDS)
                self.assertIn("Game over", self.texts())
                self.assertIn(expected, self.texts())
                self.assertEqual(self.seller.rows("active"), [])

    async def test_five_hours_after_the_start_nothing_is_polled_whatever_is_broken(self):
        for stage in ("asking", "waiting", "active"):
            with self.subTest(stage=stage):
                self.seller.forget()
                self.wallet.__init__()
                self.now, self.games.event, self.games.broken = NOW, event(), False
                await (self.bought() if stage == "asking" else
                       self.priced() if stage == "waiting" else self.selling())
                self.wallet.down = {"positions", "open_sells", "order_state", "limit_sell"}
                self.games.broken = True
                self.now = START + nba_sell.END_SECONDS
                await self.run_cycle()
                self.assertEqual(self.seller.rows(*nba_sell.OPEN), [])
                self.assertFalse(self.seller.listening_needed())
                asked, self.wallet.calls = self.games.asked, 0
                for _ in range(20):
                    await self.run_cycle(nba_sell.WALLET_SECONDS)
                self.assertEqual(self.games.asked, asked, "no game is asked about any more")
                self.assertEqual(self.wallet.calls, 20, "only the watch for new buys goes on")

    async def test_whatever_goes_wrong_every_share_ends_up_offered(self):
        """Random trouble during a game; once it stops, everything still held must be on the book."""
        for seed in range(40):
            with self.subTest(seed=seed):
                chance = random.Random(seed)
                self.seller.forget()
                self.wallet.__init__()
                self.now, self.games.event = NOW, event()
                await self.selling()
                for _ in range(30):
                    live = [i for i, o in self.wallet.book.items() if o["status"] == "live"]
                    trouble = chance.choice(("wipe", "fill", "buy", "refuse", "lose", "down", "hide", "nothing"))
                    if trouble == "wipe":
                        self.wallet.wipe()
                    elif trouble == "fill" and live:
                        order = self.wallet.book[chance.choice(live)]
                        order_id = next(i for i, o in self.wallet.book.items() if o is order)
                        self.wallet.fill(order_id, min(order["size"] - order["matched"], chance.choice((3, 20, 200))))
                    elif trouble == "buy":
                        position = self.wallet.held.get("home")
                        self.wallet.buy(shares=(position.shares if position else 0) + chance.choice((2, 25)))
                    elif trouble == "refuse":
                        self.wallet.errors.append(SellRejected("market not ready"))
                    elif trouble == "lose":
                        self.wallet.lost.append(OutcomeUnknown("Timeout"))
                    elif trouble == "down":
                        self.wallet.down = {chance.choice(("positions", "open_sells", "order_state", "limit_sell"))}
                    elif trouble == "hide":
                        self.wallet.hidden = True
                    await self.run_cycle(chance.choice((30, 60)))
                    self.wallet.down, self.wallet.hidden = set(), False
                    self.answer_and_play()
                self.wallet.errors, self.wallet.lost = [], []
                for _ in range(10):
                    await self.run_cycle(nba_sell.SLOW_RETRY_SECONDS)
                    self.answer_and_play()
                held = self.wallet.held["home"].shares if "home" in self.wallet.held else 0.0
                self.assertLess(held - self.wallet.resting(), nba_sell.MIN_SHARES)

    def answer_and_play(self):
        """A buy after everything was sold is a new bet: answer its question, and the game is still on."""
        for row in self.seller.asked():
            self.seller.set_price(row["id"], "70")
        self.seller.game_update(self.live())

    async def test_the_menu_shows_the_order_and_can_stop_it(self):
        await self.selling()
        previous = bot_ui.config, bot_ui.nba_seller
        self.addCleanup(lambda: (setattr(bot_ui, "config", previous[0]), setattr(bot_ui, "nba_seller", previous[1])))
        bot_ui.config, bot_ui.nba_seller = self.config, self.seller
        text, keyboard = bot_ui.nba_menu()
        self.assertIn("NBA-1 Raptors -5.5: offered at 70¢", text)
        self.assertIn("nba_cancel:1", [b.callback_data for row in keyboard.inline_keyboard for b in row])


class BrokerTests(unittest.TestCase):
    def client(self, **methods):
        return SimpleNamespace(**methods)

    def test_the_limit_sell_is_rounded_down_to_cents_of_a_share(self):
        seen = {}
        client = self.client(create_limit_order=lambda **order: seen.update(order) or "signed",
                             post_order=lambda signed: SimpleNamespace(ok=True, order_id="o1", status="live"))
        self.assertEqual(PolymarketBroker(client).limit_sell("t", 142.857143, Decimal("0.7")), ("o1", "live"))
        self.assertEqual(seen, {"asset_id": "t", "price": "0.7", "size": "142.85", "side": "SELL"})

    @needs_sdk
    def test_a_refusal_and_a_lost_answer_are_told_apart(self):
        def lost(signed):
            raise ConnectionError("dropped")

        refused = lambda signed: SimpleNamespace(ok=False, code="not_enough_balance", message="")
        for post, expected in ((refused, SellRejected), (lost, OutcomeUnknown)):
            with self.subTest(expected=expected), self.assertRaises(expected):
                PolymarketBroker(self.client(create_limit_order=lambda **o: 1, post_order=post)).limit_sell("t", 10, Decimal("0.7"))

    @needs_sdk
    def test_order_states(self):
        for status, expected in (("LIVE", "live"), ("ORDER_STATUS_LIVE", "live"), ("MATCHED", "filled"),
                                 ("CANCELED", "gone"), ("ORDER_STATUS_CANCELED_MARKET_RESOLVED", "gone"),
                                 ("UNMATCHED", "gone")):
            with self.subTest(status=status):
                client = self.client(get_order=lambda order_id: SimpleNamespace(status=status, size_matched="12.5"))
                self.assertEqual(PolymarketBroker(client).order_state("o"), (expected, 12.5))

    def test_a_deposit_wallet_also_lists_orders_placed_on_the_website(self):
        order = SimpleNamespace(id="w", asset_id="t", side="SELL", price="0.9", original_size="20", size_matched="0")
        client = self.client(wallet_type="DEPOSIT_WALLET",
                             list_wallet_open_orders=lambda asset_id: SimpleNamespace(iter_items=lambda: iter([order])))
        self.assertEqual(PolymarketBroker(client).open_sells("t"), [("w", Decimal("0.9"), Decimal("20"))])

    def test_only_the_named_orders_are_cancelled(self):
        client = self.client(cancel_orders=lambda order_ids: SimpleNamespace(canceled=order_ids[:1], not_canceled={"b": "x"}))
        self.assertEqual(PolymarketBroker(client).cancel_sells(["a", "b"]), (1, 1))

    def test_only_resting_sells_of_the_token_are_listed(self):
        sizes = {"original_size": "100", "size_matched": "30"}
        orders = [SimpleNamespace(id="a", asset_id="t", side="SELL", price="0.7", **sizes),
                  SimpleNamespace(id="b", asset_id="t", side="BUY", price="0.4", **sizes),
                  SimpleNamespace(id="c", asset_id="x", side="SELL", price="0.7", **sizes)]
        client = self.client(list_open_orders=lambda: SimpleNamespace(iter_items=lambda: iter(orders)))
        self.assertEqual(PolymarketBroker(client).open_sells("t"), [("a", Decimal("0.7"), Decimal("70"))])


class TelegramTests(NbaCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        previous = bot_ui.config, bot_ui.nba_seller
        self.addCleanup(lambda: (setattr(bot_ui, "config", previous[0]), setattr(bot_ui, "nba_seller", previous[1])))
        bot_ui.config, bot_ui.nba_seller = self.config, self.seller

    def message(self, text, reply_to=None):
        return SimpleNamespace(text=text, answer=AsyncMock(),
                               reply_to_message=None if reply_to is None else SimpleNamespace(text=reply_to))

    def callback(self, data):
        return SimpleNamespace(data=data, answer=AsyncMock(),
                               message=SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock()))

    async def test_a_reply_to_the_question_sets_the_price(self):
        await self.bought()
        message = self.message("70", reply_to=self.sent[-1][0])
        await bot_ui.nba_price_reply(message)
        self.assertEqual(self.seller.row(1)["cents"], 70)
        self.assertIn("✅", message.answer.call_args.args[0])

    async def test_a_bare_number_works_when_only_one_bet_is_asked_about(self):
        self.assertFalse(await bot_ui.is_bare_nba_price(self.message("70")), "nothing is asked: not ours")
        await self.bought()
        self.assertFalse(await bot_ui.is_bare_nba_price(self.message("hello")))
        self.assertTrue(await bot_ui.is_bare_nba_price(self.message("70")))
        await bot_ui.nba_price_message(self.message("70"))
        self.assertEqual(self.state(), "waiting")

    async def test_a_bare_number_passes_the_filters_as_telegram_runs_them(self):
        """aiogram runs a plain function filter in another thread, where the database cannot be used."""
        await self.bought()
        handler = next(h for h in bot_ui.router.message.handlers if h.callback is bot_ui.nba_price_message)
        matched, _ = await handler.check(self.message("70"), raw_state=None)
        self.assertTrue(matched)

    async def test_a_price_of_100_or_more_gets_the_allowed_range(self):
        """Sent on its own and as a reply, through the filters as Telegram runs them."""
        await self.bought()
        question = self.sent[-1][0]
        for callback, reply_to in ((bot_ui.nba_price_message, None), (bot_ui.nba_price_reply, question)):
            handler = next(h for h in bot_ui.router.message.handlers if h.callback is callback)
            for text in ("100", "109", "999"):
                with self.subTest(text=text, reply=reply_to is not None):
                    message = self.message(text, reply_to=reply_to)
                    matched, data = await handler.check(message, raw_state=None)
                    self.assertTrue(matched)
                    await handler.call(message, **data)
                    self.assertIn("from 56 to 99", message.answer.call_args.args[0])
        self.assertEqual((self.state(), self.seller.row(1)["cents"], self.wallet.orders), ("asking", None, []))

    async def test_a_bare_number_with_two_bets_asks_which(self):
        self.wallet.buy("home")
        await self.bought(token="away")
        message = self.message("70")
        await bot_ui.nba_price_message(message)
        self.assertIn("Reply to the message", message.answer.call_args.args[0])
        self.assertEqual(len(self.seller.asked()), 2)

    async def test_the_reply_filter_finds_the_reference(self):
        handler = next(h for h in bot_ui.router.message.handlers if h.callback is bot_ui.nba_price_reply)
        magic = handler.filters[0].magic
        self.assertTrue(magic.resolve(self.message("70", reply_to="Bet\nRef NBA-12")))
        self.assertFalse(magic.resolve(self.message("70", reply_to="Under 5.5 alert")))
        self.assertFalse(magic.resolve(self.message("70")))
        self.assertFalse(magic.resolve(self.message("70", reply_to="Waiting\n• NBA-1 Raptors -5.5: no price yet")),
                         "the menu names several bets")

    async def test_a_reply_to_the_menu_prices_nothing(self):
        await self.bought()
        message = self.message("70", reply_to=bot_ui.nba_menu()[0])
        await bot_ui.nba_price_message(message)
        self.assertEqual(self.state(), "asking")
        self.assertIn("Reply to the message of one bet", message.answer.call_args.args[0])

    async def test_the_no_order_button_cancels(self):
        await self.bought()
        callback = self.callback("nba_skip:1")
        await bot_ui.cb_nba_cancel(callback)
        self.assertEqual(self.state(), "skipped")
        callback.message.edit_reply_markup.assert_awaited()

    async def test_the_stop_button_cancels_the_order_on_the_book(self):
        await self.selling()
        await bot_ui.cb_nba_cancel(self.callback("nba_stop:1"))
        self.assertEqual((self.state(), self.wallet.resting()), ("skipped", 0))

    async def test_the_menu_lists_waiting_orders_and_asks_before_switching_off(self):
        await self.priced()
        text, keyboard = bot_ui.nba_menu()
        self.assertIn("NBA-1 Raptors -5.5: sell at 70¢", text)
        self.assertIn("nba_cancel:1", [b.callback_data for row in keyboard.inline_keyboard for b in row])
        callback = self.callback("nba_toggle")
        await bot_ui.cb_nba_toggle(callback)
        self.assertTrue(self.config.nba_sell_enabled, "a waiting order: confirm first")
        await bot_ui.cb_nba_off(self.callback("nba_off"))
        self.assertEqual((self.config.nba_sell_enabled, self.state()), (False, None))
        await bot_ui.cb_nba_toggle(self.callback("nba_toggle"))
        self.assertTrue(self.config.nba_sell_enabled)

    async def test_the_settings_button_shows_the_switch(self):
        labels = [b.text for row in bot_ui.get_settings_menu_kb().inline_keyboard for b in row]
        self.assertIn("🏀 NBA Sell Orders · On", labels)

    async def test_the_switch_is_saved_and_off_by_default(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = str(Path(folder.name) / "c.json")
        self.assertFalse(RuntimeConfig(path).nba_sell_enabled)
        RuntimeConfig(path).set_nba_sell(True)
        self.assertTrue(RuntimeConfig(path).nba_sell_enabled)


if __name__ == "__main__":
    unittest.main()
