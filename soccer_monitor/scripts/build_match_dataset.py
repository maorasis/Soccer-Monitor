"""Build the per-match training table of the goals model (offline research tool, no network, no database).

One row per match, from the settled-market catalog and the price paths of its whole-game totals ladder
(see reconstruct_goals.py and fetch_event_paths.py):
  league, kickoff, the pre-game expected total (the model's prior), the dated goals, the final total,
  and a keep flag with the reason when a match must stay out of the fit.

The pre-game expected total is read from the ladder's Under prices at kickoff: P(total >= n) is
1 - Under(n - 0.5), and the mean of the total is the sum of these over n = 1..9. The prices are the last
traded ones, so they carry a little margin, and the tail above 8.5 goals is ignored (a few hundredths of a goal).

    python build_match_dataset.py --catalog catalog.json --paths paths.json --slugs slugs.json --out matches.json
"""
import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from goals_model import expected_total_from_unders  # noqa: E402
from reconstruct_goals import final_total, goal_times, ladders, load, price_at  # noqa: E402

LADDER = tuple(n + 0.5 for n in range(9))  # the 0.5 ... 8.5 lines a full ladder has
GENERIC_TAGS = {"Sports", "Games", "Soccer"}
EPSILON = 1e-9


def league_of(tags: list) -> str:
    named = [tag for tag in tags if tag not in GENERIC_TAGS]
    return named[0] if named else ""


def pregame_total(event: dict, paths: dict) -> tuple[float | None, str]:
    """(expected total of goals from the kickoff prices, "" or why it could not be read)."""
    unders = []
    for line in LADDER:
        row = event["lines"].get(line)
        path = paths.get(row["token_id"]) if row else None
        price = price_at(path, event["start"]) if path else None
        if price is None:
            return None, f"no kickoff price for the {line} line"
        unders.append(price)
    return expected_total_from_unders(unders), ""


def build_row(slug: str, event: dict, paths: dict, tags: list) -> dict:
    total = final_total(event["score"])
    row = {
        "event_slug": slug, "title": event["title"], "league": league_of(tags),
        "kickoff": datetime.fromtimestamp(event["start"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "final_score": event["score"], "final_total": total,
        "pregame_total": None, "goal_times_min": [], "goals_reconstructed": None,
        "bucket_seconds": None, "keep": False, "reason": "",
    }
    missing = [line for line in LADDER if line not in event["lines"] or event["lines"][line]["token_id"] not in paths]
    if missing:
        row["reason"] = f"missing paths for lines {missing}"
        return row
    row["bucket_seconds"] = max(paths[event["lines"][line]["token_id"]].get("bucket", 60) for line in LADDER)
    row["pregame_total"], why = pregame_total(event, paths)
    times = goal_times(event, paths)
    row["goal_times_min"] = [round((stamp - event["start"]) / 60, 1) for _, stamp in times]
    row["goals_reconstructed"] = len(times)
    if why:
        row["reason"] = why
    elif total is None:
        row["reason"] = "no final score"
    elif len(times) != total:
        row["reason"] = "reconstructed goals differ from the score (extra time, a shootout or a thin market)"
    else:
        row["keep"] = True
    return row


def build(catalog: list, paths: dict, slugs: set) -> list:
    events = ladders(catalog)
    tags_of = {}
    for item in catalog:
        tags_of.setdefault(item["event_slug"], item.get("leagues") or [])
    return [build_row(slug, events[slug], paths, tags_of.get(slug, []))
            for slug in sorted(slugs) if slug in events]


def summary(rows: list) -> str:
    kept = [row for row in rows if row["keep"]]
    lines = [f"matches: {len(rows)}, kept for the fit: {len(kept)}"]
    for reason, count in Counter(row["reason"] for row in rows if not row["keep"]).most_common():
        lines.append(f"  left out ({count}): {reason}")
    if kept:
        goals = sum(row["final_total"] for row in kept) / len(kept)
        prior = sum(row["pregame_total"] for row in kept) / len(kept)
        lines.append(f"mean goals {goals:.2f}, mean pre-game expected total {prior:.2f}")
        lines.append("per league (kept): " + ", ".join(f"{name} {count}" for name, count in
                                                        Counter(row["league"] for row in kept).most_common()))
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", required=True)
    parser.add_argument("--paths", required=True)
    parser.add_argument("--slugs", required=True, help="JSON list of the event slugs to include")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    rows = build(load(args.catalog), load(args.paths), set(load(args.slugs)))
    Path(args.out).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print(summary(rows))


if __name__ == "__main__":
    main()
