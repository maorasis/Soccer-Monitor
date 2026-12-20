"""Rebuild the goals of past matches from the price history of their Under totals (offline research tool).

Under (n - 0.5) pays 0 from the n-th goal on, so its price collapses at that goal (see goal_inference.py).
For every alert in the alert log this finds the match's whole-game totals ladder in the settled-market
catalog, reads each line's price at the alert's moment, and bounds the goals scored at that time. It also
dates every goal by the moment its line collapsed.

Three steps, the first and third offline:
  1. select: write the tokens whose price paths are needed (the ladders of the alerted matches)
       python reconstruct_goals.py select --alerts alerts.json --catalog catalog.json > selection.json
  2. fetch the paths on a machine that reaches Polymarket (see fetch_event_paths.py)
  3. report: reconstruct, validate against the final scores, and write one JSON row per alert
       python reconstruct_goals.py report --alerts alerts.json --catalog catalog.json --paths paths.json --out rebuilt.json

Inputs: alerts.json is the alert_log table as a JSON list; catalog.json is fetch_totals_catalog.py's output.
"""
import argparse
import bisect
import json
import re
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from goal_inference import DEAD_PRICE, infer_goals, whole_game_line  # noqa: E402

# A price older than this many buckets is too stale to describe the alert's moment.
MAX_STALE_BUCKETS = 3


def load(path: str):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def ladders(catalog: list) -> dict:
    """{event_slug: {"start": unix, "score": str, "lines": {line: row}}} of whole-game totals only."""
    events = {}
    for row in catalog:
        line = whole_game_line(row.get("question") or "")
        if line is None:
            continue
        event = events.setdefault(row["event_slug"], {
            "start": datetime.fromisoformat(row["start_time"].replace("Z", "+00:00")).timestamp(),
            "title": row["event_title"], "score": row.get("score") or "", "lines": {}})
        event["lines"][line] = row
    return events


def alert_events(alerts: list, events: dict) -> dict:
    """{alert id: event slug} by the alerted market's condition id."""
    by_condition = {row["condition_id"]: slug for slug, event in events.items() for row in event["lines"].values()}
    return {alert["id"]: by_condition[alert["condition_id"]] for alert in alerts if alert["condition_id"] in by_condition}


def final_total(score: str) -> int | None:
    numbers = re.findall(r"\d+", score or "")
    return sum(map(int, numbers[:2])) if len(numbers) >= 2 else None


def price_at(path: dict, moment: float) -> float | None:
    """The last price at or before the moment, or None when there is none close enough."""
    points = path.get("points") or []
    stamps = [stamp for stamp, _ in points]
    index = bisect.bisect_right(stamps, moment) - 1
    if index < 0 or moment - stamps[index] > MAX_STALE_BUCKETS * path.get("bucket", 60):
        return None
    return float(points[index][1])


def collapse_time(path: dict) -> float | None:
    """When the price first fell to DEAD_PRICE after having been alive, else None (also when it never lived)."""
    seen = False
    for stamp, price in path.get("points") or []:
        price = float(price)
        if price > DEAD_PRICE:
            seen = True
        elif seen:
            return float(stamp)
    return None


def prices_at(event: dict, paths: dict, moment: float) -> dict:
    """{line: Under price} of the event's ladder at the moment; None for a line without a fresh price."""
    return {line: price_at(paths[row["token_id"]], moment)
            for line, row in event["lines"].items() if row["token_id"] in paths}


def goal_times(event: dict, paths: dict) -> list:
    """[(goal number, unix time)]: the n-th goal is dated by the earliest collapse of a line at or above n - 0.5.

    A higher line collapsing proves the lower ones lost by then, even when a thin lower line shows
    no clean collapse of its own, so each time is the latest the goal can have happened.
    """
    collapse = {}
    for line in sorted(event["lines"]):
        path = paths.get(event["lines"][line]["token_id"])
        stamp = collapse_time(path) if path else None
        if stamp is not None:
            collapse[int(line) + 1] = stamp
    times, earliest = [], None
    for goal in sorted(collapse, reverse=True):
        earliest = collapse[goal] if earliest is None else min(earliest, collapse[goal])
        times.append((goal, earliest))
    # Goals between the collapsed lines (a gap in the ladder) share the next higher line's time.
    top = max(collapse, default=0)
    by_goal = dict(times)
    filled, current = [], None
    for goal in range(top, 0, -1):
        current = by_goal.get(goal, current)
        filled.append((goal, current))
    return sorted(filled)


