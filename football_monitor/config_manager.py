"""Persist league, Under-limit, schedule and report settings for the live monitor.

RuntimeConfig keeps an in-memory copy of a JSON file; changing the file externally
does not automatically reload it.
"""

import json
import os
import logging
import sqlite3
import tempfile
from typing import Dict, List
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger("ConfigManager")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

SUPPORTED_LEAGUES = {
    # Top European leagues. polymarket_tags are compared, case-insensitively, with the
    # exact labels of a Gamma event's tags.
    "Premier League": {"polymarket_tags": ["premier league", "epl"], "flag": "🏴󠁧󠁢󠁥󠁮󠁧󠁿"},
    "La Liga": {"polymarket_tags": ["la liga", "laliga"], "flag": "🇪🇸"},
    "Serie A": {"polymarket_tags": ["serie a", "sea"], "flag": "🇮🇹"},
    "Bundesliga": {"polymarket_tags": ["bundesliga"], "flag": "🇩🇪"},
    "Ligue 1": {"polymarket_tags": ["ligue 1"], "flag": "🇫🇷"},
    # Polymarket uses the league codes "por" and "ere" in these leagues' URLs.
    "Primeira Liga": {"polymarket_tags": ["primeira liga", "liga portugal", "liga portugal betclic", "por"], "flag": "🇵🇹"},
    "Eredivisie": {"polymarket_tags": ["eredivisie", "dutch eredivisie", "ere"], "flag": "🇳🇱"},
    # Gamma's label is "Israel Premier League", not the league's own name.
    "Israeli Premier League": {"polymarket_tags": ["israel premier league"], "flag": "🇮🇱"},
    # Gamma's labels (tags 105725 and 105704, read from /sports and /tags): "bel1" and "sui"
    # are only the slugs, and "Swiss Super League" only the display name.
    "Belgian Pro League": {"polymarket_tags": ["belgium pro league"], "flag": "🇧🇪"},
    "Swiss Super League": {"polymarket_tags": ["switzerland super league"], "flag": "🇨🇭"},
    # International Tournaments
    "World Cup": {"polymarket_tags": ["fifa world cup", "world cup"], "flag": "🌍"},
    "Euro Championship": {"polymarket_tags": ["euro", "european championship", "uefa euro"], "flag": "🇪🇺"},
    "UEFA Nations League": {"polymarket_tags": ["uefa nations league", "unl"], "flag": "🇪🇺"},
    # UEFA Club Competitions
    "Champions League": {"polymarket_tags": ["champions league", "ucl"], "flag": "🇪🇺"},
    "Europa League": {"polymarket_tags": ["europa league", "uel"], "flag": "🇪🇺"},
    "Conference League": {"polymarket_tags": ["conference league", "europa conference league", "uecl"], "flag": "🇪🇺"},
    # Domestic Cups
    "FA Cup": {"polymarket_tags": ["fa cup"], "flag": "🏴󠁧󠁢󠁥󠁮󠁧󠁿"},
    "Carabao Cup": {"polymarket_tags": ["carabao cup", "efl cup", "league cup"], "flag": "🏴󠁧󠁢󠁥󠁮󠁧󠁿"},
    "Copa del Rey": {"polymarket_tags": ["copa del rey"], "flag": "🇪🇸"},
    "DFB Pokal": {"polymarket_tags": ["dfb pokal", "dfb-pokal", "german cup"], "flag": "🇩🇪"},
    "Coppa Italia": {"polymarket_tags": ["coppa italia", "italian cup"], "flag": "🇮🇹"},
}

DEFAULT_ACTIVE_LEAGUES = [
    "Premier League",
    "La Liga",
    "Serie A",
    "Bundesliga",
    "Ligue 1",
    "Primeira Liga",
    "Eredivisie",
    "Israeli Premier League",
    "Belgian Pro League",
    "Swiss Super League",
    "World Cup",
    "UEFA Nations League",
]
DEFAULT_LEAGUE_TAGS = {
    label.lower(): name
    for name, data in SUPPORTED_LEAGUES.items()
    for label in (name, *data["polymarket_tags"])
}
UNDER_DEFAULT_THRESHOLDS = {5.5: 0.80, 6.5: 0.85, 7.5: 0.85, 8.5: 0.92}
# Monitoring hours are always Israel time; the schedule input takes no timezone.
MONITOR_TIMEZONE = "Asia/Jerusalem"
DEFAULT_ALERT_COOLDOWN_MINUTES = 15
MIN_ALERT_COOLDOWN_MINUTES = 5
MAX_ALERT_COOLDOWN_MINUTES = 20
# Automatic stop loss: sell when the best bid has fallen this many percent below the entry price.
DEFAULT_STOP_LOSS_PERCENT = 33.0  # about a third
MIN_STOP_LOSS_PERCENT = 20.0
MAX_STOP_LOSS_PERCENT = 60.0


