# Reem Polymarket copy trader

Copies one source account into Reem's account. Default execution is a read-only connection check; real trading requires `--live`.

See the [👩🏻‍🦱 user wiki](Wiki.md) for Telegram controls, examples, and troubleshooting.

**The bot is currently dormant** (`DORMANT = True` in `copy_bot.py`): it does nothing until [woken](Wiki.md#-sleep-and-wake).

## Trading rules

- A BUY copies the source order's dollar cost **1:1 up to $50 and at 80% above $50** (a $40 bet becomes $40, a $60 bet becomes $48), rounded down to cents. The tier is fixed per source order when first seen (from the resting order's full size, or the sum of its fills), and new fills of one order are bought together. With insufficient cash the bot buys with the remaining cash, and skips the bet below Polymarket's $1 minimum.
- **Sports markets** (Polymarket `sports` tag or a sports market type) are bought automatically. **Other markets** need Reem's approval through Telegram buttons within `APPROVAL_MINUTES` (default 30); otherwise the bet is skipped. A market whose lookup fails is treated as non-sports. A source SELL of the same asset cancels a waiting request.
- A SELL follows the fraction of the source position sold. Selling 40 of 100 source shares sells 40% of the shares managed by this bot. Shares are rounded down to six decimals and may be rounded further by exchange precision rules.
- New resting SELL orders are mirrored at the source limit price. A mirror whose proportional size is below the market's minimum limit-order size (often 5 shares) is not placed; Telegram reports it, and the source exit is still followed by a market sale if that order fills. A mirror the exchange definitely rejects is reported and not retried; copying continues. Cancellation, replacement and expiry are followed on successful scans. Existing orders placed before the first live start are not adopted. Existing positions are not bought automatically.
- The bot credits confirmed mirrored SELL fills before executing a source sale. If the source sells first, it cancels copied reservations and submits a market catch-up sale. This avoids selling the same shares twice while still following a source exit.
- Confirmed source fills are copied; failed settlements are ignored. Newly observed source or follower fills that are still settling pause new placements, while source cancellations remain observable.
- Each copied BUY has a maximum price of 110% of the source fill price: an 80¢ source buy can execute at up to 88¢ per share. The cap is rounded down to the market's price increment and enforced in the signed order. If the current lowest ask exceeds it, the buy is permanently skipped and reported in Telegram; it is not retried later. Fees are separate from the per-share price cap. No extra trade-size cap is configured. Market copies use fill-or-kill: fill the complete exchange order or reject it. When a resting source BUY order fills in pieces worth less than Polymarket's $1 minimum, the pieces are collected until they reach $1; a small fill of an order that is no longer open is skipped. Order sizes are rounded down to Polymarket's two-decimal share size; a sell remainder below 0.01 share is reported as already sold or too small instead of being sent. A definite exchange refusal (HTTP 4xx other than 401/403, a closed market, an empty order book, too little balance) skips that BUY with a plain-language Telegram reason and copying continues. A SELL refused for lack of liquidity is retried every 30 seconds, up to 6 attempts; a permanent refusal, or the last failed attempt, is reported so Reem can sell manually. A copy SELL that Reem's own open sell orders would block is reported instead of sent. Failed settlements and unfilled market orders are reported once, not waited on. Exchange server errors (5xx), rate limits, timeouts, malformed responses and Polygon node failures are treated as temporary and retried. A BUY refused because Polymarket is busy (429) or the market isn't open yet is retried for 2 minutes. If the connection drops while an order is being sent, the bot never resends it blindly: it looks for the order in Reem's trades and open orders, adopts it if found, and treats it as not placed after 90 seconds. A market SELL accepted but never filled (delayed sports matching) is retried. A copied sell order that was cancelled or expired on Polymarket is no longer tracked and is not placed again. When market details can't be read, a buy waits up to 2 minutes before asking for approval. A source sale that can't be traced on-chain is sized from the source's current balance. Copying stops only for rejected credentials (401/403), a lost send that matches several of Reem's orders, or inconsistent source data.

This uses the current official `polymarket-client` SDK, separately from the soccer/SMA environment because their websocket dependencies differ. Both older outcome tokens and Polymarket V2 position identifiers use the SDK's protocol rules. Non-trading operations such as redemptions, transfers, splits, merges, and Combo trading are not copied.

## Required account access

A public source wallet address is insufficient to see resting limit orders. Configure the source signer's existing **CLOB API key, secret and passphrase**—credentials for Polymarket’s order-book service—, plus its public signer address and the account wallet address. No source private key is used. The source reader only issues authenticated GET requests.

Use the owner signer for the configured source wallet; startup rejects a signer whose derived wallets do not include that account. Credentials must cover the orders actually placed by your trading interface. Session-key credentials are not supported by this owner-wallet check. A successful connection with an empty order list does not establish that it can see a known website order. Before enabling copying, compare the reported sell-order count with your account. Do not swap credentials or wallet identities while reusing a state file.

