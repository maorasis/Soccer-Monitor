"""Record delivered alerts and send a once-a-day summary of their outcomes.

A report for a calendar day (in the configured monitoring timezone) is sent the next
morning at REPORT_TIME, and only when at least one alert was delivered that day. The
Telegram menu can switch the report off; alerts are still recorded while it is off, and
switching it back on before the next morning's run sends the report for the previous day.

After the day's totals, alerts are listed grouped by league, then by match.

Outcomes come from Polymarket's CLOB market endpoint, which marks the winning token once
a market resolves.

The monitor also stores the highest best bid seen after each alert while the market was
live. The report shows the best price inside the 92–95¢ sell window that bid allowed,
or ✗ when it never reached the window. Bids are sampled once per poll, so a
spike between polls can be missed.

An alert is a win (✅) when its Under won, or when its bid reached the 92–95¢ sell window
(🎯): a sell there locks in the profit even if the match then goes Over. A won Under never
shows ✗, since its price must have passed the window on the way to 100¢ even if no poll
caught it. Only a lost Under whose bid never reached the window counts as ❌, and it
shows no ✗ either, since ❌ already says so: ✗ appears only on pending alerts.

Next to 🎯 the report shows how many minutes after the alert a poll first saw the bid
reach the window. A rearmed market stays one line (its first alert), with no mark, and
counts once in the stats. The bottom of the report gives the win rates of the last 7 days
(overall and by line) and by alert price; pending alerts are left out of them.
"""

import asyncio
import re
import html
import json
import logging
import math
import re
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp

from config_manager import SUPPORTED_LEAGUES

logger = logging.getLogger("DailyReport")

CLOB_MARKET_URL = "https://clob.polymarket.com/markets/{}"
GAMMA_MARKET_URL = "https://gamma-api.polymarket.com/markets?condition_ids={}&closed=true"
REPORT_TIME = time(9, 0)
# If outcomes cannot be fetched, keep retrying until this local time, then send the
# report with those alerts marked as pending rather than not at all.
REPORT_DEADLINE = time(10, 0)
CHECK_INTERVAL_SECONDS = 60
# Telegram rejects messages over 4096 characters; list matches until the text nears this.
MAX_MESSAGE_CHARS = 4000
TRUNCATION_RESERVE = 60  # room for the "…and N more" line
MORE_MARKETS_SUFFIX = re.compile(r"\s*-\s*More Markets\s*$", re.IGNORECASE)

WON, LOST = "won", "lost"
# Sell window for exiting before the final whistle. A peak bid at or above the top of
# the window still counts as selling at the top: a limit sell there would have filled.
SELL_TARGET_MIN = 0.92
SELL_TARGET_MAX = 0.95
# Win rates at the bottom of the report cover this many days, ending with the report's day.
STATS_DAYS = 7
# Full-width rule between the match list and the stats; short enough not to wrap on a phone.
STATS_SEPARATOR = "━" * 16
# Alert price groups for the win rate by price: (upper bound in cents, exclusive; label).
ASK_BUCKETS = ((84, "<84¢"), (88, "84–87¢"), (float("inf"), "88¢+"))
# Match-minute groups for the win rate by minute of the alert: (last minute, exclusive upper bound; label).
# Over 0.5 price groups for the halftime statistics: (upper bound in cents, exclusive; label).
HALFTIME_ASK_BUCKETS = ((55, "<55¢"), (65, "55–65¢"), (float("inf"), "65¢+"))
# The 0-0 halftime block of the daily report never takes more than this many characters.
HALFTIME_MAX_CHARS = 1500
MINUTE_BUCKETS = ((31, "0–30'"), (61, "31–60'"), (76, "61–75'"), (float("inf"), "76'+"))


