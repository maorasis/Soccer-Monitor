"""List every settled soccer totals (Over/Under) market of the last N days from Polymarket (read-only research tool).

Writes one JSON list to stdout, one row per Under token:
    {token_id, condition_id, line, question, volume, won, event_slug, event_title, start_time, leagues, score}
`won` is True when the Under paid out. Only markets that finished decisively (a payout of 1 on one side) are kept.

Run where Polymarket is reachable (the Oracle server works):
    ssh <server> "python3 - --days 55" < football_monitor/scripts/fetch_totals_catalog.py > catalog.json
"""
import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

URL = "https://gamma-api.polymarket.com/events/keyset"
HEADERS = {"User-Agent": "Mozilla/5.0 (soccer-monitor research)", "Accept": "application/json"}
LINE = re.compile(r"(\d+\.5)")


def get(params: dict) -> dict:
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


def events_between(start: datetime, end: datetime) -> list:
    params = {"closed": "true", "tag_slug": "soccer", "limit": "50",
              "start_time_min": start.isoformat(timespec="seconds"),
              "start_time_max": end.isoformat(timespec="seconds")}
    events, seen = [], set()
    while True:
        page = get(params)
        events += page.get("events", [])
        cursor = page.get("next_cursor")
        if not cursor or cursor in seen:
            return events
        seen.add(cursor)
        params["after_cursor"] = cursor


def decode(value):
    return json.loads(value) if isinstance(value, str) else value


def rows_of(event: dict) -> list:
    leagues = [t.get("label") for t in event.get("tags") or [] if t.get("label")]
    out = []
    for market in event.get("markets") or []:
        if market.get("sportsMarketType") != "totals" or market.get("closed") is not True:
            continue
        try:
            outcomes, tokens, prices = decode(market["outcomes"]), decode(market["clobTokenIds"]), decode(market["outcomePrices"])
            under = outcomes.index("Under")
            payout = float(prices[under])
        except (KeyError, ValueError, TypeError):
            continue
        if payout not in (0.0, 1.0):
            continue
        match = LINE.search(market.get("question") or "")
        if not match:
            continue
        out.append({"token_id": tokens[under], "condition_id": market.get("conditionId"), "line": float(match.group(1)),
                    "question": market.get("question"), "volume": float(market.get("volumeNum") or market.get("volume") or 0),
                    "won": payout == 1.0, "event_slug": event.get("slug"), "event_title": event.get("title"),
                    "start_time": event.get("startTime"), "leagues": leagues, "score": event.get("score")})
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=55)
    args = parser.parse_args(sys.argv[1:])
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    rows = {}
    for back in range(args.days, 0, -1):
        start, end = now - timedelta(days=back), now - timedelta(days=back - 1)
        try:
            events = events_between(start, end)
        except Exception as exc:  # keep going: one bad day must not lose the rest
            print(f"{start:%Y-%m-%d}: {exc}", file=sys.stderr)
            continue
        for event in events:
            for row in rows_of(event):
                rows[row["token_id"]] = row
        print(f"{start:%Y-%m-%d}: {len(events)} events, {len(rows)} markets so far", file=sys.stderr)
        time.sleep(0.2)
    json.dump(list(rows.values()), sys.stdout)


if __name__ == "__main__":
    main()
