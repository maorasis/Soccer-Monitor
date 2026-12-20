"""Shared discovery and market eligibility for alerts and on-demand diagnostics."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from common import parse_game_total_line
from goal_inference import book_price, infer_goals, whole_game_line
from config_manager import RuntimeConfig, UNDER_DEFAULT_THRESHOLDS

GAMMA_URL = "https://gamma-api.polymarket.com"
EVENTS_URL = f"{GAMMA_URL}/events/keyset"
BOOKS_URL = "https://clob.polymarket.com/books"
MAX_MATCH_AGE = timedelta(hours=4)
# The live monitor polls on these boundaries; the status menu shows it.
POLL_INTERVAL_SECONDS = 10
# Gamma leaves "live" unset on some leagues' sub-events (e.g. Israel Premier League and
# DFB-Pokal "-more-markets", where the Under lines are). Such an event counts as live
# only if its main event is not finished and it kicked off at most this long ago.
NO_LIVE_FLAG_MAX_AGE = timedelta(hours=2)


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
    # (line, Under token) of every whole-game total of the match, whatever its state: the ladder the
    # goals so far are inferred from (goal_inference). Empty when the event lists none.
    ladder: tuple = ()
    # Kickoff as a unix time (0 when unknown): the shadow engine reads the pre-game prices up to it.
    kickoff: float = 0.0


@dataclass(frozen=True)
class HalftimeMatch:
    """A live match at halftime with no goals, in a league whose 0-0 halftime alert is on."""
    league: str
    title: str
    slug: str
    score: str
    elapsed: str
    # (line, Under token) of the match's totals, to double-check the goalless score (Polymarket's score lags).
    ladder: tuple = ()
    # (condition ID, Over token) of the match's whole-game O/U 0.5 market, or () when it lists none: what the
    # halftime log prices and later looks the result up by.
    over: tuple = ()


# Polymarket marks the break with period "HT" (and an empty elapsed), on the main event and on every sub-event of
# the match; read from the live API: 1H/2H while playing, HT at halftime, VFT when finished.
HALFTIME_PERIOD = "HT"
# A real half-time break comes about an hour after kickoff (even with delays); an extra-time break labelled
# the same way comes two hours after it, and is not a 0-0 halftime.
HALFTIME_MAX_KICKOFF_AGE = timedelta(minutes=90)
_GOALLESS = re.compile(r"\s*0\s*[-–:]\s*0\s*")


def over_half_market(event: dict) -> tuple:
    """(condition ID, Over token) of an event's whole-game O/U 0.5 market, or () when it has none."""
    for market in event.get("markets") or []:
        if market.get("sportsMarketType") != "totals" or whole_game_line(market.get("question") or "") != 0.5:
            continue
        try:
            outcomes, tokens = market["outcomes"], market["clobTokenIds"]
            if isinstance(outcomes, str):
                outcomes = json.loads(outcomes)
            if isinstance(tokens, str):
                tokens = json.loads(tokens)
            token = tokens[outcomes.index("Over")]
        except (KeyError, ValueError, IndexError, TypeError):
            continue
        if isinstance(token, str) and token:
            return str(market.get("conditionId") or ""), token
    return ()


def halftime_match(event: dict, parent: dict, league: str) -> HalftimeMatch | None:
    """The goalless halftime an event shows, or None. Needs period "HT" and a 0-0 score, both
    read from the event or else its main event."""
    period = str(event.get("period") or parent.get("period") or "").strip().upper()
    score = str(event.get("score") or parent.get("score") or "").strip()
    if period != HALFTIME_PERIOD or not _GOALLESS.fullmatch(score):
        return None
    slug = parent.get("slug") or event.get("slug") or ""
    if not slug:
        return None
    title = parent.get("title") or event.get("title") or ""
    return HalftimeMatch(league, title, slug, score, "HT", under_ladder(event), over_half_market(event))


