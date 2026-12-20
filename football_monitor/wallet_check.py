"""Does the key in the Auto Stop Loss settings really control the wallet next to it? (no network, no secrets printed)

A wallet address and a private key are two separate settings, and nothing in Polymarket stops them from being
copied from different accounts. A stop that watches a wallet its key cannot sell for protects nothing, so this
module answers three questions from the key alone: which wallets does it control, is the configured wallet one
of them, and is it the key (or the wallet) of the Under trader, which must stay separate.
"""
from __future__ import annotations

import os
import re


def mask(address: str) -> str:
    return f"{address[:6]}…{address[-4:]}" if len(address) > 12 else address


def parse_env(path: str) -> dict[str, str]:
    """KEY=value lines of a .env file (quotes stripped); a missing file gives {}."""
    values: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                match = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
                if match and not line.lstrip().startswith("#"):
                    values[match.group(1)] = match.group(2).strip("'\"")
    except OSError:
        pass
    return values


def derived_wallets(private_key: str) -> tuple[str, set[str]] | None:
    """(signer address, lower-case addresses of every wallet the signer controls), or None when the SDK is not available.

    Uses the Polymarket SDK's own derivation (deposit wallets, proxy and safe wallets); nothing is sent anywhere.
    """
    try:
        from eth_account import Account
        from polymarket._internal import wallet as derive
        from polymarket._internal.environment import get_environment_config
        from polymarket.environments import PRODUCTION
        signer = Account.from_key(private_key).address
        config = get_environment_config(PRODUCTION).wallet_derivation
        found = {signer.lower()}
        for name in ("derive_beacon_deposit_wallet_address", "derive_uups_deposit_wallet_address",
                     "derive_proxy_wallet_address", "derive_safe_wallet_address"):
            found.add(getattr(derive, name)(signer, config).lower())
        return signer, found
    except Exception:  # an SDK that moved its internals, a bad key: no verdict rather than a false alarm
        return None


def under_trader_wallet(project_dir: str) -> str | None:
    """The Under trader's wallet address (public) from its .env next to this project, if there is one."""
    values = parse_env(os.path.join(os.path.dirname(os.path.abspath(project_dir)), "Automatic_Trader", ".env"))
    return values.get("UNDER_WALLET_ADDRESS") or None


def problems(wallet: str, derived: tuple[str, set[str]] | None, under_wallet: str | None) -> list[str]:
    """What is wrong with this key + wallet pair, in words (empty when nothing is, or when nothing can be told)."""
    found = []
    if under_wallet and wallet.lower() == under_wallet.lower():
        found.append(f"SOCCER_SELL_WALLET_ADDRESS is the Under trader's wallet ({mask(wallet)}). "
                     "The two bots must use separate wallets.")
    if derived is None:
        return found
    signer, controlled = derived
    if wallet.lower() not in controlled:
        found.append(f"The key in SOCCER_SELL_PRIVATE_KEY does not control the wallet {mask(wallet)} (it belongs to "
                     f"the signer {mask(signer)}). A sale for that wallet is refused, so its positions are NOT protected. "
                     f"Put the private key of the account that owns {mask(wallet)} in SOCCER_SELL_PRIVATE_KEY, "
                     "or the address of a wallet this key controls in SOCCER_SELL_WALLET_ADDRESS.")
    if under_wallet and under_wallet.lower() in controlled and wallet.lower() != under_wallet.lower():
        found.append(f"SOCCER_SELL_PRIVATE_KEY is the Under trader's key (it controls {mask(under_wallet)}). "
                     "The two bots must use separate keys.")
    return found
