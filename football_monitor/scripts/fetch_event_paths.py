"""Download the price path of many settled Under tokens from Polymarket (read-only research tool).

Input: a JSON list of rows with token_id and start_time (a subset of fetch_totals_catalog.py's output).
Output (stdout): {token_id: {"bucket": seconds, "points": [[unix_ts, price], ...]}}.
Each path covers 15 minutes before kickoff until 5 hours after it, so the settlement point is included.
Under (n - 0.5) pays out at 0 from the n-th goal on: its price collapsing marks the n-th goal's time.

Granularity: 1-minute points for kickoffs younger than FINE_DAYS, 5-minute points before that
(Polymarket's documented minimums are about 7 and 60 days).

    ssh <server> "python3 - --selection -" < combined.py > paths.json
`combined.py` is this file with a line `SELECTION = [...]` prepended (the server only receives stdin).
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

URL = "https://data-api.polymarket.com/v2/prices-history"
HEADERS = {"User-Agent": "Mozilla/5.0 (soccer-monitor research)", "Accept": "application/json"}
FINE_DAYS = 6.5
BEFORE_KICKOFF = 900
AFTER_KICKOFF = 5 * 3600
WORKERS = 8


def fetch(params: dict) -> dict:
    url = URL + "?" + urllib.parse.urlencode(params)
    for attempt in range(6):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=60) as response:
                return json.load(response)
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            code = getattr(exc, "code", None)
            if attempt < 5 and (code is None or code in (406, 429, 500, 502, 503, 504)):
                time.sleep(2 ** attempt)
                continue
            raise
    raise RuntimeError("unreachable")


def one(row: dict) -> tuple[str, dict]:
    kickoff = datetime.fromisoformat(row["start_time"].replace("Z", "+00:00")).timestamp()
    bucket = 60 if time.time() - kickoff < FINE_DAYS * 86400 else 300
    params = {"token_id": row["token_id"], "start": int(kickoff) - BEFORE_KICKOFF,
              "end": int(kickoff) + AFTER_KICKOFF, "bucket_seconds": bucket, "limit": 10000}
    points = []
    try:
        while True:
            page = fetch(params)
            points += [[p["timestamp"], p["price"]] for p in page.get("data", [])]
            cursor = (page.get("pagination") or {}).get("next_cursor")
            if not cursor:
                break
            params["cursor"] = cursor
    except Exception as exc:  # one bad token must not lose the others
        print(f"{row['token_id'][:12]}: {exc}", file=sys.stderr)
        return row["token_id"], {"bucket": bucket, "points": [], "error": str(exc)}
    return row["token_id"], {"bucket": bucket, "points": points}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--selection", default="-", help="path of the JSON selection; '-' uses an embedded SELECTION")
    args = parser.parse_args(sys.argv[1:])
    rows = globals().get("SELECTION") if args.selection == "-" else json.load(open(args.selection))
    result, done = {}, 0
    with ThreadPoolExecutor(WORKERS) as pool:
        for token, data in pool.map(one, rows):
            result[token] = data
            done += 1
            if done % 500 == 0:
                print(f"{done}/{len(rows)}", file=sys.stderr)
    json.dump(result, sys.stdout)
    print(f"{len(result)} tokens, {sum(len(v['points']) for v in result.values())} points, "
          f"{sum('error' in v for v in result.values())} errors", file=sys.stderr)


if __name__ == "__main__":
    main()