def main_event(slug: str, events_by_slug: dict) -> dict:
    """Return the main event of a sub-event slug, or {} when it is not in the scan."""
    prefix = slug
    while "-" in prefix:
        prefix = prefix.rsplit("-", 1)[0]
        if prefix in events_by_slug:
            return events_by_slug[prefix]
    return {}


async def fetch_events(session, params: dict) -> list[dict]:
    """Read a complete set of Gamma results or raise on an incomplete scan."""
    params = dict(params)
    seen_cursors = set()
    events = []
    while True:
        async with session.get(EVENTS_URL, params=params) as response:
            response.raise_for_status()
            page = await response.json()
        events.extend(page["events"])

        cursor = page.get("next_cursor")
        if not cursor:
            break
        if cursor in seen_cursors:
            raise ValueError("Polymarket repeated the events page cursor")
        seen_cursors.add(cursor)
        params["after_cursor"] = cursor
    return events


def event_live_status(event: dict, parent: dict, now: datetime) -> tuple[str, str]:
    """Return the scan's live rejection reason and elapsed match time."""
    if event.get("ended") is True:
        return "The event has ended.", ""
    try:
        kickoff = datetime.fromisoformat(event["startTime"].replace("Z", "+00:00"))
        if not now - MAX_MATCH_AGE <= kickoff <= now:
            return "Kickoff is outside the scan's live window.", ""
    except (AttributeError, KeyError, TypeError, ValueError):
        return "The event has no valid kickoff time.", ""

    elapsed = event.get("elapsed")
    if event.get("live") is None:
        if parent.get("ended") is True or parent.get("live") is False or now - kickoff > NO_LIVE_FLAG_MAX_AGE:
            return "The event could not be verified as live.", ""
        elapsed = elapsed or parent.get("elapsed")
    elif event.get("live") is not True:
        return "The event is not marked live.", ""
    return "", str(elapsed or "").strip()


def event_league(event: dict, config: RuntimeConfig) -> str:
    return next((name for tag in event.get("tags") or []
                 if (name := config.match_league_name(tag.get("label") or ""))), "")


def under_market(market: dict) -> tuple[float | None, str, str]:
    """Return the parsed line, Under token and any market-level rejection reason."""
    if market.get("sportsMarketType") != "totals":
        return None, "", "This is not a totals market."
    line = parse_game_total_line(market.get("question") or "")
    if line not in UNDER_DEFAULT_THRESHOLDS:
        return line, "", "This is not a supported full-game Under line."
    try:
        outcomes = market["outcomes"]
        tokens = market["clobTokenIds"]
        if isinstance(outcomes, str):
            outcomes = json.loads(outcomes)
        if isinstance(tokens, str):
            tokens = json.loads(tokens)
        if not isinstance(tokens, list) or not isinstance(outcomes, list) or len(tokens) != len(outcomes):
            raise ValueError("Invalid market outcomes or tokens")
        token = tokens[outcomes.index("Under")]
        if not isinstance(token, str) or not token:
            raise ValueError("Missing Under token")
    except (KeyError, ValueError):
        return line, "", "The market has no usable Under token."
    if market.get("closed") is True or market.get("acceptingOrders") is not True:
        return line, token, "The market is not accepting orders."
    return line, token, ""


def under_ladder(event: dict) -> tuple:
    """Return (line, Under token) for every whole-game total of an event, lowest line first."""
    ladder = {}
    for market in event.get("markets") or []:
        if market.get("sportsMarketType") != "totals":
            continue
        line = parse_game_total_line(market.get("question") or "")
        try:
            outcomes, tokens = market["outcomes"], market["clobTokenIds"]
            if isinstance(outcomes, str):
                outcomes = json.loads(outcomes)
            if isinstance(tokens, str):
                tokens = json.loads(tokens)
            token = tokens[outcomes.index("Under")]
        except (KeyError, ValueError, IndexError, TypeError):
            continue
        if line is not None and isinstance(token, str) and token:
            ladder[line] = token
    return tuple(sorted(ladder.items()))


