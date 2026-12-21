"""Friendly Telegram texts for Reem. All texts use Telegram HTML parse mode."""
import os
from datetime import datetime, timezone
import re
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from html import escape

D = Decimal
SAME_AMOUNT_LIMIT = D('50')  # bets up to this are copied 1:1
LARGE_BET_FACTOR = D('0.8')  # larger bets are copied at this share


def _zone():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(os.getenv('REEM_TIMEZONE', 'Asia/Jerusalem'))
    except Exception:
        return timezone.utc


def clock(timestamp):
    return datetime.fromtimestamp(timestamp, _zone()).strftime('%H:%M')


def usd(value):
    value = D(value)
    sign = '−' if value < 0 else ''
    return f'{sign}${abs(value).quantize(D(".01"), ROUND_HALF_UP):,}'


def signed_usd(value):
    value = D(value)
    return ('+' if value >= 0 else '') + usd(value)


def cents(price):
    value = (D(price) * 100).quantize(D('.1'), ROUND_HALF_UP).normalize()
    return f'{value:f}¢'


def shares(count):
    return f'{D(count).quantize(D(".01"), ROUND_DOWN):,}'


def market(info):
    icon = '🏟' if info.get('sport') else '🌐'
    text = f'{icon} <b>{escape(info.get("title") or "Unknown market")}</b>'
    if info.get('outcome'):
        text += f'\n🎯 Pick: <b>{escape(info["outcome"])}</b>'
    return text


def sizing(source_cost, factor):
    # A tier stored before a rule change keeps its own factor, so the text uses the order's factor.
    rule = 'same amount (up to $50)' if D(factor) == 1 else f'{(D(factor) * 100).normalize():f}% (over $50)'
    return f'👤 Source bet: {usd(source_cost)} → {rule}'


# --- Buying -----------------------------------------------------------------

def approval_request(info, source_cost, factor, amount, source_price, max_price, deadline):
    return (f'🔔 <b>New bet — your approval needed</b>\n\n{market(info)}\n'
            f'{sizing(source_cost, factor)}\n'
            f'💵 Your bet: <b>{usd(amount)}</b> at ~{cents(source_price)} (max {cents(max_price)})\n\n'
            f'⏳ Auto-skip at <b>{clock(deadline)}</b> if you don\'t answer.')


def approval_buttons(approval_id, amount):
    return {'inline_keyboard': [[{'text': f'✅ Buy {usd(amount)}', 'callback_data': f'approve:{approval_id}'},
                                 {'text': '❌ Skip', 'callback_data': f'skip:{approval_id}'}]]}


APPROVAL_STATUS = {
    'approved': '✅ <b>Approved</b> — buying now…',
    'done': '✅ <b>Approved and placed</b>',
    'declined': '❌ <b>You skipped this bet</b>',
    'expired': '⏰ <b>No answer in time — skipped</b>',
    'cancelled': '↩️ <b>Cancelled</b> — the source already sold this position',
    'skipped': '⏭ <b>Approved, but not bought</b>',
}


def approval_closed(request_text, state, reason=None):
    line = APPROVAL_STATUS.get(state, state)
    if reason:
        line += f'\n{escape(reason)}'
    return f'{request_text}\n\n{line}'


def bought(info, count, price, note=None):
    text = (f'🟢 <b>Bought</b>\n\n{market(info)}\n'
            f'💵 {usd(D(count) * D(price))} → {shares(count)} shares at {cents(price)}')
    if note:
        text += '\n' + note
    return text


def bought_note(source_cost, factor, approved, wanted=None, amount=None, sport=False):
    lines = [sizing(source_cost, factor)]
    if wanted is not None and amount is not None and D(amount) < D(wanted):
        lines.append(f'⚠️ Not enough cash for {usd(wanted)} — bought {usd(amount)} instead')
    lines.append('✋ Approved by you' if approved else ('⚡ Sports — copied automatically' if sport else '⚡ Copied automatically'))
    return '\n'.join(lines)


class Reason(str):
    """A plain-language explanation that also carries the error type and Polymarket's own words."""
    def __new__(cls, text, code=None, detail=None):
        self = super().__new__(cls, text)
        self.code, self.detail = code, detail
        return self


NO_PRICE_GRID = 'This market has no valid price grid right now.'
NO_SELLERS = 'Nobody is selling this outcome right now.'


