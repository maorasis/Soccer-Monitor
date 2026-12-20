"""Checks the Auto Stop Loss wallet settings and lists what is missing or wrong. Prints no key, changes nothing.

Run it on the server, with the Python that has the Polymarket SDK, from the football_monitor folder:
    /home/ubuntu/soccer_monitor/Automatic_Trader/.venv/bin/python scripts/check_sell_wallet.py [path/to/.env]
Fill what it lists in football_monitor/.env yourself, then run it again until it says nothing is missing.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wallet_check import derived_wallets, mask, parse_env, problems, under_trader_wallet  # noqa: E402


def main() -> int:
    project = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(project, ".env")
    values = parse_env(path)
    key, wallet = values.get("SOCCER_SELL_PRIVATE_KEY", ""), values.get("SOCCER_SELL_WALLET_ADDRESS", "")
    missing = []
    print(f"Settings file: {path}")
    print(f"  SOCCER_SELL_PRIVATE_KEY     : {'set' if key else 'MISSING'}")
    print(f"  SOCCER_SELL_WALLET_ADDRESS  : {mask(wallet) if wallet else 'MISSING'}")
    if not key:
        missing.append("SOCCER_SELL_PRIVATE_KEY: the private key of the Polymarket account you buy soccer from by hand")
    if not wallet:
        missing.append("SOCCER_SELL_WALLET_ADDRESS: that account's wallet address (the one on its Polymarket profile)")
    wrong = []
    if key and wallet:
        derived = derived_wallets(key)
        if derived is None:
            print("  Key check                   : not possible here (run it with the Python that has the Polymarket SDK)")
        else:
            print(f"  The key controls            : signer {mask(derived[0])} and {len(derived[1]) - 1} wallet(s)")
        wrong = problems(wallet, derived, under_trader_wallet(project))
    print()
    if not missing and not wrong:
        print("Nothing is missing and nothing looks wrong.")
        return 0
    for item in missing:
        print(f"MISSING: {item}")
    for item in wrong:
        print(f"WRONG:   {item}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