def prepare_report_tables(db: sqlite3.Connection) -> None:
    """Create the alert log and report bookkeeping without touching existing rows."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS alert_log (
            id INTEGER PRIMARY KEY,
            token_id TEXT NOT NULL,
            condition_id TEXT NOT NULL,
            sent_at REAL NOT NULL,
            title TEXT NOT NULL,
            league TEXT NOT NULL,
            line REAL NOT NULL,
            ask REAL NOT NULL,
            outcome TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS alert_log_sent_at ON alert_log (sent_at)")
    db.execute("CREATE INDEX IF NOT EXISTS alert_log_token ON alert_log (token_id)")
    columns = {row[1] for row in db.execute("PRAGMA table_info(alert_log)")}
    if "peak_bid" not in columns:
        # Highest best bid seen from the alert until the market left the live list.
        db.execute("ALTER TABLE alert_log ADD COLUMN peak_bid REAL")
    if "low_bid" not in columns:
        # Lowest best bid seen from the alert until the market left the live list: how far a bet fell on its way.
        db.execute("ALTER TABLE alert_log ADD COLUMN low_bid REAL")
    if "target_at" not in columns:
        # When a poll first saw the bid reach the sell window after the alert.
        db.execute("ALTER TABLE alert_log ADD COLUMN target_at REAL")
    if "elapsed" not in columns:
        # Match time Polymarket showed when the alert was sent, exactly as received.
        # NULL when it was not shown, and for alerts sent before this column existed.
        db.execute("ALTER TABLE alert_log ADD COLUMN elapsed TEXT")
    if "score" not in columns:
        # Score Polymarket showed when the alert was sent, as received. It lags behind goals: see goals_low.
        db.execute("ALTER TABLE alert_log ADD COLUMN score TEXT")
    if "goals_low" not in columns:
        # Goals scored so far that the Under ladder proves (goal_inference), and goals_high the most it allows.
        # Equal values mean the count is exact. NULL when the ladder could not be read, and for older alerts.
        db.execute("ALTER TABLE alert_log ADD COLUMN goals_low INTEGER")
        db.execute("ALTER TABLE alert_log ADD COLUMN goals_high INTEGER")
    if "ladder" not in columns:
        # JSON {line: Under price} the goals were inferred from, kept so the inference can be redone later.
        db.execute("ALTER TABLE alert_log ADD COLUMN ladder TEXT")
    if "match_minute" not in columns:
        # Minute of the match when the alert was sent: Polymarket's clock when it showed one, else the time since the
        # kickoff. Unlike elapsed it is filled for almost every new alert. NULL for older alerts.
        db.execute("ALTER TABLE alert_log ADD COLUMN match_minute REAL")
    if "kickoff" not in columns:
        # Kickoff time (unix seconds) of the match as Polymarket lists it, so the minute can always be recomputed.
        db.execute("ALTER TABLE alert_log ADD COLUMN kickoff REAL")
    if "bid" not in columns:
        # The market's order book top when the alert was sent: best bid and the shares at the best bid and best ask
        # (ask is the alert price). NULL when no book was passed, and for older alerts.
        db.execute("ALTER TABLE alert_log ADD COLUMN bid REAL")
        db.execute("ALTER TABLE alert_log ADD COLUMN bid_size REAL")
        db.execute("ALTER TABLE alert_log ADD COLUMN ask_size REAL")
    if "final_score" not in columns:
        # The final score ("2-1") and its goal total, filled in when the outcome is. NULL until then, and when
        # Polymarket shows no final score for the match.
        db.execute("ALTER TABLE alert_log ADD COLUMN final_score TEXT")
        db.execute("ALTER TABLE alert_log ADD COLUMN final_goals INTEGER")
    # One row per match announced at a goalless halftime: the Over 0.5 price then, and later its result.
    db.execute("""
        CREATE TABLE IF NOT EXISTS halftime_log (
            id INTEGER PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            condition_id TEXT NOT NULL,
            token_id TEXT NOT NULL,
            sent_at REAL NOT NULL,
            title TEXT NOT NULL,
            league TEXT NOT NULL,
            ask REAL,
            bid REAL,
            outcome TEXT
        )
    """)
    db.execute("CREATE TABLE IF NOT EXISTS daily_reports (day TEXT PRIMARY KEY, sent_at REAL NOT NULL)")


def match_minute(market, sent_at: datetime) -> float | None:
    """Minute of the match at `sent_at`: Polymarket's clock when it shows one, else the time since kickoff."""
    found = re.match(r"\s*(\d+)", market.elapsed or "")
    if found:
        return float(found.group(1))
    if market.kickoff:
        return max((sent_at.timestamp() - market.kickoff) / 60, 0.0)
    return None


def book_top(book: dict | None) -> tuple[float | None, float | None, float | None]:
    """(best bid, shares at the best bid, shares at the best ask) of an order book; None for what it does not have."""
    def best(levels, pick):
        valid = []
        for level in levels or []:
            try:
                price, size = float(level["price"]), float(level["size"])
            except (KeyError, TypeError, ValueError):
                continue
            if 0 < price <= 1 and size > 0:
                valid.append((price, size))
        return pick(valid, key=lambda level: level[0]) if valid else None
    if not book:
        return None, None, None
    bid, ask = best(book.get("bids"), max), best(book.get("asks"), min)
    return (bid[0] if bid else None, bid[1] if bid else None, ask[1] if ask else None)


def record_alert(db: sqlite3.Connection, token: str, market, ask: float, sent_at: datetime,
                 goals=None, ladder_prices: dict | None = None, book: dict | None = None) -> None:
    """Log one delivered (or possibly delivered) alert for the daily report.

    goals is the goal_inference.GoalEstimate of the match at that moment and ladder_prices the
    {line: Under price} behind it; both are None when the ladder could not be read. book is the market's
    order book, of which the best bid and the sizes at the top are kept.
    """
    bid, bid_size, ask_size = book_top(book)
    with db:
        db.execute("""
            INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask, elapsed,
                                   score, goals_low, goals_high, ladder, match_minute, kickoff, bid, bid_size, ask_size)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (token, market.condition_id, sent_at.timestamp(), market.title, market.league, market.line, ask,
              market.elapsed or None, market.score or None,
              goals.low if goals else None, goals.high if goals else None,
              json.dumps({str(line): price for line, price in ladder_prices.items()}) if ladder_prices else None,
              match_minute(market, sent_at), market.kickoff or None, bid, bid_size, ask_size))


def record_halftime(db: sqlite3.Connection, match, ask: float | None, bid: float | None, sent_at: datetime) -> None:
    """Log a goalless halftime with the Over 0.5 ask and bid then (None when the book had none)."""
    condition_id, token = match.over or ("", "")
    with db:
        db.execute("""
            INSERT OR IGNORE INTO halftime_log (slug, condition_id, token_id, sent_at, title, league, ask, bid)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (match.slug, condition_id, token, sent_at.timestamp(), match.title, match.league, ask, bid))


