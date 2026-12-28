# 👩🏻‍🦱 Reem Trading Bot

Copies one Polymarket account (the **source**) into Reem's account: new buys, completed sells and resting sell orders.

> ⚠️ **Live trading hasn't been validated against real accounts yet.** The default run is a read-only check that places no trades.

> 😴 **The bot is dormant.** It is switched off by its owner: it copies nothing, sends nothing and answers no button, **Resume** included. Open bets and orders stay on Polymarket and are not managed by the bot, so a sale by the source is **not** mirrored. See [Sleep and wake](#-sleep-and-wake).

## 📱 Controls

Open the bot's **private chat** → `/start`. Three buttons appear:

| Button | What it does |
| --- | --- |
| 📊 **Status** (`/status`) | State, cash, bets, open orders, pending approvals |
| ⏸ **Pause** (`/pause`) | Stops new trading actions |
| ▶️ **Resume** (`/resume`) | Shows a warning, then **▶️ Yes, resume** (or type `/resume confirm`) |

🔒 Only Reem's Telegram user, in a private chat, can control the bot. Everyone else is ignored.

## 📊 Status

```text
🟢 Copying is ON
💰 Cash: $225.56   📈 Bets: $194.96
📋 Open orders: 0
🔔 Waiting for your approval: 1
🕒 Last check: 18:04
```

| State | Meaning |
| --- | --- |
| 🟢 **Copying is ON** | Copying, or waiting for source activity. Not necessarily trading right now. |
| ⏸ **Paused** | New trading actions are blocked |
| 🛑 **Stopped** | An error needs the host. **Resume can't clear it.** |
| 📡 **Connection problem** | Polymarket has been unreachable for over 1 minute, or Telegram for over 3 minutes. Trading waits (a Telegram outage shorter than 3 minutes does not stop it). |

- 🕒 Times are Israel time (`REEM_TIMEZONE` changes it). The bot checks every ~2 s.
- 💰 Cash and Bets refresh every minute and after each trade.
- 📋 Open orders includes orders placed outside the bot.

## 💰 Trading rules

### 🟢 Buys

| Source bet | Reem bets |
| --- | --- |
| ≤ $50 | **Same amount** |
| > $50 | **80%** |

```text
Source $40  →  Reem $40
Source $60  →  Reem $48   (even if it filled as $35 + $25)
```

- ⚽ **Sports markets:** bought automatically.
- 🔔 **Other markets:** sends an approval request (✅ buy / ❌ skip). No answer in **30 min**, or the source already sold → skipped.
- 💸 **Not enough cash:** buys with what's left, minus a reserve for Polymarket's fee (1% of the cash, at least $0.10). If Polymarket still refuses for balance (the fee was bigger), the buy is retried up to 5 times, each time setting aside at least double the reserve and twice the fee Polymarket quoted. Under $1 (Polymarket's minimum) → skipped.

### 💲 Price cap

A copied buy can pay at most **10% above the source's price**.

```text
Source bought at 80¢  →  Reem pays up to 88¢
Lowest ask is 90¢     →  skipped permanently + notice ⏭
```

- 🔏 The cap is also enforced in the signed order. Fees are extra.
- 🧩 **Not enough sellers:** the buy is first sent as fill-or-kill (all or nothing). If Polymarket cannot fill all of it at or below the cap (`NOT_FILLED`), it is sent again once as fill-and-kill, the same amount and the same cap, so Reem gets whatever is for sale instead of nothing. The notice says the buy may be partial.
- 🗂 Every refused order keeps its error type (`error_code`, for example `FEE_NOT_COVERED`) next to Polymarket's text in the `operations` table, so refusals can be counted with a query.

### 🔴 Sells

Reem sells the **same fraction** of the position, counting only shares the bot manages:

```text
Source sells 40 of 100 (40%)  →  Reem sells 40% of 50 = 20
Source sells everything       →  Reem sells everything the bot manages
```

### 📋 Resting sell orders

- 📌 New source sell orders are mirrored **at the same limit price**.
- 🔄 Edits, cancellations and expiries are followed.
- ⏱️ Reem's order may fill at a different time from the source's.

### 🚫 Not copied

- Anything from before the first live start.
- Transfers, redemptions, splits and merges.
- Holdings the bot doesn't manage.

## ⏸️ Pause and ▶️ Resume

**⏸ Pause**

- ✅ Stops new, changed and cancelled orders. Status and notifications continue.
- 💾 Survives restarts.
- ⚠️ **Pause doesn't cancel orders.** Open orders stay on Polymarket and **can still fill**.
  - *An open sell for 20 shares at 85¢ can still fill while paused. Cancel it on Polymarket if needed.*

**▶️ Resume**

- 🔄 **Catches up** on everything missed while paused, at **today's price**.
  - *The source bought during the pause → after resuming, the bot buys at the current price (approval still needed outside sports).*
- ➖ There's no "new activity only" option.
- 🚫 **Never delete the database** to skip missed activity. The bot would lose track of what it manages.

## 🔔 Notifications

| Notice | Meaning |
| --- | --- |
| 🔔 **Approval needed** | Non-sports buy: ✅ / ❌ within 30 min |
| 🟢 **Bought** | Amount, shares, price, source bet and the rule used |
| 🔴 **Sold** | Result vs. the average buy price |
| 📌 / 🗑 **Sell order** placed / cancelled | Mirrored from the source |
| ⏭ **Bet skipped** | A buy that did not happen. It gives the exact reason, an `Error type` and Polymarket's own words (see below). |
| ⚠️ **Polymarket refused** | Buy → skipped. Sell → retried ~3 min, then you're asked to sell manually. |
| 🔌 **Connection hiccup** | The order was checked: it either went through or will be retried |
| 🛑 **Copying stopped** | Credentials refused, or an order can't be matched. The host must review it. |
| 👩🏻‍🦱 **Online** / 🔄 **Upgraded** | One message per restart |
| 😴 **Went offline** | Unexpected stop only. Planned stops send nothing. |
| 📡 **Connection lost** → ✅ **restored** | After 1 minute of Polymarket failures or 3 minutes without Telegram, with a reminder every ~5 min |

### ⏭ Why a bet was skipped

Every failed buy sends one notice with its own text, its error type and, when Polymarket refused it, the refusal itself.

| Error type | Meaning |
| --- | --- |
| `FEE_NOT_COVERED` | Balance could not cover the bet plus Polymarket's fee, even after the retries with a bigger fee reserve |
| `INSUFFICIENT_BALANCE` | Not enough USDC for the bet (balance and bet size shown) |
| `NO_ALLOWANCE` | Polymarket may not spend enough of the USDC: approve USDC trading again |
| `NOT_ENOUGH_CASH` / `BET_BELOW_MINIMUM` | The bot's own check: cash left, or the bet would be under $1 |
| `RATE_LIMITED` | Polymarket kept rate-limiting for 2 minutes |
| `NOT_FILLED` | Not enough sellers at or below the source's price + 10% |
| `PRICE_MOVED` / `NO_SELLERS` / `NO_PRICE_GRID` | The order book had no ask within the limit, no asks, or no valid price grid |
| `MARKET_NOT_READY` / `MARKET_CLOSED` | Market not open yet, or closed / resolved |
| `INVALID_PRICE` / `BELOW_MINIMUM` / `SIGNING_FAILED` | Price steps, minimum order size, or the order could not be signed |
| `UNRECOGNISED_REFUSAL` | A refusal the bot does not know yet: the text Polymarket sent is shown so it can be added |


- 📬 Notices are saved and retried until Telegram is back. A notice Telegram never answered (it may have been delivered) is not resent right away: it waits 30 s, then 60 s, and after 3 such timeouts counts as delivered, so one slow Telegram outage does not repeat it many times.
- A duplicate message after a timeout is **not** a duplicate trade.
- ⚠️ A dead server can't send alerts. Use external monitoring.

## 🛠️ Setup (host)

```bash
cd reem_copy_bot
uv sync --frozen
cp .env.example .env && chmod 600 .env    # fill in the credentials
uv run --frozen python copy_bot.py        # read-only check
uv run --frozen python copy_bot.py --live # go live
```

- 🔑 `.env` needs the source's order-reading credentials, Reem's signing credentials, `REEM_TELEGRAM_BOT_TOKEN` and `REEM_TELEGRAM_USER_ID`.
- 🧪 The read-only check **doesn't** test Telegram, signing or live trading.
- 👩🏻‍🦱 Use a dedicated bot and a dedicated trading account (manual trades confuse share tracking).
- 🔐 Never share keys or tokens in chat, Git or this wiki.

**💾 State:** `copy_state.sqlite3` holds trades, orders, the Pause state and queued notices. A lock prevents two instances.

- 🚚 **Moving servers:** stop the old instance → copy the database **with its sidecar files** → run only one live instance.
- 🔁 **Restart:** keeps pending activity and the Pause state. A normal unpaused stop tries to cancel the copied sell orders. Check Polymarket after a crash.
- 🚀 **Deploys need no Pause:** the deploy restarts Reem only when its code changed. It sends `SIGUSR1`: Reem finishes its check, exits **keeping its open orders**, and restarts on the new code (🔄 **Upgraded**). Down only for the pull.

## 😴 Sleep and wake

The switch is `DORMANT` in [`copy_bot.py`](copy_bot.py). Telegram cannot change it.

| | What happens |
| --- | --- |
| `DORMANT = True` | `copy_bot.py` exits at once, however it is started. Every deploy stops and disables `reem_copy_bot` |
| `DORMANT = False` | The first deploy enables and starts `reem_copy_bot` again |

**To wake it:** set `DORMANT = False`, merge to `main`, deploy. The code, `.env` and the database are kept, so it wakes in its saved state. Before `/resume confirm`, remember that it catches up on source activity missed since it stopped. Telegram keeps button presses for up to 24 hours, so check `/status` after waking: a Resume pressed in the last day is applied on start.

## 🧰 Troubleshooting

| Problem | Fix |
| --- | --- |
| 🔇 No response | Process running? Credentials set? Right user, private chat? |
| 📡 Repeated connection alerts | `journalctl -u reem_copy_bot --since today \| grep -E "Read failed\|Temporary problem"`. If it's Polygon RPC, set `POLYGON_RPC_URL` to a dedicated provider. |
| ❓ No copied trade | Check Pause, the last check time and notifications. Pre-start activity isn't copied. |
| 📤 Submitted, no fill | Submission isn't settlement. Check Polymarket. |
| ▶️ Resume does nothing | `/resume` only shows the warning. Use `/resume confirm`, which won't work after a 🛑 error. |
| 🛑 Unknown outcome | Don't restart repeatedly or delete state. The host must reconcile. |

📚 [Technical README](README.md) · [`.env.example`](.env.example) · [⚽ Soccer wiki](../football_monitor/wiki/Home.md)
