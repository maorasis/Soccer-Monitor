"""Resolve a reported Polymarket match and explain current alert eligibility."""

import asyncio
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import aiohttp

from config_manager import RuntimeConfig, UNDER_DEFAULT_THRESHOLDS
from daily_report import clean_title
from market_discovery import (
    GAMMA_URL,
    event_league,
    event_live_status,
    fetch_events,
    fetch_order_books,
    lowest_ask,
    main_event,
    under_market,
)


@dataclass(frozen=True)
class ReportedMatch:
    title: str
    slug: str
    events: tuple[dict, ...]
    market_slug: str = ""

    def markets(self):
        for event in self.events:
            for market in event.get("markets") or []:
                if self.market_slug:
                    if market.get("slug") != self.market_slug:
                        continue
                elif market.get("sportsMarketType") != "totals":
                    continue
                yield event, market


@dataclass(frozen=True)
class MarketDiagnosis:
    text: str
    tags_to_add: tuple[str, ...]


def parse_polymarket_link(link: str) -> tuple[str, str, str]:
    """Allow only Polymarket links and send only validated slugs to Gamma."""
    url = urlsplit(link.strip())
    parts = url.path.strip("/").split("/")
    error = "Send a Polymarket game or market link."
    if url.scheme != "https" or url.netloc.lower() not in {"polymarket.com", "www.polymarket.com"}:
        raise ValueError(error)
    if not all(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,239}", part) for part in parts):
        raise ValueError(error)
    if parts[0] == "event" and len(parts) in (2, 3):
        return "events", parts[1], parts[2] if len(parts) == 3 else ""
    if parts[0] == "market" and len(parts) == 2:
        return "markets", parts[1], ""
    if parts[0] == "sports" and len(parts) >= 3:
        return "events", parts[-1], ""
    raise ValueError(error)


def _competition_key(name: str) -> str:
    name = re.sub(r"[-_ ]20\d{2}(?:[-_/](?:20)?\d{2})?$", "", name.lower())
    return "".join(char for char in name if char.isalnum())