def valid_stop_loss_percent(value) -> bool:
    """A real number (not a bool) from 20 to 60 with at most one decimal place."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return (MIN_STOP_LOSS_PERCENT <= value <= MAX_STOP_LOSS_PERCENT) and round(value, 1) == value


class RuntimeConfig:
    """Mutable runtime settings backed by an atomically replaced JSON file.

    Under limits are keyed by league and stringified goal line; absent entries use
    UNDER_DEFAULT_THRESHOLDS. Prices are dollar fractions, not cents.
    """
    def __init__(self, filepath=None):
        if filepath is None:
            filepath = os.path.join(SCRIPT_DIR, "config_state.json")
        self.filepath = filepath
        self._league_tags_db: sqlite3.Connection | None = None

        # Default settings
        self.active_leagues: List[str] = list(DEFAULT_ACTIVE_LEAGUES)
        # Leagues whose goalless halftimes are announced; independent of active_leagues, none by default.
        self.halftime_leagues: List[str] = []
        self.under_thresholds: Dict[str, Dict[str, float]] = {}
        self.monitor_start = "14:00"
        self.monitor_end = "23:00"
        self.monitor_timezone = MONITOR_TIMEZONE  # fixed: never loaded, saved or edited
        self.alert_cooldown_minutes = DEFAULT_ALERT_COOLDOWN_MINUTES
        self.fair_value_enabled = True
        self.auto_sell_enabled = False  # real sells: off until it is switched on in the menu
        self.stop_loss_percent = DEFAULT_STOP_LOSS_PERCENT
        self.nba_sell_enabled = False  # real sell orders on NBA bets: off until switched on in the menu
        self.load()

    def load(self):
        """Load saved fields, retaining defaults for absent or invalid fields.

        Fields of the removed websocket monitor (global and league thresholds) are
        ignored and dropped on the next save.
        """
        if os.path.exists(self.filepath):
            try:
                with open(self.filepath, 'r') as f:
                    data = json.load(f)
                self.active_leagues = data.get("active_leagues", self.active_leagues)
                self.under_thresholds = data.get("under_thresholds", {})
                halftime = data.get("halftime_leagues", [])
                if isinstance(halftime, list):
                    self.halftime_leagues = [name for name in SUPPORTED_LEAGUES if name in halftime]
                cooldown = data.get("alert_cooldown_minutes", DEFAULT_ALERT_COOLDOWN_MINUTES)
                if type(cooldown) is int and MIN_ALERT_COOLDOWN_MINUTES <= cooldown <= MAX_ALERT_COOLDOWN_MINUTES:
                    self.alert_cooldown_minutes = cooldown
                fair_value = data.get("fair_value_enabled", True)
                if type(fair_value) is bool:
                    self.fair_value_enabled = fair_value
                auto_sell = data.get("auto_sell_enabled", False)
                if type(auto_sell) is bool:
                    self.auto_sell_enabled = auto_sell
                nba_sell = data.get("nba_sell_enabled", False)
                if type(nba_sell) is bool:
                    self.nba_sell_enabled = nba_sell
                stop_loss = data.get("stop_loss_percent", DEFAULT_STOP_LOSS_PERCENT)
                if valid_stop_loss_percent(stop_loss):
                    self.stop_loss_percent = float(stop_loss)
                schedule = data.get("monitor_schedule", {})
                try:
                    self._validate_schedule(schedule.get("start", "14:00"), schedule.get("end", "23:00"))
                    self.monitor_start = schedule.get("start", "14:00")
                    self.monitor_end = schedule.get("end", "23:00")
                except (ValueError, TypeError, AttributeError):
                    logger.warning("Invalid monitoring schedule; using defaults")
                logger.info(f"Loaded config from {self.filepath}")
            except Exception as e:
                logger.error(f"Failed to load config: {e}")
        else:
            self.save()  # Create initial file

    def save(self):
        """Replace the config file atomically; return False on any write failure."""
        data = {
            "active_leagues": self.active_leagues,
            "halftime_leagues": self.halftime_leagues,
            "monitor_schedule": {"start": self.monitor_start, "end": self.monitor_end},
            "alert_cooldown_minutes": self.alert_cooldown_minutes,
            "fair_value_enabled": self.fair_value_enabled,
            "auto_sell_enabled": self.auto_sell_enabled,
            "stop_loss_percent": self.stop_loss_percent,
            "nba_sell_enabled": self.nba_sell_enabled,
        }
        if self.under_thresholds:
            data["under_thresholds"] = self.under_thresholds
        # Write a temporary file and rename it over the target. os.replace is
        # atomic, so a crash mid-save leaves the previous config intact instead of a
        # truncated file -- which load() would fail to parse and silently replace with
        # the default league list, turning a bad moment into changed alert behaviour.
        try:
            directory = os.path.dirname(self.filepath) or "."
            fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".config_state-",
                                            suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(data, f, indent=4)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self.filepath)
            except Exception:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
                raise
            return True
        except Exception as e:
            logger.error(f"Failed to save config: {e}")
            return False

    def get_under_threshold(self, league: str, line: float) -> float:
        """Resolve a league override or the built-in default for a supported line."""
        return self.under_thresholds.get(league, {}).get(str(line), UNDER_DEFAULT_THRESHOLDS[line])

    def set_alert_cooldown(self, minutes: int) -> bool:
        if type(minutes) is not int or not MIN_ALERT_COOLDOWN_MINUTES <= minutes <= MAX_ALERT_COOLDOWN_MINUTES:
            raise ValueError("Invalid alert cooldown")
        previous = self.alert_cooldown_minutes
        self.alert_cooldown_minutes = minutes
        if self.save():
            return True
        self.alert_cooldown_minutes = previous
        return False

    def set_fair_value(self, enabled: bool) -> bool:
        previous = self.fair_value_enabled
        self.fair_value_enabled = enabled
        if self.save():
            return True
        self.fair_value_enabled = previous
        return False

    def set_auto_sell(self, enabled: bool) -> bool:
        """Persist whether the automatic stop loss sells real positions; roll back if saving fails."""
        if type(enabled) is not bool:
            raise ValueError("Invalid auto sell setting")
        previous = self.auto_sell_enabled
        self.auto_sell_enabled = enabled
        if self.save():
            return True
        self.auto_sell_enabled = previous
        return False

    def set_nba_sell(self, enabled: bool) -> bool:
        """Persist whether NBA bets get a sell order; roll back if saving fails."""
        if type(enabled) is not bool:
            raise ValueError("Invalid NBA sell setting")
        previous = self.nba_sell_enabled
        self.nba_sell_enabled = enabled
        if self.save():
            return True
        self.nba_sell_enabled = previous
        return False

    def set_stop_loss_percent(self, percent) -> bool:
        """Persist the stop-loss drawdown (20-60, one decimal at most); roll back if saving fails."""
        if not valid_stop_loss_percent(percent):
            raise ValueError("Invalid stop loss percent")
        previous = self.stop_loss_percent
        self.stop_loss_percent = float(percent)
        if self.save():
            return True
        self.stop_loss_percent = previous
        return False

    @staticmethod
    def _validate_schedule(start, end):
        for value in (start, end):
            if not isinstance(value, str) or len(value) != 5 or value[2] != ":" or not (value[:2] + value[3:]).isdigit():
                raise ValueError("Use HH:MM")
            hour, minute = map(int, value.split(":"))
            if hour > 23 or minute > 59:
                raise ValueError("Invalid time")
        if start == end:
            raise ValueError("Start and end must differ")

    def set_monitor_schedule(self, start, end):
        """Validate and persist a daily schedule (local time in MONITOR_TIMEZONE); roll back memory if saving fails.

        A single-digit hour such as "9:00" is stored as "09:00", since times compare as text.
        """
        start, end = (f"0{v}" if isinstance(v, str) and len(v) == 4 and v[1] == ":" else v for v in (start, end))
        self._validate_schedule(start, end)
        previous = (self.monitor_start, self.monitor_end)
        self.monitor_start, self.monitor_end = start, end
        if self.save():
            return True
        self.monitor_start, self.monitor_end = previous
        return False

    def monitoring_active(self, now):
        """Check a timezone-aware instant against the half-open daily window.

        When start is later than end, the window crosses midnight.
        """
        local = now.astimezone(ZoneInfo(self.monitor_timezone))
        current = local.strftime("%H:%M")
        if self.monitor_start < self.monitor_end:
            return self.monitor_start <= current < self.monitor_end
        return current >= self.monitor_start or current < self.monitor_end

    def next_monitor_start(self, now):
        """Find the next active minute as a real instant, accounting for DST changes."""
        # Search real instants so skipped and repeated local times at DST changes
        # reflect when the monitor can actually become active.
        candidate = now.astimezone(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=1)
        for _ in range(3 * 24 * 60):
            if self.monitoring_active(candidate):
                return candidate.astimezone(ZoneInfo(self.monitor_timezone))
            candidate += timedelta(minutes=1)
        raise ValueError("Could not find the next monitoring window")

    def set_under_threshold(self, league: str, line: float, price: float) -> bool:
        """Persist one validated override, restoring the prior state on save failure."""
        if league not in SUPPORTED_LEAGUES or line not in UNDER_DEFAULT_THRESHOLDS or not 0 < price <= 1:
            raise ValueError("Invalid league, goal line or price")
        previous = self.under_thresholds
        overrides = previous.get(league, {}) | {str(line): price}
        self.under_thresholds = previous | {league: overrides}
        if self.save():
            return True
        self.under_thresholds = previous
        return False

    def set_under_threshold_all_leagues(self, line: float, price: float) -> bool:
        """Replace one line for all supported leagues in one atomic config save."""
        if line not in UNDER_DEFAULT_THRESHOLDS or not 0 < price <= 1:
            raise ValueError("Invalid goal line or price")
        previous = self.under_thresholds
        self.under_thresholds = previous | {
            league: previous.get(league, {}) | {str(line): price}
            for league in SUPPORTED_LEAGUES
        }
        if self.save():
            return True
        self.under_thresholds = previous
        return False

    def toggle_league(self, league_name: str) -> bool:
        """Toggle a league's active state. Return the new state (True if active)."""
        if league_name not in SUPPORTED_LEAGUES:
            return False

        if league_name in self.active_leagues:
            self.active_leagues.remove(league_name)
            self.save()
            return False
        else:
            self.active_leagues.append(league_name)
            self.save()
            return True

    def toggle_halftime_league(self, league_name: str) -> bool:
        """Toggle the 0-0 halftime alert of a league. Return the new state; roll back if saving fails."""
        if league_name not in SUPPORTED_LEAGUES:
            raise ValueError("Invalid league")
        previous = self.halftime_leagues
        enabled = league_name not in previous
        chosen = {*previous, league_name} if enabled else set(previous) - {league_name}
        self.halftime_leagues = [name for name in SUPPORTED_LEAGUES if name in chosen]
        if self.save():
            return enabled
        self.halftime_leagues = previous
        return not enabled

    def set_halftime_leagues(self, enabled: bool) -> bool:
        """Switch the 0-0 halftime alert on for every supported league, or off for all; roll back if saving fails."""
        previous = self.halftime_leagues
        self.halftime_leagues = list(SUPPORTED_LEAGUES) if enabled else []
        if self.save():
            return True
        self.halftime_leagues = previous
        return False

    def use_league_tags(self, db: sqlite3.Connection) -> None:
        """Seed the runtime mapping in the monitor's existing SQLite database."""
        with db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS league_tags (
                    label_key TEXT PRIMARY KEY,
                    league TEXT NOT NULL,
                    label TEXT NOT NULL
                )
            """)
            db.executemany("""
                INSERT OR IGNORE INTO league_tags (label_key, league, label) VALUES (?, ?, ?)
            """, [(key, league, key) for key, league in DEFAULT_LEAGUE_TAGS.items()])
        self._league_tags_db = db

    def league_labels(self, league: str) -> list[str]:
        if self._league_tags_db is None:
            return [label for label, owner in DEFAULT_LEAGUE_TAGS.items() if owner == league]
        return [label for label, in self._league_tags_db.execute(
            "SELECT label FROM league_tags WHERE league = ?", (league,)
        )]

    def match_league_name(self, polymarket_league_name: str) -> str:
        """Match an exact Polymarket tag label case-insensitively."""
        key = polymarket_league_name.lower()
        if self._league_tags_db is None:
            return DEFAULT_LEAGUE_TAGS.get(key, "")
        row = self._league_tags_db.execute("SELECT league FROM league_tags WHERE label_key = ?", (key,)).fetchone()
        return row[0] if row else ""

    def add_league_tag(self, league: str, label: str) -> bool:
        """Save an approved alias without taking a label from another league."""
        if league not in SUPPORTED_LEAGUES or not label.strip() or len(label) > 120:
            raise ValueError("Invalid league or tag label")
        if self._league_tags_db is None:
            raise RuntimeError("SQLite league tags are unavailable")
        with self._league_tags_db:
            row = self._league_tags_db.execute("""
                INSERT OR IGNORE INTO league_tags (label_key, league, label) VALUES (?, ?, ?)
            """, (label.lower(), league, label))
            if not row.rowcount and self.match_league_name(label) != league:
                raise ValueError("The tag is already mapped to another league")
        return bool(row.rowcount)
