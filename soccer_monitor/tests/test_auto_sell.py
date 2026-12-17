"""The automatic stop loss: its rule, its settings and its loop, with a fake wallet and a fake exchange."""
import asyncio
import importlib.util
import json
import sqlite3
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot_ui

import auto_sell
from auto_sell import AutoSeller, OutcomeUnknown, PolymarketBroker, Position, Sale, SellRejected, read_book, sell_floor, stop_due, trigger_price
from config_manager import RuntimeConfig, valid_stop_loss_percent

TOKEN = "tok-under-5.5"
NOW = 1_800_000_000.0


def book(bid="0.55", bid_size="100", ask="0.57", ask_size="100", tick="0.01"):
    return {"tick_size": tick,
            "bids": [] if bid is None else [{"price": bid, "size": bid_size}],
            "asks": [] if ask is None else [{"price": ask, "size": ask_size}]}


class RuleTests(unittest.TestCase):
    def test_the_trigger_is_the_entry_minus_the_percent(self):
        self.assertAlmostEqual(trigger_price(0.85, 33), 0.5695)
        self.assertAlmostEqual(trigger_price(0.85, 20), 0.68)
        self.assertAlmostEqual(trigger_price(0.85, 60), 0.34)

    def test_stops_when_the_bid_is_at_or_below_the_trigger(self):
        self.assertTrue(stop_due(0.85, book(bid="0.56", ask="0.58"), 50, 33))
        self.assertTrue(stop_due(0.85, book(bid="0.5695", ask="0.58"), 50, 33), 'exactly on the line')
        self.assertFalse(stop_due(0.85, book(bid="0.58", ask="0.60"), 50, 33), 'only 31.8% down')

    def test_a_collapsed_bid_is_sold_too_there_is_no_floor(self):
        self.assertTrue(stop_due(0.85, book(bid="0.20", ask="0.22"), 50, 33))

    def test_a_book_that_is_not_a_market_is_not_a_price(self):
        self.assertFalse(stop_due(0.85, book(bid="0.40", ask="0.50"), 50, 33), 'spread over 5c: suspended after a goal')
        self.assertFalse(stop_due(0.85, book(bid=None), 50, 33), 'nobody bids')
        self.assertFalse(stop_due(0.85, book(ask=None), 50, 33), 'nobody asks')
        self.assertFalse(stop_due(0.85, book(bid="0.40", bid_size="19", ask="0.42"), 50, 33), 'thin bid')
        self.assertTrue(stop_due(0.85, book(bid="0.40", bid_size="19", ask="0.42"), 19, 33), 'the bid covers a small position')

    def test_the_best_bid_is_the_highest_not_the_first(self):
        mixed = {"bids": [{"price": "0.30", "size": "500"}, {"price": "0.56", "size": "40"}, {"price": "0.56", "size": "30"}],
                 "asks": [{"price": "0.58", "size": "10"}]}
        self.assertEqual(read_book(mixed)[:3], (0.56, 70.0, 0.58))

    def test_garbage_levels_are_ignored(self):
        junk = {"bids": [{"price": "x", "size": "5"}, {"size": "5"}, {"price": "0", "size": "5"}, {"price": "0.5", "size": "-1"}],
                "asks": None}
        self.assertEqual(read_book(junk)[:3], (None, 0.0, None))

    def test_the_sell_accepts_five_cents_under_the_bid_but_never_below_a_tick(self):
        self.assertEqual(sell_floor(0.55, 0.01), Decimal("0.50"))
        self.assertEqual(sell_floor(0.03, 0.01), Decimal("0.01"))