def halftime_rows(db: sqlite3.Connection, start: float | None = None, end: float | None = None) -> list[dict]:
    """Logged halftimes sent in [start, end) (all of them by default), oldest first."""
    keys = ("id", "slug", "condition_id", "token_id", "sent_at", "title", "league", "ask", "bid", "outcome")
    rows = db.execute("SELECT " + ", ".join(keys) + " FROM halftime_log WHERE sent_at >= ? AND sent_at < ? ORDER BY sent_at, id",
                      (start if start is not None else 0, end if end is not None else 1e18)).fetchall()
    return [dict(zip(keys, row)) for row in rows]


def record_peak_bids(db: sqlite3.Connection, bids: dict[str, float], now: datetime,
                     max_age: timedelta = timedelta(hours=6)) -> None:
    """Raise the stored peak bid (and lower the stored low bid) of recent unresolved alerts on these tokens.

    Called on every poll with the current best bid per token, so each alert ends up
    with the highest bid seen while its market stayed live after the alert. The first
    poll whose bid reaches the sell window also stamps target_at.

    Most live markets have no such alert, so the tokens that do are looked up first and
    only their rows are written; a poll with none of them writes nothing.
    """
    if not bids:
        return
    newest, oldest = now.timestamp(), (now - max_age).timestamp()
    tracked = {token for (token,) in db.execute("""
        SELECT DISTINCT token_id FROM alert_log
        WHERE sent_at <= ? AND sent_at >= ? AND outcome IS NULL
    """, (newest, oldest))}
    bids = {token: bid for token, bid in bids.items() if token in tracked}
    if not bids:
        return
    with db:
        db.executemany("""
            UPDATE alert_log SET peak_bid = ?
            WHERE token_id = ? AND sent_at <= ? AND sent_at >= ? AND outcome IS NULL
              AND (peak_bid IS NULL OR peak_bid < ?)
        """, [(bid, token, newest, oldest, bid) for token, bid in bids.items()])
        db.executemany("""
            UPDATE alert_log SET low_bid = ?
            WHERE token_id = ? AND sent_at <= ? AND sent_at >= ? AND outcome IS NULL
              AND (low_bid IS NULL OR low_bid > ?)
        """, [(bid, token, newest, oldest, bid) for token, bid in bids.items()])
        db.executemany("""
            UPDATE alert_log SET target_at = ?
            WHERE token_id = ? AND sent_at <= ? AND sent_at >= ? AND outcome IS NULL
              AND target_at IS NULL
        """, [(newest, token, newest, oldest) for token, bid in bids.items() if bid >= SELL_TARGET_MIN])


def day_bounds(day: date, zone: ZoneInfo) -> tuple[float, float]:
    """Return the UTC timestamps of a local calendar day's first and next day's first instant."""
    start = datetime.combine(day, time(0), tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone)
    return start.timestamp(), end.timestamp()


def alerts_for_day(db: sqlite3.Connection, day: date, zone: ZoneInfo, days: int = 1) -> list[dict]:
    """Alerts sent on this local day, or on the `days` local days ending with it.

    A market counts once: rearm follow-ups (later rows of the same token) fold into its
    first alert, which keeps its time and ask, takes the best peak bid and earliest
    target_at of all of them. A follow-up sent
    on a later day than the first alert is not listed on that day.
    """
    start, _ = day_bounds(day - timedelta(days=days - 1), zone)
    _, end = day_bounds(day, zone)
    keys = ("id", "token_id", "condition_id", "sent_at", "title", "league", "line", "ask", "outcome",
            "peak_bid", "target_at", "elapsed")
    rows = db.execute("""
        SELECT a.id, a.token_id, a.condition_id, a.sent_at, a.title, a.league, a.line, a.ask,
               COALESCE(a.outcome, (SELECT MAX(o.outcome) FROM alert_log o WHERE o.token_id = a.token_id)),
               (SELECT MAX(p.peak_bid) FROM alert_log p WHERE p.token_id = a.token_id),
               (SELECT MIN(t.target_at) FROM alert_log t WHERE t.token_id = a.token_id),
               a.elapsed
        FROM alert_log a
        WHERE a.sent_at >= ? AND a.sent_at < ?
          AND NOT EXISTS (SELECT 1 FROM alert_log e WHERE e.token_id = a.token_id
                          AND (e.sent_at < a.sent_at OR (e.sent_at = a.sent_at AND e.id < a.id)))
        ORDER BY a.sent_at, a.id
    """, (start, end)).fetchall()
    return [dict(zip(keys, row)) for row in rows]


def report_due(config, db: sqlite3.Connection, now: datetime) -> date | None:
    """Return the day whose report should be sent now, or None.

    Only the previous local day is considered, from REPORT_TIME onward, so a report
    missed at that time is skipped rather than delivered days later.
    """
    local = now.astimezone(ZoneInfo(config.monitor_timezone))
    if local.time() < REPORT_TIME:
        return None
    day = local.date() - timedelta(days=1)
    if db.execute("SELECT 1 FROM daily_reports WHERE day = ?", (day.isoformat(),)).fetchone():
        return None
    zone = ZoneInfo(config.monitor_timezone)
    if not alerts_for_day(db, day, zone) and not halftime_rows(db, *day_bounds(day, zone)):
        return None
    return day


async def fetch_outcome(session, condition_id: str, token: str) -> str | None:
    """Return WON or LOST once the market has a winning token, otherwise None."""
    async with session.get(CLOB_MARKET_URL.format(condition_id)) as response:
        response.raise_for_status()
        market = await response.json()
    tokens = market.get("tokens") or []
    if not any(item.get("winner") is True for item in tokens):
        return None
    ours = next((item for item in tokens if str(item.get("token_id")) == token), None)
    if ours is None:
        raise ValueError("Resolved market does not list the alerted token")
    return WON if ours.get("winner") is True else LOST


