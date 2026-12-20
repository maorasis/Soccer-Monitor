"""Texts of the menu screens that show live or historical data (pure functions: no network, no database)."""
from __future__ import annotations

import html
from datetime import datetime
from decimal import Decimal

import hours
from decisions import explain
from health import ago
from leagues import SUPPORTED_LEAGUES
from report import ZONE, cents, clean_title, dollars, rate

D = Decimal


# ---- Positions -------------------------------------------------------------------------------------------
def position_block(index, position, book, now):
    shares, invested = D(position['shares']), D(position['usdc_invested'])
    flag = SUPPORTED_LEAGUES.get(position['league'] or '', '')
    title = html.escape(clean_title(position['title']) or position['match_id'])
    lines = [f'<b>{index}.</b> ⚽ {title} · U{position["line"]:g} {flag}'.rstrip()]
    bid = book.best_bid if book is not None else None
    line = f'   Bought {cents(position["entry_price"])}'
    if bid is not None:
        line += f' · bid {cents(bid)} · {dollars(shares * bid - invested)} unrealized'
    else:
        line += ' · bid unavailable'
    lines.append(line)
    held = int((now - (position['entry_ts'] or now)) // 60)
    if position['status'] == 'HOLD_SETTLEMENT':
        lines.append(f'   ⏳ holding to settlement · {held} min')
    elif position['tp_target_price']:
        lines.append(f'   🎯 sell order {cents(position["tp_target_price"])} · {held} min')
    else:
        lines.append(f'   🎯 sell order being placed · {held} min')
    return '\n'.join(lines)


def positions_text(positions, books, now):
    if not positions:
        return '📂 <b>Positions</b>\n\nNo open positions.'
    blocks = [position_block(i, p, books.get(p['token_id']), now) for i, p in enumerate(positions, 1)]
    return '📂 <b>Positions</b> (unrealized, before fees)\n\n' + '\n\n'.join(blocks)


def sell_confirmation(position, book):
    title = html.escape(clean_title(position['title']) or position['match_id'])
    shares = D(position['shares'])
    text = [f'🚪 <b>Sell now?</b>', f'⚽ {title} · U{position["line"]:g}', f'{shares:.2f} shares, bought at {cents(position["entry_price"])}']
    if book is not None and book.best_bid is not None:
        text.append(f'Best bid {cents(book.best_bid)}: about ${shares * book.best_bid:.2f} out (market sale, at most 5¢ under the bid)')
    text.append('The resting sell order is cancelled first.')
    return '\n'.join(text)


# ---- Why No Trade? -----------------------------------------------------------------------------------------
def decisions_text(rows, count=15):
    if not rows:
        return '🔍 <b>Why No Trade?</b>\n\nNo alerts seen yet.'
    lines = [f'🔍 <b>Why No Trade?</b> · last {len(rows)} alerts', '']
    for row in rows:
        when = datetime.fromtimestamp(row['alert_ts'] or row['ts'], ZONE).strftime('%H:%M')
        title = html.escape(clean_title(row['title']) or row['match_id'] or '?')
        icon, reason = explain(row['decision'])
        extra = f' (ask {cents(row["best_ask"])})' if row['best_ask'] and row['decision'].startswith('SKIP_PRICE') else ''
        lines.append(f'{when} U{row["line"]:g} @ {cents(row["alert_price"])} · {title}')
        lines.append(f'   {icon} {reason}{extra}')
    return '\n'.join(lines)


# ---- Balance ----------------------------------------------------------------------------------------------
def balance_text(cash, active_positions, open_limit, today, week, total):
    invested = sum((D(p['usdc_invested']) for p in active_positions), D(0))
    lines = ['💰 <b>Balance</b>', '']
    lines.append(f'USDC available: ${cash:,.2f}' if cash is not None else 'USDC available: unavailable right now')
    lines.append(f'In open positions: ${invested:,.2f} ({len(active_positions)}/{open_limit})')
    if cash is not None:
        lines.append(f'Total: ≈ ${cash + invested:,.2f} (positions at cost)')
    lines += ['', f'Closed trades · today {dollars(today)} · 7 days {dollars(week)} · all time {dollars(total)}']
    return '\n'.join(lines)


# ---- Stats ---------------------------------------------------------------------------------------------------
EXIT_NAMES = (('TP_95', '🎯 Take profit'), ('TP_945', '🎯 Take profit'), ('TP_98', '🎯 Take profit'), ('SL_WINDOW', '🛡️ Stop loss'),
              ('SETTLEMENT_WIN', '🏁 Settled won'), ('SETTLEMENT_LOSS', '🏁 Settled lost'), ('MANUAL', '🚪 Manual sell'))


def stats_text(trades, label):
    if not trades:
        return f'📈 <b>Stats</b> · {label}\n\nNo closed trades.'
    pnls = [D(t['net_pnl_usdc']) for t in trades]
    wins, losses = sum(p > 0 for p in pnls), sum(p <= 0 for p in pnls)
    total = sum(pnls, D(0))
    lines = [f'📈 <b>Stats</b> · {label}', '',
             f'{len(trades)} trades · {wins} won · {losses} lost · win rate {rate(wins, losses)}',
             f'Net {dollars(total)} · average {dollars(total / len(trades))} per trade',
             f'Best {dollars(max(pnls))} · worst {dollars(min(pnls))}', '', '<b>By line</b>']
    for line in sorted({t['line'] for t in trades}):
        rows = [D(t['net_pnl_usdc']) for t in trades if t['line'] == line]
        w = sum(p > 0 for p in rows)
        lines.append(f'U{line:g} · {len(rows)} trades · {w}✅ {len(rows) - w}❌ · {dollars(sum(rows, D(0)))}')
    lines += ['', '<b>By exit</b>']
    counts = {}
    for t in trades:
        name = dict(EXIT_NAMES).get(t['exit_type'], t['exit_type'])
        count, money = counts.get(name, (0, D(0)))
        counts[name] = (count + 1, money + D(t['net_pnl_usdc']))
    lines += [f'{name} · {count} · {dollars(money)}' for name, (count, money) in counts.items()]
    return '\n'.join(lines)


# ---- Trading hours -------------------------------------------------------------------------------------------
def hours_text(window, now: datetime):
    if not window:
        return '🕒 <b>Trading hours</b>\n\nAny hour (no limit). Asia/Jerusalem time.'
    opened = hours.is_open(window, now)
    text = f'🕒 <b>Trading hours</b>\n{window[0]}–{window[1]} · Asia/Jerusalem\nStatus: {"Open" if opened else "Closed"}'
    if not opened:
        following = hours.next_open(window, now)
        if following:
            text += f'\nNext open: {following.strftime("%Y-%m-%d %H:%M")}'
    return text + '\n\nOutside the window new buys are skipped. Open positions are still managed.'


# ---- Health -------------------------------------------------------------------------------------------------
def health_text(health, settings_line, newest_alert_ts, now_ts, open_count, failures):
    lines = ['🔌 <b>Health</b>', '', *health.lines(), '']
    lines.append('Soccer bot: ' + (f'last alert {ago(now_ts - newest_alert_ts)}' if newest_alert_ts else 'no alerts in its log yet'))
    lines.append(f'Open positions: {open_count}')
    lines.append(f'Failed cycles in a row: {failures}')
    lines.append(f'Up for {health.uptime()}')
    lines.append(settings_line)
    return '\n'.join(lines)