def _numbers(raw):
    """Dollar amounts quoted in a balance refusal (Polymarket writes them in millionths of a dollar)."""
    found = {}
    for key, name in (('balance', 'balance'), ('amount', 'order amount'), ('fee', 'fee estimate')):
        match = re.search(re.escape(name) + r': (\d+)', raw)
        found[key] = D(match.group(1)) / 1000000 if match else None
    return found


def buy_failure(raw, amount=None, tries=0):
    """The exact reason a buy failed, with its error type and the refusal text, for the 'Bet skipped' notice."""
    raw = str(raw or '')
    text = raw.lower()
    nums = _numbers(text)

    def make(code, explanation):
        return Reason(explanation, code, escape(raw.strip())[:200] or None)

    if 'fee estimate' in text:
        parts = []
        if nums['balance'] is not None:
            parts.append(f'your balance is {usd(nums["balance"])}')
        if nums['amount'] is not None:
            parts.append(f'the bet was {usd(nums["amount"])}')
        if nums['fee'] is not None:
            parts.append(f'Polymarket\'s fee was about {usd(nums["fee"])}')
        retried = f' It was retried {tries} time{"s" if tries != 1 else ""} with a bigger fee reserve and still failed.' if tries else ''
        return make('FEE_NOT_COVERED', 'The balance could not cover the bet plus Polymarket\'s fee'
                    + (f' ({", ".join(parts)}).' if parts else '.') + retried)
    if 'allowance is not enough' in text or 'insufficientallowance' in text.replace(' ', '') or (
            'allowance' in text and 'balance' not in text):
        return make('NO_ALLOWANCE', 'Polymarket is not allowed to spend enough of your USDC (the allowance is too low). '
                    'Approve USDC trading again in your Polymarket account.')
    if 'not enough balance' in text or 'not_enough_balance' in text or 'balance is not enough' in text:
        have = f' Your balance is {usd(nums["balance"])}' if nums['balance'] is not None else ''
        need = f'{" but the bet" if have else " The bet"} needed {usd(nums["amount"] or amount)}.' if (nums['amount'] or amount) else ('.' if have else '')
        return make('INSUFFICIENT_BALANCE', 'Not enough USDC on Polymarket for this bet.' + have + need)
    if 'rate limit' in text:
        return make('RATE_LIMITED', 'Polymarket was rate-limiting requests and the bet could not go through in time.')
    if 'fully filled' in text or 'fok_not_filled' in text or 'fak_not_filled' in text or 'no orders found to match' in text:
        return make('NOT_FILLED', 'Polymarket could not fill the whole bet at an allowed price: not enough sellers '
                    'at or below the source\'s price + 10%.')
    if 'market_not_ready' in text or 'not yet ready' in text:
        return make('MARKET_NOT_READY', 'The market is not open for trading right now.')
    if 'orderbook' in text or 'does not exist' in text or 'resolved' in text or 'closed' in text or 'not found' in text:
        return make('MARKET_CLOSED', 'This market is closed or already resolved, so it cannot be traded.')
    if raw.startswith(NO_PRICE_GRID):
        return Reason(NO_PRICE_GRID, 'NO_PRICE_GRID')
    if raw.startswith(NO_SELLERS):
        return Reason(NO_SELLERS, 'NO_SELLERS')
    if raw.startswith('The price moved to'):
        return Reason(raw, 'PRICE_MOVED')
    if 'tick' in text or 'invalid price' in text or 'price' in text and 'range' in text:
        return make('INVALID_PRICE', 'Polymarket rejected the price of the order (it does not fit the market\'s price steps).')
    if 'minimum' in text or 'min size' in text or 'maker amount' in text or 'rounds to zero' in text or 'lower than' in text:
        return make('BELOW_MINIMUM', 'The bet is below Polymarket\'s minimum order size.')
    if 'signing' in text or 'signature' in text:
        return make('SIGNING_FAILED', 'The order could not be signed, so it was not sent.')
    return make('UNRECOGNISED_REFUSAL', 'Polymarket refused the order for a reason the bot does not recognise yet.')


PARTIAL_FILL_NOTE = ('⚠️ Not enough was for sale at the allowed price for the whole bet, so Polymarket bought '
                     'only what was available (never above the price limit).')


def buy_skipped(info, reason, source_cost=None):
    text = f'⏭ <b>Bet skipped</b>\n\n{market(info)}\n'
    if source_cost is not None:
        text += f'👤 Source bet: {usd(source_cost)}\n'
    text += f'💬 {reason}'
    code, detail = getattr(reason, 'code', None), getattr(reason, 'detail', None)
    if code:
        text += f'\n🔧 Error type: <code>{code}</code>'
    if detail:
        text += f'\n🧾 Polymarket said: <code>{detail}</code>'
    return text


