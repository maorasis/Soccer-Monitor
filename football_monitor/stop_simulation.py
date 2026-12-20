"""What the Auto Stop Loss would have done at other percentages, replayed over the recorded alerts.

For every finished market with a recorded lowest bid, each tested percent is compared with holding
(what the alert paid without a stop). The stop fires when the lowest bid reached entry x (1 - percent)
and is assumed to sell at that trigger price, which is a little generous: the real sale is at the bid,
which can be lower, after a short wait (DWELL_SECONDS) that is not modelled.

Only the highest and lowest bid are stored, not which came first. When a market both dipped below the
trigger and reached the sell window, the order is unknown: the first case assumes the dip came after the
window (the position was already sold), the second that the stop fired first. Those rows are shown as a range.
"""
from __future__ import annotations

import sqlite3

from daily_report import hold_payoff, load_markets, target_sell_price

STEPS = tuple(range(20, 61, 5))  # percents tested; the current one is added when it is not on a step
MIN_SAMPLE = 30  # fewer finished markets than this get a warning


def _cents(value: float, sign: bool = True) -> str:
    text = f"{value * 100:+.1f}" if sign else f"{value * 100:.1f}"
    return text.replace("-", "−")


def _range(low: float, high: float) -> str:
    return _cents(low) if abs(high - low) < 5e-5 else f"{_cents(low)} … {_cents(high)}"


def simulate(markets: list[dict], percent: float) -> dict:
    """Totals over the usable markets for one stop percent, in price units per share summed over markets."""
    stops = ambiguous = 0
    low_net = high_net = low_vs = high_vs = 0.0  # cautious / generous case
    for m in markets:
        hold = hold_payoff(m)
        trigger = m["ask"] * (1 - percent / 100)
        fired = m["low_bid"] <= trigger + 1e-9
        reached_window = target_sell_price(m["peak_bid"]) is not None
        cautious = trigger if fired else hold        # the stop fired first
        generous = hold if reached_window else cautious  # the dip came after the window: already sold
        if fired and not reached_window:
            stops += 1
        elif fired:
            ambiguous += 1
        low_net += cautious - m["ask"]
        high_net += generous - m["ask"]
        low_vs += cautious - hold
        high_vs += generous - hold
    n = len(markets)
    return {"percent": percent, "stops": stops, "ambiguous": ambiguous,
            "net": (low_net / n, high_net / n), "vs_hold": (low_vs / n, high_vs / n)}


def stop_simulation_text(db: sqlite3.Connection, current_percent: float) -> str:
    """The stop-loss simulation as an HTML message: one block per tested percent, the current one marked."""
    markets = [m for m in load_markets(db)
               if m["outcome"] in ("won", "lost") and m["low_bid"] is not None and m["ask"] is not None]
    lines = ["🧪 <b>Stop loss simulation</b>", ""]
    if not markets:
        return "\n".join(lines + ["No finished alert with a recorded lowest bid yet, so there is nothing to replay."])
    hold_net = sum(hold_payoff(m) - m["ask"] for m in markets) / len(markets)
    lines.append(f"{len(markets)} finished alerts · without a stop: <b>{_cents(hold_net)}¢</b> per share")
    if len(markets) < MIN_SAMPLE:
        lines.append(f"⚠️ Fewer than {MIN_SAMPLE} alerts: treat this as a hint, not a result.")
    lines.append("")
    percents = sorted(set(STEPS) | {round(current_percent, 1)})
    results = [simulate(markets, p) for p in percents]
    for r in results:
        mark = " ⭐ now" if abs(r["percent"] - current_percent) < 1e-9 else ""
        extra = f" (+{r['ambiguous']}?)" if r["ambiguous"] else ""
        lines.append(f"<b>{r['percent']:g}%</b>{mark} · {r['stops']} stop{'s' if r['stops'] != 1 else ''}{extra}")
        lines.append(f"   net {_range(*r['net'])}¢ · vs hold {_range(*r['vs_hold'])}¢")
    best = max(results, key=lambda r: r["vs_hold"][0])
    lines.append("")
    if best["vs_hold"][0] > 0:
        lines.append(f"Best in the cautious case: <b>{best['percent']:g}%</b>, {_cents(best['vs_hold'][0])}¢ per share better than holding.")
    else:
        lines.append("In the cautious case no tested percent beats holding to the end.")
    lines += ["",
              "<i>net = average profit per share; vs hold = difference from not using a stop (cents). "
              "A stop is assumed to sell at its trigger price, which is generous. "
              "(+n?) = alerts that dipped to the trigger and also reached the sell window: the order is unknown, "
              "so those rows show a range, cautious … generous.</i>"]
    return "\n".join(lines)