def select(args) -> None:
    alerts, events = load(args.alerts), ladders(load(args.catalog))
    wanted = sorted(set(alert_events(alerts, events).values()))
    rows = [{"token_id": row["token_id"], "start_time": row["start_time"]}
            for slug in wanted for row in events[slug]["lines"].values()]
    json.dump(rows, sys.stdout)
    print(f"{len(alerts)} alerts, {len(wanted)} matches found in the catalog, {len(rows)} tokens", file=sys.stderr)


def report(args) -> None:
    alerts, events, paths = load(args.alerts), ladders(load(args.catalog)), load(args.paths)
    slug_of = alert_events(alerts, events)
    out, stats = [], defaultdict(int)
    final_cache = {}
    for alert in alerts:
        slug = slug_of.get(alert["id"])
        if slug is None:
            stats["alert not in catalog"] += 1
            continue
        event = events[slug]
        if slug not in final_cache:
            times = goal_times(event, paths)
            # The goals shown at the end: the highest collapsed line, against the final score.
            end_prices = {line: (float(paths[row["token_id"]]["points"][-1][1]) if paths.get(row["token_id"], {}).get("points") else None)
                          for line, row in event["lines"].items()}
            final_cache[slug] = (times, infer_goals(end_prices), final_total(event["score"]))
        times, end_estimate, total = final_cache[slug]
        prices = prices_at(event, paths, alert["sent_at"])
        estimate = infer_goals(prices)
        minute = (alert["sent_at"] - event["start"]) / 60
        row = {
            "id": alert["id"], "title": alert["title"], "league": alert["league"], "line": alert["line"],
            "ask": alert["ask"], "outcome": alert["outcome"], "elapsed_logged": alert.get("elapsed"),
            "since_kickoff_min": round(minute, 1),
            "goals_low": estimate.low, "goals_high": estimate.high, "exact": estimate.exact,
            "ladder": {str(line): price for line, price in sorted(prices.items())},
            "goal_times_min": [round((stamp - event["start"]) / 60, 1) for _, stamp in times],
            "final_score": event["score"], "final_total": total,
            "final_low": end_estimate.low, "final_high": end_estimate.high,
        }
        out.append(row)
        stats["alerts rebuilt"] += 1
        stats["exact at alert" if estimate.exact else "bounds only at alert"] += 1
        if total is not None:
            stats["checked against final score"] += 1
            stats["final goals match the score" if end_estimate.low == total else "final goals differ from the score"] += 1
            stats["alert goals <= final total" if estimate.low <= total else "alert goals above final total (error)"] += 1
        # The alerted line must have lost iff the final total exceeds it.
        if total is not None and alert["outcome"] in ("won", "lost"):
            lost = total > alert["line"]
            stats["outcome agrees with score" if lost == (alert["outcome"] == "lost") else "outcome disagrees with score"] += 1
        if alert.get("elapsed") and str(alert["elapsed"]).isdigit():
            stats["with logged minute"] += 1
            stats["_minute_error_sum"] += abs(minute - int(alert["elapsed"]))
    if args.out:
        Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for key, value in sorted(stats.items()):
        if not key.startswith("_"):
            print(f"{key}: {value}")
    if stats["with logged minute"]:
        print(f"mean |since kickoff - logged minute|: {stats['_minute_error_sum'] / stats['with logged minute']:.1f} min "
              f"(the break and stoppage time make the clock run ahead of the match minute)")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name, function in (("select", select), ("report", report)):
        command = sub.add_parser(name)
        command.add_argument("--alerts", required=True)
        command.add_argument("--catalog", required=True)
        if name == "report":
            command.add_argument("--paths", required=True)
            command.add_argument("--out")
        command.set_defaults(function=function)
    args = parser.parse_args()
    args.function(args)


if __name__ == "__main__":
    main()