Reem needs an existing funded account, its correct signing private key, and the trading approvals required by Polymarket. The read-only check does not test Reem's private key, signing, approvals, or order submission.

Never send private keys or API secrets in chat, commit them, or paste them into shell command arguments.

## Local setup

1. Change into `reem_copy_bot/`.
2. Run `uv sync --frozen`.
3. Copy `.env.example` to `.env`.
4. Run `chmod 600 .env`.
5. Fill in `.env` using a local editor.
6. Configure `REEM_TELEGRAM_BOT_TOKEN` for a dedicated bot and `REEM_TELEGRAM_USER_ID` for Reem’s positive numeric Telegram user ID. Controls accept only that user in the private chat.
7. Run `uv run --frozen python copy_bot.py`.
8. Compare the reported source sell-order count and both account totals with the accounts.
9. When ready for real trading, run `uv run --frozen python copy_bot.py --live`.

To generate the source account's three CLOB credentials, run `uv run --frozen python setup_credentials.py source` from this folder. Enter **your source account's** signing private key at the hidden terminal prompt, not Reem's key. The helper signs an authentication message, creates or retrieves credentials, and saves them atomically to `.env`; it never saves the source key or places trades. When a source wallet is configured, the supplied key must own it; this check also allows the helper to correct a stale signer field. A key belonging to another account is rejected before any credential request. It uses the pinned SDK's authentication helpers without initializing a trading client or deploying a wallet.

