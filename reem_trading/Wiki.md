# 🤖 Reem Trading Bot

The bot follows one Polymarket account (the **source**) and copies its new buys, completed sells and resting sell orders into Reem's account.

> ⚠️ The host must configure both accounts and a dedicated Telegram bot first. **Live trading has not yet been validated against real accounts.** The default connection check places no trades.

| I want to… | Go to |
| --- | --- |
| Use the controls | [📱 Controls](#controls) |
| Check that copying works | [📊 Status](#status) |
| Stop trading actions | [⏸️ Pause](#pause) |
| Resume after a break | [▶️ Resume](#resume) |
| Understand messages | [🔔 Notifications](#notifications) |
| Understand trade sizes | [💰 Trading rules](#sizing) |
| Set up the bot | [🛠️ Setup](#setup) |
| Fix a problem | [🧰 Troubleshooting](#troubleshooting) |

<a id="controls"></a>

## 📱 Telegram controls

Open the Reem bot's **private chat** and send `/start`. Three buttons appear below the chat:

| Button | Same as | Effect |
| --- | --- | --- |
| 📊 Status | `/status` | State, cash, bets, open orders, requests waiting for approval |
| ⏸ Pause | `/pause` | Saves Pause and stops new trading actions |
| ▶️ Resume | `/resume` | Explains what resuming will do and shows a **▶️ Yes, resume** button. Typing `/resume confirm` also works. |

Only the configured Telegram user can control the bot, from their private chat. Other users, groups and channels are ignored. Reem doesn't need server access.

<a id="status"></a>

## 📊 Status

```text
📊 Reem copy bot

🟢 Copying is ON
💰 Cash: $225.56   📈 Bets: $194.96
📋 Open orders: 0
🔔 Waiting for your approval: 1
🕒 Last check: 18:04
```

- Times are **Israel time** (set `REEM_TIMEZONE` in `.env` to change it).
- **Open orders** counts **all** of Reem's open orders, including ones placed outside the bot. It's a snapshot from the last scan, not a live view. Before the first scan it shows **unknown**, not zero.
- **Cash** and **Bets** are refreshed once a minute, and right after a trade or an order change, so they can be up to a minute old. **Last check** is the last full successful check (every ~2 s).

| State | Meaning | Action |
| --- | --- | --- |
| 🟢 **Copying is ON** | Copying is on | Check the last-check time |
| ⏸ **Paused** | New trading actions blocked | Manage existing orders on Polymarket if needed |
| 🛑 **Stopped** | A trading or config error needs review | Host inspects logs and saved operations. Resume can't clear it. |
| 📡 **Connection problem** | Telegram unreachable, or account checks failing, for over a minute | Trading is suspended until checks succeed |

**Copying is ON ≠ trading right now.** The bot may be waiting for source activity or settlement.

<a id="pause"></a>

## ⏸️ Pause

Press ⏸ Pause and wait for the **⏸ Paused** reply. Slow networks can delay it.

- **While paused:** no new, changed or cancelled orders, and no closed positions. Account reads, status and notifications continue.
- **Survives** server restarts and process stops. A stop while paused leaves orders alone.

> ⚠️ **Pause is not "cancel all".** Existing orders stay on Polymarket and **can still fill**. A request submitted before the pause was processed can't be undone.
> *Example:* an open sell for 20 shares at 85¢ can still fill while paused if a buyer matches it. Reem can cancel it manually on Polymarket.

<a id="resume"></a>

## ▶️ Resume

1. Press ▶️ Resume and read the catch-up warning.
2. Press **▶️ Yes, resume** only if you accept copying the activity missed while paused.
3. Wait for the **▶️ Resumed** reply.

- Resume **catches up from saved history** and can place delayed trades, at the price available **when processed**, not the source's original price. A "new activity only" mode doesn't exist.
  *Example:* the source bought during the break. After resuming, the bot attempts that buy at today's price (non-sports buys still ask for approval).
- **Never delete the state database** to skip missed activity or clear an error. That breaks the record of which positions and orders the bot manages.

<a id="notifications"></a>

## 🔔 Notifications

Notices are saved locally first and retried until Telegram is reachable. Every trade notice shows the market name and the pick.

| Notice | Meaning |
| --- | --- |
| 🔔 **New bet — your approval needed** | A non-sports buy. Press ✅ to buy or ❌ to skip; after 30 minutes it is skipped. The message updates with the result. |
| 🟢 **Bought** | A buy filled: amount, shares, price, the source's bet and the rule used. One order can produce several. |
| 🔴 **Sold** | A sale filled, with the result versus the average buy price. When Reem's own sell order sold before the source's sale appeared, this is the only message: nothing more is sold or sent. |
| 📌 **Sell order placed** / 🗑 **cancelled** | A waiting sell order mirrored from the source, or removed because the source changed it. |
| 🤖 **Copy bot is online** / 🔄 **was upgraded** | The bot started. After a code update it says it was upgraded instead; either way one message per restart. |
| 😴 **Copy bot went offline** | The bot stopped unexpectedly. A planned stop (e.g. for an upgrade) sends nothing; the next start message covers it. |
| ⏭ **Bet skipped** / ℹ️ | E.g. the price moved more than 10%, not enough cash, or a source sale with nothing to sell. |
| ⚠️ **Polymarket refused** | The exchange refused a copy (closed market, no liquidity, low balance, below minimum). A buy is skipped; a sell is retried for up to about 3 minutes, then you're asked to sell it yourself. Copying continues. |
| 🔌 **Connection hiccup** | The connection dropped while sending an order. The bot checked Polymarket and says whether it went through or will be retried. |
| 🛑 **Copying stopped** | Credentials were refused, or a lost order can't be matched to exactly one of your orders. The bot **doesn't blindly resubmit**; the host reviews it. Resume can't override it. |

**Connection notices:**
- **Lost:** checks have failed for over a minute; trading waits for a full successful check. Shorter blips are retried silently.
- **Still unavailable:** reminder roughly every 5 minutes.
- **Restored:** a full check-and-copy cycle succeeded (sent only after a Lost notice).
- **Telegram unavailable:** trading is suspended from the first failed check, since Reem can't control the bot. Reem is only told about it (📡 then ✅ Telegram is back) when Telegram stayed unreachable for over a minute; a shorter blip is retried silently. Notices are delivered once Telegram is back.

Control and error notices take priority over routine ones. Notifications retry independently of orders. A duplicate Telegram message after a timeout is **not** a duplicate trade.

> ⚠️ A dead server can't alert. A power failure, a killed process or a full outage needs external monitoring.

<a id="sizing"></a>

## 💰 Trading rules

**🟢 Buys:** bets up to **$50** are copied at the **same amount**; larger bets at **half**.

```text
Source bets $40  →  Reem bets $40
Source bets $60  →  Reem bets $30
```

- The rule uses the **whole source order**: a $60 bet that fills in parts ($35 + $25) is one $30 buy.
- **Sports markets** are bought automatically. **Other markets** send an approval request; with no answer in **30 minutes** the bet is skipped. If the source sells before Reem answers, the request is cancelled.
- **Not enough cash:** the bot buys with what's left. Below Polymarket's $1 minimum, the bet is skipped.

**💲 Price cap:** copied buys may pay at most **10% above the source fill price**, rounded down to the market's price increment (an 80¢ source buy allows up to 88¢).
- If the lowest ask is higher, the buy is **permanently skipped** and a Telegram notice is sent.
- The signed order also enforces the cap if the price moves during submission.
- Fees are separate.
- A price move or thin liquidity can still cause a fill-or-kill rejection: a buy is skipped, a sell is retried, and copying continues.

**🔴 Sells:** same **fraction** of the position, applied only to shares the bot manages.

```text
Source sells 40 of 100 (40%)  →  Reem sells 40% of 50 managed = 20
```

A full source exit closes the whole managed position. Unrelated holdings aren't adopted.

**📋 Resting sell orders:** new source sell orders are mirrored at the source's limit price. Edits, cancellations and expiries are followed while copying is on. Reem's order may fill at a different time from the source's.

**Not copied:** orders and positions from before the first live start, and transfers, redemptions, splits and merges.

**🕒 Timing:** polling every 2 s **plus** network and processing time. Settlement waits, history scans and queues add more. There's no guaranteed 2-second execution.

**📉 Light checks:** a check with nothing new reads only the source's and Reem's recent trades and orders. Balances are read from the blockchain only when a trade is about to be copied. This keeps the bot well within Polymarket's and the blockchain server's limits.

<a id="setup"></a>

## 🛠️ Setup (host)

Full details are in the [technical README](README.md).

1. In `reem_trading/`, run `uv sync --frozen`.
2. Copy `.env.example` to `.env` and run `chmod 600 .env`.
3. Fill in the account credentials locally, plus `REEM_TELEGRAM_BOT_TOKEN` (dedicated bot) and `REEM_TELEGRAM_USER_ID` (Reem's numeric ID).
4. Run the read-only check: `uv run --frozen python copy_bot.py`. Compare the account values and the source sell-order count with Polymarket.
5. Go live only when the setup and rules are acceptable: `uv run --frozen python copy_bot.py --live`.
6. Send `/status` in the private chat.

- **Credentials:** the source needs authenticated order-reading credentials, so its unfilled sell orders are visible. Reem's funded account needs signing credentials and exchange approvals.
- **The read-only check does not test** Telegram, signing, approvals or live execution.
- **Telegram bot:** use a dedicated one, with no webhook and no other process reading its updates.
- **Trading account:** use a dedicated one. Manual trades or transfers can make the share tracking inaccurate.

> 🔐 Never share private keys, API secrets or bot tokens in chat or Git, and never put them in this wiki.

## 💾 History and restarts

`copy_state.sqlite3` stores processed trades, copied orders, managed fills, the Pause state, Telegram update progress and queued notices. A process lock blocks a second instance in the same folder.

**Moving servers:**
1. Stop the old instance.
2. Keep the database and its SQLite sidecar files.
3. Copy the credentials privately.
4. Confirm only one live instance per account.

**Trade history:** each check reads only the last 6 hours of trades, and further back only for something still unfinished (a trade settling, a fill not handled yet, or a copied sell order still open, even for days). Everything older is already in the database. The full history is read at startup and once an hour, so the first check after a restart can take a little longer.

**Restart behavior:**
- A normal restart keeps pending activity and the Pause state.
- An unpaused normal stop tries to cancel tracked copied sell orders, but only if controls are reachable and there's no recorded trading error.
- A pause, failed cancellation, crash or trading error can leave orders open. Check Polymarket.

<a id="troubleshooting"></a>

## 🧰 Troubleshooting

| Symptom | Action |
| --- | --- |
| No Telegram response | Check the process is running, the credentials are set, and you're the allowed user in the private chat |
| Open orders "unknown" | Wait for the first full account check. Check for connection warnings. |
| 📡 Connection problem alerts keep coming | The host checks which server fails: `journalctl -u reem_trading --since today \| grep -E "Read failed\|Temporary problem"`. Each line names the host and error. If it's the blockchain server (Polygon RPC), set `POLYGON_RPC_URL` in `.env` to a dedicated provider and restart. |
| Cash in Status looks out of date | It refreshes within a minute, or right after a trade. Compare with Polymarket if it stays wrong. |
| No copied trade | Check Pause, the last check time, settlement and notifications. Pre-start activity isn't adopted. |
| Submitted, no fill notice | Submission isn't settlement. Check the order on Polymarket. |
| Outcome unknown | Don't restart repeatedly or delete state. The host must reconcile. |
| Sale while paused | An open exchange order filled. Check its reference. |
| Resume does nothing | `/resume` is only the warning. `/resume confirm` works only with no recorded trading error. |
| Server is gone | Use the hosting console or contact the host. Telegram can't fix a stopped server. |

## 📚 More

- [Setup, limitations and Oracle service](README.md)
- [Credential field examples](.env.example)
- [Soccer Monitor wiki](../soccer_monitor/wiki/Home.md)
