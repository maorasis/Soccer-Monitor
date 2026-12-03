"""Record delivered alerts and send a once-a-day summary of their outcomes.

A report for a calendar day (in the configured monitoring timezone) is sent the next
morning at REPORT_TIME, and only when at least one alert was delivered that day. The
Telegram menu can switch the report off; alerts are still recorded while it is off, and
switching it back on before the next morning's run sends the report for the previous day.

After the day's totals, alerts are listed grouped by league, then by match.

Outcomes come from Polymarket's CLOB market endpoint, which marks the winning token once
a market resolves. P&L is counted per alert, as if one share had been bought at the
alerted ask and held to the end: a won market earns 1 - ask and a lost one costs the ask.

The day's win count only includes alerts whose Under won (✅) and whose bid also reached
the 92–95¢ sell window (🎯); every other resolved alert counts as ❌.

The monitor also stores the highest best bid seen after each alert while the market was
live. The report shows the best price inside the 92–95¢ sell window that bid allowed,
or ✗ when it never reached the window. Bids are sampled once per poll, so a
spike between polls can be missed.
"""

import asyncio
import html
import logging
import re
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp

logger = logging.getLogger("DailyReport")

CLOB_MARKET_URL = "https://clob.polymarket.com/markets/{}"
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
    db.execute("CREATE TABLE IF NOT EXISTS daily_reports (day TEXT PRIMARY KEY, sent_at REAL NOT NULL)")


