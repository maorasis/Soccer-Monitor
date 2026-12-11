"""The daily report: one line per position bought that day, then a summary of the last 7 days.

Days are Israel calendar days (as in the soccer bot's report), assigned by the time of the buy.
"""
from __future__ import annotations

import html
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from leagues import SUPPORTED_LEAGUES
from rules import MORE_MARKETS

D = Decimal
ZONE = ZoneInfo('Asia/Jerusalem')
STATS_DAYS = 7
SEPARATOR = '━' * 16
PENDING = ('ENTERING', 'OPEN', 'HOLD_SETTLEMENT')


def day_bounds(day: date, zone=ZONE):
    start = datetime(day.year, day.month, day.day, tzinfo=zone)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def cents(price) -> str:
    return f'{D(price) * 100:.1f}'.rstrip('0').rstrip('.') + '¢'


def dollars(value) -> str:
    value = D(value)
    return f'{"+" if value >= 0 else "−"}${abs(value):.2f}'


def is_pending(position) -> bool:
    return position['status'] in PENDING


def net(position) -> Decimal:
    return D(position['net_pnl_usdc'])


def is_win(position) -> bool:
    return not is_pending(position) and position['net_pnl_usdc'] is not None and net(position) > 0


def is_loss(position) -> bool:
    return not is_pending(position) and position['net_pnl_usdc'] is not None and net(position) <= 0


def result_text(position) -> str:
    status = position['status']
    if status == 'HOLD_SETTLEMENT':
        return '⏳ holding to settlement'
    if is_pending(position):
        return '⏳'
    if position['net_pnl_usdc'] is None:
        return '➖'
    pnl = dollars(net(position))
    held = ''
    if position['exit_ts'] and position['entry_ts']:
        held = f' (+{int((position["exit_ts"] - position["entry_ts"]) // 60)} min)'
    if status == 'TP_FILLED':
        return f'✅ {pnl} · 🎯 {cents(position["exit_price"])}{held}'
    if status == 'SETTLED_WIN':
        return f'✅ {pnl} · 🏁 settled'
    if status == 'SETTLED_LOSS':
        return f'❌ {pnl}'
    if status == 'MANUAL_SOLD':
        return f'🚪 {pnl} · sold {cents(position["exit_price"])}{held}'
    if status == 'SL_FILLED':
        return f'🛡️ {pnl} · stop {cents(position["exit_price"])}{held}'
    return pnl


def line_for(position, zone=ZONE) -> str:
    when = datetime.fromtimestamp(position['entry_ts'], zone).strftime('%H:%M')
    return f'{when} U{position["line"]:g} @ {cents(position["entry_price"])} → {result_text(position)}'


def clean_title(title) -> str:
    return MORE_MARKETS.sub('', title or '').strip()


def tally(positions):
    wins = sum(is_win(p) for p in positions)
    losses = sum(is_loss(p) for p in positions)
    pending = sum(is_pending(p) for p in positions)
    total = sum((net(p) for p in positions if p['net_pnl_usdc'] is not None and not is_pending(p)), D(0))
    return wins, losses, pending, total


def rate(wins, losses) -> str:
    return f'{100 * wins / (wins + losses):.0f}%' if wins + losses else '–'


def day_lines(positions, zone=ZONE) -> list[str]:
    out = []
    leagues = {}
    for p in positions:
        leagues.setdefault(p['league'] or 'Other', {}).setdefault(clean_title(p['title']) or p['match_id'], []).append(p)
    for league, matches in leagues.items():
        out.append(f'🏆 <b>{html.escape(league)}</b> {SUPPORTED_LEAGUES.get(league, "")}'.rstrip())
        for title, rows in matches.items():
            out.append(f'⚽ {html.escape(title)}')
            out.extend(line_for(p, zone) for p in rows)
        out.append('')
    return out


def format_report(day: date, positions, week, zone=ZONE) -> str:
    """`week` is [(date, positions)] for the last STATS_DAYS days ending with `day`, oldest first."""
    wins, losses, pending, total = tally(positions)
    text = [f'📅 <b>Under Trader report</b> · {day.strftime("%a %d %b")}', '']
    text += day_lines(positions, zone)
    summary = f'💵 Net {dollars(total)} · {wins} won · {losses} lost'
    text.append(summary + (f' · {pending} pending' if pending else ''))
    text += ['', SEPARATOR, f'📆 <b>Last {STATS_DAYS} days</b>']
    all_rows = []
    for each, rows in week:
        all_rows += rows
        w, l, p, t = tally(rows)
        label = each.strftime('%a %d %b')
        if rows:
            text.append(f'{label} · {len(rows)} trades · {w}✅ {l}❌' + (f' {p}⏳' if p else '') + f' · {dollars(t)}')
        else:
            text.append(f'{label} · no trades')
    w, l, p, t = tally(all_rows)
    text.append(f'📊 Total {len(all_rows)} trades · win rate {rate(w, l)} · net {dollars(t)}')
    return '\n'.join(text)


def build_report(store, day: date, zone=ZONE):
    """The report text for `day`, or None when nothing was bought that day."""
    start, end = day_bounds(day, zone)
    positions = store.positions_entered_between(start, end)
    if not positions:
        return None
    week = []
    for back in range(STATS_DAYS - 1, -1, -1):
        each = day - timedelta(days=back)
        week.append((each, store.positions_entered_between(*day_bounds(each, zone))))
    return format_report(day, positions, week, zone)
