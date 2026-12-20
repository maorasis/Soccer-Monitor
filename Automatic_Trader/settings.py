"""Settings changed from the Telegram menu, saved in the state database so a restart keeps them."""
from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation

from leagues import DEFAULT_ACTIVE_LEAGUES, SUPPORTED_LEAGUES
from rules import DEFAULT_STAKE, MAX_STAKE, MIN_STAKE


def parse_stake(text):
    """Decimal dollars from user text ('250', '$250', '99.5'), or None when it is not an allowed amount."""
    try:
        value = Decimal(str(text).strip().lstrip('$').replace(',', ''))
    except InvalidOperation:
        return None
    if not value.is_finite() or not MIN_STAKE <= value <= MAX_STAKE or value != value.quantize(Decimal('0.01')):
        return None
    return value


class Settings:
    # Trading hours (Israel time) as ('HH:MM', 'HH:MM'), or None for any hour.
    def __init__(self, store):
        self.store = store

    @property
    def paused(self):
        return self.store.get('paused', '0') == '1'

    def set_paused(self, paused):
        self.store.put('paused', '1' if paused else '0')

    @property
    def hours(self):
        saved = self.store.get('hours')
        return tuple(saved.split('-')) if saved else None

    def set_hours(self, start, end):
        self.store.put('hours', f'{start}-{end}')

    def clear_hours(self):
        self.store.put('hours', '')

    @property
    def stake(self):
        try:
            return Decimal(self.store.get('stake', str(DEFAULT_STAKE)))
        except InvalidOperation:
            return DEFAULT_STAKE

    def set_stake(self, stake):
        self.store.put('stake', stake)

    @property
    def leagues(self):
        """Enabled league names, in the soccer bot's order."""
        saved = self.store.get('leagues')
        try:
            enabled = set(json.loads(saved)) if saved else set(DEFAULT_ACTIVE_LEAGUES)
        except (ValueError, TypeError):
            enabled = set(DEFAULT_ACTIVE_LEAGUES)  # a damaged saved list falls back to the defaults
        return [name for name in SUPPORTED_LEAGUES if name in enabled]

    def toggle_league(self, name):
        if name not in SUPPORTED_LEAGUES:
            return None
        enabled = set(self.leagues)
        enabled.symmetric_difference_update({name})
        self.store.put('leagues', json.dumps(sorted(enabled)))
        return name in enabled