def record_alert(db: sqlite3.Connection, token: str, market, ask: float, sent_at: datetime) -> None:
    """Log one delivered (or possibly delivered) alert for the daily report."""
    with db:
        db.execute("""
            INSERT INTO alert_log (token_id, condition_id, sent_at, title, league, line, ask)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (token, market.condition_id, sent_at.timestamp(), market.title, market.league, market.line, ask))


def record_peak_bids(db: sqlite3.Connection, bids: dict[str, float], now: datetime,
                     max_age: timedelta = timedelta(hours=6)) -> None:
    """Raise the stored peak bid of recent unresolved alerts on these tokens.

    Called on every poll with the current best bid per token, so each alert ends up
    with the highest bid seen while its market stayed live after the alert.
    """
    if not bids:
        return
    newest, oldest = now.timestamp(), (now - max_age).timestamp()
    with db:
        db.executemany("""
            UPDATE alert_log SET peak_bid = ?
            WHERE token_id = ? AND sent_at <= ? AND sent_at >= ? AND outcome IS NULL
              AND (peak_bid IS NULL OR peak_bid < ?)
        """, [(bid, token, newest, oldest, bid) for token, bid in bids.items()])


def day_bounds(day: date, zone: ZoneInfo) -> tuple[float, float]:
    """Return the UTC timestamps of a local calendar day's first and next day's first instant."""
    start = datetime.combine(day, time(0), tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone)
    return start.timestamp(), end.timestamp()


def alerts_for_day(db: sqlite3.Connection, day: date, zone: ZoneInfo) -> list[dict]:
    start, end = day_bounds(day, zone)
    rows = db.execute("""
        SELECT id, token_id, condition_id, sent_at, title, league, line, ask, outcome, peak_bid
        FROM alert_log WHERE sent_at >= ? AND sent_at < ? ORDER BY sent_at, id
    """, (start, end)).fetchall()
    keys = ("id", "token_id", "condition_id", "sent_at", "title", "league", "line", "ask", "outcome", "peak_bid")
    return [dict(zip(keys, row)) for row in rows]


def report_due(config, db: sqlite3.Connection, now: datetime) -> date | None:
    """Return the day whose report should be sent now, or None.

    Only the previous local day is considered, from REPORT_TIME onward, so a report
    switched off at that time is skipped rather than delivered days later.
    """
    if not config.daily_report_enabled:
        return None
    local = now.astimezone(ZoneInfo(config.monitor_timezone))
    if local.time() < REPORT_TIME:
        return None
    day = local.date() - timedelta(days=1)
    if db.execute("SELECT 1 FROM daily_reports WHERE day = ?", (day.isoformat(),)).fetchone():
        return None
    if not alerts_for_day(db, day, ZoneInfo(config.monitor_timezone)):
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
                db.execute("UPDATE alert_log SET outcome = ? WHERE id = ?", (alert["outcome"], alert["id"]))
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


def _exit_text(peak_bid: float | None) -> str:
    """The best exit inside the sell window, or ✗ when the bid never reached it."""
    if peak_bid is None:
        return ""  # not tracked: alerts logged before bids were recorded
    sell = target_sell_price(peak_bid)
    if sell is not None:
        return f" · 🎯 {_price(sell)}"
    return " · ✗"


def is_win(alert: dict) -> bool:
    """A win for the day's count: the Under won and the bid also reached the sell window."""
    return alert["outcome"] == WON and target_sell_price(alert["peak_bid"]) is not None


def _result(alerts: list[dict]) -> float:
    """Profit of the resolved alerts, one share each at the alerted ask."""
    return sum(1 - a["ask"] if a["outcome"] == WON else -a["ask"]
               for a in alerts if a["outcome"] in (WON, LOST))


def _group(alerts: list[dict], key) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for alert in alerts:
        groups.setdefault(key(alert), []).append(alert)
    return groups


def _alert_line(alert: dict, zone: ZoneInfo) -> str:
    sent = datetime.fromtimestamp(alert["sent_at"], timezone.utc).astimezone(zone).strftime("%H:%M")
    if alert["outcome"] == WON:
        result = f"✅ {_cents(1 - alert['ask'])}"
    elif alert["outcome"] == LOST:
        result = f"❌ {_cents(-alert['ask'])}"
    else:
        result = "⏳"
    return f"{sent} U{alert['line']:g} @ {_price(alert['ask'])} → {result}{_exit_text(alert['peak_bid'])}"


def format_report(day: date, alerts: list[dict], zone: ZoneInfo) -> str:
    """Build the HTML report text for one day's alerts, grouped by league and match."""
    won = [a for a in alerts if a["outcome"] == WON]
    lost = [a for a in alerts if a["outcome"] == LOST]
    pending = len(alerts) - len(won) - len(lost)
    wins = sum(is_win(a) for a in alerts)
    matches = _group(alerts, lambda a: clean_title(a["title"]))
    profit = _result(alerts)
    staked = sum(a["ask"] for a in won + lost)
    tracked = [a for a in alerts if a["peak_bid"] is not None]
    hit = [a for a in tracked if target_sell_price(a["peak_bid"]) is not None]

    lines = [
        f"🗓 <b>Daily report · {day.isoformat()}</b>",
        "",
        f"Alerts: {len(alerts)} on {len(matches)} match{'es' if len(matches) != 1 else ''}",
        f"✅ Wins: {wins} · ❌ {len(won) + len(lost) - wins}" + (f" · ⏳ {pending} pending" if pending else ""),
        f"<i>Win = ✅ Under and 🎯 {SELL_TARGET_MIN * 100:g}–{SELL_TARGET_MAX * 100:g}¢</i>",
    ]
    if staked:
        lines.append(f"💰 P&L {_cents(profit)} on {_price(staked)} staked ({profit / staked * 100:+.1f}%)")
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

    budget = MAX_MESSAGE_CHARS - TRUNCATION_RESERVE - len("\n".join(lines))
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
    return "\n".join(lines)


async def send_due_report(session, config, db: sqlite3.Connection, send_text, now: datetime) -> bool:
    """Send the previous day's report if it is due. Return True if one was sent."""
    day = report_due(config, db, now)
    if day is None:
        return False
    zone = ZoneInfo(config.monitor_timezone)
    alerts = alerts_for_day(db, day, zone)
    complete = await resolve_outcomes(session, db, alerts)
    if not complete and now.astimezone(zone).time() < REPORT_DEADLINE:
        return False  # retry the failed lookups on the next check

    delivered = await send_text(format_report(day, alerts, zone))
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
