"""Poll live full-game Under markets and send initial and manually rearmed alerts.

Alert claims, rearms and the daily report's alert log (including the highest bid seen
after each alert) live in one SQLite file beside the config. Prices are fractions of a dollar internally; the control panel accepts cents.
"""

import asyncio
import html
import json
import logging
import math
import re
import signal
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import aiohttp

from bot_ui import start_bot_polling
from common import (
    DEP_BOOKS,
    DEP_GAMMA,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    ApiHealth,
    ErrorAlertHandler,
    TelegramSender,
    error_alert_loop,
    parse_game_total_line,
)
from config_manager import RuntimeConfig, UNDER_DEFAULT_THRESHOLDS
from daily_report import clean_title, prepare_report_tables, record_alert, record_peak_bids, run_daily_reports

logger = logging.getLogger("LiveUnderMonitor")
EVENTS_URL = "https://gamma-api.polymarket.com/events/keyset"
BOOKS_URL = "https://clob.polymarket.com/books"
MAX_MATCH_AGE = timedelta(hours=4)
# Gamma leaves "live" unset on some leagues' sub-events (e.g. Israel Premier League and
# DFB-Pokal "-more-markets", where the Under lines are). Such an event counts as live
# only if its main event is not finished and it kicked off at most this long ago.
NO_LIVE_FLAG_MAX_AGE = timedelta(hours=2)
POLL_INTERVAL_SECONDS = 15
MAX_FAIR_VALUE_SPREAD = 0.10


@dataclass(frozen=True)
class UnderMarket:
    """Metadata needed to display and evaluate one Under outcome token."""
    league: str
    line: float
    title: str
    slug: str
    score: str
    # Identifies the market at Polymarket; the daily report looks up its outcome by it.
    condition_id: str = ""
    elapsed: str = ""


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


def main_event(slug: str, events_by_slug: dict) -> dict:
    """Return the main event of a sub-event slug, or {} when it is not in the scan."""
    prefix = slug
    while "-" in prefix:
        prefix = prefix.rsplit("-", 1)[0]
        if prefix in events_by_slug:
            return events_by_slug[prefix]
    return {}


async def fetch_live_markets(session, config: RuntimeConfig, now: datetime) -> dict[str, UnderMarket]:
    """Return eligible live Under markets keyed by token ID, following Gamma cursors.

    Only enabled leagues, recent live events, open full-game totals and configured
    Under lines qualify. A failed page raises so callers do not treat a partial scan
    as a complete snapshot.
    """
    if not config.active_leagues:
        return {}

    now = now.astimezone(timezone.utc)
    earliest = now - MAX_MATCH_AGE
    params = {
        "closed": "false",
        "tag_slug": "soccer",
        "limit": "100",
        "start_time_min": earliest.isoformat(timespec="seconds"),
        "start_time_max": now.isoformat(timespec="seconds"),
    }
    events = []
    while True:
        async with session.get(EVENTS_URL, params=params) as response:
            response.raise_for_status()
            page = await response.json()
        events.extend(page["events"])

        cursor = page.get("next_cursor")
        if not cursor:
            break
        if cursor == params.get("after_cursor"):
            raise ValueError("Polymarket repeated the events page cursor")
        params["after_cursor"] = cursor

    # A match's main event has the plain slug; its sub-events add a suffix such as
    # "-more-markets".
    events_by_slug = {event.get("slug"): event for event in events}
    markets = {}
    for event in events:
        if event.get("ended") is True:
            continue
        try:
            kickoff = datetime.fromisoformat(event["startTime"].replace("Z", "+00:00"))
            if not earliest <= kickoff <= now:
                continue
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        elapsed = event.get("elapsed")
        if event.get("live") is None:
            main = main_event(event.get("slug") or "", events_by_slug)
            if main.get("live") is False or main.get("ended") is True or now - kickoff > NO_LIVE_FLAG_MAX_AGE:
                continue
            elapsed = elapsed or main.get("elapsed")
        elif event.get("live") is not True:
            continue

        league = next((name for tag in event.get("tags", [])
                       if (name := config.match_league_name(tag.get("label") or ""))), "")
        if league not in config.active_leagues:
            continue

        for market in event.get("markets", []):
            if (market.get("sportsMarketType") != "totals" or market.get("closed") is True
                    or market.get("acceptingOrders") is not True):
                continue
            line = parse_game_total_line(market.get("question") or "")
            if line not in UNDER_DEFAULT_THRESHOLDS:
                continue
            try:
                outcomes = market["outcomes"]
                tokens = market["clobTokenIds"]
                if isinstance(outcomes, str):
                    outcomes = json.loads(outcomes)
                if isinstance(tokens, str):
                    tokens = json.loads(tokens)
                if not isinstance(tokens, list) or not isinstance(outcomes, list) or len(tokens) != len(outcomes):
                    continue
                token = tokens[outcomes.index("Under")]
                if not isinstance(token, str) or not token:
                    continue
            except (KeyError, ValueError):
                continue

            markets[token] = UnderMarket(league, line, event["title"], event["slug"], str(event.get("score") or ""),
                                         str(market.get("conditionId") or ""),
                                         elapsed=str(elapsed or "").strip())
    return markets


