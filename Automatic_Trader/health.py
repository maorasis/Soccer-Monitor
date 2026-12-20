"""What the bot already knows about its own connections. Recorded from calls it makes anyway: opening the
Health screen probes nothing (the soccer bot's ApiHealth works the same way)."""
from __future__ import annotations

import time

DEP_ALERTS = 'Alert database'
DEP_LOOP = 'Trading loop'
DEP_BOOKS = 'Polymarket order books'
DEP_ORDERS = 'Polymarket orders'
DEP_RESULTS = 'Polymarket results'
DEP_RPC = 'Polygon balance (RPC)'
DEP_TELEGRAM = 'Telegram menu'
ORDER = (DEP_LOOP, DEP_ALERTS, DEP_BOOKS, DEP_ORDERS, DEP_RESULTS, DEP_RPC, DEP_TELEGRAM)


def ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f'{seconds} s ago'
    if seconds < 3600:
        return f'{seconds // 60} min ago'
    if seconds < 86400:
        return f'{seconds // 3600} h {seconds % 3600 // 60} min ago'
    return f'{seconds // 86400} d ago'


class Health:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.started = clock()
        self.items: dict[str, dict] = {}

    def ok(self, name):
        self.items.setdefault(name, {})['ok'] = self.clock()

    def fail(self, name, error=''):
        item = self.items.setdefault(name, {})
        item['fail'], item['error'] = self.clock(), error

    def line(self, name) -> str:
        item = self.items.get(name)
        if not item:
            return f'⚪ {name} · not used yet'
        now = self.clock()
        ok, fail = item.get('ok'), item.get('fail')
        if fail is not None and (ok is None or fail >= ok):
            since = f' · last OK {ago(now - ok)}' if ok is not None else ''
            return f'❌ {name} · failed {ago(now - fail)} ({item.get("error") or "error"}){since}'
        return f'✅ {name} · OK {ago(now - ok)}'

    def lines(self) -> list[str]:
        return [self.line(name) for name in ORDER]

    def uptime(self) -> str:
        return ago(self.clock() - self.started).replace(' ago', '')
