"""Pure trading rules of the Under dip-trading bot: no network, no database, no clock.

Every threshold lives here so the spec in Wiki.md and the code can be compared line by line.
Prices are Decimal fractions of a dollar (0.84 = 84 cents).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_UP

D = Decimal

# Rule 1: allowed alert-price range per line (inclusive). Any other line is rejected.
LINE_RANGES = {
    5.5: (D('0.825'), D('0.850')),
    6.5: (D('0.830'), D('0.910')),
    7.5: (D('0.830'), D('0.910')),
    8.5: (D('0.830'), D('0.910')),
}
# Rule 2: blacklist trigger. (The rapid-velocity rule was removed: a higher line following the U5.5 is the very
# signal the wait below looks for.)
EARLY_COLLAPSE_LINE = 5.5
EARLY_COLLAPSE_MAX_PRICE = D('0.770')
# A passing U5.5 alert is not bought at once: the bot waits WAIT_SECONDS for a higher line (U6.5 and up) of the same
# match to show up, which then replaces it. If none did, the U5.5 is bought only if its live ask is still inside
# WAIT_ENTRY_RANGE.
WAIT_LINE = 5.5
WAIT_SECONDS = 600
WAIT_ENTRY_RANGE = (D('0.825'), D('0.860'))
# Rule 3: sizing and exposure.
DEFAULT_STAKE = D(100)  # USDC per trade; changeable from the menu
MIN_STAKE = D(5)
MAX_STAKE = D(10000)
MAX_OPEN_POSITIONS = 10
# Section 5: order-book validation.
SUSPENDED_SPREAD = D('0.05')
SUSPENDED_RETRIES = 10
SUSPENDED_RETRY_SECONDS = 3
SLIPPAGE_ALLOWANCE = D('0.01')
# Section 7: take-profit and settlement hold.
TP_PRICE = D('0.950')
TP_PRICE_HIGH_ENTRY = D('0.945')
TP_HIGH_ENTRY_ABOVE = D('0.885')
# A held position is not held all the way: a sell order rests at this price instead of the take-profit.
HOLD_SELL_PRICE = D('0.980')
SETTLEMENT_HOLD_SECONDS = 3600
SETTLEMENT_HOLD_MIN_BID = D('0.850')
# Section 8: protected stop-loss window, as fractions of the entry price. The stop loss is switched off: in 3 weeks of
# alerts it sold more positions that went on to win than to lose. Set True to bring it back.
STOP_LOSS_ENABLED = False
SL_UPPER_FACTOR = D('0.55')
SL_FLOOR_FACTOR = D('0.35')
SL_MAX_SPREAD = D('0.05')
SL_MIN_BID_SIZE = D(20)
SL_SELL_DISCOUNT = D('0.01')

# Added to the spec: an alert older than this (bot was down, DB backlog) is recorded but not traded.
MAX_ALERT_AGE_SECONDS = 90

TEAM_NOISE = {'fc', 'cf', 'sc', 'afc', 'kv', 'bk', 'fk', 'sk', '1'}
MORE_MARKETS = re.compile(r'\s+-\s+More Markets\s*$', re.IGNORECASE)


def normalize_team(name: str) -> str:
    text = unicodedata.normalize('NFKD', name)
    text = ''.join(c for c in text if not unicodedata.combining(c)).lower()
    words = [w for w in re.sub(r'[^a-z0-9 ]+', ' ', text).split() if w not in TEAM_NOISE]
    return '-'.join(words)


def match_id_from_title(title: str) -> str:
    """'RSC Anderlecht vs. TSG 1899 Hoffenheim - More Markets' -> 'rsc-anderlecht_vs_tsg-1899-hoffenheim'."""
    title = MORE_MARKETS.sub('', title).strip()
    parts = re.split(r'\s+vs\.?\s+', title, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) != 2:
        return normalize_team(title)
    return f'{normalize_team(parts[0])}_vs_{normalize_team(parts[1])}'


def price_of(value) -> Decimal:
    return D(str(value))


@dataclass(frozen=True)
class Alert:
    row_id: int
    token_id: str
    condition_id: str
    ts: float
    title: str
    league: str
    line: float
    price: Decimal
    elapsed: str
    match_id: str
    is_repeat: bool


@dataclass(frozen=True)
class MatchView:
    """What the gate needs to know about a match: alerts before this one, plus the stored flags."""
    blacklist_reason: str | None
    positions_opened: int


def blacklist_trigger(alert: Alert) -> str | None:
    """Rule 2: a U5.5 alert at 77c or less (the market expects many goals) blacklists the match."""
    if alert.line == EARLY_COLLAPSE_LINE and alert.price <= EARLY_COLLAPSE_MAX_PRICE:
        return 'EARLY_COLLAPSE'
    return None


def needs_wait(alert: Alert) -> bool:
    """A U5.5 alert waits for a higher line before it is bought; U6.5 and up are bought at once."""
    return alert.line == WAIT_LINE


def gate(alert: Alert, match: MatchView, trigger: str | None, open_positions: int, free_usdc: Decimal,
         now: float, stake: Decimal = DEFAULT_STAKE, leagues=None, paused: bool = False,
         trading_open: bool = True) -> str:
    """Decision for one alert: 'PASS' or the REJECT_* name logged in alerts_log.

    `trigger` is what blacklist_trigger returned for this alert (already stored on the match by the caller).
    """
    if alert.is_repeat:
        return 'REJECT_REPEAT'
    if leagues is not None and alert.league not in leagues:
        return 'REJECT_LEAGUE'
    low_high = LINE_RANGES.get(alert.line)
    if low_high is None:
        return 'REJECT_LINE'
    if not low_high[0] <= alert.price <= low_high[1]:
        return 'REJECT_PRICE'
    if match.blacklist_reason:
        return 'REJECT_BLACKLIST'
    if trigger:
        return 'REJECT_BLACKLIST'
    if match.positions_opened >= 1:
        return 'REJECT_ALREADY_TRADED'
    if now - alert.ts > MAX_ALERT_AGE_SECONDS:
        return 'REJECT_STALE'
    if paused:
        return 'REJECT_PAUSED'
    if not trading_open:
        return 'REJECT_HOURS'
    if open_positions >= MAX_OPEN_POSITIONS or free_usdc < stake:
        return 'REJECT_PORTFOLIO'
    return 'PASS'


@dataclass(frozen=True)
class Book:
    bids: tuple  # ((price, size), ...) best first
    asks: tuple  # best first
    tick: Decimal
    min_size: Decimal

    @property
    def best_bid(self):
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self):
        return self.asks[0][0] if self.asks else None

    @property
    def spread(self):
        return None if self.best_bid is None or self.best_ask is None else self.best_ask - self.best_bid


def parse_book(raw: dict) -> Book:
    def levels(rows, reverse):
        out = []
        for row in rows or []:
            try:
                price, size = D(str(row['price'])), D(str(row['size']))
            except (KeyError, ArithmeticError, ValueError):
                continue
            if 0 < price <= 1 and size > 0:
                out.append((price, size))
        return tuple(sorted(out, reverse=reverse))
    try:
        tick = D(str(raw.get('tick_size') or '0.01'))
    except ArithmeticError:
        tick = D('0.01')
    if not tick.is_finite() or not 0 < tick < 1:
        tick = D('0.01')
    try:
        min_size = D(str(raw.get('min_order_size') or '5'))
    except ArithmeticError:
        min_size = D(5)
    return Book(levels(raw.get('bids'), True), levels(raw.get('asks'), False), tick, min_size)


def max_entry_price(alert: Alert) -> Decimal:
    return min(alert.price + SLIPPAGE_ALLOWANCE, LINE_RANGES[alert.line][1])


@dataclass(frozen=True)
class BookCheck:
    decision: str  # 'OK', 'SUSPENDED' (retry), 'SKIP_PRICE_MOVED'
    best_ask: Decimal | None = None
    best_bid: Decimal | None = None
    spread: Decimal | None = None


def check_book(book: Book, alert: Alert) -> BookCheck:
    return check_book_at(book, max_entry_price(alert))


def check_book_at(book: Book, cap: Decimal, floor: Decimal | None = None) -> BookCheck:
    """The entry conditions on a book: settled (spread within 5c) and the best ask at or below `cap` (and, when a
    `floor` is given, at or above it)."""
    ask, bid, spread = book.best_ask, book.best_bid, book.spread
    if spread is None or spread > SUSPENDED_SPREAD:
        return BookCheck('SUSPENDED', ask, bid, spread)
    if ask > cap or (floor is not None and ask < floor):
        return BookCheck('SKIP_PRICE_MOVED', ask, bid, spread)
    return BookCheck('OK', ask, bid, spread)


def to_tick(price: Decimal, tick: Decimal, up: bool) -> Decimal:
    return (price / tick).to_integral_value(rounding=ROUND_UP if up else ROUND_DOWN) * tick


def tp_price_for(entry_price: Decimal) -> Decimal:
    return TP_PRICE_HIGH_ENTRY if entry_price > TP_HIGH_ENTRY_ABOVE else TP_PRICE


def sl_window(entry_price: Decimal) -> tuple[Decimal, Decimal]:
    """(floor, upper): the stop triggers while the best bid is inside [floor, upper]."""
    return (round(entry_price * SL_FLOOR_FACTOR, 3), round(entry_price * SL_UPPER_FACTOR, 3))


def stop_loss_due(book: Book, entry_price: Decimal) -> bool:
    floor, upper = sl_window(entry_price)
    bid, spread = book.best_bid, book.spread
    if bid is None or spread is None or not floor <= bid <= upper:
        return False
    return spread <= SL_MAX_SPREAD and book.bids[0][1] >= SL_MIN_BID_SIZE


def stop_loss_sell_price(book: Book, entry_price: Decimal) -> Decimal:
    floor, _ = sl_window(entry_price)
    return max(book.best_bid - SL_SELL_DISCOUNT, floor)


MANUAL_SELL_SLIPPAGE = D('0.05')


def manual_sell_floor(book: Book) -> Decimal:
    """Lowest price a manual 'Sell Now' accepts: 5 cents under the best bid, never below one tick."""
    return max(book.best_bid - MANUAL_SELL_SLIPPAGE, book.tick)


def settlement_hold_due(book: Book, held_seconds: float) -> bool:
    return (held_seconds >= SETTLEMENT_HOLD_SECONDS and book.best_bid is not None
            and book.best_bid >= SETTLEMENT_HOLD_MIN_BID)
