"""Plain-language reasons for every decision the bot logs in `alerts_log` (the 'Why No Trade?' screen).

tests/test_decisions.py fails when the code logs a decision that has no entry here."""

DECISIONS = {
    'EXECUTED': ('✅', 'Bought'),
    'EXECUTED_UNCONFIRMED': ('❓', 'Buy sent, answer lost: checked later from the chain'),
    'REJECT_REPEAT': ('❌', 'Repeat of an alert already seen (rearm)'),
    'REJECT_LEAGUE': ('❌', 'League not enabled in Markets'),
    'REJECT_LINE': ('❌', 'Line is not traded (only U5.5 to U8.5)'),
    'REJECT_PRICE': ('❌', 'Alert price outside the allowed range for this line'),
    'REJECT_BLACKLIST': ('⛔', 'Match is blacklisted (early collapse)'),
    'REJECT_DELTA_T': ('⛔', 'Old rule, no longer used: less than 6 min after an earlier alert of the match'),
    'REJECT_ALREADY_TRADED': ('❌', 'This match already has a position'),
    'REJECT_STALE': ('❌', 'Alert was older than 90 s when the bot saw it'),
    'REJECT_PAUSED': ('⏸', 'Trading is paused'),
    'REJECT_HOURS': ('🕒', 'Outside trading hours'),
    'REJECT_PORTFOLIO': ('❌', 'Too many open positions, or not enough USDC for the bet'),
    'WAIT_HIGHER_LINE': ('⏳', 'U5.5 waits 10 min for a higher line (U6.5 and up) of the match before it is bought'),
    'SKIP_SUPERSEDED': ('🔀', 'Not bought: the match got a position on a higher line while this U5.5 waited'),
    'SKIP_BOOK_UNAVAILABLE': ('⚠️', 'Order book could not be read'),
    'SKIP_MARKET_SUSPENDED': ('⏸', 'Market stayed suspended or the spread stayed over 5¢'),
    'SKIP_PRICE_MOVED': ('🏃', 'Price had moved out of the allowed entry range (after the 10 min wait: outside 82.5–86¢)'),
    'SKIP_ORDER_REJECTED': ('⚠️', 'Polymarket rejected the buy order'),
    'SKIP_NOT_FILLED': ('🏃', 'The buy order found nobody to fill it'),
}


def explain(decision: str) -> tuple[str, str]:
    return DECISIONS.get(decision, ('❔', decision))
