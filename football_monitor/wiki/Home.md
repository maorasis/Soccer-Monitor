# ⚽ Football Under Monitor

Telegram bot that alerts when live soccer **Under** markets on Polymarket get cheap.

- 📣 Sends alerts. It places orders **only** through two optional features, each off until you configure a selling wallet and switch it on: the [🛡️ Auto Stop Loss](#️-auto-stop-loss) and [🏀 NBA Sell Orders](#-nba-sell-orders).
- 🖥️ The host must install it and configure your chat first: [Oracle deployment guide](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/oracle_daemon_guide.md).

## 👀 How it works

Every **10 seconds** during monitoring hours, the bot checks the **lowest ask** of live full-game Under markets in enabled leagues.

- 🐢 If Polymarket answers **HTTP 429** (too many requests), the wait between polls doubles each time (20 s, 40 s, at most 60 s) and returns to 10 s after one poll works.
- 🐕 **Watchdog:** if no complete poll has finished for **5 minutes** (a reply with order books for fewer than half of the live markets does not count as complete) inside the monitoring hours, the bot sends `⚠️ Polling stopped` (once), and `✅ Polling is back` when it recovers. Nothing is sent outside the hours. This is separate from the 30-minute API outage alert.

| Market | Wins if total goals ≤ | Default limit |
| --- | :---: | ---: |
| Under 5.5 | 5 | 80¢ |
| Under 6.5 | 6 | 85¢ |
| Under 7.5 | 7 | 85¢ |
| Under 8.5 | 8 | 92¢ |

- 🔔 **Alert rule:** ask **≤ limit** → alert with match, league, line, ask, limit and a Polymarket link.
  - *Under 5.5 at 79¢, limit 80¢ → alert ✅*
  - *Under 5.5 at 82¢, limit 80¢ → no alert ❌*
- 👁️ **First look counts:** already below the limit on the first check is enough.
- 1️⃣ **Once per market**, even across restarts, unless you [rearm](#-rearm) it.
- ⚡ Prices can change before you open the link.
- 📈 **Fair Value** is switched off: its code is commented out, alerts do not show it and Settings has no toggle.

## 🏆 Leagues

| | Leagues |
| --- | --- |
| ✅ **On by default** | Premier League · La Liga · Serie A · Bundesliga · Ligue 1 · Primeira Liga · Eredivisie · Israeli Premier League · Belgian Pro League · Swiss Super League · World Cup · UEFA Nations League |
| ➖ **Off by default** | Euro Championship · Champions League · Europa League · Conference League · FA Cup · Carabao Cup · Copa del Rey · DFB Pokal · Coppa Italia |

- Toggle any league in **Manage Leagues**.
- ⚠️ An existing install keeps its saved list, so a newly added league (like Belgium or Switzerland) must be turned on there once.

## 🚀 Control panel

- Send `/start` or `/menu` → tap buttons. **Back** / **Main menu** return.
- `/cancel` aborts an edit in progress.
- 🔒 Only the configured chat can control the bot.

| Main menu | What it does |
| --- | --- |
| ⚙️ **Edit Thresholds** | Change a limit (see below) |
| 🏆 **Manage Leagues** | Tap a league to toggle ✅ / ❌. Disabling keeps its limits. |
| ⏸ **Halftime 0-0 Alerts** | Pick the leagues (✅ / ❌, or **All leagues** / **None**) where you want a message when a match goes into halftime goalless. Off for every league by default; independent of Manage Leagues and of the Under limits. See below. |
| 📋 **View Thresholds** | All limits (✏️ = custom) |
| ⚽ **Live Markets** | Live markets that are **≤ limit** right now, with the score and match minute. 🔄 **Refresh** reloads the current page. Never sends alerts. |
| ⚙️ **Settings** | 📊 Status (leagues, schedule, API health) · 🕒 Monitoring Schedule · ❄️ Edit Cooldown · 🛡️ Auto Stop Loss · 🏀 NBA Sell Orders · 📈 All-Time Statistics (win rate of all recorded alerts, overall, per Under line (🥇🥈🥉 for the three best win rates), per league (with its country flag, best first: ranked by win rate weighted by how many alerts it rests on, so 100% from 2 alerts sits below 80% from 50) per match minute of the alert (0–30', 31–60', 61–75', 76'+, with the average profit per share) and per alert price; results of finished matches are looked up when it opens) · 🔎 Report Missing Alert · 🔔 Send Test Notification |

## ⏸ Halftime 0-0 alerts

For each league you switch on in **Halftime 0-0 Alerts**, the bot sends one message per match that reaches the break at 0-0 (title, league, link, and the Over 0.5 ask and bid). Same polling and hours as the Under alerts; no Under market needed. If a collapsed Under line proves a goal Polymarket's score has not shown yet, the alert waits for the next poll.

Each match is logged (`halftime_log`) and settled like the Under results: ✅ if a goal came after the break (Over 0.5 paid 100¢), ❌ if it stayed 0-0. Profit per share: `100¢ − ask` on ✅, `−ask` on ❌.

It appears as a block in the daily report, a 7-day review (by league and Over 0.5 price) and in All-Time Statistics.

## 🛡️ Auto Stop Loss

Sells **real shares** by itself when a soccer Under position you hold falls too far.

- 🔐 **Setup (once):** `SOCCER_SELL_PRIVATE_KEY` and `SOCCER_SELL_WALLET_ADDRESS` in `football_monitor/.env`, then restart. Use a wallet separate from the Under trader's. Without them nothing can be sold.
- ▶️ **Off by default.** Settings → **Auto Stop Loss** → **Turn on** (second tap to confirm) / **Turn off**.
- 📉 **Rule:** sells when the best bid is at or below the wallet's average buy price minus the **Percent** (20–60, default 33). Entry 85¢ at 33% → sells at 57¢ or lower.
- ⚽ **Scope:** only Under markets this bot alerted on (last 48 h) or is polling live. Other positions are never touched.
- 🛟 **Safety:** the trigger must hold 10 seconds on a healthy book (bid and ask, spread ≤5¢, enough size) and is re-checked right before the sale. Sale is a single market order; a sale with no reply is checked against the wallet.
- 📩 **Telegram:** a message when it goes on duty, on each early sale, and when it cannot sell or is not protecting you.
- 🧪📊 **Simulation** and **Stop History** (same menu): replay the recorded alerts at 20–60%, and compare each past stop sale with holding to the end.
- 🛑 **Limits:** no protection while the bot is down or the wallet unreadable; no buys, no redeeming. Don't share the wallet with the Under trader. Log: `journalctl -u football_monitor | grep AutoSell`.

## 🏀 NBA Sell Orders

Polymarket cancels resting orders when a game starts, and NBA games start at night in Israel. You buy, name your price, and the bot places the sell once the game is running.

- ▶️ **Off by default.** Settings → **NBA Sell Orders** → **Turn on**. It uses the Auto Stop Loss's selling wallet and key.
- 🎯 **Which buys:** full-game NBA **winner** and **spread** markets whose game has not ended, including ones held when you switch it on. Not totals, player props, quarters or halves.
- 💬 **The question** comes once the buy stops filling (1 minute). Reply to it with a price in whole cents, above your average buy price and at most 99. With one question open, the number alone is enough. **✖️ No order** skips it.
- ⏱ 5 minutes to answer, one reminder with 5 more, then **no order**.
- 🔴 **When it is sent:** Polymarket shows the game live **and a point has been scored**. With no such news 20 minutes after the start time, it is sent anyway and you are told.
- 👂 **Listening:** Polymarket's sports websocket, open only from 10 minutes before a game with an order waiting. The market API is read every 15 minutes for a moved start, and every 30 s if the websocket is down or the start is 5 minutes overdue.
- 🛟 **Every share stays offered:** while the game is on, the bot compares what you hold with what is offered, every 30 s for the first 10 minutes and every minute after. Shares with no sell order get one: after a wiped book, a removed order, a failed send or a later buy. It keeps trying and alerts after a minute of failures, then every 10 minutes. If the wallet cannot be read, it goes by the size it last saw; if the shares stop being listed without being sold by these orders, it keeps watching for them.
- 💰 **Fill messages:** when an order sells you get the shares, the price and the profit. When it ends, you get what was not sold.
- ✖️ **Stop selling** (under the order messages and in the menu) cancels this bet's sell orders (the bot's, and any at the same price) and sends no more. Other orders of yours stay. Cancelling on Polymarket alone is not enough: the bot puts the order back.
- 🏁 **It ends** when the shares are gone, the game is over, you stop it, or at the latest **5 hours after the start time** (a start Polymarket moves, moves this too). After that nothing about the bet is polled.
- ⚠️ **No order (and a message)** when you hold under 5 shares (Polymarket's minimum), your average buy price is at or above your sell price (reply with a higher one, also after the order is in), the shares are already offered in another order, or the game is over.
- ❗ **What it cannot do:** a limit sell fills only if a buyer reaches your price. If the team loses, the shares are not sold; this is not a stop loss. Nothing is placed while the server is down.
- ⏹ **Turning it off** drops the waiting orders. Orders already on Polymarket stay there, without being put back or reported.

It works at any hour, independent of the monitoring hours. Log: `journalctl -u football_monitor | grep NbaSell`.

## 🎯 Alert limits

Enter limits in **cents**, above 0 and up to 100: `80` = 80¢, `85.5` = 85.5¢.

- **One league:** Edit Thresholds → league → line → value.
- **All leagues:** Edit Thresholds → **All leagues** → line → value.
  - *Under 6.5 → `88` sets 88¢ in **every** league (disabled ones too). The other lines stay the same.*

## 🔁 Rearm

Tap the blue **🔁 Rearm in 15 min** button on an alert to get **one** follow-up for that market.

| Before tap | After tap |
| --- | --- |
| 🔵 `🔁 Rearm in 15 min` | 🟢 `✅ Rearmed · alerts again from 18:15` |

- ⏳ The countdown starts when you tap. Tapping the green button again only repeats the time.
- 🔔 After it ends, the first poll where the market is live and **≤ limit** sends the follow-up, which has its own rearm button.
- 📋 In the daily report the market stays **one line**, with no mark ([see below](#-daily-report)).
- 💾 Survives restarts (`live_under_alerts.sqlite3`).
- Changing the delay (Settings → **Edit Cooldown**, 5–20 min) affects future alerts only. One tap on **5 / 10 / 15 / 20 min** saves it; a number from 5 to 20 can also be typed.

## 🕒 Monitoring hours

- Default: **14:00–23:00 Asia/Jerusalem**.
- To change: Settings → Monitoring Schedule → **Change schedule** → send `start-end`.
  - *`13:00-23:30`*
  - *`22:00-02:00` (overnight works) 🌙*
- 24-hour times (`9:00` works as `09:00`), start ≠ end. Always **Jerusalem** time; there is no timezone to enter. Applies from the next poll.

## 🗓 Daily report

At **09:00**, a summary of yesterday's alerts (no alerts, no report), grouped by league → match, **one line per market** (a rearmed market stays one line, counted once).

| Mark | Meaning |
| --- | --- |
| ✅ | Win: the Under won, **or** the bid reached the 92–95¢ sell window |
| ❌ | Loss: the Under lost and never reached 92¢ |
| ⏳ | Pending (`✗` = not at 92¢ yet) |
| 🎯 N¢ (+M min) | Best sell price in the 92–95¢ window and minutes until it was reached |
| ⏱67' | Match minute of the alert (left out when unknown) |

```text
18:42 ⏱67' U5.5 @ 81¢ → ✅ +13¢ · 🎯 94¢ (+18 min)   went Over, sold at 94¢ → win
21:10 U5.5 @ 80¢ → ❌ -80¢                      went Over, never reached 92¢
```

- 💰 Profit per share: Under won = 100¢ − ask, sale at 🎯 = 🎯 − ask, loss = −ask. No daily total.
- 📊 Bottom: 7-day win rate overall, per Under line (🥇🥈🥉 for the best three) and per price range (<84¢ / 84–87¢ / 88¢+).
- ⚠️ Bids are checked every 10 s, so a very short spike can be missed.
- 🔄 Results are looked up every hour for alerts of the last 30 days, and when **All-Time Statistics** opens.

## 📐 Under probability model (shadow mode)

A statistical engine that checks whether an alert is a real edge. **It only logs: nothing is sent and no order is placed.**

- **Model and engine** (`goals_model.py`, `under_engine.py`): pre-game expected total as a Gamma prior, updated by goals seen so far; returns ENTER (edge ≥ 5 points), WATCH or SKIP with a quarter-Kelly size. All numbers are in `under_model.json`.
- **Shadow log** (`under_shadow.py`): after each alert, one row in `shadow_evaluations` (inputs, fair values, edge, decision). Join to `alert_log` on `token_id` and `alert_sent_at = sent_at`.
- **Fit** (offline, `scripts/build_match_dataset.py`, `scripts/fit_goals_model.py`): on 347 matches the data preferred the pre-game total over in-game updating, and the goal count is close to Poisson.
- **Not proven yet:** the edge itself; it needs the alerts logged from now on, tested out of sample.

## 🧰 Troubleshooting

**No alerts?** Check:

1. ✅ The server is running.
2. ✅ The league is enabled.
3. ✅ It's within monitoring hours.
4. ✅ A market is **≤ limit** (check **Live Markets**).
5. ✅ It hasn't already alerted (check Settings → **Status**).
6. ✅ **Send Test Notification** works.

🔎 **Still missing?** Settings → **Report Missing Alert** → league → paste the Polymarket link. The bot explains why the match didn't alert. If the league tag is missing, it offers an **Add tag** button that fixes the mapping from the next scan.

---

## 🛠️ Internals (for developers)

One daemon polls Polymarket (Gamma + CLOB APIs) and sends messages through Telegram.

| File | Role |
| --- | --- |
| [`live_under_monitor.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/live_under_monitor.py) | Polling, alerts, rearms, `main` (fair value is commented out) |
| [`market_discovery.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/market_discovery.py) | Gamma events, league mapping, order books |
| [`market_diagnostics.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/market_diagnostics.py) | "Report Missing Alert" checks |
| [`daily_report.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/daily_report.py) | Alert log, results, peak bids, the report |
| [`bot_ui.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/bot_ui.py) | Telegram control panel (aiogram) |
| [`config_manager.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/config_manager.py) | Leagues and saved settings |
| [`auto_sell.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/auto_sell.py) | The Auto Stop Loss: rule, wallet positions, sells |
| [`nba_sell.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/nba_sell.py) | NBA Sell Orders: new buys, the price question, game start, the limit sell |
| [`common.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/common.py) | Telegram sending, API health, error alerts |

**💾 State**

- `config_state.json`: leagues, halftime-alert leagues, limits, cooldown, schedule, auto-sell switch and stop percent. Saved atomically. Not reloaded if edited by hand.
- `live_under_alerts.sqlite3`: claimed alerts, rearms, `halftime_alerted` (matches already announced), `halftime_log` (their Over 0.5 price and result), `alert_log` (each alert's line, ask, the match time Polymarket showed when it was sent, the peak bid and **low bid** after it, and the goals so far: see below), `stop_sales` (every Auto Stop Loss sale), `nba_sells` (NBA questions and orders), sent reports, league tags (`league_tags`, including ones added with **Add tag**). **Keep it when moving servers.**

**Goals so far in each alert.** Polymarket's score lags, so the real count comes from the totals ladder: Under (n − 0.5) collapses to about zero from the n-th goal (0.2¢ or less counts as lost). At each alert the bot reads the ladder once and stores `goals_low`, `goals_high` (equal when exact) and `ladder`. A failed read leaves them empty and never blocks the alert. Logic in `goal_inference.py`; `scripts/reconstruct_goals.py` rebuilds older alerts. A cup tie's final score may include a shootout, which the totals ignore.

**Match minute.** `alert_log.match_minute`: Polymarket's clock when shown, else time since kickoff. The Automatic Trader's U5.5 wait uses it.

**Research columns in `alert_log`** (empty for older alerts): `kickoff`; `bid`, `bid_size`, `ask_size` (order book top at the alert); `final_score`, `final_goals` (filled in with the outcome).

- `.env`: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and for the Auto Stop Loss and NBA Sell Orders `SOCCER_SELL_PRIVATE_KEY`, `SOCCER_SELL_WALLET_ADDRESS` (the key can sell everything in that wallet). 🔐 Never commit it.
- ⚠️ No locking: **never run two daemons** with the same config or bot token.

**🔄 Alert flow**

1. Gamma → live events in enabled leagues, ≤ 4 h since kickoff, supported Under lines. An event's league comes from its tag labels, matched case-insensitively against `league_tags`.
2. CLOB → order books in batches of 100 → lowest valid ask.
3. Ask ≤ limit → claim the token in SQLite → send with a blue Rearm button (`style: primary`). A tap turns it green (`style: success`).
4. Send failed → the claim is released for a retry. Result uncertain → the claim is kept (no duplicates).

**🗓 Report flow**

- From 09:00, results come from CLOB by `conditionId`. Failed lookups retry until 10:00, then show as ⏳.
- Every poll raises `peak_bid` for alerts from the last 6 h, and sets `target_at` the first time the bid is ≥ 92¢. Only tokens with such an alert are written.
- 🔁 Each rearm follow-up is its own `alert_log` row. `alerts_for_day` merges rows per token: first row's time and ask, best `peak_bid`, earliest `target_at`. A follow-up after midnight stays with its first day. An outcome is written to every row of the token.

**🔐 Control panel and errors**

- Messages and button presses are accepted only from `TELEGRAM_CHAT_ID`. The panel refuses to start if it is missing or invalid.
- `ApiHealth` records the calls the daemon already makes. Settings → **Status** never probes a service.
- ERROR logs are sent to Telegram, at most once per hour per code location. An API that keeps failing for 30 min sends one alert. A failure to send to Telegram is never reported through Telegram.

**🧰 Helper script**

- [`fetch_and_plot_trades.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/scripts/fetch_and_plot_trades.py): fetches a market's price history and writes a CSV and a plot to the working directory. ⚠️ It calls external services and writes files, so check its constants first. The `1 - price` series is calculated, not fetched.

**🧪 Tests and deployment**

- From `football_monitor/`, run `uv run python -m unittest`. Tests run offline. CI runs them on every push and PR.
- 🚀 Deploy: **Actions → Deploy to Oracle** tests the new code, then pulls and restarts on the server ([how it works](https://github.com/maorasis/Soccer-Monitor/blob/main/ORACLE_RELOAD.md#-automatic-deploy-soccer--sma--reem)).
- 📣 Host notices from this bot: `✅ Deployed …` after a successful deploy, and `🛑 <bot> stopped …` when a bot (soccer, SMA or Reem) crashed 5 times in 15 min and systemd stopped restarting it.
- Service: [`football_monitor.service`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/football_monitor.service). Dependencies are pinned in [`uv.lock`](https://github.com/maorasis/Soccer-Monitor/blob/main/uv.lock).

📚 [Soccer README](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/README.md) · [Deployment guide](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/oracle_daemon_guide.md) · [🤖 Reem bot wiki](https://github.com/maorasis/Soccer-Monitor/blob/main/reem_copy_bot/Wiki.md)
