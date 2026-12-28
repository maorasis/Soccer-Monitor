"""Poll live full-game Under markets and send initial and manually rearmed alerts.

Alert claims, rearms and the daily report's alert log (including the highest bid seen
after each alert) live in one SQLite file beside the config. Prices are fractions of a dollar internally; the control panel accepts cents.
"""

import asyncio
import html
import logging
import math
import re
import signal
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import aiohttp

from auto_sell import create_auto_seller, run_auto_sell, run_auto_sell_watchdog
from nba_sell import NbaSeller, PolymarketGames, run_nba_sell
from bot_ui import start_bot_polling
from common import (
    DEP_BOOKS,
    DEP_GAMMA,
    POLL_WATCHDOG_SECONDS,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    ApiHealth,
    ErrorAlertHandler,
    TelegramSender,
    error_alert_loop,
)
from config_manager import RuntimeConfig
from daily_report import (
    clean_title,
    prepare_report_tables,
    record_alert,
    record_halftime,
    record_peak_bids,
    refresh_outcomes,
    run_daily_reports,
    run_outcome_refresh,
)
from under_shadow import start_shadow_evaluation
from market_discovery import (
    POLL_INTERVAL_SECONDS,
    HalftimeMatch,
    UnderMarket,
    fetch_live_markets,
    fetch_order_books,
    goals_from_ladder,
    highest_bid,
    lowest_ask,
)
from market_diagnostics import MarketDiagnostics

logger = logging.getLogger("LiveUnderMonitor")
MAX_FAIR_VALUE_SPREAD = 0.10


