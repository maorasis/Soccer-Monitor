"""Under dip-trading bot: reads football_monitor's alerts, decides with rules.py, trades through broker.py.

Flow per alert: record it in the match history -> gate (line, price, blacklist, one-shot, exposure) -> read the
Under book and validate it -> FAK buy -> resting post-only sell at 95c. A U5.5 alert first waits 10 minutes for a
higher line of the match (which then replaces it); U6.5 and up are bought at once. Open positions are then watched
every cycle for the take-profit fill, the 60-minute settlement hold and resolution (the stop loss is switched off).
"""
from __future__ import annotations

import argparse
import dataclasses
import html
import logging
import os
import signal
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx

import hours
import rules
from broker import Broker, Fill, OrderRejected, OutcomeUnknown, auth_failure, describe_failure, redact, transient
from menu import Menu
from notify import ErrorAlertHandler, Notifier
from rules import Alert, D, MatchView
from health import DEP_ALERTS, DEP_LOOP, Health
from leagues import SUPPORTED_LEAGUES
from report import ZONE, build_report, cents, clean_title, dollars
from settings import Settings
from store import Store

logger = logging.getLogger('UnderBot')
FOLDER = Path(__file__).resolve().parent
ALERT_POLL_SECONDS = 1.0
POSITION_CYCLE_SECONDS = 2.0
ORDER_CHECK_SECONDS = 10.0  # how often a resting take-profit is asked about; the book is read every cycle
RECONCILE_SECONDS = 60
LOW_CASH_ALERT_SECONDS = 6 * 3600
# Estimated taker fee rate for sports markets (fee = shares * rate * p * (1 - p)); only used for the PnL estimate.
DEFAULT_FEE_RATE = D('0.03')
REPORT_HOUR = 9  # the daily report goes out from 09:00 Israel time
MIN_ORDER_SHARES = D(5)  # Polymarket's minimum order size; fewer shares cannot be sold and wait for settlement
LATE_FILL_CHECKS = 4  # wallet checks, LATE_FILL_SECONDS apart, after an order that reported no fill
LATE_FILL_SECONDS = 2
LATE_FILL_SETTLE_CHECKS = 4  # extra wallet checks until the balance stops growing (a delayed match lands in parts)
# After the first fill the rest of the bet is bought as the book allows, never above the entry price cap.
ACCUMULATE_SECONDS = 600  # stop topping up this long after the entry began
ACCUMULATE_RETRY_SECONDS = 3  # between top-up attempts
ACCUMULATE_DELAYED_SECONDS = 6  # wait after a top-up the exchange accepted without a fill, so it is not bought twice
ACCUMULATE_MAX_REJECTIONS = 3
SL_UNFILLED_ALERT_SECONDS = 180  # a stop loss that found no buyer for this long is reported
SL_UNFILLED_GAP_SECONDS = 30  # attempts further apart than this are not one streak (the price left the window)
MIN_TOPUP_USDC = D(1)  # Polymarket's minimum market order; a smaller remainder is not bought
ORPHAN_WINDOW_SECONDS = 86400  # an entry closed as "not filled" is re-checked against the wallet for this long
ORPHAN_CHECK_SECONDS = 600
ENTERING_GIVE_UP_SECONDS = 300 # an unconfirmed entry is closed only after this long with no shares on the chain
TP_RETRY_SECONDS = 30  # a refused take-profit is tried again after this long, not every 2 s cycle
TP_BALANCE_GRACE_SECONDS = 120  # "not enough balance" this soon after a buy is the exchange lagging the chain
OUTCOME_CHECK_SECONDS = 180  # how often one position's resolution is looked up
REPORT_RETRY_SECONDS = 300
PENDING_GRACE_SECONDS = 300  # a waiting U5.5 found this long past its time (bot was down) is dropped, not bought
OUTAGE_ALERT_SECONDS = 60
OUTAGE_REMINDER_SECONDS = 300


def tp_exit_type(price):
    """The exit type of a filled sell order, from the price it rested at."""
    return {rules.TP_PRICE_HIGH_ENTRY: 'TP_945', rules.HOLD_SELL_PRICE: 'TP_98'}.get(price, 'TP_95')


def fee(shares, price, rate):
    return shares * rate * price * (1 - price)


EXIT_LABELS = {
    'TP_95': '🎯 Take profit', 'TP_945': '🎯 Take profit', 'TP_98': '🎯 Take profit', 'SL_WINDOW': '🛡️ Stop loss',
    'SETTLEMENT_WIN': '🏁 Settled: won', 'SETTLEMENT_LOSS': '🏁 Settled: lost', 'MANUAL': '🚪 Manual sell',
}


def bought_message(alert, position, shares, usdc, entry_fee, entry):
    league = f'{alert.league} {SUPPORTED_LEAGUES.get(alert.league, "")}'.strip()
    lines = [f'🟢 <b>Bought</b>' + (f' · {html.escape(league)}' if league else ''),
             f'⚽ {html.escape(clean_title(alert.title))}', f'📊 Under {alert.line:g}',
             f'💰 Alert {cents(alert.price)} → filled {cents(entry)} ({(entry - alert.price) * 100:+.1f}¢)',
             f'🧾 {shares:.2f} shares · ${usdc:.2f} (fee ≈ ${entry_fee:.2f})',
             f'🎯 Sell order at {cents(position["tp_target_price"])}' if position['tp_target_price'] else
             '🎯 Sell order not placed yet: retrying']
    if position['latency_ms'] is not None:
        lines.append(f'⏱ {position["latency_ms"] / 1000:.1f} s from the alert')
    return '\n'.join(lines)