async def fetch_final_score(session, condition_id: str) -> tuple[str, int] | None:
    """("2-1", 3) for a finished match, or None when Polymarket shows no final score (never raises on a bad shape)."""
    async with session.get(GAMMA_MARKET_URL.format(condition_id)) as response:
        response.raise_for_status()
        markets = await response.json()
    event = ((markets or [{}])[0].get("events") or [{}])[0]
    found = re.fullmatch(r"\s*(\d{1,2})\s*[-–:]\s*(\d{1,2})\s*", str(event.get("score") or ""))
    if not found or event.get("ended") is not True:
        return None
    return f"{found.group(1)}-{found.group(2)}", int(found.group(1)) + int(found.group(2))


async def resolve_outcomes(session, db: sqlite3.Connection, alerts: list[dict]) -> bool:
    """Fill in outcomes of unresolved alerts. Return False if any lookup failed."""
    complete = True
    cache: dict[tuple[str, str], str | None] = {}
    for alert in alerts:
        if alert["outcome"] is not None or not alert["condition_id"]:
            continue
        key = (alert["condition_id"], alert["token_id"])
        if key not in cache:
            try:
                cache[key] = await fetch_outcome(session, *key)
            except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError, ValueError) as exc:
                logger.warning("Could not fetch the outcome of %s: %s", alert["title"], type(exc).__name__)
                complete = False
                continue
        alert["outcome"] = cache[key]
        if alert["outcome"] is not None:
            with db:
                # Every row of the token, so rearm follow-ups stop being tracked too.
                db.execute("UPDATE alert_log SET outcome = ? WHERE token_id = ? AND outcome IS NULL",
                           (alert["outcome"], alert["token_id"]))
            try:  # best effort: the final score is research data, never a reason to lose or delay the outcome
                final = await fetch_final_score(session, alert["condition_id"])
            except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError, ValueError, IndexError) as exc:
                logger.warning("Could not fetch the final score of %s: %s", alert["title"], type(exc).__name__)
                final = None
            if final is not None:
                with db:
                    db.execute("UPDATE alert_log SET final_score = ?, final_goals = ? "
                               "WHERE token_id = ? AND final_score IS NULL", (*final, alert["token_id"]))
    return complete


async def resolve_halftime_outcomes(session, db: sqlite3.Connection, rows: list[dict]) -> bool:
    """Fill in the Over 0.5 result of logged halftimes whose market has resolved. False if a lookup failed."""
    complete = True
    for row in rows:
        if row["outcome"] is not None or not row["condition_id"] or not row["token_id"]:
            continue
        try:
            row["outcome"] = await fetch_outcome(session, row["condition_id"], row["token_id"])
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError, ValueError) as exc:
            logger.warning("Could not fetch the Over 0.5 result of %s: %s", row["title"], type(exc).__name__)
            complete = False
            continue
        if row["outcome"] is not None:
            with db:
                db.execute("UPDATE halftime_log SET outcome = ? WHERE id = ?", (row["outcome"], row["id"]))
    return complete


def _cents(value: float) -> str:
    return f"{value * 100:+.1f}".rstrip("0").rstrip(".") + "¢"


def _price(value: float) -> str:
    return f"{round(value * 100, 1):g}¢"


def clean_title(title: str) -> str:
    """Drop Polymarket's " - More Markets" suffix so the match name stays short."""
    return MORE_MARKETS_SUFFIX.sub("", title).strip()


def target_sell_price(peak_bid: float | None) -> float | None:
    """Return the best price inside the sell window the peak bid allowed, or None."""
    if peak_bid is None or peak_bid < SELL_TARGET_MIN:
        return None
    return min(peak_bid, SELL_TARGET_MAX)


def pending_outcome_alerts(db: sqlite3.Connection, now: datetime, days: int = 30) -> list[dict]:
    """One entry per market alerted in the last `days` days whose result is not recorded yet."""
    since = (now - timedelta(days=days)).timestamp()
    rows = db.execute("""
        SELECT token_id, MIN(condition_id), MIN(title) FROM alert_log
        WHERE sent_at >= ? AND condition_id IS NOT NULL AND condition_id != ''
        GROUP BY token_id HAVING MAX(outcome) IS NULL
    """, (since,)).fetchall()
    return [{"token_id": token, "condition_id": condition, "title": title, "outcome": None}
            for token, condition, title in rows]


async def refresh_outcomes(session, db: sqlite3.Connection) -> bool:
    """Record the result of every recent alert whose market has resolved since. False if a lookup failed."""
    now = datetime.now(timezone.utc)
    alerts_complete = await resolve_outcomes(session, db, pending_outcome_alerts(db, now))
    recent = halftime_rows(db, (now - timedelta(days=30)).timestamp())
    return await resolve_halftime_outcomes(session, db, recent) and alerts_complete


OUTCOME_REFRESH_SECONDS = 3600


async def run_outcome_refresh(session, db: sqlite3.Connection) -> None:
    """Resolve pending results every hour, so statistics do not wait for the next daily report."""
    while True:
        try:
            await refresh_outcomes(session, db)
        except Exception:
            logger.exception("Could not refresh alert outcomes")
        await asyncio.sleep(OUTCOME_REFRESH_SECONDS)


