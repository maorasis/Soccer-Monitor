"""Infer how many goals a match has had from the Under prices of its whole-game totals ladder.

Polymarket's score field lags behind the match, but the markets react at once: Under (n - 0.5) pays 0
from the n-th goal on, so its price collapses to about zero. A collapsed line therefore proves at least
n goals, and an Under line that still has a real price has not lost, so the match has at most floor(line) goals.

The same function serves the live bot (best bid and ask of each order book) and the offline
reconstruction (one historical price per line), so the offline results validate the live logic.
"""

import re
from dataclasses import dataclass

# An Under at or below this price has lost. Measured on 786 settled Under lines of 179 matches: a lost line
# sits at 0.0005 (99.9% of its dead prices), while a line still in play trades down to about 0.004 and rarely lower.
# A looser limit such as 3 cents reads cheap live lines in lopsided games as lost goals.
DEAD_PRICE = 0.002
# A thin book whose bid is dead but whose ask is above this is undecided, not lost.
UNDECIDED_ASK = 0.15

_WHOLE_GAME = re.compile(r"o/u (\d+\.5)")


def whole_game_line(question: str) -> float | None:
    """Return the line of a whole-game total ("A vs. B: O/U 2.5"), or None for team, half or corner lines."""
    match = _WHOLE_GAME.fullmatch((question or "").lower().split(": ")[-1].strip())
    return float(match.group(1)) if match else None


@dataclass(frozen=True)
class GoalEstimate:
    """Bounds on the goals scored so far. low is proven by collapsed lines, high by lines still alive."""
    low: int
    high: int | None

    @property
    def exact(self) -> bool:
        return self.high is not None and self.low == self.high


def book_price(bid: float | None, ask: float | None) -> float | None:
    """One price for an Under book: the best bid, or the ask when nobody bids; None when it cannot be told.

    A dead line shows a bid at about zero or no bid at all; a bid near zero under a high ask is a
    thin, undecided book, so it gives no answer.
    """
    if bid is None:
        return ask
    if bid <= DEAD_PRICE and ask is not None and ask > UNDECIDED_ASK:
        return None
    return bid


def infer_goals(prices: dict[float, float | None]) -> GoalEstimate:
    """Bound the goals from {line: Under price}; a line without a price is ignored.

    The ladder is monotonic: once a line has lost, every lower line has lost too, so a stale price on
    a lower line (a thin book's last trade) is not allowed to contradict it.
    """
    low = max((int(line) + 1 for line, price in prices.items() if price is not None and price <= DEAD_PRICE), default=0)
    alive = [int(line) for line, price in prices.items() if price is not None and price > DEAD_PRICE and int(line) >= low]
    return GoalEstimate(low, min(alive, default=None))