def price_moved(lowest_ask, cap):
    return f'The price moved to {cents(lowest_ask)}, above your limit of {cents(cap)} (source price + 10%).'


# --- Selling ----------------------------------------------------------------

def sold(info, count, price, average_cost=None):
    text = (f'🔴 <b>Sold</b>\n\n{market(info)}\n'
            f'💵 {shares(count)} shares at {cents(price)} = {usd(D(count) * D(price))}')
    if average_cost:
        profit = (D(price) - D(average_cost)) * D(count)
        pct = ((D(price) / D(average_cost) - 1) * 100).quantize(D('.1'), ROUND_HALF_UP)
        icon = '📈' if profit >= 0 else '📉'
        text += f'\n{icon} Result: <b>{signed_usd(profit)}</b> ({"+" if pct >= 0 else ""}{pct}%) vs. buy price {cents(average_cost)}'
    return text


def sell_order_placed(info, count, price):
    return (f'📌 <b>Sell order placed</b>\n\n{market(info)}\n'
            f'💵 {shares(count)} shares at {cents(price)} — it sells if the price gets there')


def sell_order_cancelled(info):
    return f'🗑 <b>Sell order cancelled</b>\n\n{market(info)}\n💬 The source changed or closed its own sell order.'


def sell_order_too_small(info, count, minimum):
    return (f'ℹ️ <b>Sell order not copied</b>\n\n{market(info)}\n'
            f'💬 Your share ({shares(count)} shares) is below this market\'s minimum of {shares(minimum)} for waiting orders. '
            'If the source\'s order sells, you will sell right away too.')


def sell_nothing_to_sell(info, count, price):
    return (f'ℹ️ <b>Source sold — nothing to sell</b>\n\n{market(info)}\n'
            f'👤 Source sold {shares(count)} shares at {cents(price)}\n💬 You have no copied shares in this market.')


def sell_too_small(info):
    return f'ℹ️ <b>Source sold a tiny amount</b>\n\n{market(info)}\n💬 Your share rounds to zero, so nothing was sold.'


RETRYABLE = ('rate limit', 'fok_not_filled', 'fak_not_filled', 'fully filled', 'no orders found to match', 'market_not_ready',
             'not yet ready', 'unmatched', 'try again', 'delayed')


def retryable(reason):
    """Exchange refusals worth retrying later (liquidity or a temporarily closed market)."""
    text = str(reason or '').lower()
    return any(word in text for word in RETRYABLE)


def friendly(reason):
    """Plain-language explanation of a Polymarket refusal."""
    text = str(reason or '').lower()
    if 'rate limit' in text:
        return 'Polymarket is busy right now.'
    if 'fully filled' in text or 'fok_not_filled' in text or 'fak_not_filled' in text or 'no orders found to match' in text:
        return 'Not enough buyers or sellers at a fair price right now.'
    if 'not_enough_balance' in text or 'not enough balance' in text or 'allowance' in text:
        return 'Not enough balance on Polymarket for this order.'
    if 'market_not_ready' in text or 'not yet ready' in text:
        return 'The market is not open for trading right now.'
    if 'orderbook' in text or 'not found' in text or 'closed' in text or 'resolved' in text or 'does not exist' in text:
        return 'This market is closed for trading.'
    if 'maker amount' in text or 'min' in text or 'size' in text or 'rounds to zero' in text or 'amount' in text:
        return 'The amount is below Polymarket\'s minimum.'
    return f'Polymarket refused the order ({escape(str(reason))[:120]}).'


def sell_retrying(info, reason):
    return f'⏳ <b>Couldn\'t sell yet — trying again</b>\n\n{market(info)}\n💬 {reason}'


def sell_failed(info, count, reason):
    return (f'⚠️ <b>Couldn\'t copy this sale</b>\n\n{market(info)}\n💬 {reason}\n'
            f'👉 You still hold about {shares(count)} shares here. Sell them on Polymarket if you want to exit too.')


def sell_blocked_by_own_order(info):
    return (f'⚠️ <b>Sale not copied</b>\n\n{market(info)}\n'
            '💬 Your own open sell order on this market holds the shares. Cancel it on Polymarket if the bot should sell.')


def settlement_failed(info, side):
    return (f'⚠️ <b>{side.title()} did not go through</b>\n\n{market(info)}\n'
            '💬 Polymarket could not settle this trade, so nothing changed in your account.')