For Telegram, create a dedicated bot with [@BotFather](https://t.me/BotFather) using `/newbot`, and save its token locally as `REEM_TELEGRAM_BOT_TOKEN`. Ask Reem to send `/setup_reem` in that bot's private chat. Run `uv run --frozen python setup_credentials.py telegram` to save the unique sender's numeric user ID. Verify the sender is Reem; the helper does not send messages or start copying. It refuses ambiguous senders or a mismatch with an already configured user ID.

The first live start establishes the persistent start boundary at the next whole second. Restarting keeps that boundary and catches up later source activity. It does not start over from the current time.

Do not run a second live instance in another checkout or host using the same Reem account. The local lock prevents duplicate instances only within this folder.

## Telegram controls and notifications

Live mode requires a dedicated Telegram bot without a webhook or another update consumer. `/start`, `/menu`, and `/status` show running/paused/error state, the last complete successful account check, the last known count of all Reem open orders, and pending notices. These values are snapshots; counts remain unknown before a successful scan. Cash and bet value are refreshed once a minute and after any change in Reem's trades or orders.

`/pause` persists across restarts and prevents new trading actions, including cancellations and shutdown cleanup. Existing exchange orders and positions remain untouched and may still fill. Pause takes effect when processed; slow reads or an already submitted request can delay acknowledgement. Read-only account checks and confirmed-fill notifications continue while paused.

`/resume` only shows a warning. `/resume confirm` explicitly accepts catching up on activity missed while paused; it does not offer a new-activity-only mode or bypass errors. A resume processed after account reads waits for the next fresh cycle before copying.

Notifications distinguish submissions from confirmed fills and report source details, actual follower fill prices, cancellations, skips, rejections, covered sells, and runtime halts. They are queued in SQLite with UTC timestamps. Replies and error alerts take priority over routine notices. Retrying an ambiguous Telegram delivery can duplicate a notice; it does not retry the trade.

Account checks that keep failing for a minute generate an outage alert, five-minute reminders, and a recovery notice after a complete cycle succeeds; a shorter failure is retried silently (it is still logged). Each failed check is logged with the error type, the host that failed and its HTTP status or node error, without URLs or credentials, and recovery is logged with the outage length. Trading errors leave controls alive in an error state for inspection; they require reconciliation and a process restart. Telegram commands are received by a background thread with long polling (`getUpdates` held open up to 10 seconds), so a button press arrives at once with a few requests a minute; each batch is handled and its offset saved on the main thread before the next request confirms it to Telegram. Loss of Telegram controls blocks new trading actions from the first failed request until polling recovers; Reem is told only when it lasts over a minute. A restart sends one message: "upgraded" when the bot's `.py` files changed since the last run, otherwise "online". A planned stop (SIGTERM/SIGINT) sends no offline notice; an unexpected exit still does. Telegram outages delay their own alerts; force kills, power loss, or a dead server require an external monitor for immediate notification.

## State, uncertainty and stopping

`copy_state.sqlite3` contains source-event deduplication, linked orders, confirmed follower fills, pause state, Telegram command progress, queued notices, and signed submission records. Keep it when moving hosts; stop the old instance before copying the database and any SQLite sidecars. It is ignored by Git and created with owner-only permissions.

The durable submission claim is written before sending an order. An ambiguous submission is never resent blindly, because that could place the trade twice: the bot first checks Reem's trades and open orders for it. Only when the lost send matches more than one order does the bot stop and report the operation number; then inspect Reem's open orders and trade history before reconciling that record. Do not delete the database to clear an error. Reconciliation of an ambiguous order currently requires manual inspection and assistance with the stored record.

SIGINT/SIGTERM stops polling and, only when unpaused with reachable Telegram controls and no recorded trading error, attempts to cancel this bot's tracked resting SELL orders. A cancellation the exchange does not confirm is retried on later cycles and reported in Telegram. A crash or unreachable exchange may leave an order open; inspect the account if cancellation could not be confirmed. The supplied service restarts the process 30 seconds after an unexpected exit (at most 5 times in 15 minutes), for example when the network isn't ready after a reboot; this is safe because a send with an unknown outcome is looked up in Reem's history, never resent blindly. Mirrors the bot cancelled at shutdown are placed again after a restart. Runtime trading errors keep the process alive for status and review without placing more trades. A Telegram notice Telegram refuses is resent as plain text, or dropped, so it cannot block trading. Tied BUY/SELL source fills without chain order are copied BUY first. A 401/403 from the Polygon RPC provider (usually a quota limit) is a connection problem, not a credentials error. After changing `reem_copy_bot.service`, copy it to `/etc/systemd/system/` and run `sudo systemctl daemon-reload`.

Use a dedicated Reem account for this strategy. The bot tracks its own fills, but shares of the same outcome are fungible: mixing manual trading, transfers or redemptions into bot-managed positions can invalidate its inventory accounting.

## Timing and limitations

Polling defaults to two seconds plus request and processing time. Each poll reads the source's and Reem's trade history for the last 6 hours only, reaching further back just to the oldest item still unfinished: a trade not yet settled, a source fill not yet handled (for example small fills collecting toward $1, or fills waiting while paused), or an order the bot sent that isn't finished (such as a mirrored sell order resting for days). Finished trades are already recorded in the state file. The full history since the bot started is read at startup, every hour (to catch a trade Polymarket lists late) and whenever the window can't be worked out; the log notes each full read and why a window reaches back further than 6 hours. Cancels and placements are not instantaneous. Orders placed and cancelled entirely between scans may never be mirrored, and Reem's independently resting order can fill before the source order. Equal prices, fill times, or returns cannot be guaranteed. Good Till Date (GTD) orders, which have an expiry, with less than roughly three minutes left cannot be recreated through the SDK and are logged rather than converted into an order with a different expiry.

The bot reads on-chain share balances for traded assets, only when a decision needs them: cash before a copied BUY, and a share balance before a copied SELL or a mirrored sell order in a market where the bot bought shares. A cycle with nothing to copy reads only the source's and Reem's trades and orders. For a copied SELL, it reconstructs the source balance immediately before its share transfer, including earlier transfers in that block; later transfers or redemptions cannot change that sell fraction. This requires a Polygon RPC endpoint—a server that reads blockchain data—that serves recent historical balances and logs. Mixed-side fills sharing a timestamp use chain transaction order, including sales that fund buys of other assets. Ambiguous batched transfers (for example, multiple identical-size source sells of the same asset in one transaction, or mixed BUY/SELL fills in one transaction) pause copying rather than guessing. Position *valuations* still depend on the Data API. These reads and the source fill feed are not an atomic historical snapshot, so rapid concurrent activity and price changes can affect BUY allocations. Small exchange rounding differences and fee differences are possible.

Because each poll reads only the recent window, a long history no longer slows every check; only the hourly full read grows with it.

## Oracle installation

The service assumes the checkout root is `/home/ubuntu/soccer_monitor` and the bot lives in its `reem_copy_bot/` subfolder. It has its own `.venv`; it does not use the existing root `venv`.

1. Install `uv` and a supported Python on the server.
2. Change into `/home/ubuntu/soccer_monitor/reem_copy_bot`.
3. Run `uv sync --frozen`.
4. Configure `.env` with mode `600`.
5. Run the default read-only check.
6. Install `reem_copy_bot.service` into `/etc/systemd/system/`.
7. Run `sudo systemctl daemon-reload`.
8. Run `sudo systemctl enable --now reem_copy_bot` only when real trading is intended.
9. Inspect logs with `journalctl -u reem_copy_bot -f`.

Starting the service places real orders. No service installation or activation is performed by this repository change.

## Offline tests

Run `uv run --frozen python -m unittest discover -s tests -v` from this folder. Tests use temporary SQLite files and simulated network boundaries; they do not connect accounts or submit orders.

Official references: [Python SDK](https://github.com/Polymarket/py-sdk), [order access](https://docs.polymarket.com/trading/manage-orders), [wallet authentication](https://docs.polymarket.com/trading/wallets-auth), [order types](https://docs.polymarket.com/trading/place-orders).