def _exit_text(peak_bid: float | None) -> str:
    """The best exit inside the sell window, or ✗ when the bid never reached it."""
    if peak_bid is None:
        return ""  # not tracked: alerts logged before bids were recorded
    sell = target_sell_price(peak_bid)
    if sell is not None:
        return f" · 🎯 {_price(sell)}"
    return " · ✗"


def is_win(alert: dict) -> bool:
    """A win: the Under won, or the bid reached the sell window whatever the outcome."""
    return alert["outcome"] == WON or target_sell_price(alert["peak_bid"]) is not None


def is_loss(alert: dict) -> bool:
    """A loss: the Under lost and the bid never reached the sell window."""
    return alert["outcome"] == LOST and not is_win(alert)


def hold_payoff(alert: dict) -> float:
    """What one share of a decided alert paid when held: 1 if the Under won, else the sell-window price, else 0."""
    if alert["outcome"] == WON:
        return 1.0
    sell = target_sell_price(alert["peak_bid"])
    return sell if sell is not None else 0.0


def minute_of(elapsed) -> int | None:
    """The match minute out of the stored match time ("67:12" -> 67, "45+2:10" -> 45), None if unknown (HT, empty)."""
    found = re.match(r"\s*(\d+)", elapsed or "")
    return int(found.group(1)) if found else None


def load_markets(db: sqlite3.Connection) -> list[dict]:
    """One row per market, as the statistics see it: the first alert's line, league, price and match time,
    and the market's result, highest bid and lowest bid (rearm follow-ups fold into the market)."""
    rows = db.execute("""
        SELECT first.line, first.league, first.ask, merged.outcome, merged.peak_bid, merged.low_bid, first.elapsed
        FROM (SELECT token_id, MAX(outcome) AS outcome, MAX(peak_bid) AS peak_bid, MIN(low_bid) AS low_bid
              FROM alert_log GROUP BY token_id) AS merged
        JOIN alert_log AS first ON first.id = (SELECT MIN(id) FROM alert_log WHERE token_id = merged.token_id)
    """).fetchall()
    return [{"line": line, "league": league or "Unknown", "ask": ask, "outcome": outcome, "peak_bid": peak,
             "low_bid": low, "elapsed": elapsed}
            for line, league, ask, outcome, peak, low, elapsed in rows]


def _group(alerts: list[dict], key) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for alert in alerts:
        groups.setdefault(key(alert), []).append(alert)
    return groups


def _match_minute(elapsed) -> str:
    """The match minute out of the stored match time ("67:12" -> "67'", "45+2:10" -> "45+2'"), or "" if unknown."""
    found = re.match(r"\s*(\d+(?:\+\d+)?)", elapsed or "")
    return f"{found.group(1)}'" if found else ""


def _alert_line(alert: dict, zone: ZoneInfo) -> str:
    sent = datetime.fromtimestamp(alert["sent_at"], timezone.utc).astimezone(zone).strftime("%H:%M")
    sell = target_sell_price(alert["peak_bid"])
    exit_text = _exit_text(alert["peak_bid"])
    if alert["outcome"] == WON:
        result = f"✅ {_cents(1 - alert['ask'])}"
    elif alert["outcome"] == LOST:
        # Went Over: still a win if the bid reached the window, counted as a sell there.
        result = f"✅ {_cents(sell - alert['ask'])}" if sell is not None else f"❌ {_cents(-alert['ask'])}"
    else:
        result = "⏳"
    if alert["outcome"] is not None and sell is None:
        # A won Under passed the window on its way to 100¢ even if no poll caught it,
        # and ❌ already says a lost one never reached it: ✗ is only for pending alerts.
        exit_text = ""
    if sell is not None and alert.get("target_at") is not None:
        # How long after the alert the bid first reached the window.
        minutes = max(0, round((alert["target_at"] - alert["sent_at"]) / 60))
        exit_text += f" (+{minutes} min)"
    minute = _match_minute(alert.get("elapsed"))
    if minute:
        sent += f" ⏱{minute}"  # the match minute when the alert was sent
    return f"{sent} U{alert['line']:g} @ {_price(alert['ask'])} → {result}{exit_text}"


def _rate(alerts: list[dict]) -> str:
    """Win rate of the decided alerts, as "75% (3/4)"."""
    wins = sum(is_win(a) for a in alerts)
    return f"{round(wins / len(alerts) * 100)}% ({wins}/{len(alerts)})"


def _ask_bucket(ask: float) -> int:
    cents = round(ask * 100, 1)
    return next((i for i, (top, _) in enumerate(ASK_BUCKETS) if cents < top), len(ASK_BUCKETS) - 1)


def stats_lines(history: list[dict]) -> list[str]:
    """Win rates over the last STATS_DAYS days: overall, by line and by alert price.

    Pending alerts are left out; an alert counts once it is a win or a loss.
    """
    decided = [a for a in history if is_win(a) or is_loss(a)]
    if not decided:
        return []
    by_line = _group(sorted(decided, key=lambda a: a["line"]), lambda a: f"U{a['line']:g}")
    by_ask = _group(sorted(decided, key=lambda a: a["ask"]), lambda a: ASK_BUCKETS[_ask_bucket(a["ask"])][1])
    medals = _line_medals(by_line)  # 🥇🥈🥉 for the three best Under lines, as in All-Time Statistics
    return [
        "",
        STATS_SEPARATOR,  # same ━ as the league headings, set apart from the match list
        f"📊 <b>Last {STATS_DAYS} days</b>",
        f"Wins: {_rate(decided)}",
        *(f"• {medals.get(line, '')}{line} {_rate(group)}" for line, group in by_line.items()),  # one row per line
        "",
        f"💲 <b>Wins by alert price</b> ({STATS_DAYS} days)",
        *(f"• {html.escape(label)} {_rate(group)}" for label, group in by_ask.items()),
    ]