def market_order_unfilled(info, side):
    return f'⚠️ <b>{side.title()} was not completed</b>\n\n{market(info)}\n💬 Polymarket did not fill the whole order.'


def cancel_pending(info):
    return f'⏳ <b>Cancelling your sell order…</b>\n\n{market(info)}\n💬 Polymarket has not confirmed it yet; retrying.'


def order_rejected(info, side, reason):
    return f'⚠️ <b>Polymarket refused the {side.lower()} order</b>\n\n{market(info)}\n💬 {friendly(reason)}\nCopying continues.'


# --- Bot state ----------------------------------------------------------------

def status(state, last_check, cash, equity, open_orders, waiting, error=None, connection_ok=True):
    icon, label = {'running': ('🟢', 'Copying is ON'), 'paused': ('⏸', 'Paused'), 'error': ('🛑', 'Stopped')}[state]
    lines = ['📊 <b>Reem copy bot</b>', '', f'{icon} {label}']
    if not connection_ok:
        lines.append('📡 Connection problem — no new trades until it\'s back')
    if cash is not None and equity is not None:
        lines.append(f'💰 Cash: {usd(cash)}   📈 Bets: {usd(D(equity) - D(cash))}')
    lines.append(f'📋 Open orders: {open_orders if open_orders is not None else "unknown yet"}')
    if waiting:
        lines.append(f'🔔 Waiting for your approval: {waiting}')
    lines.append(f'🕒 Last check: {clock(last_check) if last_check else "not yet"}')
    if error:
        lines += ['', f'⚠️ Reason: {escape(error)}', 'The bot must be checked and restarted; Resume cannot clear this.']
    return '\n'.join(lines)


MENU = '\n\nUse the buttons below: 📊 Status · ⏸ Pause · ▶️ Resume'
STARTED = '👩🏻‍🦱 <b>Copy bot is online</b>\nSports bets are copied automatically; other bets wait for your OK.'
STARTED_PAUSED = '👩🏻‍🦱 <b>Copy bot is online</b>\n⏸ Still paused — press ▶️ Resume to start copying.'
UPGRADED = '🔄 <b>Copy bot was upgraded</b>\nIt restarted and is back online, copying as before.'
UPGRADED_PAUSED = '🔄 <b>Copy bot was upgraded</b>\nIt restarted and is back online.\n⏸ Still paused — press ▶️ Resume to start copying.'
STOPPED ='😴 <b>Copy bot went offline</b>\nNothing is copied until it restarts. Open orders on Polymarket stay as they are.'
PAUSED = ('⏸ <b>Paused</b>\nNo new bets, sells or cancellations. Your open bets and orders stay as they are '
          '(an order sent just before this can still fill).')
RESUMED = '▶️ <b>Resumed</b>\nCatching up on anything the source did while paused.'
RESUME_ASK = ('▶️ <b>Resume copying?</b>\nThe bot will catch up on what the source did while paused, '
              'so some bets may be placed late, at today\'s prices.')
RESUME_BLOCKED = '🛑 Resume is blocked by an error. The bot must be checked and restarted first.'
CONNECTION_LOST = ('📡 <b>Connection problem</b>\nPolymarket hasn\'t answered for over a minute. '
                   'No new trades until it\'s back. Open orders may still fill.')
CONNECTION_RESTORED = '✅ <b>Connection restored</b> — copying normally again.'
TELEGRAM_LOST = '📡 Telegram was unreachable for a while; trading waited until it came back.'
TELEGRAM_RESTORED = '✅ Telegram is back — any missed messages follow.'


def halted(reason):
    return (f'🛑 <b>Copying stopped</b>\n💬 {escape(reason)}\n\n'
            'Nothing new will be bought or sold until the bot is checked and restarted. Your current bets are untouched.')


def send_resolved(info, side, placed):
    what = 'buy' if side == 'BUY' else 'sell'
    if placed:
        return (f'🔌 <b>Connection hiccup, order went through</b>\n\n{market(info)}\n'
                f'💬 The connection dropped while sending your {what}, but Polymarket received it. Nothing else to do.')
    return (f'🔌 <b>Connection hiccup, order not placed</b>\n\n{market(info)}\n'
            f'💬 The connection dropped while sending your {what} and Polymarket never received it. Trying again.')


def mirror_closed(info):
    return (f'ℹ️ <b>Your copied sell order closed</b>\n\n{market(info)}\n'
            '💬 It was cancelled or expired on Polymarket. It won\'t be placed again; '
            'when the source sells, you sell at market.')
