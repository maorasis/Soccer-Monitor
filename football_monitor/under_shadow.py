"""Shadow mode of the Under engine: after every alert, work out what under_engine.evaluate() would have said
and log it in the table shadow_evaluations. Nothing is sent to Telegram and no order is placed.

It runs as a background task so it can never delay the alert loop, and every failure is only logged.
The pre-game total comes from the ladder's Under prices at kickoff (Polymarket's price history) and is cached per match.
"""
import asyncio
import json
import logging
import re
import sqlite3
import time
from datetime import datetime

from goals_model import expected_total_from_unders
from under_engine import EngineConfig, evaluate, format_message, load_config

logger = logging.getLogger(__name__)

PRICE_HISTORY_URL = "https://data-api.polymarket.com/v2/prices-history"
LADDER_LINES = tuple(n + 0.5 for n in range(9))  # the lines the pre-game total is read from
BEFORE_KICKOFF = 900       # look this far back for the last price before kickoff
FETCH_TIMEOUT = 8          # seconds for all nine requests together
MAX_CACHED_MATCHES = 500
_pregame_cache: dict[str, float | None] = {}  # event slug -> pre-game total (None = could not be read)


def prepare_shadow_table(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS shadow_evaluations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            evaluated_at REAL NOT NULL,
            token_id TEXT NOT NULL,
            condition_id TEXT,
            alert_sent_at REAL,        -- joins to alert_log (token_id, sent_at) for the outcome
            title TEXT, league TEXT, line REAL,
            minute REAL, minute_source TEXT,   -- 'elapsed' (Polymarket's clock) or 'kickoff' (time since kickoff)
            goals INTEGER, goals_exact INTEGER,
            market_price REAL, pregame_total REAL, mu REAL,
            fair_nb REAL, fair_poisson REAL, edge_points REAL, stake_pct REAL,
            decision TEXT, reason TEXT, params TEXT, message TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS shadow_evaluations_token ON shadow_evaluations (token_id)")


def minute_of_match(elapsed: str, kickoff: float, now: float) -> tuple[float | None, str]:
    """(match minute, where it came from): Polymarket's clock when shown, else the time since kickoff."""
    found = re.match(r"\s*(\d+)", elapsed or "")
    if found:
        return float(found.group(1)), "elapsed"
    if kickoff:
        return max((now - kickoff) / 60, 0.0), "kickoff"
    return None, ""


async def _last_price_before(session, token: str, kickoff: float) -> float | None:
    params = {"token_id": token, "start": int(kickoff) - BEFORE_KICKOFF, "end": int(kickoff),
              "bucket_seconds": 60, "limit": 10000}
    async with session.get(PRICE_HISTORY_URL, params=params) as response:
        response.raise_for_status()
        points = (await response.json()).get("data") or []
    return float(points[-1]["price"]) if points else None


async def fetch_pregame_total(session, slug: str, ladder: tuple, kickoff: float) -> float | None:
    """Expected total from the kickoff prices of the 0.5 ... 8.5 lines; None when any is missing. Cached per match."""
    if slug in _pregame_cache:
        return _pregame_cache[slug]
    tokens = dict(ladder)
    if not kickoff or any(line not in tokens for line in LADDER_LINES):
        return None  # not cached: a later alert of the same match may carry a full ladder
    prices = await asyncio.wait_for(
        asyncio.gather(*(_last_price_before(session, tokens[line], kickoff) for line in LADDER_LINES)), FETCH_TIMEOUT)
    total = None if any(price is None for price in prices) else expected_total_from_unders(prices)
    if len(_pregame_cache) >= MAX_CACHED_MATCHES:
        _pregame_cache.pop(next(iter(_pregame_cache)))  # the oldest match: it is long over
    _pregame_cache[slug] = total
    return total


def record_evaluation(db: sqlite3.Connection, row: dict) -> None:
    columns = ", ".join(row)
    with db:
        prepare_shadow_table(db)
        db.execute(f"INSERT INTO shadow_evaluations ({columns}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))


async def shadow_evaluate(session, db: sqlite3.Connection, token: str, market, price: float, now: datetime,
                          goals, config: EngineConfig | None = None) -> None:
    """Evaluate one delivered alert and log the result. `price` is the ask in 0..1, `goals` the GoalEstimate."""
    try:
        config = config or load_config()
        stamp = now.timestamp()
        minute, source = minute_of_match(market.elapsed, market.kickoff, stamp)
        exact = bool(goals and goals.exact)
        base = {"evaluated_at": time.time(), "token_id": token, "condition_id": market.condition_id,
                "alert_sent_at": stamp, "title": market.title, "league": market.league, "line": market.line,
                "minute": minute, "minute_source": source, "goals": goals.low if goals else None,
                "goals_exact": int(exact), "market_price": price, "params": json.dumps({
                    "a": config.prior_strength_a, "r": config.dispersion_r, "threshold": config.edge_threshold_points})}
        reason = None
        pregame = None
        if not exact:
            reason = "goals so far not exact"
        elif minute is None:
            reason = "match minute unknown"
        else:
            try:
                pregame = await fetch_pregame_total(session, market.slug, market.ladder, market.kickoff)
            except Exception as exc:  # a slow or failing history request still leaves a row to learn from
                logger.warning("Pre-game prices unavailable for %s: %s", market.title, exc)
                pregame = None
            if pregame is None:
                reason = "pre-game total unavailable"
        if reason:
            record_evaluation(db, dict(base, pregame_total=pregame, decision="SKIP", reason=reason))
            return
        result = evaluate(market.slug, minute, goals.low, 0, market.line, price * 100, pregame, config)
        record_evaluation(db, dict(
            base, pregame_total=pregame, mu=result.mu, fair_nb=result.fair_nb, fair_poisson=result.fair_poisson,
            edge_points=result.edge_points, stake_pct=result.stake_pct, decision=result.decision,
            reason=result.reason, message=format_message(result, market.title, config)))
    except Exception as exc:  # never raise out of a background task
        logger.warning("Shadow evaluation failed for %s: %s", getattr(market, "title", token), exc)


_tasks: set = set()


def start_shadow_evaluation(session, db, token, market, price, now, goals) -> None:
    """Fire and forget: the evaluation runs beside the alert loop, which never waits for it."""
    task = asyncio.ensure_future(shadow_evaluate(session, db, token, market, price, now, goals))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