MEDALS = ("🥇 ", "🥈 ", "🥉 ")


def _line_medals(by_line: dict) -> dict:
    """Medals for the best three Under lines by win rate (🥇 best); lines with the same rate share one.

    No medals when only one line has results: there is nothing to rank.
    """
    if len(by_line) < 2:
        return {}
    rates = {line: sum(is_win(a) for a in group) / len(group) for line, group in by_line.items()}
    ordered = sorted(set(rates.values()), reverse=True)
    return {line: MEDALS[ordered.index(rate)] for line, rate in rates.items() if ordered.index(rate) < len(MEDALS)}


def _minute_bucket(alert: dict) -> int:
    minute = minute_of(alert["elapsed"])
    return next(i for i, (top, _) in enumerate(MINUTE_BUCKETS) if minute < top)


def _profit(alerts: list[dict]) -> str:
    """Average profit per share of the decided alerts, in cents: what holding paid minus the alert price."""
    values = [hold_payoff(a) - a["ask"] for a in alerts if a["ask"] is not None]
    if not values:
        return "n/a"
    return f"{sum(values) / len(values) * 100:+.1f}¢".replace("-", "−")


def _league_rank(group: list[dict]) -> tuple[float, int]:
    """Sort key for a league: the Wilson lower bound (95%) of its win rate, then its alert count.

    The more alerts a rate rests on, the more it counts: 100% from 2 alerts ranks below 80% from 50,
    because the lower bound pulls a small sample toward 50%.
    """
    n = len(group)
    p = sum(is_win(a) for a in group) / n
    z = 1.96
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return ((p + z * z / (2 * n) - margin) / (1 + z * z / n), n)


def _league_label(league: str) -> str:
    """League name with its country flag, when the league is a known one."""
    flag = SUPPORTED_LEAGUES.get(league, {}).get("flag", "")
    return f"{flag} {league}" if flag else league


def _ht_decided(rows: list[dict]) -> list[dict]:
    return [row for row in rows if row["outcome"] in (WON, LOST)]


def _ht_rate(rows: list[dict]) -> str:
    """How often Over 0.5 hit (a goal after the break) among decided halftimes, as "75% (3/4)"."""
    hits = sum(row["outcome"] == WON for row in rows)
    return f"{round(hits / len(rows) * 100)}% ({hits}/{len(rows)})"


def _ht_profit(rows: list[dict]) -> str:
    """Average profit per share of buying Over 0.5 at the halftime ask, in cents; n/a without a priced row."""
    values = [(1.0 if row["outcome"] == WON else 0.0) - row["ask"] for row in rows if row["ask"] is not None]
    if not values:
        return "n/a"
    return f"{sum(values) / len(values) * 100:+.1f}¢".replace("-", "−")


def _ht_line(row: dict, zone: ZoneInfo) -> str:
    sent = datetime.fromtimestamp(row["sent_at"], timezone.utc).astimezone(zone).strftime("%H:%M")
    price = _price(row["ask"]) if row["ask"] is not None else "n/a"
    won = (1.0 if row["outcome"] == WON else 0.0) - (row["ask"] or 0)
    if row["outcome"] is None:
        result = "⏳"
    elif row["ask"] is None:
        result = "✅" if row["outcome"] == WON else "❌"
    else:
        result = f"{'✅' if row['outcome'] == WON else '❌'} {_cents(won)}"
    return f"{sent} · Over 0.5 @ {price} → {result}"


def halftime_lines(rows: list[dict], zone: ZoneInfo) -> list[str]:
    """The daily report's 0-0 halftime block: apart from the Under alerts, grouped by league, then by match."""
    if not rows:
        return []
    decided = _ht_decided(rows)
    head = [STATS_SEPARATOR, f"⏸ <b>0-0 at halftime</b> · {len(rows)} match{'es' if len(rows) != 1 else ''}"]
    if decided:
        head.append(f"Over 0.5 hit: {_ht_rate(decided)} · avg {_ht_profit(decided)}")
    lines = list(head)
    for index, (league, group) in enumerate(_group(rows, lambda r: r["league"] or "Other").items()):
        block = ["", f"━━ 🏆 <b>{html.escape(league)}</b> ━━"]
        for title, matches in _group(group, lambda r: clean_title(r["title"])).items():
            block += [f"<b>{html.escape(title)}</b>"] + [_ht_line(row, zone) for row in matches]
        if len("\n".join(lines + block)) > HALFTIME_MAX_CHARS and index:
            shown = sum(1 for _ in lines if _.startswith("<b>"))
            lines.append(f"…and {len(rows) - shown} more")
            break
        lines += block
    return lines