def prepare_alert_history(db: sqlite3.Connection) -> None:
    """Create the alert tables without deleting existing claims."""
    db.execute("CREATE TABLE IF NOT EXISTS alerted (token_id TEXT PRIMARY KEY)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS alert_rearms (
            token_id TEXT PRIMARY KEY,
            button_id TEXT NOT NULL UNIQUE,
            cooldown_minutes INTEGER NOT NULL,
            due_at REAL
        )
    """)
    # One row per match whose goalless halftime was announced: it is announced once.
    db.execute("CREATE TABLE IF NOT EXISTS halftime_alerted (slug TEXT PRIMARY KEY)")
    prepare_report_tables(db)


def schedule_rearm(db: sqlite3.Connection, button_id: str, now: datetime) -> int | None:
    """Schedule the current button once. A superseded button cannot rearm a line."""
    with db:
        updated = db.execute("""
            UPDATE alert_rearms
            SET due_at = ? + cooldown_minutes * 60
            WHERE button_id = ? AND due_at IS NULL
        """, (now.timestamp(), button_id)).rowcount
        if not updated:
            return None
        return db.execute("SELECT cooldown_minutes FROM alert_rearms WHERE button_id = ?",
                          (button_id,)).fetchone()[0]


def poisson_under(max_goals: int, expected_goals: float) -> float:
    """Probability of at most max_goals additional goals."""
    term = total = math.exp(-expected_goals)
    for goals in range(1, max_goals + 1):
        term *= expected_goals / goals
        total += term
    return total


def implied_goals(max_goals: int, probability: float) -> float:
    """Invert the Under probability, which falls as expected goals rise."""
    if probability == 1:
        return 0.0
    low, high = 0.0, 8.0
    while poisson_under(max_goals, high) > probability:
        high *= 2
    for _ in range(40):
        middle = (low + high) / 2
        if poisson_under(max_goals, middle) > probability:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def estimate_fair_value(target: UnderMarket, markets, books) -> float | None:
    score = re.fullmatch(r"\s*([0-9]{1,2})\s*[-–:]\s*([0-9]{1,2})\s*", target.score)
    if not score:
        return None
    scored = sum(map(int, score.groups()))
    remaining = int(target.line) - scored
    if remaining < 0:
        return None

    references = {}
    for token, market in markets.items():
        max_goals = int(market.line) - scored
        if market.slug != target.slug or market.line == target.line or max_goals < 0 or market.score != target.score:
            continue
        book = books.get(token, {})
        bid, ask = highest_bid(book), lowest_ask(book)
        if bid is None or ask is None or bid >= ask or ask - bid > MAX_FAIR_VALUE_SPREAD + 1e-9:
            continue
        if market.line in references:
            return None  # Ambiguous reference market for this line.
        references[market.line] = (max_goals, bid, ask)
    if len(references) < 2:
        return None

    # Each bid/ask pair bounds lambda in reverse price order. A shared lambda
    # must explain every reference within its quoted spread.
    lower, upper = 0.0, math.inf
    weighted_goals = total_weight = 0.0
    for max_goals, bid, ask in references.values():
        lower = max(lower, implied_goals(max_goals, ask))
        upper = min(upper, implied_goals(max_goals, bid))
        weight = 1 / max(ask - bid, 0.001)
        weighted_goals += weight * implied_goals(max_goals, (bid + ask) / 2)
        total_weight += weight
    if lower > upper + 1e-9:
        return None
    expected_goals = max(lower, min(upper, weighted_goals / total_weight))
    return poisson_under(remaining, expected_goals)


MIN_BOOK_COVERAGE = 0.5  # Fewer order books than this share of the live markets is an incomplete poll.


def books_incomplete(markets: dict, books: dict) -> bool:
    """True when markets were found but the book reply covers fewer than MIN_BOOK_COVERAGE of them."""
    if not markets:
        return False
    return sum(1 for token in markets if token in books) < len(markets) * MIN_BOOK_COVERAGE


async def send_halftime_alerts(session, db: sqlite3.Connection, send_text, matches: dict[str, HalftimeMatch],
                               now: datetime | None = None) -> None:
    """Announce each goalless halftime once. Claimed in SQLite before sending, like the Under alerts."""
    for slug, match in matches.items():
        if db.execute("SELECT 1 FROM halftime_alerted WHERE slug = ?", (slug,)).fetchone():
            continue
        if match.ladder:
            try:
                # Polymarket's score lags behind goals: a collapsed Under line proves a goal the score has not shown.
                goals, _ = await goals_from_ladder(session, match.ladder)
            except Exception as exc:
                logger.warning("Could not double-check the halftime score of %s: %s", match.title, exc)
            else:
                if goals.low > 0:
                    continue  # looked again on the next poll
        with db:
            if not db.execute("INSERT OR IGNORE INTO halftime_alerted VALUES (?)", (slug,)).rowcount:
                continue
        ask = bid = None
        if match.over:
            try:  # the Over 0.5 price now; a failed read leaves it out and never blocks the alert
                book = (await fetch_order_books(session, [match.over[1]])).get(match.over[1], {})
                ask, bid = lowest_ask(book), highest_bid(book)
            except Exception as exc:
                logger.warning("Could not read the Over 0.5 book of %s: %s", match.title, exc)
        message = (
            f"⏸ <b>HALFTIME 0-0</b>\n\n"
            f"⚽ <b>{html.escape(clean_title(match.title))}</b>\n"
            f"🏆 {html.escape(match.league)}\n"
            f"🎯 Score: {html.escape(match.score)} · ⏱ {html.escape(match.elapsed)}\n"
        )
        if ask is not None or bid is not None:
            prices = [f"{ask * 100:g}¢ ask" if ask is not None else "", f"{bid * 100:g}¢ bid" if bid is not None else ""]
            message += f"💰 Over 0.5: {' · '.join(price for price in prices if price)}\n"
        message += f"🔗 https://polymarket.com/event/{html.escape(slug)}"
        delivered = await send_text(message)
        if delivered is not False:
            record_halftime(db, match, ask, bid, now or datetime.now(timezone.utc))
        if delivered is False:
            with db:
                db.execute("DELETE FROM halftime_alerted WHERE slug = ?", (slug,))  # retry on the next poll
        elif delivered:
            logger.info("Halftime 0-0 alert sent for %s", match.title)
        else:
            logger.warning("Uncertain Telegram delivery for the halftime alert of %s. It will not be repeated.", match.title)


async def poll_once(session, config: RuntimeConfig, db: sqlite3.Connection, send_text,
                    health: ApiHealth, now: datetime, auto_seller=None) -> None:
    """Fetch markets and books, send alerts and record the bids the daily report tracks.

    A qualifying token is claimed in SQLite before delivery. An explicit failure
    releases the claim for retry; uncertain delivery retains it to avoid duplicates.
    """
    halftime: dict[str, HalftimeMatch] = {}
    try:
        markets, books = await fetch_market_books(session, config, health, now, halftime)
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError, ValueError) as exc:
        health.poll_failed(exc)
        return
    if books_incomplete(markets, books):
        # A reply that is mostly empty is not a finished poll: the watchdog keeps counting, so a feed that
        # answers but sends (almost) no order books is reported instead of looking healthy.
        detail = f"only {len(books)} order books for {len(markets)} markets"
        logger.warning("Incomplete poll: %s", detail, extra=health.fail(DEP_BOOKS, detail))
    else:
        health.poll_ok()
    if auto_seller is not None:
        auto_seller.note_markets(markets)  # so a position on a market that has not alerted yet is still covered

    logger.info("Polled %d live Under markets, received %d order books", len(markets), len(books))
    try:
        await send_halftime_alerts(session, db, send_text, halftime, now)
    except Exception:  # a halftime problem must never stop the Under alerts of the same poll
        logger.exception("Halftime alerts failed")
    for token, market in markets.items():
        if market.league not in config.active_leagues:
            continue
        price = lowest_ask(books.get(token, {}))
        threshold = config.get_under_threshold(market.league, market.line)
        if price is None or price > threshold:
            continue

        # Commit the claim and rotate the button before sending. An ambiguous
        # delivery keeps the claim, since Telegram may already have sent it.
        button_id = uuid4().hex
        cooldown = config.alert_cooldown_minutes
        with db:
            first_alert = db.execute("INSERT OR IGNORE INTO alerted VALUES (?)", (token,)).rowcount
            previous_rearm = None
            if not first_alert:
                previous_rearm = db.execute("""
                    SELECT button_id, cooldown_minutes, due_at FROM alert_rearms
                    WHERE token_id = ? AND due_at <= ?
                """, (token, now.timestamp())).fetchone()
                if previous_rearm is None:
                    continue
            db.execute("INSERT OR REPLACE INTO alert_rearms VALUES (?, ?, ?, NULL)",
                       (token, button_id, cooldown))

        message = (
            f"🚨 <b>LIVE UNDER PRICE ALERT</b>\n\n"
            f"⚽ <b>{html.escape(clean_title(market.title))}</b>\n"
            f"🏆 {html.escape(market.league)}\n"
            f"📊 Under {market.line:g} goals\n"
            f"💰 Lowest ask: {price * 100:g}¢ · Limit: {threshold * 100:g}¢\n"
        )
        # Fair Value is switched off (commented out).
        # if config.fair_value_enabled:
        #     fair_value = estimate_fair_value(market, markets, books)
        #     if fair_value is None:
        #         message += "📈 Fair Value: unavailable\n"
        #     else:
        #         if math.isclose(price, fair_value, rel_tol=0, abs_tol=1e-9):
        #             indicator = "➖"
        #         else:
        #             indicator = "🟢⬆️" if price < fair_value else "❌"
        #         message += f"📈 Fair Value: {fair_value * 100:.1f}¢ vs ask: {price * 100:g}¢ {indicator}\n"
        match_details = []
        if market.score:
            match_details.append(f"🎯 Score: {html.escape(market.score)}")
        if market.elapsed:
            match_details.append(f"⏱ Match time: {html.escape(market.elapsed)}")
        if match_details:
            message += " · ".join(match_details) + "\n"
        message += f"🔗 https://polymarket.com/event/{html.escape(market.slug)}"
        markup = {"inline_keyboard": [[{
            "text": f"🔁 Rearm in {cooldown} min",
            "callback_data": f"rearm_alert:{button_id}",
            "style": "primary",  # blue; turns green once tapped (bot_ui.cb_rearm_alert)
        }]]}
        delivered = await send_text(message, reply_markup=markup)
        if delivered is not False:
            goals, ladder_prices = None, None
            if market.ladder:
                try:
                    # Polymarket's score lags behind goals, so the goals so far come from the totals ladder.
                    goals, ladder_prices = await goals_from_ladder(session, market.ladder)
                except Exception as exc:  # the alert is already sent: never lose its log row over this
                    logger.warning("Could not infer the goals for %s: %s", market.title, exc)
            record_alert(db, token, market, price, now, goals, ladder_prices, books.get(token))
            start_shadow_evaluation(session, db, token, market, price, now, goals)
        if delivered:
            logger.info("Alert sent for %s, Under %g at %g¢", market.title, market.line, price * 100)
        elif delivered is False:
            with db:
                if previous_rearm is None:
                    db.execute("DELETE FROM alert_rearms WHERE token_id = ?", (token,))
                    db.execute("DELETE FROM alerted WHERE token_id = ?", (token,))
                else:
                    db.execute("UPDATE alert_rearms SET button_id = ?, cooldown_minutes = ?, due_at = ? WHERE token_id = ?",
                               (*previous_rearm, token))
        else:
            logger.warning("Uncertain Telegram delivery for %s, Under %g. Alert will be skipped on future polls.",
                           market.title, market.line)

    # After this poll's alerts are logged, so an alert's own poll counts toward its peak.
    bids = {token: bid for token in markets if (bid := highest_bid(books.get(token, {}))) is not None}
    record_peak_bids(db, bids, now)


async def fetch_market_books(session, config, health, now, halftime=None):
    """Fetch complete market discovery and order books, or raise on failure.

    A dict passed as halftime is filled with the goalless halftimes of the same scan.
    """
    dependency = DEP_GAMMA
    try:
        markets = await fetch_live_markets(session, config, now, halftime)
        if config.active_leagues or (halftime is not None and config.halftime_leagues):
            health.ok(DEP_GAMMA, f"{len(markets)} live Under markets")
        dependency = DEP_BOOKS
        books = await fetch_order_books(session, list(markets))
        if markets:
            health.ok(DEP_BOOKS, f"{len(books)} books")
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError, ValueError) as exc:
        detail = f"{type(exc).__name__}: {exc}"
        logger.error("%s poll failed: %s", dependency, detail,
                     extra=health.fail(dependency, detail, exc=exc))
        raise
    return markets, books


async def fetch_ui_markets(session, config, health):
    now = datetime.now(timezone.utc)
    markets, books = await fetch_market_books(session, config, health, now)
    return {"at": datetime.now(timezone.utc), "markets": [
        (market, lowest_ask(books.get(token, {}))) for token, market in markets.items()
    ]}


async def run_polls(session, config, db, send_text, health, auto_seller=None):
    """Poll on POLL_INTERVAL_SECONDS boundaries inside the saved local-time monitoring window."""
    while True:
        now = datetime.now(timezone.utc)
        if config.monitoring_active(now):
            local = now.astimezone(ZoneInfo(config.monitor_timezone))
            hour, minute = map(int, config.monitor_end.split(":"))
            close = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if close <= local:
                close = (local + timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)
            seconds = (close.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds()
            try:
                await asyncio.wait_for(poll_once(session, config, db, send_text, health, now, auto_seller), max(0, seconds))
            except asyncio.TimeoutError:
                logger.info("Polling window closed during the final poll")
        if health.rate_limited_polls:
            # Polymarket is refusing requests: ease off for a while instead of adding to the load every 10 s.
            await asyncio.sleep(health.poll_delay(POLL_INTERVAL_SECONDS))
        else:
            await asyncio.sleep(POLL_INTERVAL_SECONDS - time.time() % POLL_INTERVAL_SECONDS)


async def run_watchdog(config, health, send_text, check_seconds: float = 30) -> None:
    """Report a silent stall: no finished poll for POLL_WATCHDOG_SECONDS during the monitoring hours.

    Failing upstream calls are reported on their own only after a long outage; this notices a loop that
    stopped (or never finished a poll) soon, and says when polling is back.
    """
    active_since, alerted = None, False
    while True:
        now = datetime.now(timezone.utc)
        if config.monitoring_active(now):
            if active_since is None:
                active_since = now.timestamp()
            quiet_since = max(health.last_poll_ok or 0, active_since)
            silent = now.timestamp() - quiet_since
            if not alerted and silent >= POLL_WATCHDOG_SECONDS:
                alerted = True
                minutes = int(silent // 60)
                await send_text(f"⚠️ <b>Polling stopped</b>\n\nNo complete poll has finished for {minutes} min during the monitoring "
                                f"hours, so no alerts can be sent. Check <b>Status → API Health</b>.")
            elif alerted and silent < POLL_WATCHDOG_SECONDS:
                alerted = False
                await send_text("✅ <b>Polling is back</b>")
        else:
            active_since, alerted = None, False
        await asyncio.sleep(check_seconds)


async def main():
    """Own the HTTP session, SQLite connection and concurrent long-running tasks."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required")
    int(TELEGRAM_CHAT_ID)
    config = RuntimeConfig()
    health = ApiHealth()
    error_queue = asyncio.Queue(maxsize=100)
    logging.getLogger().addHandler(ErrorAlertHandler(error_queue))
    logger.info("Starting live Under monitor, active from %s to %s (%s)",
                config.monitor_start, config.monitor_end, config.monitor_timezone)

    history = Path(config.filepath).with_name("live_under_alerts.sqlite3")
    with closing(sqlite3.connect(history)) as db:
        prepare_alert_history(db)
        config.use_league_tags(db)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            telegram = TelegramSender(session, health)
            send_alert = partial(telegram.send_text, report_uncertain=True)
            diagnostics = MarketDiagnostics(session, config, db)
            auto_seller = await create_auto_seller(config, db, session, send_alert)
            if auto_seller is None and config.auto_sell_enabled:
                logger.error("Auto stop loss is switched on but not configured, so it is not selling. "
                             "Set SOCCER_SELL_PRIVATE_KEY and SOCCER_SELL_WALLET_ADDRESS in .env and restart.")
            # NBA sell orders use the same wallet and key as the stop loss.
            nba_seller = None if auto_seller is None else NbaSeller(
                config, db, auto_seller.broker, PolymarketGames(session), send_alert, wallet=auto_seller.wallet,
                setup_problems=auto_seller.setup_problems)
            if nba_seller is None and config.nba_sell_enabled:
                logger.error("NBA sell orders are switched on but no selling wallet is configured, so none will be placed.")
            tasks = asyncio.gather(
                run_polls(session, config, db, send_alert, health, auto_seller),
                *([run_auto_sell(auto_seller), run_auto_sell_watchdog(auto_seller)] if auto_seller else []),
                *([run_nba_sell(nba_seller)] if nba_seller else []),
                run_daily_reports(session, config, db, send_alert),
                run_outcome_refresh(session, db),
                run_watchdog(config, health, send_alert),
                error_alert_loop(telegram, error_queue),
                start_bot_polling(
                    TELEGRAM_BOT_TOKEN, config, TELEGRAM_CHAT_ID, health,
                    notification_sender=send_alert,
                    live_market_fetcher=partial(fetch_ui_markets, session, config, health),
                    alert_rearmer=partial(schedule_rearm, db),
                    diagnostics=diagnostics,
                    history_db=db,
                    refresh_outcomes=partial(refresh_outcomes, session, db),
                    seller=auto_seller,
                    nba=nba_seller,
                ),
            )
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, tasks.cancel)
            try:
                await tasks
            except asyncio.CancelledError:
                logger.info("Live Under monitor stopped")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(name)s - %(levelname)s - %(message)s")
    asyncio.run(main())