def sold_message(position, exit_type, price, received, pnl, now, note=None):
    held = int((now - (position['entry_ts'] or now)) // 60)
    icon = '✅' if pnl > 0 else '🔻'
    league = position['league'] or ''
    lines = [
        f'{icon} <b>Sold</b> · {EXIT_LABELS.get(exit_type, exit_type)}' + (f' · {html.escape(league)}' if league else ''),
        f'⚽ {html.escape(clean_title(position["title"]) or position["match_id"])} · Under {position["line"]:g}',
        f'📈 Bought {cents(position["entry_price"])} → sold {cents(price)}',
        f'🧾 ${D(position["usdc_invested"]):.2f} in → ${received:.2f} out',
        f'💵 Net {dollars(pnl)} · held {held} min']
    if note:
        lines.append(f'ℹ️ {note}')
    return '\n'.join(lines)


class Trader:
    def __init__(self, store, broker, notifier, alerts_db, fee_rate=DEFAULT_FEE_RATE, sleep=time.sleep, clock=time.time,
                 health=None):
        self.store, self.broker, self.notify = store, broker, notifier
        self.health = health or Health(clock)
        self.settings = Settings(store)
        self.alerts_db, self.fee_rate, self.sleep, self.clock = alerts_db, fee_rate, sleep, clock
        self.failures = 0
        self.next_reconcile = 0.0
        self.next_positions = 0.0
        self.order_checked = {}
        self.outcome_checked = {}
        self.orphan_checked = {}
        self.gone_seen = set()
        self.tp_retry_at = {}
        self.accumulate_at = {}
        self.sl_unfilled = {}
        self.accumulate_rejections = {}
        self.failing_since = None
        self.outage_notified = False
        self.report_retry_at = 0.0
        self.last_reminder = 0.0

    # ---- alerts -------------------------------------------------------------------------------------------
    def start_cursor(self):
        """First start: skip the alert history that already exists; only alerts from now on are considered."""
        if self.store.get('cursor') is None:
            newest = self.alerts_db.execute('SELECT COALESCE(MAX(id), 0) FROM alert_log').fetchone()[0]
            self.store.put('cursor', newest)

    def new_alerts(self):
        cursor = int(self.store.get('cursor', 0))
        rows = self.alerts_db.execute('''SELECT id, token_id, condition_id, sent_at, title, league, line, ask, elapsed
                                         FROM alert_log WHERE id > ? ORDER BY sent_at, line, id''', (cursor,)).fetchall()
        return [Alert(row_id=row[0], token_id=str(row[1]), condition_id=row[2] or '', ts=row[3], title=row[4],
                      league=row[5], line=float(row[6]), price=rules.price_of(row[7]), elapsed=row[8] or '',
                      match_id=rules.match_id_from_title(row[4]), is_repeat=False)
                for row in rows]

    def newest_alert_ts(self):
        """When the soccer bot last logged an alert (for the Health screen), or None."""
        return self.alerts_db.execute('SELECT MAX(sent_at) FROM alert_log').fetchone()[0]

    def handle_alerts(self):
        try:
            alerts = self.new_alerts()
        except Exception as exc:
            self.health.fail(DEP_ALERTS, type(exc).__name__)
            raise
        self.health.ok(DEP_ALERTS)
        for alert in alerts:
            try:
                self.handle_alert(alert)
            except Exception as exc:
                # One bad alert must not block the ones behind it, and must not vanish silently.
                if self.credentials_refused(exc):
                    pass
                elif transient(exc):
                    logger.warning('Alert %s not handled (%s)', alert.row_id, type(exc).__name__)
                else:
                    logger.error('Alert %s (%s U%g) failed: %s', alert.row_id, alert.match_id, alert.line,
                                 describe_failure(exc), exc_info=True)
            finally:
                self.store.put('cursor', max(alert.row_id, int(self.store.get('cursor', 0))))

    def credentials_refused(self, exc):
        """On HTTP 401/403 stop opening new positions (open ones are still watched) and say so. True when it was one."""
        if not auth_failure(exc):
            return False
        if not self.settings.paused:
            self.settings.set_paused(True)
            self.notify.send('🛑 Polymarket refused the credentials (HTTP 401/403). New trades are paused; open '
                             'positions are still watched. Fix the API credentials, then press Resume in /menu.')
        return True

    def handle_alert(self, alert):
        # Evaluated here, not when the batch was read: two alerts on one token in a batch must not both look new.
        alert = dataclasses.replace(alert, is_repeat=self.store.token_seen(alert.token_id))
        trigger = rules.blacklist_trigger(alert)
        self.store.add_alert(alert)  # Rule 0: always, before any filter.
        if trigger:
            self.store.blacklist(alert.match_id, trigger)
        decision = self.decide(alert, trigger, self.clock())
        if decision != 'PASS':
            self.store.log_alert(alert, decision)
            logger.info('%s %s U%g @ %s -> %s', alert.match_id, alert.league, alert.line, alert.price, decision)
            return
        if rules.needs_wait(alert):
            self.store.add_pending(alert, alert.ts + rules.WAIT_SECONDS)
            self.store.log_alert(alert, 'WAIT_HIGHER_LINE')
            logger.info('%s U%g @ %s waits %d s for a higher line', alert.match_id, alert.line, alert.price,
                        rules.WAIT_SECONDS)
            return
        self.enter(alert)

    def decide(self, alert, trigger, now):
        """The gate on the match's current state: 'PASS' or the REJECT_* name."""
        prior_reason, opened = self.store.match(alert.match_id)
        view, open_count = MatchView(prior_reason, opened), self.store.open_count()
        # The balance is an on-chain read: only an alert that passes every other rule pays for it.
        stake, leagues, paused = self.settings.stake, self.settings.leagues, self.settings.paused
        open_now = hours.is_open(self.settings.hours, datetime.fromtimestamp(self.clock(), timezone.utc))
        decision = rules.gate(alert, view, trigger, open_count, stake, now, stake, leagues, paused, open_now)
        if decision == 'PASS':
            free = self.cash_or_none()
            decision = rules.gate(alert, view, trigger, open_count, free if free is not None else D(0), now,
                                  stake, leagues, paused, open_now)
        return decision

    def process_pending(self):
        """Decide the U5.5 alerts whose wait is over: buy at the live ask if it is still in range, else skip."""
        for row in self.store.pending_due(self.clock()):
            alert = Alert(row_id=row['row_id'], token_id=row['token_id'], condition_id=row['condition_id'] or '',
                          ts=row['alert_ts'], title=row['title'] or '', league=row['league'] or '', line=float(row['line']),
                          price=D(row['price']), elapsed=row['elapsed'] or '', match_id=row['match_id'], is_repeat=False)
            try:
                self.finish_wait(alert, row['due_ts'])
            except Exception as exc:
                if self.credentials_refused(exc):
                    continue
                if transient(exc):
                    logger.warning('Waiting alert %s not decided (%s); retrying', alert.row_id, type(exc).__name__)
                    continue
                logger.error('Waiting alert %s (%s U%g) failed: %s', alert.row_id, alert.match_id, alert.line,
                             describe_failure(exc), exc_info=True)
                self.store.drop_pending(alert.row_id)

    def finish_wait(self, alert, due_ts):
        if self.clock() - due_ts > PENDING_GRACE_SECONDS:  # the bot was down through the wait: too late to trade it
            decision = 'REJECT_STALE'
        else:
            # now=alert.ts: the 90 s freshness rule is for new alerts, this one is old by design.
            decision = self.decide(alert, None, alert.ts)
        if decision == 'REJECT_ALREADY_TRADED':
            decision = 'SKIP_SUPERSEDED'  # a higher line of the match was bought meanwhile
        if decision != 'PASS':
            self.store.drop_pending(alert.row_id)
            self.store.log_alert(alert, decision)
            logger.info('%s U%g wait over -> %s', alert.match_id, alert.line, decision)
            return
        self.store.drop_pending(alert.row_id)  # before the order: a crash must not buy it twice
        self.enter(alert, waited=True)

    def cash_or_none(self):
        try:
            return self.broker.cash()
        except Exception as exc:
            logger.warning('Balance not read (%s); treating cash as unavailable', type(exc).__name__)
            return None

    # ---- entry --------------------------------------------------------------------------------------------
    def read_book(self, alert, waited=False):
        """Validated Under book, retrying a suspended (goal / VAR) book every 3 seconds, up to 10 reads.

        A waited U5.5 is checked against rules.WAIT_ENTRY_RANGE instead of the alert price."""
        check = None
        for attempt in range(rules.SUSPENDED_RETRIES):
            try:
                book = self.broker.books([alert.token_id]).get(alert.token_id)
            except Exception as exc:
                if not transient(exc):
                    raise
                logger.warning('Book read failed for %s (%s); retrying', alert.match_id, type(exc).__name__)
                book = None
                if attempt == rules.SUSPENDED_RETRIES - 1:
                    raise
            if book is not None:
                check = (rules.check_book_at(book, rules.WAIT_ENTRY_RANGE[1], rules.WAIT_ENTRY_RANGE[0]) if waited
                         else rules.check_book(book, alert))
                if check.decision != 'SUSPENDED':
                    return book, check
            if attempt < rules.SUSPENDED_RETRIES - 1:
                self.sleep(rules.SUSPENDED_RETRY_SECONDS)
        return None, check

    def enter(self, alert, waited=False):
        received = self.clock()
        cap = rules.WAIT_ENTRY_RANGE[1] if waited else rules.max_entry_price(alert)
        try:
            stake = self.settings.stake
            book, check = self.read_book(alert, waited)
        except Exception as exc:
            if not transient(exc):
                raise
            self.store.log_alert(alert, 'SKIP_BOOK_UNAVAILABLE')
            logger.warning('Book not read for %s (%s)', alert.match_id, type(exc).__name__)
            return
        if book is None:
            self.store.log_alert(alert, 'SKIP_MARKET_SUSPENDED', check and check.best_ask, check and check.spread)
            return
        if check.decision != 'OK':
            self.store.log_alert(alert, check.decision, check.best_ask, check.spread)
            logger.info('%s U%g skipped: %s (ask %s, spread %s)', alert.match_id, alert.line, check.decision,
                        check.best_ask, check.spread)
            return
        position_id = 'pos_' + uuid.uuid4().hex[:10]
        # The claim precedes the order: a crash between them is reconciled from the chain balance (ENTERING).
        self.store.create_position(position_id, alert)
        try:
            fill = self.broker.buy_fak(alert.token_id, stake, check.best_ask, book.tick)
        except OrderRejected as exc:
            self.store.update_position(position_id, status='CLOSED')
            self.store.release_match(alert.match_id)
            self.store.log_alert(alert, 'SKIP_ORDER_REJECTED', check.best_ask, check.spread)
            logger.warning('Entry rejected for %s: %s', alert.match_id, exc.reason)
            self.notify.send(f'⚠️ Entry rejected: {html.escape(alert.title)} U{alert.line:g}\n{html.escape(exc.reason)}')
            return
        except OutcomeUnknown:
            self.store.log_alert(alert, 'EXECUTED_UNCONFIRMED', check.best_ask, check.spread)
            logger.warning('Entry outcome unknown for %s; reconciling from the chain', alert.match_id)
            self.next_reconcile = 0.0
            return
        if fill.shares <= 0:
            # The response can say "nothing filled" while the match lands a moment later (sports markets delay
            # matching), so the wallet decides, not the response.
            late = self.late_shares(alert.token_id)
            if late > 0:
                logger.warning('Order reported no fill for %s but %s shares arrived; recording the entry', alert.match_id, late)
                self.store.log_alert(alert, 'EXECUTED', check.best_ask, check.spread)
                self.after_first_fill(position_id, alert, late, late * check.best_ask, stake, received=received,
                                      price=check.best_ask, tick=book.tick, cap=cap)
                return
            if fill.order_id:  # accepted but not matched yet: reconcile keeps watching the wallet
                self.store.log_alert(alert, 'EXECUTED_UNCONFIRMED', check.best_ask, check.spread)
                self.next_reconcile = 0.0
                return
            self.store.update_position(position_id, status='CLOSED')
            self.store.release_match(alert.match_id)
            self.store.log_alert(alert, 'SKIP_NOT_FILLED', check.best_ask, check.spread)
            return
        self.store.log_alert(alert, 'EXECUTED', check.best_ask, check.spread)
        self.after_first_fill(position_id, alert, fill.shares, fill.usdc, stake, received=received, tick=book.tick, cap=cap)

    def late_shares(self, token):
        """Shares of the token in the wallet, checked for ~6 s after an order that reported no fill."""
        for attempt in range(LATE_FILL_CHECKS):
            try:
                held = self.broker.shares_held(token)
            except Exception as exc:
                if not transient(exc):
                    raise
                held = D(0)
            if held >= D('0.01'):
                return self.settled_shares(token, held)
            if attempt < LATE_FILL_CHECKS - 1:
                self.sleep(LATE_FILL_SECONDS)
        return D(0)

    def settled_shares(self, token, held):
        """A delayed match can land in parts: wait until two checks in a row show the same balance."""
        for _ in range(LATE_FILL_SETTLE_CHECKS):
            self.sleep(LATE_FILL_SECONDS)
            try:
                again = self.broker.shares_held(token)
            except Exception as exc:
                if not transient(exc):
                    raise
                return held
            if again <= held:
                return held
            held = again
        return held

    def after_first_fill(self, position_id, alert, shares, usdc, stake, received=None, price=None, tick=None, cap=None):
        """The first buy filled `usdc` of the `stake`. A real part is left to buy: keep the position ACCUMULATING and
        top it up as the book allows; the take-profit and the Bought message wait for the whole position."""
        if stake - usdc < MIN_TOPUP_USDC:
            self.open_position(position_id, alert, shares, usdc, received=received, price=price, tick=tick)
            return
        entry = price if price is not None else usdc / shares
        now = self.clock()
        self.store.update_position(
            position_id, status='ACCUMULATING', entry_price=entry, shares=shares, usdc_invested=usdc, entry_ts=now,
            latency_ms=None if received is None else int((now - alert.ts) * 1000),
            slippage_cents=(entry - alert.price) * 100, target_usdc=stake,
            cap_price=cap if cap is not None else rules.max_entry_price(alert))
        logger.info('%s bought $%s of $%s; buying the rest as the book allows', alert.match_id, usdc, stake)

    def open_position(self, position_id, alert, shares, usdc, received=None, price=None, tick=None):
        entry = price if price is not None else usdc / shares
        entry_fee = fee(shares, entry, self.fee_rate)
        now = self.clock()
        self.store.update_position(
            position_id, status='OPEN', entry_price=entry, shares=shares, usdc_invested=usdc, entry_fee_usdc=entry_fee,
            entry_ts=now, latency_ms=None if received is None else int((now - alert.ts) * 1000),
            slippage_cents=(entry - alert.price) * 100)
        position = self.store.position(position_id)
        self.place_take_profit(position, tick)
        position = self.store.position(position_id)
        self.notify.send(bought_message(alert, position, shares, usdc, entry_fee, entry))

    def place_take_profit(self, position, tick=None):
        entry, shares = D(position['entry_price']), D(position['shares'])
        if shares < MIN_ORDER_SHARES:
            self.park_dust(position)
            return
        target = rules.tp_price_for(entry)
        if tick is None:  # Only a re-placement needs the book; a fresh entry passes the tick it just read.
            book = self.broker.books([position['token_id']]).get(position['token_id'])
            tick = book.tick if book else D('0.01')
        try:
            order_id, placed = self.broker.sell_post_only(position['token_id'], shares, target, tick)
        except OrderRejected as exc:
            if exc.code != 'post_only_would_cross':
                self.take_profit_refused(position, exc)
                return
            # The market is already at or above the target: take the profit now with a plain FAK sell at 95c.
            fill = self.broker.sell_fak(position['token_id'], shares, rules.TP_PRICE, tick)
            if fill.shares > 0:
                self.sold(position, fill, 'TP_95', taker=True)
            return
        self.store.update_position(position['position_id'], tp_order_id=order_id, tp_target_price=placed)

    def take_profit_refused(self, position, exc):
        """The sell was refused. A balance refusal is checked against the wallet; every refusal backs off 30 s.

        Logged as a warning (not an error) so one problem is one Telegram message, not two.
        """
        pid = position['position_id']
        self.tp_retry_at[pid] = self.clock() + TP_RETRY_SECONDS
        reason = exc.reason or ''
        if 'balance' in reason or 'allowance' in reason:
            try:
                held = self.broker.shares_held(position['token_id'])
            except Exception as read_exc:
                if not transient(read_exc):
                    raise
                held = None
            shares = D(position['shares'])
            age = self.clock() - (position['entry_ts'] or position['created'])
            if held is not None and held < shares * D('0.99'):
                if held >= D('0.01'):
                    # Fewer shares than recorded (part sold elsewhere): sell what is really there.
                    logger.warning('Position %s holds %s shares, not %s; resized', pid, held, shares)
                    self.store.update_position(pid, shares=held)
                    return
                if age >= TP_BALANCE_GRACE_SECONDS:
                    # No shares at all: sold or moved outside the bot. Retrying can never succeed.
                    self.store.update_position(pid, status='CLOSED', tp_order_id=None)
                    self.store.release_match(position['match_id'])
                    self.notify.send(f'⚠️ {html.escape(position["title"] or "")} U{position["line"]:g}: no shares are '
                                     'in the wallet any more (sold or moved outside the bot). Closed in the bot; '
                                     'check the Polymarket wallet.')
                    return
            if age < TP_BALANCE_GRACE_SECONDS:
                logger.info('Take-profit for %s waits for the exchange to see the new shares', pid)
                return
        logger.warning('Take-profit for %s not placed: %s', pid, reason)
        self.notify.send(f'🛑 Take-profit not placed for {html.escape(position["title"] or "")}: {html.escape(reason)}',
                         key=('tp', pid), every=300)

    def park_dust(self, position):
        """Fewer shares than Polymarket's minimum order cannot be sold: hold them to settlement, no retries."""
        self.store.update_position(position['position_id'], status='HOLD_SETTLEMENT', tp_order_id=None)
        self.notify.send(f'🧩 Only {D(position["shares"]):.2f} shares of {html.escape(position["title"] or "")} '
                         f'U{position["line"]:g} are left, below the {MIN_ORDER_SHARES} minimum order. '
                         'They are held to settlement.')

    def bank(self, position, shares, proceeds, exit_fee):
        """Record a partial sale: fewer shares are left and the money is added to the position's realized total."""
        realized = D(position['realized_usdc']) + proceeds - exit_fee
        self.store.update_position(position['position_id'], shares=D(position['shares']) - shares, realized_usdc=realized)
        return self.store.position(position['position_id'])

    def sold(self, position, fill, exit_type, taker, note=None):
        """A sell filled `fill.shares`: close the position when none are left, else bank it and carry on."""
        price = fill.usdc / fill.shares
        exit_fee = fee(fill.shares, price, self.fee_rate) if taker else D(0)
        if fill.shares + D('0.01') >= D(position['shares']):
            self.finish(position, exit_type, price, fill.usdc, exit_fee, note=note)
        else:
            left = self.bank(position, fill.shares, fill.usdc, exit_fee)
            self.store.update_position(position['position_id'], tp_order_id=None)
            if D(left['shares']) < MIN_ORDER_SHARES:
                self.park_dust(self.store.position(position['position_id']))

    def finish(self, position, exit_type, price, proceeds, exit_fee, status=None, note=None):
        pnl = (D(position['realized_usdc']) + proceeds - exit_fee - D(position['entry_fee_usdc'])
               - D(position['usdc_invested']))
        final = status or {'TP_95': 'TP_FILLED', 'TP_945': 'TP_FILLED', 'TP_98': 'TP_FILLED', 'SL_WINDOW': 'SL_FILLED',
                           'MANUAL': 'MANUAL_SOLD'}.get(exit_type, 'CLOSED')
        self.store.close_position(position['position_id'], final, exit_type, price, pnl, self.clock())
        self.notify.send(sold_message(position, exit_type, price, proceeds + D(position['realized_usdc']), pnl,
                                      self.clock(), note))

    def cycle_positions(self):
        positions = self.store.positions('OPEN', 'HOLD_SETTLEMENT', 'ACCUMULATING')
        if not positions:
            return
        books = self.broker.books([p['token_id'] for p in positions])
        for position in positions:
            try:
                if position['status'] == 'ACCUMULATING':
                    self.accumulate(position, books.get(position['token_id']))
                else:
                    self.watch(position, books.get(position['token_id']))
            except Exception as exc:
                if not transient(exc):
                    raise
                logger.warning('Position %s not checked (%s)', position['position_id'], type(exc).__name__)

    def accumulate(self, position, book):
        """Buy the rest of the bet while the book allows: settled (spread within 5c) and the ask within the entry cap.

        The wallet is the truth: shares that arrived beyond what was recorded (a delayed match) are adopted first.
        The position is completed when the bet is bought, the remainder is below the minimum order, the time is up,
        or the exchange keeps refusing.
        """
        pid = position['position_id']
        now = self.clock()
        if now < self.accumulate_at.get(pid, 0):
            return
        shares, invested = D(position['shares']), D(position['usdc_invested'])
        try:
            held = self.broker.shares_held(position['token_id'])
        except Exception as exc:
            if not transient(exc):
                raise
            held = None
        if held is not None and held > shares + D('0.01'):
            invested += (held - shares) * D(position['entry_price'])
            shares = held
            self.store.update_position(pid, shares=shares, usdc_invested=invested)
        remaining = D(position['target_usdc']) - invested
        if remaining < MIN_TOPUP_USDC or now - position['created'] > ACCUMULATE_SECONDS:
            self.complete_entry(pid, book)
            return
        if book is None:
            return
        check = rules.check_book_at(book, D(position['cap_price']))
        if check.decision != 'OK':
            return  # the book is still settling after a goal or the price ran away: wait
        try:
            fill = self.broker.buy_fak(position['token_id'], remaining, check.best_ask, book.tick)
        except OrderRejected as exc:
            self.accumulate_at[pid] = now + ACCUMULATE_RETRY_SECONDS
            self.accumulate_rejections[pid] = self.accumulate_rejections.get(pid, 0) + 1
            logger.warning('Top-up rejected for %s: %s', pid, exc.reason)
            if self.accumulate_rejections[pid] >= ACCUMULATE_MAX_REJECTIONS:
                self.complete_entry(pid, book)
            return
        except OutcomeUnknown:
            self.accumulate_at[pid] = now + ACCUMULATE_DELAYED_SECONDS  # the wallet check above settles it
            return
        if fill.shares > 0:
            self.store.update_position(pid, shares=shares + fill.shares, usdc_invested=invested + fill.usdc)
            self.accumulate_at[pid] = now + ACCUMULATE_RETRY_SECONDS
            if D(position['target_usdc']) - (invested + fill.usdc) < MIN_TOPUP_USDC:
                self.complete_entry(pid, book)
        else:
            self.accumulate_at[pid] = now + (ACCUMULATE_DELAYED_SECONDS if fill.order_id else ACCUMULATE_RETRY_SECONDS)

    def complete_entry(self, position_id, book):
        """The position is as large as it will get: price it, place the take-profit and send the Bought message."""
        position = self.store.position(position_id)
        shares, invested = D(position['shares']), D(position['usdc_invested'])
        entry = invested / shares
        self.store.update_position(position_id, status='OPEN', entry_price=entry, entry_fee_usdc=fee(shares, entry, self.fee_rate),
                                   slippage_cents=(entry - D(position['alert_price'])) * 100)
        self.accumulate_at.pop(position_id, None)
        self.accumulate_rejections.pop(position_id, None)
        position = self.store.position(position_id)
        self.place_take_profit(position, book.tick if book else None)
        position = self.store.position(position_id)
        alert = SimpleNamespace(league=position['league'] or '', title=position['title'] or '',
                                price=D(position['alert_price']), line=position['line'])
        self.notify.send(bought_message(alert, position, shares, invested, D(position['entry_fee_usdc']), entry))

    def watch(self, position, book):
        holding = position['status'] == 'HOLD_SETTLEMENT'
        place = self.place_hold_sell if holding else self.place_take_profit
        if position['tp_order_id'] is None:
            if self.clock() < self.tp_retry_at.get(position['position_id'], 0):
                return
            place(position, book.tick if book else None)
            return
        shares = D(position['shares'])
        now = self.clock()
        if now - self.order_checked.get(position['position_id'], -1e12) >= ORDER_CHECK_SECONDS:
            self.order_checked[position['position_id']] = now
            status, matched = self.broker.order(position['tp_order_id'])
            if matched is not None and matched >= shares:
                self.take_profit_filled(position)
                return
            if status == 'GONE' or status.startswith('CANCEL'):
                # The exchange forgot a finished order after a while: the chain balance tells filled from lost.
                if self.broker.shares_held(position['token_id']) < shares * D('0.99'):
                    # A lagging RPC could report a low balance: act only when two checks in a row agree.
                    if position['position_id'] not in self.gone_seen:
                        self.gone_seen.add(position['position_id'])
                        self.order_checked[position['position_id']] = -1e12
                        return
                    self.gone_seen.discard(position['position_id'])
                    self.take_profit_filled(position)
                else:
                    self.gone_seen.discard(position['position_id'])
                    self.store.update_position(position['position_id'], tp_order_id=None)
                    place(self.store.position(position['position_id']), book.tick if book else None)
                return
        if holding or book is None:
            return  # a held position only waits for its sell order or the result
        entry = D(position['entry_price'])
        if rules.STOP_LOSS_ENABLED and rules.stop_loss_due(book, entry):
            self.stop_loss(position, book)
        elif rules.settlement_hold_due(book, self.clock() - position['entry_ts']):
            self.start_hold(position, book)

    def start_hold(self, position, book):
        """After the hour with a high bid: swap the 95¢ sell order for one at 98¢ and hold up to that price."""
        pid = position['position_id']
        if not self.broker.cancel(position['tp_order_id']):
            return
        _, matched = self.broker.order(position['tp_order_id'])
        if matched and matched > 0:  # The 95¢ order filled partly before it was cancelled.
            position = self.bank(position, matched, matched * D(position['tp_target_price']), D(0))
        self.store.update_position(pid, status='HOLD_SETTLEMENT', tp_order_id=None)
        position = self.store.position(pid)
        self.notify.send(f'⏳ Holding: {html.escape(position["title"] or "")} U{position["line"]:g} '
                         f'(bid {book.best_bid * 100:.1f}¢). Selling at {rules.HOLD_SELL_PRICE * 100:.0f}¢ at the latest.')
        self.place_hold_sell(position, book.tick)

    def place_hold_sell(self, position, tick=None):
        """Rest a sell at HOLD_SELL_PRICE for a held position; a market already at or above it sells at once."""
        pid, shares = position['position_id'], D(position['shares'])
        if shares < MIN_ORDER_SHARES:
            return  # dust cannot be sold: it waits for the result
        if tick is None:
            book = self.broker.books([position['token_id']]).get(position['token_id'])
            tick = book.tick if book else D('0.01')
        try:
            order_id, placed = self.broker.sell_post_only(position['token_id'], shares, rules.HOLD_SELL_PRICE, tick)
        except OrderRejected as exc:
            if exc.code != 'post_only_would_cross':
                self.tp_retry_at[pid] = self.clock() + TP_RETRY_SECONDS
                logger.warning('Hold sell for %s not placed: %s', pid, exc.reason or exc.code)
                self.notify.send(f'🛑 Sell order at {rules.HOLD_SELL_PRICE * 100:.0f}¢ not placed for '
                                 f'{html.escape(position["title"] or "")}: {html.escape(exc.reason or str(exc.code))}. '
                                 'The shares are held to settlement meanwhile.', key=('hold', pid), every=3600)
                return
            fill = self.broker.sell_fak(position['token_id'], shares, rules.HOLD_SELL_PRICE, tick)
            if fill.shares > 0:
                self.sold(position, fill, 'TP_98', taker=True)
            return
        self.store.update_position(pid, tp_order_id=order_id, tp_target_price=placed)

    def take_profit_filled(self, position):
        price, shares = D(position['tp_target_price']), D(position['shares'])
        self.finish(position, tp_exit_type(price), price, shares * price, D(0))

    def stop_loss(self, position, book):
        self.exit_at_market(position, book, 'SL_WINDOW', rules.stop_loss_sell_price(book, D(position['entry_price'])))

    def exit_at_market(self, position, book, exit_type, floor):
        """Cancel the take-profit, then sell what is left with a FAK sell no lower than `floor`.

        Returns False when the cancel was not confirmed (nothing sold, nothing changed), else True. The take-profit is
        never left alive next to a sell: it could fill at the same moment.
        """
        if position['tp_order_id'] and not self.broker.cancel(position['tp_order_id']):
            return False
        matched = D(0)
        if position['tp_order_id']:
            _, matched = self.broker.order(position['tp_order_id'])
            matched = matched or D(0)
        if matched > 0:  # The take-profit filled partly before it was cancelled.
            position = self.bank(position, matched, matched * D(position['tp_target_price']), D(0))
        remaining = D(position['shares'])
        if remaining <= 0:
            self.finish(position, tp_exit_type(D(position['tp_target_price'])), D(position['tp_target_price']), D(0), D(0))
            return True
        if remaining < MIN_ORDER_SHARES:
            self.park_dust(position)
            return True
        fill = self.broker.sell_fak(position['token_id'], remaining, floor, book.tick)
        self.store.update_position(position['position_id'], tp_order_id=None)  # Re-armed next cycle if still open or held.
        note = None
        if fill.shares <= 0:
            # The exchange may report "nothing sold" and match a moment later: the wallet decides.
            left = self.shares_left_after_sale(position['token_id'], remaining)
            if left is None:
                logger.warning('%s sell for %s found no buyer', exit_type, position['position_id'])
                if exit_type == 'SL_WINDOW':
                    self.report_unfilled_stop_loss(position, remaining, floor)
                return True
            sold_shares = remaining - left
            price = max(floor, book.best_bid or floor)
            fill = Fill(fill.order_id, sold_shares, sold_shares * price)
            note = 'The exchange confirmed this sale late, so the price is an estimate; check Polymarket for the exact one.'
        self.sl_unfilled.pop(position['position_id'], None)
        self.sold(position, fill, exit_type, taker=True, note=note)
        return True

    def report_unfilled_stop_loss(self, position, remaining, floor):
        """Say so only when the stop loss has found no buyer for a long streak and the position is still open."""
        pid, now = position['position_id'], self.clock()
        first, last = self.sl_unfilled.get(pid, (now, now))
        if now - last > SL_UNFILLED_GAP_SECONDS:
            first = now
        self.sl_unfilled[pid] = (first, now)
        if now - first >= SL_UNFILLED_ALERT_SECONDS:
            minutes = int((now - first) // 60)
            self.notify.send(
                f'⚠️ Stop loss not executed: {html.escape(clean_title(position["title"]) or position["match_id"])} U{position["line"]:g}\n'
                f'The stop loss is due but nobody has bought at {cents(floor)} or more for {minutes} min, so '
                f'{remaining:.2f} shares are still held. The bot keeps trying.',
                key=('sl_unfilled', pid), every=600)

    def shares_left_after_sale(self, token, expected):
        """After a sell that reported no fill: the shares still held if the wallet shows the sale happened, else None."""
        for attempt in range(LATE_FILL_CHECKS):
            try:
                held = self.broker.shares_held(token)
            except Exception as exc:
                if not transient(exc):
                    raise
                held = None
            if held is not None and held < expected * D('0.99'):
                return held
            if attempt < LATE_FILL_CHECKS - 1:
                self.sleep(LATE_FILL_SECONDS)
        return None

    def sell_now(self, position_id):
        """The menu's Sell Now: sell a position at market. Returns (done, text) for the user."""
        position = self.store.position(position_id)
        if position is None or position['status'] not in ('OPEN', 'HOLD_SETTLEMENT'):
            return False, 'This position is no longer open.'
        try:
            book = self.broker.books([position['token_id']]).get(position['token_id'])
            if book is None or book.best_bid is None:
                return False, 'Nobody is bidding right now. Try again in a moment.'
            if not self.exit_at_market(position, book, 'MANUAL', rules.manual_sell_floor(book)):
                return False, 'Could not confirm cancelling the sell order, so nothing was sold. Try again.'
        except Exception as exc:
            if not transient(exc) and not isinstance(exc, OrderRejected):
                raise
            logger.warning('Manual sell of %s failed (%s)', position_id, type(exc).__name__)
            return False, f'The sale failed ({type(exc).__name__}). Check the position and try again.'
        after = self.store.position(position_id)
        if after['status'] == 'MANUAL_SOLD':
            return True, 'Sold. The details are in the Sold message.'
        if D(after['shares']) < D(position['shares']):
            return True, f'Sold {D(position["shares"]) - D(after["shares"]):.2f} shares; the rest stays open.'
        return False, 'No buyer took the order at an acceptable price, so the position stays open.'

    # ---- reconciliation (every 60 s) -------------------------------------------------------------------------
    def recover(self, position, held):
        """Shares are in the wallet for an entry the bot did not record: open it now (take-profit and Bought message)."""
        alert_price = D(position['alert_price'])
        fake = Alert(0, position['token_id'], position['condition_id'] or '', position['created'],
                     position['title'] or '', '', position['line'], alert_price, '', position['match_id'], False)
        logger.warning('Recovered position %s from the chain balance (%s shares)', position['position_id'], held)
        self.open_position(position['position_id'], fake, held, held * alert_price, price=alert_price)

    def reconcile(self):
        for position in self.store.positions('ENTERING'):
            held = self.broker.shares_held(position['token_id'])
            if held > 0:
                self.recover(position, held)
            elif self.clock() - position['created'] > ENTERING_GIVE_UP_SECONDS:
                self.store.update_position(position['position_id'], status='CLOSED')
                self.store.release_match(position['match_id'])
                self.notify.send(f'⚠️ An entry on {html.escape(position["title"] or position["match_id"])} U{position["line"]:g} '
                                 f'was never confirmed and no shares were found after {ENTERING_GIVE_UP_SECONDS // 60} minutes. '
                                 'Closed in the bot; check the Polymarket wallet to be sure.')
        # An entry closed as "not filled" may still have bought: look in the wallet for a while.
        for position in self.store.positions('CLOSED'):
            if position['entry_price'] is not None or self.clock() - position['created'] > ORPHAN_WINDOW_SECONDS:
                continue
            if self.clock() - self.orphan_checked.get(position['position_id'], -1e12) < ORPHAN_CHECK_SECONDS:
                continue
            self.orphan_checked[position['position_id']] = self.clock()
            try:
                held = self.broker.shares_held(position['token_id'])
            except Exception as exc:
                if not transient(exc):
                    raise
                continue
            if held >= D('0.01'):
                self.store.ensure_counted(position['match_id'])
                self.recover(position, held)
        for position in self.store.positions('OPEN', 'HOLD_SETTLEMENT'):
            # A missing or vanished take-profit is handled each cycle by watch(); only resolution is checked here.
            if not position['condition_id']:
                continue
            if self.clock() - self.outcome_checked.get(position['position_id'], -1e12) < OUTCOME_CHECK_SECONDS:
                continue
            self.outcome_checked[position['position_id']] = self.clock()
            try:
                outcome = self.broker.outcome(position['condition_id'], position['token_id'])
                if outcome is not None:
                    self.settle(self.store.position(position['position_id']), outcome)
            except Exception as exc:  # one position's failure must not skip the others
                if not transient(exc):
                    raise
                logger.warning('Resolution of %s not read (%s)', position['position_id'], type(exc).__name__)
        cash = self.cash_or_none()
        if cash is not None and cash < self.settings.stake:
            self.notify.send(f'⚠️ USDC balance low: ${cash:.2f} (a trade needs ${self.settings.stake})',
                             key='low-cash', every=LOW_CASH_ALERT_SECONDS)

    def settle(self, position, outcome):
        if position['status'] not in ('OPEN', 'HOLD_SETTLEMENT'):
            return
        shares = D(position['shares'])
        if position['tp_order_id'] and not self.broker.cancel(position['tp_order_id']):
            logger.warning('Take-profit order of %s could not be cancelled at settlement', position['position_id'])
            self.notify.send(f'⚠️ The sell order of {html.escape(position["title"] or "")} U{position["line"]:g} could not '
                             'be confirmed cancelled after the market resolved. Check it on Polymarket.',
                             key=('cancel', position['position_id']), every=3600)
        won = outcome == 'WON'
        self.finish(position, 'SETTLEMENT_WIN' if won else 'SETTLEMENT_LOSS', D(1) if won else D(0),
                    shares if won else D(0), D(0), status='SETTLED_WIN' if won else 'SETTLED_LOSS')

    # ---- daily report ---------------------------------------------------------------------------------------
    def daily_report(self, now=None):
        """Once a day from 09:00 Israel time: yesterday (Israel date) plus the last 7 days. No positions, no report."""
        now = datetime.now(timezone.utc) if now is None else now
        local = now.astimezone(ZONE)
        if local.hour < REPORT_HOUR:
            return False
        day = local.date() - timedelta(days=1)
        if self.store.report_sent(day.isoformat()) or self.clock() < self.report_retry_at:
            return False
        self.report_retry_at = self.clock() + REPORT_RETRY_SECONDS
        text = build_report(self.store, day)
        if text and not self.notify.send(text):
            return False  # not delivered (or not configured): the report is tried again on the next cycle
        self.store.mark_report(day.isoformat())
        return text is not None

    # ---- main loop ------------------------------------------------------------------------------------------
    def cycle_failed(self, exc):
        """Called by the main loop when a cycle raised: classify, log without secrets, announce a lasting outage."""
        self.failures += 1
        self.health.fail(DEP_LOOP, type(exc).__name__)
        now = self.clock()
        if self.credentials_refused(exc):
            return
        if transient(exc):
            logger.warning('Temporary problem (%s)', describe_failure(exc))
        else:
            logger.error('Cycle failed: %s', describe_failure(exc), exc_info=True)
        if self.failing_since is None:
            self.failing_since = now
        if now - self.failing_since >= OUTAGE_ALERT_SECONDS and (
                not self.outage_notified or now - self.last_reminder >= OUTAGE_REMINDER_SECONDS):
            self.outage_notified, self.last_reminder = True, now
            self.notify.send(f'🛑 The trader has been failing for {int(now - self.failing_since)} s: '
                             f'{html.escape(describe_failure(exc))}')

    def cycle_ok(self):
        if self.outage_notified:
            self.notify.send('✅ The trader is working again.')
        self.failures, self.failing_since, self.outage_notified = 0, None, False

    def run_once(self):
        self.handle_alerts()
        self.process_pending()
        if self.clock() >= self.next_positions:
            self.next_positions = self.clock() + POSITION_CYCLE_SECONDS
            self.cycle_positions()
        if self.clock() >= self.next_reconcile:
            self.next_reconcile = self.clock() + RECONCILE_SECONDS
            self.reconcile()
        self.daily_report()
        self.health.ok(DEP_LOOP)


def env_or(name, default):
    """A setting from the environment; an empty value (a blank line in .env) counts as not set."""
    return os.getenv(name, '').strip() or default


def open_alerts_db(path):
    db = sqlite3.connect(f'file:{Path(path).as_posix()}?mode=ro', uri=True)
    db.execute('PRAGMA query_only=ON')
    return db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Read-only: verify configuration, alert DB and balance, then exit')
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv(FOLDER / '.env')

    def required(name):
        value = os.getenv(name, '').strip()
        if not value:
            raise SystemExit(f'Missing {name}; configure Automatic_Trader/.env first')
        return value
    wallet = required('UNDER_WALLET_ADDRESS')
    rpc = env_or('POLYGON_RPC_URL', 'https://polygon.drpc.org')
    alerts_path = Path(env_or('ALERTS_DB', FOLDER.parent / 'football_monitor' / 'live_under_alerts.sqlite3'))
    if not alerts_path.exists():
        raise SystemExit(f'Alert database not found: {alerts_path}')
    fee_rate = D(env_or('FEE_RATE', str(DEFAULT_FEE_RATE)))
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with httpx.Client(timeout=15) as http:
        notifier = Notifier(http, os.getenv('UNDER_TELEGRAM_BOT_TOKEN', '').strip(), os.getenv('UNDER_TELEGRAM_CHAT_ID', '').strip())
        if args.check:
            from broker import collateral_balance
            logger.info('Wallet %s holds $%s; alert DB %s', wallet, collateral_balance(http, wallet, rpc), alerts_path)
            return
        from polymarket import SecureClient
        client = SecureClient.create(private_key=required('UNDER_PRIVATE_KEY'), wallet=wallet)
        store = Store(FOLDER / 'under_state.sqlite3')
        alerts_db = open_alerts_db(alerts_path)
        health = Health()
        trader = Trader(store, Broker(client, http, wallet, rpc, health), notifier, alerts_db, fee_rate, health=health)
        trader.start_cursor()
        if store.get('paused') is None:
            # The very first start begins paused: nothing is bought until you press Resume in /menu.
            trader.settings.set_paused(True)
            logger.warning('First start: trading is paused. Press Resume in /menu to begin')
        logging.getLogger().addHandler(ErrorAlertHandler(notifier))
        menu = Menu(notifier, trader.settings, store, os.getenv('UNDER_TELEGRAM_CHAT_ID', '').strip(), trader=trader, health=health)
        if menu.enabled:
            menu.register_commands()
            menu.start_listener(httpx.Client())
        else:
            logger.warning('Telegram menu disabled: set UNDER_TELEGRAM_BOT_TOKEN and a numeric UNDER_TELEGRAM_CHAT_ID')
        notifier.send('🤖 Under trader online')
        try:
            while not stopped:
                try:
                    trader.run_once()
                    trader.cycle_ok()
                except Exception as exc:
                    trader.cycle_failed(exc)
                if menu.enabled:
                    menu.poll(wait=ALERT_POLL_SECONDS)  # answers a button press at once, else waits one second
                else:
                    time.sleep(ALERT_POLL_SECONDS)
        finally:
            # Resting take-profit orders stay on Polymarket; the next start picks them up from the database.
            menu.stop()
            notifier.send('🔄 Under trader stopped; open orders were left in place')
            store.close()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    logging.getLogger('httpx').setLevel(logging.WARNING)
    main()