def halftime_stats_lines(history: list[dict]) -> list[str]:
    """The report's 7-day review of 0-0 halftimes: Over 0.5 hit rate overall, by league and by price.

    Same shape as the Under review above it; undecided halftimes are left out and only counted.
    """
    decided = _ht_decided(history)
    if not decided:
        return []
    by_league = _group(sorted(decided, key=lambda r: r["league"] or ""), lambda r: r["league"] or "Other")
    by_league = dict(sorted(by_league.items(), key=lambda item: _ht_league_rank(item[1]), reverse=True))
    lines = ["", STATS_SEPARATOR, f"⏸ <b>0-0 at halftime · last {STATS_DAYS} days</b>",
             f"Over 0.5 hit: {_ht_rate(decided)} · avg {_ht_profit(decided)}"]
    lines += [f"• {html.escape(_league_label(league))}: {_ht_rate(group)} · {_ht_profit(group)}" for league, group in by_league.items()]
    priced = sorted((r for r in decided if r["ask"] is not None), key=lambda r: r["ask"])
    by_price = _group(priced, lambda r: next(label for top, label in HALFTIME_ASK_BUCKETS if r["ask"] * 100 < top))
    if by_price:
        lines += ["", f"💲 <b>Over 0.5 hit by price</b> ({STATS_DAYS} days)"]
        lines += [f"• {html.escape(label)}: {_ht_rate(group)}" for label, group in by_price.items()]
    pending = len(history) - len(decided)
    if pending:
        lines.append(f"<i>{pending} pending, not counted</i>")
    return lines


def halftime_all_time_lines(db: sqlite3.Connection) -> list[str]:
    """The All-Time Statistics section for 0-0 halftimes: Over 0.5 hit rate, by league and by price."""
    rows = halftime_rows(db)
    decided = _ht_decided(rows)
    if not rows:
        return []
    lines = ["", "⏸ 0-0 at halftime"]
    if decided:
        lines.append(f"Over 0.5 hit: {_ht_rate(decided)} · avg {_ht_profit(decided)}")
        by_league = _group(sorted(decided, key=lambda r: r["league"]), lambda r: r["league"] or "Unknown")
        by_league = dict(sorted(by_league.items(), key=lambda item: _ht_league_rank(item[1]), reverse=True))
        lines += ["🏆 By league"] + [f"• {_league_label(league)}: {_ht_rate(group)} · {_ht_profit(group)}"
                                     for league, group in by_league.items()]
        priced = sorted((r for r in decided if r["ask"] is not None), key=lambda r: r["ask"])
        by_price = _group(priced, lambda r: next(label for top, label in HALFTIME_ASK_BUCKETS if r["ask"] * 100 < top))
        if by_price:
            lines += ["💲 By Over 0.5 price"] + [f"• {label}: {_ht_rate(group)}" for label, group in by_price.items()]
    pending = len(rows) - len(decided)
    if pending:
        lines.append(f"({pending} pending, not counted)" if decided else f"{pending} pending, not counted yet.")
    return lines


def _ht_league_rank(group: list[dict]) -> tuple[float, int]:
    """Same ranking as _league_rank (Wilson lower bound of the hit rate, then the count) for halftimes."""
    n = len(group)
    p = sum(row["outcome"] == WON for row in group) / n
    z = 1.96
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return ((p + z * z / (2 * n) - margin) / (1 + z * z / n), n)


def all_time_stats_text(db: sqlite3.Connection) -> str:
    """Win rate of every alert ever recorded, overall and per Under line.

    One grouped pass over alert_log, one row per market (rearm follow-ups fold into it,
    as in the daily report), computed when the screen is opened, so it is always current
    and needs no stored counters. Pending alerts are counted apart, not in the rates.
    """
    markets = load_markets(db)
    decided = [a for a in markets if is_win(a) or is_loss(a)]
    if not decided:
        return "\n".join(["📈 All-time statistics", "", "No decided alerts yet.", *halftime_all_time_lines(db)])
    pending = len(markets) - len(decided)
    lines = ["📈 All-time statistics", "", f"Wins: {_rate(decided)}"]
    by_line = _group(sorted(decided, key=lambda a: a["line"]), lambda a: a["line"])
    medals = _line_medals(by_line)
    lines += [f"• {medals.get(line, '')}U{line:g}: {_rate(group)}" for line, group in by_line.items()]
    by_league = _group(sorted(decided, key=lambda a: a["league"]), lambda a: a["league"])
    by_league = dict(sorted(by_league.items(), key=lambda item: _league_rank(item[1]), reverse=True))
    lines += ["", "🏆 By league"] + [f"• {_league_label(league)}: {_rate(group)}" for league, group in by_league.items()]
    timed = [a for a in decided if minute_of(a.get("elapsed")) is not None]
    if timed:
        by_minute = _group(sorted(timed, key=lambda a: minute_of(a["elapsed"])), lambda a: MINUTE_BUCKETS[_minute_bucket(a)][1])
        lines += ["", "⏱ By match minute"] + [f"• {label}: {_rate(group)} · {_profit(group)}" for label, group in by_minute.items()]
        if len(timed) < len(decided):
            lines.append(f"({len(decided) - len(timed)} without a match time not counted)")
    priced = [a for a in decided if a["ask"] is not None]
    by_price = _group(sorted(priced, key=lambda a: a["ask"]), lambda a: ASK_BUCKETS[_ask_bucket(a["ask"])][1])
    lines += ["", "💲 By alert price"] + [f"• {label}: {_rate(group)}" for label, group in by_price.items()]
    if pending:
        lines.append("")
        lines.append(f"{pending} pending alert{'s' if pending != 1 else ''} not counted.")
    return "\n".join(lines + halftime_all_time_lines(db))


