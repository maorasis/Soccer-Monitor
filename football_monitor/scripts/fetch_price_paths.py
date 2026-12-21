"""Download the in-game price path of every alerted market from Polymarket (read-only research tool).

For each distinct token in the alert log it asks Polymarket's public Data API v2 (`/v2/prices-history`)
for the price from just before the first alert until a few hours after the last one, and writes one JSON
file: {token_id: {"alerts": [...alert rows...], "points": [[unix_ts, price], ...]}}.

Granularity: 1-minute points exist for about the last 7 days, 5-minute points for about 60 days
(Polymarket's documented minimums), so alerts older than FINE_DAYS get 5-minute points.
The last point of a resolved market is the settlement (price 1.0 or 0.0).

Run it where Polymarket is reachable (the Oracle server works; some office networks reset the connection):
    ssh <server> "python3 - --db /home/ubuntu/soccer_monitor/soccer_monitor/live_under_alerts.sqlite3" \
        < soccer_monitor/scripts/fetch_price_paths.py > price_paths.json
The alert database is opened read-only. Nothing is written except the output file.
"""
import argparse
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

URL = "https://data-api.polymarket.com/v2/prices-history"
FINE_DAYS = 6.5          # younger than this: 1-minute points
AFTER_LAST_ALERT = 6 * 3600
BEFORE_FIRST_ALERT = 600


def fetch(params: dict) -> dict:
    request = urllib.request.Request(URL + "?" + urllib.parse.urlencode(params),
                                     headers={"User-Agent": "soccer-monitor-research"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(2 ** attempt)
                continue
            raise
        except urllib.error.URLError:
            if attempt < 4:
                time.sleep(2 ** attempt)
                continue
            raise
    raise RuntimeError("unreachable")


def token_path(token: str, start: int, end: int, bucket: int) -> list:
    points, cursor = [], None
    while True:
        params = {"token_id": token, "start": start, "end": end, "bucket_seconds": bucket, "limit": 10000}
        if cursor:
            params["cursor"] = cursor
        page = fetch(params)
        points += [[p["timestamp"], p["price"]] for p in page.get("data", [])]
        cursor = (page.get("pagination") or {}).get("next_cursor")
        if not cursor:
            return points
        time.sleep(0.1)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, help="path of live_under_alerts.sqlite3 (opened read-only)")
    args = parser.parse_args(sys.argv[1:])
    db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    alerts: dict[str, list] = {}
    for row in db.execute("SELECT * FROM alert_log ORDER BY sent_at"):
        alerts.setdefault(row["token_id"], []).append(dict(row))
    now = time.time()
    result = {}
    for number, (token, rows) in enumerate(alerts.items(), 1):
        first, last = rows[0]["sent_at"], rows[-1]["sent_at"]
        bucket = 60 if now - first < FINE_DAYS * 86400 else 300
        try:
            points = token_path(token, int(first) - BEFORE_FIRST_ALERT, int(min(now, last + AFTER_LAST_ALERT)), bucket)
        except Exception as exc:  # keep going: one bad market must not lose the others
            print(f"{number}/{len(alerts)} {rows[0]['title'][:40]}: {exc}", file=sys.stderr)
            points = []
        result[token] = {"alerts": rows, "bucket": bucket, "points": points}
        time.sleep(0.1)
    json.dump(result, sys.stdout)
    print(f"{len(result)} tokens, {sum(len(v['points']) for v in result.values())} points", file=sys.stderr)


if __name__ == "__main__":
    main()