def lowest_ask(book) -> float | None:
    """Return the lowest valid positive-size ask, or None for an empty book."""
    prices = []
    for ask in book.get("asks") or []:
        try:
            price = float(ask["price"])
            if 0 < price <= 1 and float(ask["size"]) > 0:
                prices.append(price)
        except (KeyError, TypeError, ValueError):
            continue
    return min(prices, default=None)


def highest_bid(book) -> float | None:
    """Return the highest valid positive-size bid, or None when nobody is bidding."""
    prices = []
    for bid in book.get("bids") or []:
        try:
            price = float(bid["price"])
            if 0 < price <= 1 and float(bid["size"]) > 0:
                prices.append(price)
        except (KeyError, TypeError, ValueError):
            continue
    return max(prices, default=None)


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


async def poll_once(session, config: RuntimeConfig, db: sqlite3.Connection, send_text,
                    health: ApiHealth, now: datetime, snapshot=None) -> None:
    """Fetch markets and books, update the optional UI snapshot, and send alerts.

    A qualifying token is claimed in SQLite before delivery. An explicit failure
    releases the claim for retry; uncertain delivery retains it to avoid duplicates.
    Failed discovery/book requests leave the previous successful snapshot intact.
    """
    try:
        markets, books = await fetch_market_books(session, config, health, now)
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError, ValueError):
        return

    logger.info("Polled %d live Under markets, received %d order books", len(markets), len(books))
    if snapshot is not None:
        snapshot["at"] = now
        snapshot["markets"] = [(market, lowest_ask(books.get(token, {}))) for token, market in markets.items()]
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
        if config.fair_value_enabled:
            fair_value = estimate_fair_value(market, markets, books)
            if fair_value is None:
                message += "📈 Fair Value: unavailable\n"
            else:
                if math.isclose(price, fair_value, rel_tol=0, abs_tol=1e-9):
                    indicator = "➖"
                else:
                    indicator = "🟢⬆️" if price < fair_value else "❌"
                message += f"📈 Fair Value: {fair_value * 100:.1f}¢ vs ask: {price * 100:g}¢ {indicator}\n"
        match_details = []
        if market.score:
            match_details.append(f"🎯 Score: {html.escape(market.score)}")
        if market.elapsed:
            match_details.append(f"⏱ Match time: {html.escape(market.elapsed)}")
        if match_details:
            message += " · ".join(match_details) + "\n"
        message += f"🔗 https://polymarket.com/event/{html.escape(market.slug)}"
        markup = {"inline_keyboard": [[{
            "text": f"Rearm in {cooldown} min",
            "callback_data": f"rearm_alert:{button_id}",
        }]]}
        delivered = await send_text(message, reply_markup=markup)
        if delivered is not False:
            record_alert(db, token, market, price, now)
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


async def fetch_market_books(session, config, health, now):
    """Fetch complete market discovery and order books, or raise on failure."""
    dependency = DEP_GAMMA
    try:
        markets = await fetch_live_markets(session, config, now)
        if config.active_leagues:
            health.ok(DEP_GAMMA, f"{len(markets)} live Under markets")
        dependency = DEP_BOOKS
        tokens = list(markets)
        books = {}
        for start in range(0, len(tokens), 100):
            batch = tokens[start:start + 100]
            async with session.post(BOOKS_URL, json=[{"token_id": token} for token in batch]) as response:
                response.raise_for_status()
                books.update((book["asset_id"], book) for book in await response.json())
        if tokens:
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


async def run_polls(session, config, db, send_text, health, snapshot=None):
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
                await asyncio.wait_for(poll_once(session, config, db, send_text, health, now, snapshot), max(0, seconds))
            except asyncio.TimeoutError:
                logger.info("Polling window closed during the final poll")
        await asyncio.sleep(POLL_INTERVAL_SECONDS - time.time() % POLL_INTERVAL_SECONDS)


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
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            telegram = TelegramSender(session, health)
            send_alert = partial(telegram.send_text, report_uncertain=True)
            snapshot = {}
            tasks = asyncio.gather(
                run_polls(session, config, db, send_alert, health, snapshot),
                run_daily_reports(session, config, db, send_alert),
                error_alert_loop(telegram, error_queue),
                start_bot_polling(
                    TELEGRAM_BOT_TOKEN, config, TELEGRAM_CHAT_ID, health, snapshot,
                    notification_sender=send_alert,
                    live_market_fetcher=partial(fetch_ui_markets, session, config, health),
                    alert_rearmer=partial(schedule_rearm, db),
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