def format_report(day: date, alerts: list[dict], zone: ZoneInfo, history: list[dict] | None = None,
                  halftime: list[dict] | None = None, halftime_history: list[dict] | None = None) -> str:
    """Build the HTML report text for one day's alerts, grouped by league and match.

    `history` holds the alerts of the last STATS_DAYS days, for the win rates at the bottom, and `halftime`
    the day's 0-0 halftimes, shown in a block of their own between the Under alerts and those win rates;
    `halftime_history` holds the 0-0 halftimes of the same STATS_DAYS days, for their hit rates at the very bottom.
    """
    footer = (([""] + halftime_lines(halftime or [], zone) if halftime else []) + stats_lines(history or [])
              + halftime_stats_lines(halftime_history or []))
    wins = sum(is_win(a) for a in alerts)
    losses = sum(is_loss(a) for a in alerts)
    pending = len(alerts) - wins - losses
    matches = _group(alerts, lambda a: clean_title(a["title"]))
    tracked = [a for a in alerts if a["peak_bid"] is not None]
    hit = [a for a in tracked if target_sell_price(a["peak_bid"]) is not None]

    lines = [f"🗓 <b>Daily report · {day.isoformat()}</b>"]
    if alerts or not halftime:
        lines += [
            "",
            f"Alerts: {len(alerts)} on {len(matches)} match{'es' if len(matches) != 1 else ''}",
            f"✅ Wins: {wins} · ❌ {losses}" + (f" · ⏳ {pending} pending" if pending else ""),
            f"<i>Win = ✅ Under or 🎯 {SELL_TARGET_MIN * 100:g}–{SELL_TARGET_MAX * 100:g}¢</i>",
        ]
    if tracked:
        lines.append(f"🎯 Exit at {SELL_TARGET_MIN * 100:g}–{SELL_TARGET_MAX * 100:g}¢ possible: "
                     f"{len(hit)}/{len(tracked)} alerts")

    # Leagues, and the matches inside each league, follow the order of their first alert.
    blocks = []
    for league, league_alerts in _group(alerts, lambda a: a["league"] or "Other").items():
        heading = ["", f"━━ 🏆 <b>{html.escape(league)}</b> ━━"]
        for title, group in _group(league_alerts, lambda a: clean_title(a["title"])).items():
            body = [f"<b>{html.escape(title)}</b>"] + [_alert_line(alert, zone) for alert in group]
            blocks.append((group, (heading or [""]) + body))
            heading = None

    budget = MAX_MESSAGE_CHARS - TRUNCATION_RESERVE - len("\n".join(lines + footer)) - 1
    left_alerts, left_matches = len(alerts), len(matches)
    for group, block in blocks:
        size = len("\n".join(block)) + 1
        if size > budget:
            break
        lines += block
        budget -= size
        left_alerts -= len(group)
        left_matches -= 1
    if left_matches:
        lines += ["", f"…and {left_alerts} more alert{'s' if left_alerts != 1 else ''} "
                      f"on {left_matches} match{'es' if left_matches != 1 else ''}"]
    return "\n".join(lines + footer)


async def send_due_report(session, config, db: sqlite3.Connection, send_text, now: datetime) -> bool:
    """Send the previous day's report if it is due. Return True if one was sent."""
    day = report_due(config, db, now)
    if day is None:
        return False
    zone = ZoneInfo(config.monitor_timezone)
    alerts = alerts_for_day(db, day, zone)
    halftime = halftime_rows(db, *day_bounds(day, zone))
    complete = await resolve_outcomes(session, db, alerts)
    complete = await resolve_halftime_outcomes(session, db, halftime) and complete
    if not complete and now.astimezone(zone).time() < REPORT_DEADLINE:
        return False  # retry the failed lookups on the next check

    # Earlier days' alerts may still be unresolved (a day whose report was off, or a
    # lookup that failed then). Try them once; a failure only leaves them out of the stats.
    history = alerts_for_day(db, day, zone, days=STATS_DAYS)
    day_ids = {alert["id"] for alert in alerts}
    await resolve_outcomes(session, db, [a for a in history if a["id"] not in day_ids])

    # The same for the halftimes of the last STATS_DAYS days.
    _, week_end = day_bounds(day, zone)
    week_start, _ = day_bounds(day - timedelta(days=STATS_DAYS - 1), zone)
    halftime_history = halftime_rows(db, week_start, week_end)
    day_ht_ids = {row["id"] for row in halftime}
    await resolve_halftime_outcomes(session, db, [r for r in halftime_history if r["id"] not in day_ht_ids])
    halftime_history = halftime_rows(db, week_start, week_end)

    delivered = await send_text(format_report(day, alerts, zone, history, halftime, halftime_history))
    if delivered is False:
        return False  # explicit failure: retry on the next check
    # Delivered, or uncertain: Telegram may already have shown it, so do not repeat it.
    with db:
        db.execute("INSERT OR IGNORE INTO daily_reports VALUES (?, ?)", (day.isoformat(), now.timestamp()))
    logger.info("Daily report for %s %s", day, "sent" if delivered else "delivery uncertain")
    return True


async def run_daily_reports(session, config, db: sqlite3.Connection, send_text) -> None:
    """Check once a minute whether a daily report is due."""
    while True:
        try:
            await send_due_report(session, config, db, send_text, datetime.now(timezone.utc))
        except Exception:
            logger.exception("Daily report failed")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
