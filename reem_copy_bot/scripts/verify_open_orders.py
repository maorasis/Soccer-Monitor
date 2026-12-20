"""Read-only check, against Reem's real account, of the open-order shortcut in unsettled().

The bot skips get_order for an order that this poll's open-order list (GET /data/orders) shows
LIVE with nothing new matched. This script checks, on live data, that the shortcut is safe:

1. Each order in the open-order list has the same status, size_matched, original_size,
   order_type, price, side and asset as get_order returns for it.
2. For each of those orders, unsettled() gives the same answer with the shortcut as when it
   looks the order up (the shortcut switched off).

It places, changes and cancels nothing, and sends no Telegram messages. Creating the client
derives Reem's existing API keys, as the bot does on every start. Order IDs are shortened
and no key, secret or balance is printed.

Run on the server, from reem_copy_bot/ of a checkout of this branch (never the live one):
    /home/ubuntu/soccer_monitor/reem_copy_bot/.venv/bin/python scripts/verify_open_orders.py \
        --env /home/ubuntu/soccer_monitor/reem_copy_bot/.env
Exit code 0: every check agreed (or there was nothing to check). 1: a difference was found.
2: setup problem (missing .env values, connection error).
"""
import os
import sys
import time
from pathlib import Path

FOLDER = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(FOLDER))

FIELDS = ('status', 'size_matched', 'original_size', 'order_type', 'price', 'side', 'asset_id')
HISTORY_SECONDS = 6 * 3600  # the bot's own read window (HISTORY_LOOKBACK_SECONDS)


def short(order_id):
    return f'{order_id[:6]}…{order_id[-4:]}' if len(order_id) > 12 else order_id


def field(order, name):
    value = getattr(order, name)
    return str(value).upper() if name in ('status', 'order_type', 'side') else str(value)


def compare_fields(listed, fetched):
    """Names of the fields where the open-order list and get_order disagree."""
    return [name for name in FIELDS if field(listed, name) != field(fetched, name)]


def decisions(broker, order_id):
    """unsettled() for one order: (with the shortcut, with get_order), each as (pending, done, problems)."""
    results = []
    for use_list in (True, False):
        saved = broker._orders
        if not use_list:
            broker._orders = []  # nothing listed: unsettled() must ask get_order
        try:
            done, problems = set(), []
            pending = broker.unsettled({order_id}, done, problems)
            results.append((pending, sorted(done), sorted(problems)))
        finally:
            broker._orders = saved
    return results


def run(client, reader, wallet, out=print):
    from copy_bot import PolymarketBroker
    broker = PolymarketBroker(client, reader, None, wallet, None)
    broker.fills(time.time() - HISTORY_SECONDS)  # reads Reem's recent trades and her open-order list
    listed = list(broker._orders)
    out(f'Open orders listed (GET /data/orders): {len(listed)}')
    if not listed:
        out('Nothing to compare right now. Run again while Reem has at least one open order.')
        return 0
    differences = 0
    skipped = 0
    for order in listed:
        fetched = client.get_order(order_id=order.id)
        mismatched = compare_fields(order, fetched)
        with_list, with_lookup = decisions(broker, order.id)
        same_decision = with_list == with_lookup
        resting = (str(order.status).upper() == 'LIVE')
        skipped += resting and same_decision
        state = 'OK' if not mismatched and same_decision else 'DIFFERENT'
        differences += state != 'OK'
        out(f'  {short(order.id)}  {field(order, "side"):4} {field(order, "status"):9} '
            f'matched {field(order, "size_matched")}/{field(order, "original_size")}  '
            f'fields: {"same" if not mismatched else "differ in " + ", ".join(mismatched)}  '
            f'decision: {"same" if same_decision else f"list {with_list} vs get_order {with_lookup}"}  -> {state}')
    out(f'Result: {len(listed) - differences} of {len(listed)} orders agree.')
    if differences:
        out('A difference was found: keep the shortcut off until it is understood.')
        return 1
    out('The open-order list says what get_order says, so the shortcut is safe on live data.')
    return 0


def main(argv=None):
    import argparse
    from dotenv import load_dotenv
    parser = argparse.ArgumentParser(description='Read-only live check of the open-order shortcut.')
    parser.add_argument('--env', type=Path, default=FOLDER / '.env', help="the Reem bot's .env (default: ../.env)")
    args = parser.parse_args(argv)
    if not args.env.is_file():
        print(f'No .env at {args.env}: point --env at the Reem bot\'s .env.')
        return 2
    load_dotenv(args.env)
    wallet, key = os.getenv('REEM_WALLET_ADDRESS', '').strip(), os.getenv('REEM_PRIVATE_KEY', '').strip()
    if not wallet or not key:
        print('Missing REEM_WALLET_ADDRESS or REEM_PRIVATE_KEY in reem_copy_bot/.env: is the Reem bot installed here?')
        return 2
    import httpx
    from polymarket import SecureClient
    from copy_bot import SourceReader
    try:
        with httpx.Client(timeout=15) as http, SecureClient.create(private_key=key, wallet=wallet) as client:
            credentials = client.credentials
            reader = SourceReader(http, wallet=wallet, signer=str(client.signer), key=credentials.key,
                                  secret=credentials.secret, passphrase=credentials.passphrase)
            return run(client, reader, wallet)
    except Exception as exc:  # Never print the exception text: URLs and payloads can carry credentials.
        print(f'Could not complete the check ({type(exc).__name__}). Nothing was changed.')
        return 2


if __name__ == '__main__':
    sys.exit(main())