class MarketDiagnostics:
    def __init__(self, session, config: RuntimeConfig, db: sqlite3.Connection):
        self.session = session
        self.config = config
        self.db = db

    async def _by_slug(self, kind: str, slug: str) -> dict:
        async with self.session.get(f"{GAMMA_URL}/{kind}/slug/{slug}") as response:
            if response.status == 404:
                return {}
            response.raise_for_status()
            return await response.json()

    async def resolve(self, link: str) -> ReportedMatch:
        kind, slug, market_slug = parse_polymarket_link(link)
        if kind == "markets":
            market_slug = slug
            market = await self._by_slug(kind, slug)
            related_slugs = [item["slug"] for item in market.get("events") or [] if item.get("slug")]
            if not market or len(set(related_slugs)) > 1:
                raise ValueError("Could not identify one match. Send the game link from Polymarket.")
            slug = related_slugs[0] if related_slugs else slug

        dated_match = re.match(r"^(.+?-\d{4}-\d{2}-\d{2})(?:-|$)", slug)
        main_slug = dated_match[1] if dated_match else slug.removesuffix("-more-markets")
        slugs = tuple(dict.fromkeys((slug, main_slug, f"{main_slug}-more-markets")))
        results = await asyncio.gather(*(self._by_slug("events", item) for item in slugs))
        events = tuple(event for event in results if event.get("slug") in slugs)
        if not events or (kind == "events" and not results[0]):
            raise ValueError("Could not find that game on Polymarket. Check the link and try again.")
        main = next((event for event in events if event["slug"] == main_slug), events[0])
        match = ReportedMatch(clean_title(main["title"]), main["slug"], events, market_slug)
        if market_slug and not any(match.markets()):
            raise ValueError("Could not find that market in the game. Send the game link to check its Under lines.")
        return match

    def _tag_candidates(self, event: dict, league: str, parent: dict) -> set[str]:
        known = {_competition_key(label) for label in self.config.league_labels(league)}
        identity = set(known)
        for source in (event, parent):
            for series in source.get("series") or []:
                keys = {_competition_key(series.get(field) or "") for field in ("title", "slug", "ticker")} - {""}
                if keys & known:
                    identity.update(keys)

        candidates = set()
        for tag in event.get("tags") or []:
            label = tag.get("label") or ""
            if not label.strip() or len(label) > 120 or self.config.match_league_name(label):
                continue
            if {_competition_key(label), _competition_key(tag.get("slug") or "")} & identity:
                candidates.add(label)
        return candidates

    async def diagnose(self, match: ReportedMatch, league: str, now: datetime) -> MarketDiagnosis:
        """Compare the reported market with the discovery and alert rules at the current time."""
        recent = await asyncio.gather(*(self._by_slug("events", event["slug"]) for event in match.events))
        if any(not event for event in recent):
            raise ValueError("The reported event is no longer available")
        current = ReportedMatch(match.title, match.slug, tuple(recent), match.market_slug)
        markets = list(current.markets())
        if not markets and match.market_slug:
            return MarketDiagnosis("The selected market is no longer listed under this match.", ())
        market_details = [(event, market, *under_market(market)) for event, market in markets]
        if not match.market_slug:
            market_details = [detail for detail in market_details if detail[2] in UNDER_DEFAULT_THRESHOLDS]
            if not market_details:
                return MarketDiagnosis("No supported full-game Under lines found for this game.", ())

        events_by_slug = {event["slug"]: event for event in current.events}
        soccer_slugs = {event["slug"] for event in await fetch_events(self.session, {
            "slug": list(events_by_slug),
            "tag_slug": "soccer",
            "limit": "100",
        })}
        active_tokens = list(dict.fromkeys(token for _, _, _, token, reason in market_details if not reason))
        try:
            books = await fetch_order_books(self.session, active_tokens)
        except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError, TypeError):
            books = None

        local = now.astimezone(ZoneInfo(self.config.monitor_timezone))
        summary = [f"Current check · {local:%Y-%m-%d %H:%M %Z}"]
        if not self.config.monitoring_active(now):
            summary.append("The monitor is outside its scheduled hours.")
        if league not in self.config.active_leagues:
            summary.append(f"Monitoring is disabled for {league}.")

        candidates = set()
        tag_unresolved = False
        for event, market, line, token, reason in market_details:
            slug = event["slug"]
            parent = main_event(slug, events_by_slug)
            in_soccer = slug in soccer_slugs
            live_parent = parent if parent.get("slug") in soccer_slugs and parent.get("closed") is not True else {}
            live_reason, _ = event_live_status(event, live_parent, now)
            mapped = event_league(event, self.config)
            heading = f"Under {line:g}" if line is not None else (market.get("question") or "Reported market")[:160]
            if slug.endswith("-more-markets"):
                heading += " · More Markets"
            summary.append(f"\n{heading}")

            if not in_soccer:
                summary.append("• This event is missing from Gamma's soccer filter. A league tag cannot fix that.")
            if event.get("closed") is True:
                summary.append("• Gamma marks the event closed.")
            elif live_reason:
                summary.append(f"• {live_reason}")
            if mapped != league:
                if mapped:
                    summary.append(f"• The scanner assigns this event to {mapped} from its tags.")
                else:
                    labels = ", ".join(tag["label"] for tag in event.get("tags") or [] if tag.get("label"))
                    summary.append(f"• No recognized competition tag. Gamma tags: {labels[:450] or 'none'}")
                    if in_soccer and token:
                        suggestions = self._tag_candidates(event, league, parent)
                        candidates.update(suggestions)
                        tag_unresolved |= not suggestions
            if reason:
                summary.append(f"• {reason}")
            if token:
                summary.extend(self._alert_status(mapped or league, line, token, books, now, not reason))

        if candidates:
            summary.append("\nChoose a tag below to add it to the selected competition.")
        if tag_unresolved:
            summary.append("\nSome events have no tag that can be linked to the selected competition.")
        summary.append("\nThis check uses current Gamma data and local alert history.")
        return MarketDiagnosis("\n".join(summary), tuple(sorted(candidates, key=str.lower)))

    def _alert_status(self, league, line, token, books, now, accepting_orders):
        status = []
        last = self.db.execute(
            "SELECT max(sent_at) FROM alert_log WHERE token_id = ?", (token,)
        ).fetchone()[0]
        if last is not None:
            sent_at = datetime.fromtimestamp(last, timezone.utc).astimezone(ZoneInfo(self.config.monitor_timezone))
            status.append(f"• Previous alert recorded at {sent_at:%Y-%m-%d %H:%M %Z} (delivery may be uncertain).")

        claimed = self.db.execute("""
            SELECT alert_rearms.due_at FROM alerted LEFT JOIN alert_rearms USING (token_id)
            WHERE alerted.token_id = ?
        """, (token,)).fetchone()
        if claimed:
            if claimed[0] is None:
                status.append("• Automatic repeat alerts are blocked until this line is rearmed.")
            elif claimed[0] > now.timestamp():
                due = datetime.fromtimestamp(claimed[0], timezone.utc).astimezone(ZoneInfo(self.config.monitor_timezone))
                status.append(f"• Rearm cooldown ends at {due:%Y-%m-%d %H:%M %Z}.")
        if not accepting_orders:
            return status
        if books is None or token not in books:
            status.append("• Current price could not be fetched.")
        else:
            price = lowest_ask(books[token])
            limit = self.config.get_under_threshold(league, line)
            if price is None:
                status.append(f"• No sell offer. Alert limit: {limit * 100:g}¢.")
            else:
                comparison = "above" if price > limit else "at or below"
                status.append(f"• Lowest ask {price * 100:g}¢ is {comparison} the {limit * 100:g}¢ limit.")
        return status