async def fetch_live_markets(session, config: RuntimeConfig, now: datetime,
                             halftime: dict | None = None) -> dict[str, UnderMarket]:
    """Return eligible live Under markets keyed by token ID.

    When a dict is given, it also receives the goalless halftimes of the leagues in
    config.halftime_leagues, keyed by match slug, from the same scan.
    """
    if not config.active_leagues and not (halftime is not None and config.halftime_leagues):
        return {}

    now = now.astimezone(timezone.utc)
    events = await fetch_events(session, {
        "closed": "false",
        "tag_slug": "soccer",
        "limit": "100",
        "start_time_min": (now - MAX_MATCH_AGE).isoformat(timespec="seconds"),
        "start_time_max": now.isoformat(timespec="seconds"),
    })
    events_by_slug = {event.get("slug"): event for event in events}
    markets = {}
    for event in events:
        reason, elapsed = event_live_status(event, main_event(event.get("slug") or "", events_by_slug), now)
        if reason:
            continue
        parent = main_event(event.get("slug") or "", events_by_slug)
        kickoff_time = datetime.fromisoformat(event["startTime"].replace("Z", "+00:00"))  # validated above
        league = event_league(event, config)
        halftime_league = league or event_league(parent, config)
        if halftime is not None and halftime_league in config.halftime_leagues:
            match = None if now - kickoff_time > HALFTIME_MAX_KICKOFF_AGE else halftime_match(event, parent, halftime_league)
            # A match's main event and its sub-events are one match: keep the one that has the totals ladder.
            if match and (match.slug not in halftime or
                          (bool(match.over), bool(match.ladder)) > (bool(halftime[match.slug].over), bool(halftime[match.slug].ladder))):
                halftime[match.slug] = match
        if league not in config.active_leagues:
            continue
        ladder = under_ladder(event)
        kickoff = kickoff_time.timestamp()

        for market in event.get("markets") or []:
            line, token, reason = under_market(market)
            if reason:
                continue
            markets[token] = UnderMarket(league, line, event["title"], event["slug"], str(event.get("score") or ""),
                                         str(market.get("conditionId") or ""), elapsed=elapsed, ladder=ladder, kickoff=kickoff)
    return markets


async def fetch_order_books(session, tokens: list[str]) -> dict:
    books = {}
    for start in range(0, len(tokens), 100):
        batch = tokens[start:start + 100]
        async with session.post(BOOKS_URL, json=[{"token_id": token} for token in batch]) as response:
            response.raise_for_status()
            books.update((book["asset_id"], book) for book in await response.json())
    return books


def valid_prices(levels) -> list[float]:
    """Prices of the order-book levels with a price in (0, 1] and a positive size; malformed levels are skipped."""
    prices = []
    for level in levels or []:
        try:
            price = float(level["price"])
            if 0 < price <= 1 and float(level["size"]) > 0:
                prices.append(price)
        except (KeyError, TypeError, ValueError):
            continue
    return prices


def lowest_ask(book) -> float | None:
    """Return the lowest valid positive-size ask, or None for an empty book."""
    return min(valid_prices(book.get("asks")), default=None)


def highest_bid(book) -> float | None:
    """Return the highest valid positive-size bid, or None when nobody is bidding."""
    return max(valid_prices(book.get("bids")), default=None)


async def goals_from_ladder(session, ladder: tuple) -> tuple[object, dict]:
    """Read the ladder's order books and return (GoalEstimate, {line: Under price}) for the match so far."""
    books = await fetch_order_books(session, [token for _, token in ladder])
    prices = {}
    for line, token in ladder:
        book = books.get(token)
        prices[line] = book_price(highest_bid(book), lowest_ask(book)) if book else None
    return infer_goals(prices), prices