class SettingsTests(unittest.TestCase):
    def test_percent_validation(self):
        for good in (20, 33, 33.0, 27.5, 60):
            with self.subTest(good=good):
                self.assertTrue(valid_stop_loss_percent(good))
        for bad in (19.9, 60.1, 33.33, 0, -5, True, "33", None, float("nan"), float("inf")):
            with self.subTest(bad=bad):
                self.assertFalse(valid_stop_loss_percent(bad))

    def test_defaults_are_off_and_a_third_and_changes_survive_a_restart(self):
        with TemporaryDirectory() as folder:
            path = str(Path(folder) / "config_state.json")
            config = RuntimeConfig(path)
            self.assertFalse(config.auto_sell_enabled)
            self.assertEqual(config.stop_loss_percent, 33.0)
            self.assertTrue(config.set_stop_loss_percent(27.5))
            self.assertTrue(config.set_auto_sell(True))
            again = RuntimeConfig(path)
            self.assertTrue(again.auto_sell_enabled)
            self.assertEqual(again.stop_loss_percent, 27.5)

    def test_bad_values_are_refused_and_a_bad_saved_value_falls_back(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "config_state.json"
            config = RuntimeConfig(str(path))
            with self.assertRaises(ValueError):
                config.set_stop_loss_percent(75)
            with self.assertRaises(ValueError):
                config.set_auto_sell("yes")
            self.assertEqual(config.stop_loss_percent, 33.0)
            path.write_text(json.dumps({"auto_sell_enabled": "yes", "stop_loss_percent": 5}))
            again = RuntimeConfig(str(path))
            self.assertFalse(again.auto_sell_enabled)
            self.assertEqual(again.stop_loss_percent, 33.0)


class FakeBroker:
    def __init__(self, positions):
        self.held = positions
        self.calls = []
        self.sale = None  # a Sale, an exception to raise, or None for "sold everything at the floor + 3c"
        self.fail_positions = False
        self.fail_cancel = False
        self.history = True  # the wallet has held something at some point

    def has_history(self):
        return self.history

    def positions(self):
        if self.fail_positions:
            raise ConnectionError("down")
        return list(self.held)

    def cancel_orders(self, token):
        self.calls.append(("cancel", token))
        if self.fail_cancel:
            raise RuntimeError("nothing to cancel")

    def sell(self, token, shares, floor, tick):
        self.calls.append(("sell", token, shares, floor))
        if isinstance(self.sale, Exception):
            raise self.sale
        return self.sale or Sale(shares, shares * 0.52)


REAL_DWELL = auto_sell.DWELL_SECONDS  # what the bot really waits (10 s)


class SellerCase(unittest.IsolatedAsyncioTestCase):
    DWELL = 5  # most tests only need "a short wait"; RealDwellTests uses the real one

    def setUp(self):
        patcher = patch.object(auto_sell, "DWELL_SECONDS", self.DWELL)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE alert_log (token_id TEXT, sent_at REAL)")
        self.db.execute("INSERT INTO alert_log VALUES (?, ?)", (TOKEN, NOW - 3600))
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.config = RuntimeConfig(str(Path(self.folder.name) / "config_state.json"))
        self.config.set_auto_sell(True)
        self.now = NOW
        self.books = {TOKEN: book(bid="0.60", ask="0.62")}  # 29% under an 85c entry: not yet
        self.sent = []
        self.broker = FakeBroker([Position(TOKEN, 50.0, 0.85, "Chelsea vs. Arsenal")])
        self.seller = AutoSeller(self.config, self.db, self.broker, self.fetch, self.send, "0xabc0000000000000000000000000def4",
                                 clock=lambda: self.now, sleep=self.no_sleep)
        self.seller.announced_on = True  # the "is on" message has its own test; the others look at what follows

    async def no_sleep(self, seconds):
        self.slept = getattr(self, "slept", 0) + seconds

    async def fetch(self, tokens):
        return {t: self.books[t] for t in tokens if t in self.books}

    async def send(self, text, **kwargs):
        self.sent.append(text)
        return True

    async def run_cycles(self, count=1):
        for _ in range(count):
            await self.seller.cycle()
            self.now += auto_sell.CYCLE_SECONDS

    def drop(self, bid="0.55", ask="0.57"):
        self.books[TOKEN] = book(bid=bid, ask=ask)


class SellerTests(SellerCase):

    async def test_nothing_is_sold_while_the_bid_is_above_the_trigger(self):
        await self.run_cycles(5)
        self.assertEqual(self.broker.calls, [])

    async def test_a_book_that_stops_being_a_market_restarts_the_count_too(self):
        self.drop()
        await self.seller.cycle()
        self.now = NOW + 3
        self.books[TOKEN] = book(bid="0.30", ask="0.60")  # suspended
        await self.seller.cycle()
        self.drop()
        self.now = NOW + 6
        await self.seller.cycle()
        self.now = NOW + 7
        await self.seller.cycle()
        self.assertEqual(self.broker.calls, [], 'the dwell began again at +6')

    async def test_the_last_look_cancels_a_sale_when_the_price_came_back(self):
        self.drop()
        await self.seller.cycle()
        reads = []

        async def fetch(tokens):
            reads.append(tokens)
            return {TOKEN: book(bid="0.55", ask="0.57") if len(reads) == 1 else book(bid="0.70", ask="0.72")}
        self.seller.fetch_books = fetch
        self.now = NOW + 6
        await self.seller.cycle()  # the dwell is over; the fresh book says the price is back
        self.assertEqual(len(reads), 2)
        self.assertEqual(self.broker.calls, [], 'nothing cancelled, nothing sold')
        self.assertEqual(self.sent, [])
        self.assertNotIn(TOKEN, self.seller.armed_since)

    async def test_the_last_look_uses_the_fresh_bid_for_the_sale_floor(self):
        self.drop()
        await self.seller.cycle()
        reads = []

        async def fetch(tokens):
            reads.append(tokens)
            return {TOKEN: book(bid="0.55", ask="0.57") if len(reads) == 1 else book(bid="0.45", ask="0.47")}
        self.seller.fetch_books = fetch
        self.now = NOW + 6
        await self.seller.cycle()
        self.assertEqual(self.broker.calls[1][3], Decimal("0.40"), '45c fresh bid minus 5c')

    async def test_books_are_read_every_second_only_while_a_stop_is_counting_down(self):
        self.assertEqual(self.seller.next_delay(), auto_sell.CYCLE_SECONDS)
        self.drop()
        await self.seller.cycle()
        self.assertEqual(self.seller.next_delay(), auto_sell.ARMED_CYCLE_SECONDS)
        self.books[TOKEN] = book(bid="0.70", ask="0.72")
        self.now += 1
        await self.seller.cycle()
        self.assertEqual(self.seller.next_delay(), auto_sell.CYCLE_SECONDS)

    async def test_a_countdown_does_not_outlive_its_position(self):
        self.drop()
        await self.seller.cycle()
        self.assertIn(TOKEN, self.seller.armed_since)
        self.broker.held.clear()
        self.now += auto_sell.POSITIONS_REFRESH_SECONDS
        await self.seller.cycle()
        self.assertEqual(self.seller.armed_since, {})

    async def test_a_blip_resets_the_count(self):
        self.drop()
        await self.run_cycles(1)
        self.books[TOKEN] = book(bid="0.70", ask="0.72")
        await self.run_cycles(1)
        self.drop()
        await self.run_cycles(1)
        self.assertEqual(self.broker.calls, [])

    async def test_it_does_nothing_while_switched_off(self):
        self.config.set_auto_sell(False)
        self.drop()
        await self.run_cycles(4)
        self.assertEqual(self.broker.calls, [])
        self.assertEqual(self.broker.held[0].shares, 50.0)

    async def test_switching_off_in_between_forgets_the_count(self):
        self.drop()
        await self.run_cycles(1)
        self.config.set_auto_sell(False)
        await self.run_cycles(1)
        self.config.set_auto_sell(True)
        await self.run_cycles(1)
        self.assertEqual(self.broker.calls, [], 'the first read after switching on counts as the first')

    async def test_the_percent_setting_moves_the_trigger_for_open_positions(self):
        self.books[TOKEN] = book(bid="0.65", ask="0.67")  # 23.5% under
        await self.run_cycles(3)
        self.assertEqual(self.broker.calls, [])
        self.config.set_stop_loss_percent(20)
        await self.run_cycles(3)
        self.assertEqual([c[0] for c in self.broker.calls], ["cancel", "sell"])

    async def test_only_soccer_under_tokens_are_touched(self):
        other = Position("tok-something-else", 100.0, 0.80, "Will it rain?")
        self.broker.held.append(other)
        self.books["tok-something-else"] = book(bid="0.10", ask="0.12")
        self.drop()
        await self.run_cycles(3)
        self.assertEqual({c[1] for c in self.broker.calls}, {TOKEN})

    async def test_a_live_market_without_an_alert_is_covered_too(self):
        self.broker.held.append(Position("tok-live", 30.0, 0.80, "Roma vs. Lazio"))
        self.books["tok-live"] = book(bid="0.30", ask="0.32")
        self.seller.note_markets({"tok-live": object()})
        await self.run_cycles(3)
        self.assertIn(("cancel", "tok-live"), self.broker.calls)

    async def test_an_old_alert_no_longer_makes_a_token_eligible(self):
        self.db.execute("UPDATE alert_log SET sent_at = ?", (NOW - 3 * 86400,))
        self.drop()
        await self.run_cycles(3)
        self.assertEqual(self.broker.calls, [])

    async def test_redeemable_and_empty_positions_are_ignored(self):
        self.broker.held[:] = [Position(TOKEN, 50.0, 0.85, "x", redeemable=True)]
        self.drop(bid="0.01", ask="0.02")
        await self.run_cycles(3)
        self.assertEqual(self.broker.calls, [])

    async def test_a_suspended_book_waits(self):
        self.drop(bid="0.30", ask="0.60")  # 30c spread right after a goal
        await self.run_cycles(4)
        self.assertEqual(self.broker.calls, [])

    async def test_a_partial_fill_is_finished_on_the_next_attempt(self):
        self.broker.sale = Sale(20.0, 10.0)
        self.drop()
        await self.run_cycles(3)
        self.assertIn("30.00 shares are still held", self.sent[0])
        self.broker.held[0] = Position(TOKEN, 30.0, 0.85, "Chelsea vs. Arsenal")
        self.broker.sale = None
        self.now += auto_sell.SELL_COOLDOWN_SECONDS
        await self.run_cycles(3)
        sells = [c for c in self.broker.calls if c[0] == "sell"]
        self.assertEqual([c[2] for c in sells], [50.0, 30.0])

    async def test_a_sale_is_not_repeated_inside_the_cooldown(self):
        self.drop()
        await self.run_cycles(8)  # 24 s, the same stale position still listed
        self.assertEqual([c[0] for c in self.broker.calls].count("sell"), 1)

    async def test_a_rejected_sale_is_announced_once_and_retried(self):
        self.broker.sale = SellRejected("not enough balance")
        self.drop()
        await self.run_cycles(3)
        self.now += auto_sell.SELL_COOLDOWN_SECONDS
        await self.run_cycles(3)
        self.assertEqual([c[0] for c in self.broker.calls].count("sell"), 2)
        self.assertEqual(len(self.sent), 1, 'one notice per 10 minutes')
        self.assertIn("could not sell", self.sent[0])
        self.assertIn("not enough balance", self.sent[0])

    async def test_an_unanswered_sale_that_the_wallet_shows_as_filled_is_reported_as_sold(self):
        self.broker.sale = OutcomeUnknown("TimeoutError")
        self.drop()
        original = self.broker.positions

        def positions():  # the shares are gone by the time the wallet is read again
            return [] if any(c[0] == "sell" for c in self.broker.calls) else original()
        self.broker.positions = positions
        await self.run_cycles(3)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Early sale", self.sent[0])
        self.assertIn("Confirmed from the wallet", self.sent[0])
        self.assertIn("≈ sold 55.0¢", self.sent[0], 'the price is the bid, marked as an estimate')
        self.assertEqual(self.db.execute("SELECT shares, estimated FROM stop_sales").fetchall(), [(50.0, 1)])

    async def test_an_unanswered_sale_the_wallet_does_not_show_is_not_repeated_at_once(self):
        self.broker.sale = OutcomeUnknown("TimeoutError")
        self.drop()
        await self.run_cycles(3)
        self.assertEqual([c[0] for c in self.broker.calls].count("sell"), 1)
        self.assertIn("got no answer", self.sent[0])
        self.assertIn("still shows", self.sent[0])
        await self.run_cycles(4)  # inside the 30 s cooldown
        self.assertEqual([c[0] for c in self.broker.calls].count("sell"), 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stop_sales").fetchone()[0], 0)

    async def test_a_sale_that_reports_no_fill_but_leaves_the_wallet_is_a_late_fill(self):
        self.broker.sale = Sale(0.0, 0.0)  # "not matched" in the reply, matched a moment later
        self.drop()
        original = self.broker.positions
        self.broker.positions = lambda: [] if any(c[0] == "sell" for c in self.broker.calls) else original()
        await self.run_cycles(3)
        self.assertEqual(self.seller.sold_count, 1)
        self.assertIn("Early sale", self.sent[0])
        self.assertEqual(self.slept, auto_sell.LATE_CHECK_SECONDS, 'it looked once, 3 s later, and found it gone')

    async def test_a_hung_sdk_call_is_abandoned_and_a_hung_sell_is_an_unknown_outcome(self):
        self.drop()
        calls = []

        def hang(*args):
            calls.append(args)
            import time
            time.sleep(0.5)
            return Sale(50.0, 25.0)
        self.broker.sell = hang
        old = auto_sell.SELL_TIMEOUT_SECONDS
        auto_sell.SELL_TIMEOUT_SECONDS = 0.05
        self.addCleanup(setattr, auto_sell, "SELL_TIMEOUT_SECONDS", old)
        # call() takes its timeout as a default argument; pass it explicitly through a tiny wrapper
        original_call = self.seller.call

        async def call(func, *args, timeout=auto_sell.CALL_TIMEOUT_SECONDS):
            return await original_call(func, *args, timeout=0.05 if func is hang else timeout)
        self.seller.call = call
        await self.run_cycles(3)
        self.assertEqual(len(calls), 1)
        self.assertIn("got no answer (Timeout)", self.sent[0])

    async def test_no_buyer_is_announced_and_nothing_is_recorded_as_sold(self):
        self.broker.sale = Sale(0.0, 0.0)
        self.drop()
        await self.run_cycles(3)
        self.assertIn("found no buyer", self.sent[0])
        self.assertIn("still shows", self.sent[0])
        self.assertEqual(self.seller.sold_count, 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stop_sales").fetchone()[0], 0)

    async def test_a_failed_cancel_does_not_stop_the_sale(self):
        self.broker.fail_cancel = True
        self.drop()
        await self.run_cycles(3)
        self.assertEqual([c[0] for c in self.broker.calls], ["cancel", "sell"])

    async def test_a_position_under_the_minimum_order_is_explained_not_sold(self):
        self.broker.held[:] = [Position(TOKEN, 3.0, 0.85, "Chelsea vs. Arsenal")]
        self.drop(bid="0.50", ask="0.52")
        await self.run_cycles(4)
        self.assertEqual(self.broker.calls, [])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("minimum order", self.sent[0])

    async def test_an_unreadable_wallet_is_announced_after_two_minutes_once_and_nothing_is_sold(self):
        self.broker.fail_positions = True
        await self.run_cycles(6)
        await self.seller.check_stall()
        self.assertEqual(self.sent, [], 'a blip is not announced')
        self.now += auto_sell.POSITIONS_UNREADABLE_SECONDS
        await self.seller.cycle()
        await self.seller.check_stall()
        await self.seller.check_stall()
        self.assertEqual(self.broker.calls, [])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("NOT protecting you", self.sent[0])
        self.assertIn("could not be read", self.sent[0])
        self.broker.fail_positions = False
        self.now += auto_sell.POSITIONS_REFRESH_SECONDS
        await self.seller.cycle()
        await self.seller.check_stall()
        self.assertIn("checking again", self.sent[-1])

    async def test_a_loop_that_stopped_running_is_announced_by_the_watchdog(self):
        await self.run_cycles(1)
        last = self.seller.last_cycle_ok
        self.now = last + auto_sell.STALL_SECONDS - 1
        await self.seller.check_stall()
        self.assertEqual(self.sent, [])
        self.now = last + auto_sell.STALL_SECONDS + 1
        await self.seller.check_stall()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("the checks have stopped running", self.sent[0])

    async def test_nothing_is_announced_while_it_is_switched_off(self):
        self.config.set_auto_sell(False)
        self.now += 10_000
        await self.seller.check_stall()
        self.assertEqual(self.sent, [])

    async def test_switching_on_after_a_long_off_period_is_not_a_stall(self):
        self.config.set_auto_sell(False)
        await self.seller.cycle()
        self.now += 10_000
        self.config.set_auto_sell(True)
        await self.seller.check_stall()
        self.assertEqual(self.sent, [])

    async def test_it_announces_when_it_goes_on_duty_once(self):
        self.seller.announced_on = False
        await self.run_cycles(2)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Auto stop loss is on", self.sent[0])
        self.assertIn("watching 1 position", self.sent[0])
        self.assertIn("33% under the entry after 5 s", self.sent[0])
        self.config.set_auto_sell(False)
        await self.run_cycles(1)
        self.config.set_auto_sell(True)
        await self.run_cycles(1)
        self.assertEqual(len(self.sent), 2, 'again after being switched off and on')


class RealDwellTests(SellerCase):
    """The stop sells only after the price has stayed in range for the real DWELL_SECONDS (10 s), without a break."""
    DWELL = REAL_DWELL

    def test_the_wait_is_ten_seconds(self):
        self.assertEqual(REAL_DWELL, 10)

    async def test_it_sells_only_after_ten_seconds_in_range(self):
        self.drop()
        await self.seller.cycle()  # t+0: the countdown starts
        for offset in (1, 3, 5, 9.9):
            self.now = NOW + offset
            await self.seller.cycle()
            self.assertEqual(self.broker.calls, [], f"{offset} s is not enough")
        self.now = NOW + 10
        await self.seller.cycle()
        self.assertEqual([c[0] for c in self.broker.calls], ["cancel", "sell"], 'cancel resting orders first, then sell')
        self.assertEqual(self.broker.calls[1][1:3], (TOKEN, 50.0))
        self.assertEqual(self.broker.calls[1][3], Decimal("0.50"), 'best bid 55c minus 5c')
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Early sale · Auto stop loss", self.sent[0])
        self.assertIn("Bid fell to 55.0¢, 33% under the entry (trigger 56.9¢)", self.sent[0])
        self.assertIn("85.0¢ → sold 52.0¢", self.sent[0])
        self.assertIn("−$16.50", self.sent[0])

    async def test_one_read_outside_the_range_restarts_the_ten_seconds(self):
        self.drop()
        await self.seller.cycle()  # t+0
        self.now = NOW + 6
        self.books[TOKEN] = book(bid="0.70", ask="0.72")  # a spike back up
        await self.seller.cycle()
        self.drop()
        self.now = NOW + 7
        await self.seller.cycle()  # the count restarts here
        for offset in (10, 14, 16.9):
            self.now = NOW + offset
            await self.seller.cycle()
            self.assertEqual(self.broker.calls, [], f"{offset} s: only {offset - 7:g} s since it restarted")
        self.now = NOW + 17
        await self.seller.cycle()
        self.assertEqual([c[0] for c in self.broker.calls], ["cancel", "sell"])

    async def test_the_messages_name_the_ten_seconds(self):
        self.seller.announced_on = False
        await self.seller.cycle()
        self.assertIn("after 10 s", self.sent[0])


class LogTests(SellerCase):
    """The log says what happened and why, and stays silent when nothing did."""

    async def test_a_quiet_stretch_writes_nothing(self):
        await self.run_cycles(1)  # going on duty and the first look at the wallet are logged
        with self.assertNoLogs("AutoSell", "DEBUG"):
            await self.run_cycles(20)

    async def test_going_on_duty_and_what_it_watches_are_logged_once(self):
        with self.assertLogs("AutoSell", "INFO") as logs:
            await self.run_cycles(3)
        text = "\n".join(logs.output)
        self.assertIn("switched on: wallet 0xabc0…def4, stop at 33% under the entry, 5 s dwell", text)
        self.assertEqual(text.count("Watching 1 soccer Under position(s): Chelsea vs. Arsenal 50.00 sh @ 0.850"), 1)
        self.assertEqual(text.count("Ignoring"), 0)

    async def test_positions_it_ignores_are_logged_when_the_count_changes(self):
        self.broker.held.append(Position("tok-rain", 10.0, 0.5, "Will it rain?"))
        with self.assertLogs("AutoSell", "INFO") as logs:
            await self.run_cycles(1)
        self.assertIn("Ignoring 1 other wallet position(s)", "\n".join(logs.output))

    async def test_switching_off_is_logged(self):
        await self.run_cycles(1)
        self.config.set_auto_sell(False)
        with self.assertLogs("AutoSell", "INFO") as logs:
            await self.run_cycles(2)
        self.assertEqual(sum("switched off" in line for line in logs.output), 1)

    async def test_arming_and_the_reason_it_disarmed_are_logged(self):
        await self.run_cycles(1)
        self.drop()
        with self.assertLogs("AutoSell", "INFO") as logs:
            await self.run_cycles(1)
            self.books[TOKEN] = book(bid="0.30", ask="0.60")
            await self.run_cycles(1)
        text = "\n".join(logs.output)
        self.assertIn("Stop armed: Chelsea vs. Arsenal: bid 0.550 is at or below the trigger 0.569 (entry 0.850, 33%)", text)
        self.assertIn("Stop disarmed after 3.0 s: Chelsea vs. Arsenal: spread 0.300 is wider than 0.05", text)

    async def test_a_sale_is_logged_from_decision_to_result(self):
        self.broker.sale = Sale(50.0, 26.0, "0xorder1")
        await self.run_cycles(1)
        self.drop()
        with self.assertLogs("AutoSell", "INFO") as logs:
            await self.run_cycles(3)
        text = "\n".join(logs.output)
        self.assertIn("Selling Chelsea vs. Arsenal: 50.00 shares, entry 0.850, best bid 0.550 (trigger 0.569), accepting down to 0.50", text)
        self.assertIn("Sell answer for Chelsea vs. Arsenal: filled 50.00 of 50.00 shares for $26.00 (order 0xorder1)", text)
        self.assertIn("Early sale of Chelsea vs. Arsenal: 50.00 shares at 0.520 (entry 0.850), result -16.50 USDC", text)
        self.assertLess(text.index("Stop armed"), text.index("Selling"))
        self.assertLess(text.index("Selling"), text.index("Sell answer"))

    async def test_a_last_look_that_cancels_the_sale_says_why(self):
        self.drop()
        await self.seller.cycle()
        reads = []

        async def fetch(tokens):
            reads.append(tokens)
            return {TOKEN: book(bid="0.55", ask="0.57") if len(reads) == 1 else book(bid="0.70", ask="0.72")}
        self.seller.fetch_books = fetch
        self.now = NOW + 6
        with self.assertLogs("AutoSell", "INFO") as logs:
            await self.seller.cycle()
        self.assertIn("Last look cancelled the sale of Chelsea vs. Arsenal: bid 0.700 is above the trigger 0.569", "\n".join(logs.output))

    async def test_a_failed_sale_logs_the_reason_and_where_it_came_from(self):
        self.broker.sale = SellRejected("HTTP 400 not_enough_balance")
        self.drop()
        with self.assertLogs("AutoSell", "INFO") as logs:
            await self.run_cycles(3)
        text = "\n".join(logs.output)
        self.assertIn("Sell of Chelsea vs. Arsenal failed, nothing was sold: SellRejected: HTTP 400 not_enough_balance at test_auto_sell.py:", text)

    async def test_the_wallet_check_after_an_unfilled_sell_is_logged(self):
        self.broker.sale = Sale(0.0, 0.0)
        self.drop()
        with self.assertLogs("AutoSell", "INFO") as logs:
            await self.run_cycles(3)
        self.assertIn("Wallet check after the unfilled sell of Chelsea vs. Arsenal: still holds the 50.00 shares after 3 reads",
                      "\n".join(logs.output))

    async def test_a_repeating_failure_is_logged_once_then_reminded_then_closed(self):
        self.broker.fail_positions = True
        with self.assertLogs("AutoSell", "INFO") as logs:
            for _ in range(40):  # about two minutes of retries
                self.now += auto_sell.CYCLE_SECONDS
                await self.seller.cycle()
        self.assertEqual(sum("Wallet positions not read" in line for line in logs.output), 1)
        with self.assertLogs("AutoSell", "INFO") as logs:
            self.now += auto_sell.FAILURE_REMINDER_SECONDS
            self.broker.fail_positions = True
            self.seller.positions_at = -1e12
            await self.seller.cycle()
            self.broker.fail_positions = False
            self.seller.positions_at = -1e12
            await self.seller.cycle()
        text = "\n".join(logs.output)
        self.assertIn("(still failing:", text)
        self.assertIn("Reading the wallet's positions recovered after", text)

    async def test_a_stall_and_its_end_are_logged(self):
        await self.run_cycles(1)
        self.now = self.seller.last_cycle_ok + auto_sell.STALL_SECONDS + 1
        with self.assertLogs("AutoSell", "INFO") as logs:
            await self.seller.check_stall()
            await self.seller.check_stall()
            await self.seller.cycle()
            await self.seller.check_stall()
        text = "\n".join(logs.output)
        self.assertEqual(text.count("not protecting"), 1)
        self.assertIn("checking again", text)


class DescribeTests(unittest.TestCase):
    def test_type_hidden_message_and_the_line_it_came_from(self):
        try:
            raise ValueError("bad key 0x" + "ab" * 32)
        except ValueError as exc:
            text = auto_sell.describe(exc)
        self.assertRegex(text, r"^ValueError: bad key \[hidden\] at test_auto_sell\.py:\d+$")

    def test_an_exception_with_no_message_is_just_its_type_and_place(self):
        try:
            raise TimeoutError()
        except TimeoutError as exc:
            self.assertRegex(auto_sell.describe(exc), r"^TimeoutError at test_auto_sell\.py:\d+$")

    def test_the_reason_a_stop_is_not_due(self):
        entry = 0.85
        self.assertEqual(auto_sell.why_not_due(entry, book(bid=None), 50, 33), "nobody is bidding")
        self.assertEqual(auto_sell.why_not_due(entry, book(ask=None), 50, 33), "nobody is asking")
        self.assertIn("spread 0.300", auto_sell.why_not_due(entry, book(bid="0.30", ask="0.60"), 50, 33))
        self.assertIn("holds only 19 shares", auto_sell.why_not_due(entry, book(bid_size="19"), 50, 33))
        self.assertIn("above the trigger 0.569", auto_sell.why_not_due(entry, book(bid="0.70", ask="0.72"), 50, 33))


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE alert_log (token_id TEXT, sent_at REAL, outcome TEXT)")
        auto_sell.prepare_stop_table(self.db)

    def stop(self, token, entry, shares, usdc, title="A vs. B", estimated=0, at=NOW):
        self.db.execute("INSERT INTO stop_sales (sold_at, token_id, title, entry, percent, trigger_price, bid, shares, usdc, estimated)"
                        " VALUES (?, ?, ?, ?, 33, 0.57, 0.55, ?, ?, ?)", (at, token, title, entry, shares, usdc, estimated))

    def test_no_sales_yet(self):
        self.assertIn("No stop-loss sale yet", auto_sell.stop_history_text(self.db))

    def test_it_compares_each_stop_with_holding_to_the_end(self):
        self.stop("lost-1", 0.85, 100, 50.0)  # sold 50c; held would have paid 0: the stop saved $50
        self.stop("won-1", 0.85, 100, 55.0)   # sold 55c; held would have paid $100: the stop cost $45
        self.stop("open-1", 0.85, 100, 52.0)  # no result yet
        self.db.executemany("INSERT INTO alert_log VALUES (?, ?, ?)",
                            [("lost-1", NOW - 99, "lost"), ("won-1", NOW - 99, "won"), ("open-1", NOW - 99, None)])
        text = auto_sell.stop_history_text(self.db)
        self.assertIn("3 sales", text)
        self.assertIn("With a known result (2): the stop saved $50.00 on 1 that lost, and cost $45.00 on 1 that went on to win.", text)
        self.assertIn("Net effect of stopping: +$5.00", text)
        self.assertIn("later WON", text)
        self.assertIn("later LOST", text)

    def test_the_last_seven_days_are_summed_up_apart_from_the_older_sales(self):
        day = 24 * 3600
        self.stop("recent-lost", 0.85, 100, 50.0, at=NOW - 2 * day)   # result -$35, the stop saved $50
        self.stop("recent-open", 0.85, 100, 60.0, at=NOW - 1 * day)   # result -$25, no result yet
        self.stop("old-won", 0.85, 100, 55.0, at=NOW - 9 * day)       # outside the week, would have cost $45
        self.db.executemany("INSERT INTO alert_log VALUES (?, ?, ?)",
                            [("recent-lost", NOW - 3 * day, "lost"), ("old-won", NOW - 10 * day, "won")])
        text = auto_sell.stop_history_text(self.db, now=NOW)
        self.assertIn("📅 Last 7 days: 2 sales · result −$60.00 · net effect of stopping +$50.00", text)
        self.assertIn("3 sales", text)                      # the all-time lines still cover everything
        self.assertIn("Net effect of stopping: +$5.00", text)

    def test_a_week_without_sales_says_so_and_a_week_without_results_leaves_out_the_net(self):
        day = 24 * 3600
        self.stop("old", 0.85, 100, 50.0, at=NOW - 20 * day)
        self.assertIn("📅 Last 7 days: no stop-loss sale", auto_sell.stop_history_text(self.db, now=NOW))
        self.stop("fresh-open", 0.85, 100, 60.0, at=NOW - day)
        text = auto_sell.stop_history_text(self.db, now=NOW)
        self.assertIn("📅 Last 7 days: 1 sale · result −$25.00\n", text + "\n")
        self.assertNotIn("Last 7 days: 1 sale · result −$25.00 · net", text)

    def test_unresolved_only_says_there_is_nothing_to_compare(self):
        self.stop("open-1", 0.85, 100, 52.0, estimated=1)
        text = auto_sell.stop_history_text(self.db)
        self.assertIn("nothing to compare", text)
        self.assertIn("(est.)", text)


class LowBidTests(unittest.TestCase):
    def test_the_low_bid_only_falls_and_peak_bid_still_only_rises(self):
        from datetime import datetime, timezone
        from daily_report import prepare_report_tables, record_peak_bids
        db = sqlite3.connect(":memory:")
        prepare_report_tables(db)
        now = datetime.fromtimestamp(NOW, timezone.utc)
        db.execute("INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask) VALUES ('t', 'c', ?, 'x', 'y', 5.5, 0.8)",
                   (NOW - 60,))
        for bid in (0.80, 0.55, 0.70, 0.90):
            record_peak_bids(db, {"t": bid}, now)
        self.assertEqual(db.execute("SELECT peak_bid, low_bid FROM alert_log").fetchone(), (0.90, 0.55))


    async def test_status_text(self):
        self.assertEqual(self.seller.status(), "On · watching 0 positions · not checking right now")
        await self.run_cycles(1)
        self.assertEqual(self.seller.status(), "On · watching 1 position")
        self.config.set_auto_sell(False)
        self.assertEqual(self.seller.status(), "Off")


@unittest.skipUnless(importlib.util.find_spec("polymarket"), "the SDK needs Python 3.11+")
class BrokerTests(unittest.TestCase):
    """PolymarketBroker.sell against a fake SDK client: the same calls Under_Bot_Trader/broker.sell_fak makes."""

    def client(self, response=None, post=None, create=None):
        calls = []

        def create_market_order(**kwargs):
            calls.append(kwargs)
            if create:
                raise create
            return "signed"

        def post_order(signed):
            if post:
                raise post
            return response
        return SimpleNamespace(create_market_order=create_market_order, post_order=post_order, calls=calls)

    def filled(self, **kwargs):
        return SimpleNamespace(ok=True, making_amount="40", taking_amount="20.8", **kwargs)

    def test_a_fill_reports_shares_sold_and_money_received(self):
        client = self.client(self.filled())
        sale = PolymarketBroker(client).sell(TOKEN, 40.0, Decimal("0.50"), 0.01)
        self.assertEqual(sale, Sale(40.0, 20.8))
        self.assertEqual(client.calls, [dict(asset_id=TOKEN, side="SELL", shares="40.00", min_price="0.50", order_type="FAK")])

    def test_shares_are_cut_to_two_decimals_and_the_floor_rounds_up_to_the_tick(self):
        client = self.client(self.filled())
        PolymarketBroker(client).sell(TOKEN, 12.3456, Decimal("0.4949"), 0.01)
        self.assertEqual((client.calls[0]["shares"], client.calls[0]["min_price"]), ("12.34", "0.50"))

    def test_nothing_matched_is_a_sale_of_zero(self):
        for code in ("fak_not_filled", "unmatched"):
            response = SimpleNamespace(ok=False, code=code, message="")
            self.assertEqual(PolymarketBroker(self.client(response)).sell(TOKEN, 40.0, Decimal("0.5"), 0.01), Sale(0.0, 0.0))

    def test_a_refusal_is_a_rejection_with_its_reason(self):
        response = SimpleNamespace(ok=False, code="not_enough_balance", message="balance too low")
        with self.assertRaisesRegex(SellRejected, "not_enough_balance"):
            PolymarketBroker(self.client(response)).sell(TOKEN, 40.0, Decimal("0.5"), 0.01)

    def test_a_definite_refusal_from_the_sdk_is_a_rejection_but_a_dropped_connection_is_unknown(self):
        from polymarket.errors import UserInputError
        with self.assertRaises(SellRejected):
            PolymarketBroker(self.client(post=UserInputError("bad size"))).sell(TOKEN, 40.0, Decimal("0.5"), 0.01)
        with self.assertRaises(OutcomeUnknown):
            PolymarketBroker(self.client(post=ConnectionResetError("reset"))).sell(TOKEN, 40.0, Decimal("0.5"), 0.01)

    def test_no_liquidity_when_signing_is_a_sale_of_zero_and_other_signing_errors_are_rejections(self):
        from polymarket.errors import InsufficientLiquidityError
        try:
            error = InsufficientLiquidityError("empty book")
        except TypeError:
            self.skipTest("the SDK builds this error differently")
        self.assertEqual(PolymarketBroker(self.client(create=error)).sell(TOKEN, 40.0, Decimal("0.5"), 0.01), Sale(0.0, 0.0))
        with self.assertRaises(SellRejected):
            PolymarketBroker(self.client(create=RuntimeError("boom"))).sell(TOKEN, 40.0, Decimal("0.5"), 0.01)

    def test_positions_are_read_from_the_wallet_with_their_average_price(self):
        item = SimpleNamespace(asset_id=TOKEN, current_size=Decimal("42.5"), avg_price=Decimal("0.84"), title="A vs. B",
                               redeemable=False)
        seen = {}

        def list_positions(**kwargs):
            seen.update(kwargs)
            return SimpleNamespace(iter_items=lambda: iter([item]))
        found = PolymarketBroker(SimpleNamespace(list_positions=list_positions)).positions()
        self.assertEqual(found, [Position(TOKEN, 42.5, 0.84, "A vs. B", False)])
        self.assertEqual(seen["status"], "OPEN")


class VisibilityTests(SellerCase):
    """The 16 Dec Carabao Cup miss: the stop watched a wallet that never held anything and said nothing."""

    async def test_a_wallet_that_never_held_anything_is_announced_as_probably_the_wrong_one(self):
        self.broker.held, self.broker.history = [], False
        await self.run_cycles(1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("wrong wallet", self.sent[0])
        self.now += 100
        self.seller.positions_at = -1e12
        await self.run_cycles(1)
        self.assertEqual(len(self.sent), 1, "the same warning is not repeated within hours")

    async def test_an_empty_wallet_that_has_traded_before_is_normal_and_silent(self):
        self.broker.held, self.broker.history = [], True
        await self.run_cycles(2)
        self.assertEqual(self.sent, [])

    async def test_a_setup_problem_is_announced_once_in_a_while(self):
        self.seller.setup_problems = ["The key does not control the wallet 0x2222…2222."]
        await self.run_cycles(3)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("setup problem", self.sent[0])

    async def test_a_soccer_total_the_stop_does_not_cover_is_announced(self):
        stray = Position("tok-other", 40.0, 0.80, "Liverpool FC vs. AFC Bournemouth: O/U 5.5", False, "Under")
        self.broker.held = [stray]
        await self.run_cycles(1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("does NOT cover", self.sent[0])
        self.assertEqual(self.seller.positions, [])

    async def test_other_wallet_positions_are_not_nagged_about(self):
        self.broker.held = [Position("tok-x", 100.0, 0.06, "Will Israel win Eurovision 2026?", False, "Yes")]
        await self.run_cycles(2)
        self.assertEqual(self.sent, [])

    def logic_alerts(self):
        return [text for text in self.sent if "problem in the stop logic" in text]

    async def run_for(self, seconds):
        for _ in range(int(seconds // auto_sell.CYCLE_SECONDS) + 1):
            await self.run_cycles(1)

    async def test_a_guard_that_keeps_a_position_unsold_for_90_seconds_raises_the_alarm(self):
        self.books[TOKEN] = book(bid="0.30", ask="0.60")  # the bid is far under the stop, the spread is a suspended book
        await self.run_for(auto_sell.LOGIC_ALERT_SECONDS - 10)
        self.assertEqual(self.logic_alerts(), [], "not yet")
        await self.run_for(20)
        self.assertEqual(self.broker.calls, [])
        self.assertEqual(len(self.logic_alerts()), 1)
        self.assertIn("spread", self.logic_alerts()[0])
        await self.run_for(60)
        self.assertEqual(len(self.logic_alerts()), 1, "the same alarm is not repeated within 10 minutes")

    async def test_a_sale_that_keeps_failing_raises_the_alarm_too(self):
        self.drop()  # a clean book at the stop: the stop arms and tries to sell
        self.broker.sale = SellRejected("HTTP 400 not enough balance")
        await self.run_for(auto_sell.LOGIC_ALERT_SECONDS + 10)
        self.assertEqual(len(self.logic_alerts()), 1)
        self.assertIn("did not complete", self.logic_alerts()[0])

    async def test_an_open_under_the_stop_does_not_cover_raises_the_alarm(self):
        stray = Position("tok-other", 40.0, 0.80, "Liverpool FC vs. AFC Bournemouth: O/U 5.5", False, "Under")
        self.broker.held = [stray]
        self.books["tok-other"] = book(bid="0.30", ask="0.32")
        await self.run_for(auto_sell.LOGIC_ALERT_SECONDS + 10)
        self.assertEqual(len(self.logic_alerts()), 1)
        self.assertIn("not covered", self.logic_alerts()[0])

    async def test_a_sale_that_works_raises_no_alarm(self):
        self.drop()
        real_sell = self.broker.sell

        def sell_and_leave_the_wallet(token, shares, floor, tick):
            sale = real_sell(token, shares, floor, tick)
            self.broker.held = []  # the shares are gone from the wallet, as after a real sale
            return sale
        self.broker.sell = sell_and_leave_the_wallet
        await self.run_for(auto_sell.LOGIC_ALERT_SECONDS + 10)
        self.assertEqual([call[0] for call in self.broker.calls], ["cancel", "sell"])
        self.assertEqual(self.logic_alerts(), [])

    async def test_a_bid_that_comes_back_above_the_stop_resets_the_count(self):
        self.books[TOKEN] = book(bid="0.30", ask="0.60")
        await self.run_for(60)
        self.books[TOKEN] = book(bid="0.70", ask="0.72")
        await self.run_for(10)
        self.books[TOKEN] = book(bid="0.30", ask="0.60")
        await self.run_for(60)
        self.assertEqual(self.logic_alerts(), [], "each stretch was under 90 s")

    async def test_a_price_that_is_simply_above_the_stop_is_not_called_a_problem(self):
        await self.run_cycles(40)
        self.assertEqual(self.sent, [])


class MenuTests(unittest.TestCase):
    """The Telegram menu: nothing real is switched on without a wallet and a second tap."""

    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.config = RuntimeConfig(str(Path(self.folder.name) / "config_state.json"))
        self.old = bot_ui.config, bot_ui.auto_seller
        self.addCleanup(lambda: setattr(bot_ui, "config", self.old[0]) or setattr(bot_ui, "auto_seller", self.old[1]))
        bot_ui.config = self.config
        bot_ui.auto_seller = SimpleNamespace(wallet="0x1234567890abcdef1234567890abcdef12345678",
                                             status=lambda: "On · watching 0 positions")

    def callback(self, data):
        message = SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
        return SimpleNamespace(data=data, message=message, answer=AsyncMock())

    def shown(self, callback):
        kwargs = callback.message.edit_text.await_args.kwargs
        return callback.message.edit_text.await_args.args[0], [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]

    def test_turning_on_needs_a_second_tap(self):
        first = self.callback("toggle_auto_sell")
        asyncio.run(bot_ui.cb_toggle_auto_sell(first))
        text, buttons = self.shown(first)
        self.assertFalse(self.config.auto_sell_enabled)
        self.assertIn("confirm_auto_sell_on", buttons)
        self.assertNotIn("0x1234", text)  # the wallet address is not shown
        second = self.callback("confirm_auto_sell_on")
        asyncio.run(bot_ui.cb_confirm_auto_sell_on(second))
        self.assertTrue(self.config.auto_sell_enabled)

    def test_turning_off_is_one_tap(self):
        self.config.set_auto_sell(True)
        callback = self.callback("toggle_auto_sell")
        asyncio.run(bot_ui.cb_toggle_auto_sell(callback))
        self.assertFalse(self.config.auto_sell_enabled)

    def test_without_a_wallet_it_cannot_be_turned_on_and_says_why(self):
        bot_ui.auto_seller = None
        for handler, data in ((bot_ui.cb_toggle_auto_sell, "toggle_auto_sell"), (bot_ui.cb_confirm_auto_sell_on, "confirm_auto_sell_on")):
            callback = self.callback(data)
            asyncio.run(handler(callback))
            self.assertFalse(self.config.auto_sell_enabled)
            callback.answer.assert_awaited_once()
        screen = self.callback("menu_auto_sell")
        asyncio.run(bot_ui.cb_menu_auto_sell(screen, AsyncMock()))
        text, buttons = self.shown(screen)
        self.assertIn("SOCCER_SELL_PRIVATE_KEY", text)
        self.assertNotIn("toggle_auto_sell", buttons)

    def test_the_history_button_shows_the_stop_sales(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE alert_log (token_id TEXT, sent_at REAL, outcome TEXT)")
        auto_sell.prepare_stop_table(db)
        old = bot_ui.alert_db
        self.addCleanup(setattr, bot_ui, "alert_db", old)
        bot_ui.alert_db = db
        callback = self.callback("auto_sell_history")
        asyncio.run(bot_ui.cb_auto_sell_history(callback))
        text, buttons = self.shown(callback)
        self.assertIn("No stop-loss sale yet", text)
        self.assertIn("menu_auto_sell", buttons)
        screen = self.callback("menu_auto_sell")
        asyncio.run(bot_ui.cb_menu_auto_sell(screen, AsyncMock()))
        self.assertIn("auto_sell_history", self.shown(screen)[1])

    def test_percent_input_is_validated(self):
        state = AsyncMock()
        for text, expected in (("19", 33.0), ("61", 33.0), ("abc", 33.0), ("25%", 25.0), ("27.5", 27.5)):
            message = SimpleNamespace(text=text, answer=AsyncMock())
            asyncio.run(bot_ui.process_stop_loss_percent(message, state))
            self.assertEqual(self.config.stop_loss_percent, expected, text)
        state.clear.assert_awaited()


class ErrorTextTests(unittest.TestCase):
    def test_key_like_strings_never_reach_telegram(self):
        self.assertEqual(auto_sell._clean("bad key 0x" + "ab" * 32 + " given"), "bad key [hidden] given")
        self.assertEqual(auto_sell._clean("x" * 500), "x" * 200)

    def test_wallet_is_shortened(self):
        self.assertEqual(auto_sell.mask_wallet("0x1234567890abcdef1234567890abcdef12345678"), "0x1234…5678")


if __name__ == "__main__":
    unittest.main()
