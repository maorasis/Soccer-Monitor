# 🤖 Automatic Trader

Trades live soccer **Under** markets on Polymarket automatically: buys a dip (a U5.5 first waits 10 minutes for a higher line), rests a sell at 95¢, otherwise holds, selling at 98¢ at the latest. There is no stop loss.

- 💸 **Places real orders** with real money, **$100 per trade by default** ([changeable](#-control-panel)). There is **no dry-run mode**: with credentials in `.env`, it trades.
- 📣 It trades the alerts of the [⚽ soccer bot](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/wiki/Home.md). That bot does not trade.
- 🚧 **Status:** the decision engine and order lifecycle are built and unit-tested, but **no live order has been sent yet**. The wallet setup is not built (part 2). The control panel below is built and tested offline; it needs a Telegram bot token to run.

## 👀 How it works

1. The soccer bot sends an alert: a live Under market whose lowest ask fell to its limit.
2. This bot sees the alert (it reads the soccer bot's alert database, read only, every second) and applies the [rules](#-rules).
3. If the alert passes: a **U6.5, U7.5 or U8.5** checks the order book and **buys the bet size** (default $100) at once. A **U5.5 waits 10 minutes** first (see [The U5.5 wait](#-the-u55-wait)).
4. It immediately rests a **sell at 95¢**. Then it watches the position until it is sold or settled.

| Outcome | Result on a $100 bet |
| --- | --- |
| 🎯 Sell fills at 95¢ / 94.5¢ | about +$4 to +$15 (the cheaper the entry, the more) |
| ✅ Under wins at settlement | about +$10 to +$21 |
| ❌ Under loses | about −$100 (there is no stop loss) |

- ⏱️ On the first start it **skips every alert that already exists**. It never trades history.
- 🔁 A **rearmed** alert (same market again) is a repeat: recorded, never traded.
- 🕒 An alert older than **90 s** is recorded but not traded (for example after the bot was down).

## ⚙️ Soccer bot limits

⚠️ The alert price is the lowest ask **at or below the soccer bot's limit**, so a limit lower than this bot's range hides trades.

| Line | Trades at alert price | Soccer limit must be at least |
| --- | :---: | :---: |
| Under 5.5 | 82.5–85¢ | 85¢ (default 80¢) |
| Under 6.5 · 7.5 · 8.5 | 83–91¢ | 91¢ (defaults 85¢ / 85¢ / 92¢) |

Raising a soccer limit also sends you more alerts there. This bot never changes it.

## 📏 Rules

Every alert is first **written to its match's history, even if it is rejected**. A match is identified by its team names (`Team A vs. Team B`), shared by all its lines.

| Check | Rule | Logged as |
| --- | --- | --- |
| 🔁 Repeat | Market already alerted | `REJECT_REPEAT` |
| 🏆 Market | The league is enabled in the menu | `REJECT_LEAGUE` |
| 📊 Line | Only U5.5, U6.5, U7.5, U8.5 | `REJECT_LINE` |
| 💰 Price | Inside the range above | `REJECT_PRICE` |
| ⛔ Blacklist | The match is blacklisted (below) | `REJECT_BLACKLIST` |
| 1️⃣ One shot | **One** position per match, ever. No second entry and no averaging down; only the first entry is topped up to the bet size (see Trade lifecycle) | `REJECT_ALREADY_TRADED` |
| 🧮 Portfolio | At most **10** open positions and at least the **bet size** in USDC free | `REJECT_PORTFOLIO` |
| 🕒 Freshness | Alert not older than 90 s | `REJECT_STALE` |
| ⏸ Paused | Trading is paused in the menu | `REJECT_PAUSED` |
| 🕒 Hours | Outside the trading hours set in the menu (none set = any hour) | `REJECT_HOURS` |

**⛔ A match is blacklisted forever when:**

- 💥 **Early collapse:** a U5.5 alert at **77¢ or less** (the market expects many goals).
- ⚡ The old **rapid-velocity** rule (a higher line within 6 minutes of an earlier alert) was **removed**: a higher line right after the U5.5 is exactly what the wait below looks for. `REJECT_DELTA_T` only appears in old rows.

### ⏳ The U5.5 wait

Research on 3 weeks of alerts: when a U6.5 or higher line alerted within an hour of a U5.5, the U5.5 won only 65% of the time; when none did, it won 89%. So a passing U5.5 is **not bought at once**:

1. It is logged `WAIT_HIGHER_LINE` and waits **10 minutes** from its alert (saved in the database, so a restart keeps the wait). The match's one position is **not** used up.
2. A **U6.5 / U7.5 / U8.5** of the match that passes the rules meanwhile is bought at once, and the U5.5 is dropped when its time comes (`SKIP_SUPERSEDED`).
3. After the 10 minutes the rules are checked again (paused, trading hours, blacklist, USDC and positions, one per match). Then the **live** book is read: it buys only if the best ask is **82.5¢ to 86¢** and the spread is 5¢ or less, otherwise `SKIP_PRICE_MOVED` and the match stays free. The top-up cap of such a position is 86¢.
4. A wait found more than 5 minutes overdue (the bot was down) is dropped as `REJECT_STALE`. A U5.5 rearmed at 77¢ or less during the wait blacklists the match, so it is not bought.

U6.5 and up are bought at once, as before.

### 📖 Order-book check

Before buying, the Under token's book must pass:

| Check | Rule | If not |
| --- | --- | --- |
| ⏸️ Suspended | Empty side, or spread over 5¢ (goal or VAR). Re-read every 3 s, 10 reads in all. A failed read (network) counts as one of the 10 and is retried the same way | `SKIP_MARKET_SUSPENDED` (`SKIP_BOOK_UNAVAILABLE` if the book never loaded) |
| 🏃 Price moved | Best ask ≤ the lower of **alert + 1¢** and the line's range top (U5.5 after its wait: **82.5¢ to 86¢**) | `SKIP_PRICE_MOVED` |

A skipped trade leaves the match free for a later alert. (A waited U5.5 uses the live-ask range above instead of "alert + 1¢".)

## 💼 Trade lifecycle

**1. Entry:** a **FAK** buy of the bet size, with the best ask as the price limit. Zero shares means no position.

- 🧱 **Buy what the book allows, then the rest.** After a goal the book reorganises, and for a moment the spread, price and depth do not all hold together. A partial first fill is therefore not final: the position stays `ACCUMULATING` and every 3 s the bot reads the book. Whenever it is settled (spread ≤ 5¢) and the best ask is within the entry cap (alert + 1¢, never above the line's range top), it buys the **remaining** amount with another FAK. It stops when the bet is bought, the remainder is under **$1**, **10 minutes** have passed, or the exchange refused 3 times.
- 👛 The wallet is the truth: shares that arrive beyond what was recorded (a delayed match) are added. After a buy the exchange accepted without a fill, the bot waits 6 s before the next one, so nothing is bought twice.
- ⏱️ When the response says nothing filled but shares show up in the wallet, the bot waits until two checks in a row show the same balance before recording it.
- 📣 The 🟢 Bought message and the 95¢ sell order come once the position is complete (average price, all shares). While it accumulates there is no stop loss and no sell order, for at most 10 minutes.

**2. Take profit:** a resting **post-only** sell (no taker fee).

| Fill price | Sell at |
| --- | :---: |
| 88.5¢ or less | 95¢ |
| Above 88.5¢ | 94.5¢ |

Prices are rounded up to the market's tick. If the market is already at the target and post-only would cross, it sells immediately at 95¢ instead.

**3. 🛡️ Stop loss: switched off.** In 3 weeks of alerts it sold more positions that went on to win than to lose, so a position is now held to the 95¢ sell, the 98¢ hold or settlement. The code is still there: `rules.STOP_LOSS_ENABLED = True` brings it back (window: best bid between 35% and 55% of the entry price, spread ≤ 5¢, at least 20 shares on the bid; it cancels the take-profit, waits for the cancel to be confirmed, then sells with FAK at `max(best bid − 1¢, 35% of entry)`).

**4. ⏳ Settlement hold:** 60 minutes after entry, if the best bid is **85¢ or more**, the 95¢ sell is cancelled and a **sell at 98¢** rests instead, so the shares are held for up to 98¢ and not to the end of the match. If the market is already at 98¢ or more, it sells at once. A refused 98¢ order is retried every 30 s (the shares are held meanwhile); if the match resolves first, the order is cancelled and the result is booked. Below 85¢ the sell stays at 95¢.

**5. 🏁 Resolution:** each open position is looked up on Polymarket every 3 minutes. The result is booked and the slot freed.

- 🧩 **Dust:** fewer than **5 shares** (Polymarket's minimum order) cannot be sold. After a partial take-profit fill or partial stop-loss sale leaves fewer, the rest is held to settlement (`HOLD_SETTLEMENT`) with a message; no sell is attempted.
- 💰 **Redeeming winnings is not automated.** Redeem winning shares on Polymarket yourself; the bot sends no message about it.

**6. 🧾 Safety net (once a minute):**

- A position without a sell order gets one.
- An entry whose answer was lost (connection dropped while sending) is recovered from the on-chain share balance. If no shares appear within **5 minutes** it is closed with a message asking you to check the wallet.
- A sell order Polymarket forgot: if the shares are gone it was filled and is booked as a win, otherwise it is placed again. "Gone" must be seen on **two checks in a row** (10 s apart), so a lagging chain read cannot book a false win.
- USDC below the bet size sends a warning.

💵 Fees are an **estimate** (`FEE_RATE`, default 3%): `shares × rate × p × (1 − p)` on taker orders. Resting sells pay none.

## 🚀 Control panel

Send `/menu` (or `/start`) to the bot. Only the configured chat can use it. One message with buttons, edited as you navigate. At startup the bot registers its commands (`/menu`, `/cancel`) with Telegram, so the **/** button next to the text box lists them, as in the soccer bot.

| Button | What it does |
| --- | --- |
| 📂 **Positions** | Every open position with its live bid and unrealized result, and a **Sell** button for each. See [Positions and Sell Now](#-positions-and-sell-now) |
| 💰 **Balance** | USDC available, money in open positions, and closed-trade results for today, 7 days and all time |
| 📈 **Stats** | Closed trades for **7 days / 30 days / all time**: win rate, net, average, best and worst, per line and per exit type |
| 🔍 **Why No Trade?** | The last 15 alerts and what the bot decided about each, in plain language. See [below](#-why-no-trade) |
| ⏸ **Pause Trading** / ▶️ **Resume Trading** | One tap toggles it |
| 💵 **Bet Size** | Shows the current size. Send a new amount in dollars: **$5 to $10,000**, at most 2 decimals. `/cancel` aborts. **Default $100** |
| ⚙️ **Settings** | Opens the Settings menu (below) |
| ❌ **Close** | Deletes the menu message |

**⚙️ Settings menu** (every screen under it has a *Back to Settings* button, and *Back to Main Menu* leaves it):

| Button | What it does |
| --- | --- |
| 📊 **Status** | Trading or paused, bet size, trading hours, markets enabled, open positions |
| 📅 **Daily Report** | Send the report for **Yesterday** or **Today (so far)** now. See [below](#-daily-report) |
| 🏆 **Markets** | Tap a league to trade it (✅) or not (❌). The list and the defaults are **copied from the soccer bot** |
| 🕒 **Trading Hours** | A daily window, **Asia/Jerusalem** time, entered as `HH:MM-HH:MM` (`9:00` works, overnight works, same as the soccer bot's schedule). **Any hour** removes the limit. Default: any hour |
| 🔌 **Health** | Whether each connection worked, and when. See [below](#-health) |
| 🔔 **Send Test Notification** | Sends a test message to the admin chat and tells you whether it arrived |

- ⏸ **Pause only stops new buys.** Open positions keep being managed: take-profit orders, settlement hold. Pausing never leaves a position unprotected. An alert that arrives while paused is recorded but does not use up its match's one shot.
- 💵 A new bet size applies to the **next** buys. It also sets the minimum USDC balance.
- 🏆 Disabling a market affects new buys only. Alerts of a disabled league are logged as `REJECT_LEAGUE`.
- 🕒 Outside the trading hours new buys are skipped (`REJECT_HOURS`); open positions are still managed, as when paused.
- 💾 Pause, bet size, markets and trading hours are saved in the database and survive a restart.
- ⚠️ Keep the market list the same as the soccer bot's: a test fails when a league is added there and not here. Soccer's own enabled leagues are separate: this bot only sees alerts the soccer bot sends.

## 🚪 Positions and Sell Now

**📂 Positions** reads the live order book once (one batched request) when you open or refresh it, so nothing is polled while it is closed.

```text
1. ⚽ RSC Anderlecht vs. TSG 1899 Hoffenheim · U5.5 🇪🇺
   Bought 84¢ · bid 88¢ · +$4.76 unrealized
   🎯 sell order 95¢ · 22 min
```

- The unrealized figure is shares × bid − cost, **before fees**.
- A position held to settlement shows `⏳ holding to settlement`.

**🚪 Sell Now** (the button beside each position) asks **"Sell now?"** first, with the shares and the expected proceeds at the current bid. After **Yes**:

1. The resting sell order is **cancelled and the cancel must be confirmed**. If it is not, nothing is sold. This avoids the order filling at the same moment as the new sale.
2. A part of the take-profit that already filled is booked as a sale; only the rest is sold.
3. A FAK sell at market, **no lower than 5¢ under the best bid**.
4. The usual **Sold** message follows (`🚪 Manual sell`) and the position is closed (`MANUAL_SOLD`). No buyer at that price means the position stays open and its sell order is re-placed on the next cycle.

No bid at all (empty bids): nothing is done and you are told. It also works for a position being held to settlement.

## 🔍 Why no trade

Shows the last 15 alerts from `alerts_log`, newest first, each with a plain reason:

```text
20:14 U5.5 @ 86¢ · Anderlecht vs. Hoffenheim
   ❌ Alert price outside the allowed range for this line
20:09 U6.5 @ 88¢ · Roma vs. Lazio
   🏃 Price had already moved past the allowed entry price (ask 91¢)
```

Every decision the code can log has a reason in `decisions.py`, and a test fails when one is missing.

## 🔌 Health

Shows, for each part, ✅ OK with when, ❌ failing with the error type and the last OK time, or ⚪ not used yet:

| Line | Meaning |
| --- | --- |
| Trading loop | The main loop finished a cycle |
| Alert database | The soccer bot's alert log could be read |
| Polymarket order books · orders · results | The calls the bot already makes |
| Polygon balance (RPC) | The USDC balance read |
| Telegram menu | The menu's long-poll connection |

It also shows when the soccer bot last logged an alert, open positions, failed cycles in a row, uptime and the trading hours. **It records calls the bot makes anyway and never probes a service.**

## 📅 Daily report

Sent automatically from **09:00 Israel time** for the previous Israel day, and on demand from the menu. No positions that day, no report.

```text
📅 Under Trader report · Thu 10 Dec

🏆 Europa League 🇪🇺
⚽ RSC Anderlecht vs. TSG 1899 Hoffenheim
20:14 U5.5 @ 84¢ → ✅ +$12.40 · 🎯 95¢ (+18 min)
21:14 U6.5 @ 88¢ → 🛡️ −$51.20 · stop 39¢ (+30 min)
22:14 U7.5 @ 86¢ → ⏳

1 won · 1 lost · 1 pending
━━━━━━━━━━━━━━━━
📆 Last 7 days
Fri 04 Dec · no trades
...
Thu 10 Dec · 3 trades · 1✅ 1❌ 1⏳ · −$38.80
📊 Total 11 trades · win rate 64% · net +$57.20
```

| Mark | Meaning |
| --- | --- |
| ✅ | Won: the sell order filled (🎯 price, minutes after the buy) or the Under won at settlement (🏁) |
| ❌ | The Under lost at settlement |
| 🛡️ | Sold by the stop loss (only while it is switched on) |
| 🚪 | Sold manually with Sell Now |
| ⏳ | Not finished yet (open or holding to settlement) |

- One line per **position**, grouped by league and match. The time and price are those of the **buy** (the filled price, not the alert price). The day is the Israel day of the buy.
- The dollar amount is the **net** result after estimated fees.
- **Last 7 days:** one line per day (trades, wins, losses, pending, net) and a total with the win rate. Pending trades are not in the win rate.

## 📨 Messages

| Message | When |
| --- | --- |
| 🟢 **Bought** | A buy filled: league, match, line, alert price vs filled price and difference, shares, cost and estimated fee, the sell order's price, seconds from the alert |
| ✅ / 🔻 **Sold** | A position ended (🎯 take profit, 🛡️ stop loss, 🏁 settled): bought price → sold price, money in and out, **net** result, minutes held |
| ⚠️ **Stop loss not executed** | The stop loss is due but nobody has bought at its price for **3 minutes in a row** and the shares are still held. At most once per 10 min; the bot keeps trying. A sale the exchange confirms late is checked against the wallet and booked as a normal Sold message with an estimated price |
| ⏳ Holding | The 60-minute hold started: a sell at 98¢ now rests |
| ⚠️ / 🛑 Problems | Entry rejected, sell order not placed, low USDC, an entry never confirmed, a sell order that could not be cancelled at settlement, any ERROR in the log (once per 15 min per place in the code) |
| 🛑 / ✅ Outage | Cycles failing for 60 s (reminder every 5 min), then "working again" |
| 🛑 Credentials refused | Polymarket answered HTTP 401/403: **new trades are paused** (open positions are still watched). Fix the credentials, then Resume in the menu |
| 📅 Daily report | See above |
| 🤖 / 🔄 Online / stopped | Start and stop |

Without `UNDER_TELEGRAM_BOT_TOKEN` and `UNDER_TELEGRAM_CHAT_ID` (a number) there are no messages and no menu; everything is only written to the log.

## 🚀 Running

```powershell
uv sync
uv run python -m unittest discover -s tests
uv run python trader.py --check   # read only: wallet balance and alert database
uv run python trader.py           # LIVE
```

- Copy `.env.example` to `.env` first. 🔐 Never commit it.
- Stopping the bot (**SIGTERM / Ctrl+C**) leaves the resting sell orders on Polymarket. The next start continues from the database.
- ⚠️ **Never run two copies** against the same wallet.
- 🖥️ **On the server:** after the code is deployed from `main`, run `bash /home/ubuntu/soccer_monitor/Automatic_Trader/deploy/install_on_server.sh` once. It installs the `automatic_trader` systemd service (restarts on failure, Telegram notice if it stops for good) but does not start it. Fill `.env`, then `sudo systemctl start automatic_trader`. The **Deploy to Oracle** workflow restarts it only when its own code changed and its service is running (tests first, then stop and start; resting sell orders stay on Polymarket). A stopped or not installed service is never started by a deploy.
- ⏸️ **The first start is paused.** Nothing is bought until you press **Resume** in `/menu`.
- 📲 `uv run python setup_telegram.py` finds your Telegram chat id and writes it to `.env` (you only paste the bot token).

## 🧰 Troubleshooting

**No trades?** Check:

1. ✅ The soccer bot is running and its limits are at least those in [Soccer bot limits](#-soccer-bot-limits).
2. ✅ `alerts_log` shows what happened to each alert: the *decision* column is the reason from the tables above.
3. ✅ The USDC balance is at least $100 and fewer than 10 positions are open.
4. ✅ `ALERTS_DB` points at the soccer bot's `live_under_alerts.sqlite3`.

---

## 🛠️ Internals (for developers)

One daemon, one loop. Network calls are kept to a minimum.

| File | Role |
| --- | --- |
| [`trader.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/trader.py) | Main loop: alerts, entry, position watching, reconciliation, daily report |
| [`rules.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/rules.py) | **Every threshold** and all decisions as pure functions |
| [`broker.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/broker.py) | Polymarket: books, balances, the four order types, cancel |
| [`store.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/store.py) | SQLite state and logs |
| [`menu.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/menu.py) | `/menu` control panel (inline buttons) |
| [`views.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/views.py) | Texts of the Positions, Why No Trade, Balance, Stats, Hours and Health screens |
| [`decisions.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/decisions.py) | Plain-language reason for every logged decision |
| [`health.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/health.py) | Records which connection worked and when |
| [`hours.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/hours.py) | Trading-hours window (copied from the soccer bot's schedule logic) |
| [`settings.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/settings.py) | Pause, bet size and markets, saved in the database |
| [`leagues.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/leagues.py) | Market list copied from the soccer bot |
| [`report.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/report.py) | The daily report and 7-day summary |
| [`notify.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/Automatic_Trader/notify.py) | Telegram sending |

Chain reads, failure classification and cancel handling are copied from [`reem_copy_bot/copy_bot.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/reem_copy_bot/copy_bot.py). Orders use the same pinned `polymarket-client` SDK. Where the spec and those projects differ about Polymarket, the projects win.

**💾 State**

- `under_state.sqlite3`: pause, bet size and markets (`meta`), the menu's Telegram offset, `positions`, per-match history and blacklist, `pending_entries` (U5.5 alerts waiting for a higher line), `alerts_log` (every decision, with the match minute `elapsed` when Polymarket showed it), `trades_log` (every closed trade), the alert cursor, sent reports.
- `.env`: `UNDER_WALLET_ADDRESS`, `UNDER_PRIVATE_KEY`, `UNDER_TELEGRAM_BOT_TOKEN`, `UNDER_TELEGRAM_CHAT_ID`, `ALERTS_DB`, `POLYGON_RPC_URL`, `FEE_RATE`.
- Errors sent to Telegram and logs have URLs and secrets removed (as in `reem_copy_bot`).
- A bad alert (unexpected error) is logged and reported, and the alerts behind it are still handled. A repeated token is detected when the alert is handled, so two alerts on one token in one batch cannot both buy.
- A button pressed twice within 0.7 s runs once. The daily report is marked sent only after Telegram accepted it, and is retried every 5 minutes otherwise.
- The soccer bot's database is opened **read only**. This bot never writes to it.

**🔄 Position states:** `ENTERING` → `OPEN` → `TP_FILLED` / `SL_FILLED` / `HOLD_SETTLEMENT` → `SETTLED_WIN` / `SETTLED_LOSS`. A position is saved as `ENTERING` **before** the order is sent, so a crash between the two is recovered from the chain balance.

**🛑 Take-profit refused ("not enough balance / allowance"):** a refused sell is retried every 30 s (not every cycle) and logged as a warning, so it is one Telegram message, not two. For a balance refusal the bot checks the wallet: within 2 minutes of the buy it waits quietly (the exchange can lag the chain); fewer shares than recorded → the position is resized to what is held; no shares after 2 minutes (sold or moved outside the bot) → the position is closed in the bot with one message to check the wallet.

**🕒 Fills the response missed:** Polymarket can answer "nothing filled" (or accept the order as delayed) and match it a moment later, as happens on sports markets. So when the response shows no fill, the bot checks the wallet four times, 2 s apart, and a found balance is recorded as the entry: Bought message, Positions, and the 95¢ take-profit. An accepted order that is still empty stays `ENTERING` and reconcile keeps watching the wallet; an entry the bot closed as "not filled" is re-checked against the wallet every 10 minutes for 24 hours and recovered if shares show up. An entry that really bought nothing no longer uses up the match's one position, so a later line of the same match can still trade. Buy responses are logged (status, amounts, rejection code).

**📉 Request economy**

- Screens fetch on demand only: **Positions** = one batched book request, **Sell** confirmation = one book request, **Balance** = one balance read, **Health**, **Stats** and **Why No Trade?** = none.
- Alerts come from local SQLite (1 s): no network.
- A rejected alert makes **no** network call. The balance (on-chain) is read only for an alert that passed every other rule. The book is read once per trade and its tick is reused for the sell.
- Open positions share **one** batched book request every 2 s. None open means no request.
- A resting sell is asked about every 10 s per position.
- Once a minute: the balance. Every 3 minutes: one resolution lookup per open position.
- The menu long-polls Telegram in a background thread (one request per 10 s when idle). Its updates are handled on the main thread between cycles, so the database is never used from two threads.

**🔀 Differences from the original spec**

- Alerts come from the soccer database, not from reading Telegram text. The market is not searched in Gamma: the alert already holds the Under token.
- Prices and positions are polled over HTTP, as `reem_copy_bot` does, not over WebSockets.
- Added: the 90 s freshness rule.
- Not built: automatic `redeemPositions` and the wallet setup. The menu uses plain Bot API calls over `httpx` (like `reem_copy_bot/operator_ui.py`), not aiogram, because this bot is not async.
- `.env` `UNDER_TELEGRAM_CHAT_ID` must be the numeric id of the chat that may use the menu.

**🧪 Tests and CI**

- From `Automatic_Trader/`, run `uv run python -m unittest discover -s tests`. Tests run offline, with a fake broker. CI runs them on every push and PR. Some tests count network calls, so a new call that is not needed fails them.
- 🚀 There is no Oracle deployment for this bot yet. The deploy workflow does not restart it.

📝 **Keep this page current:** any change to the rules, thresholds, order behavior, messages or files changes this page in the **same commit** (`CLAUDE.md` makes the wikis the source of truth).

📚 [⚽ Soccer bot wiki](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/wiki/Home.md) · [🤖 Reem bot wiki](https://github.com/maorasis/Soccer-Monitor/blob/main/reem_copy_bot/Wiki.md)
