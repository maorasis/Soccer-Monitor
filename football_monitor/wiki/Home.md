# ⚽ Football Under Monitor

Telegram bot that alerts when live soccer **Under** markets on Polymarket get cheap.

- 📣 Sends alerts. It places orders **only** through the optional [🛡️ Auto Stop Loss](#️-auto-stop-loss), which is off until you configure a selling wallet and switch it on.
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
| ⚙️ **Settings** | 📊 Status (leagues, schedule, API health) · 🕒 Monitoring Schedule · ❄️ Edit Cooldown · 🛡️ Auto Stop Loss · 📈 All-Time Statistics (win rate of all recorded alerts, overall, per Under line (🥇🥈🥉 for the three best win rates), per league (with its country flag, best first: ranked by win rate weighted by how many alerts it rests on, so 100% from 2 alerts sits below 80% from 50) per match minute of the alert (0–30', 31–60', 61–75', 76'+, with the average profit per share) and per alert price; results of finished matches are looked up when it opens) · 🔎 Report Missing Alert · 🔔 Send Test Notification |

## ⏸ Halftime 0-0 alerts

For each league you switch on in **Halftime 0-0 Alerts**, the bot sends one message when a live match is at the break with a 0-0 score: title, league, score and a Polymarket link. Polymarket marks the break with `period: "HT"` (its `elapsed` is empty then; the other periods are `1H`, `2H` and `VFT`), on the match's main event and on every sub-event, so the bot counts them as one match. Each match is announced once (kept in the `halftime_alerted` table). It uses the same polling and monitoring hours as the Under alerts, and needs no Under market. Before sending, the bot double-checks the totals ladder (Polymarket's score lags behind goals): if a collapsed Under line proves a goal, the alert waits and is judged again on the next poll. A match whose score field is empty is not announced, nor one that kicked off over 90 minutes ago (an extra-time break is not a halftime).

**Logged and reported.** Each announced match is also logged (`halftime_log`) with the match name, league, time and the **Over 0.5** ask and bid at that moment (read from the match's whole-game O/U 0.5 market; the alert shows them too). A match with no readable book is logged without a price (`n/a`). Its result comes from Polymarket like the Under results (checked hourly and before the daily report): ✅ if a goal came after the break (Over 0.5 paid 100¢), ❌ if it stayed 0-0, ⏳ until the match is settled. Profit per share is `100¢ − ask` on a ✅ and `−ask` on a ❌.

- **Daily report:** its own block, apart from the Under alerts and just above the 7-day summary, grouped by league then match: `19:00 · Over 0.5 @ 62¢ → ✅ +38¢`, with the day's hit rate and average profit. A day with only 0-0 halftimes (no Under alerts) still gets a report.
- **7-day review (bottom of the daily report):** below the Under win rates, the Over 0.5 hit rate of the last 7 days' 0-0 halftimes: overall with the average profit, by league (best first) and by Over 0.5 price (`<55¢`, `55–65¢`, `65¢+`). Pending matches are left out and only counted; earlier days still unresolved are looked up before sending. Shown once at least one halftime in the week is decided.
- **All-Time Statistics:** a closing section with the Over 0.5 hit rate and average profit, the same by league (ranked like the Under leagues, by hit rate weighted by sample size) and by Over 0.5 price (<55¢, 55–65¢, 65¢+); pending matches are counted apart.

## 🛡️ Auto Stop Loss

Sells **real shares** by itself when a position you hold falls too far. It exists to take the hoping out of a bet that is going wrong.

- 🔐 **Setup (once):** put `SOCCER_SELL_PRIVATE_KEY` and `SOCCER_SELL_WALLET_ADDRESS` in `football_monitor/.env` and restart the bot. Use a wallet **separate from the Under trader's**, the one you buy from by hand. Without both, the menu says it is not available and nothing can be sold. The key stays on the server; the bot never prints or sends it.
- ▶️ **Off by default.** Settings → **Auto Stop Loss** → **Turn on** asks for a second tap to confirm (a position already down that far is sold right away). **Turn off** is one tap.
- 📉 **The rule:** a position is sold when its **best bid is at or below the entry price minus the stop percent**. Entry 85¢ at 33% → sells when the bid reaches 57¢ or lower. The entry price is the wallet's **average buy price** for that token.
- ✏️ **Percent:** Settings → Auto Stop Loss → **Percent**. A number from **20 to 60**, at most one decimal (`33`, `33%`, `27.5`). **Default 33** (about a third). It applies to positions that are already open.
- ⚽ **Only soccer Under markets.** Of the wallet's positions, only tokens this bot alerted on in the last 48 hours, or that are among the live Under markets it is polling, are ever touched. Everything else in the wallet is left alone.
- 🧊 **No price floor:** a bid that has collapsed after a goal is sold like any other.
- 🛟 **Guards, so a bad book cannot fire a sale:** the book needs a bid **and** an ask, a spread of at most 5¢, a best bid of at least 20 shares (or the whole position if smaller), and the trigger must hold **without a break for 10 seconds**. One check outside the range (or a book that is not a market) restarts the 10 seconds, so a momentary touch never sells. Books are read every 3 s, **every second while a stop is counting down**; the wallet is re-read every 20 s. Right before the sale a **fresh book is read once more**: if the price has come back, nothing is cancelled and nothing is sold. While a book is suspended after a goal, the stop waits for it to settle.
- 🧾 **How it sells:** cancels the wallet's resting orders on that token (a resting sell would lock the shares; a resting buy would add to a position being cut), then one fill-or-kill market sell no lower than the best bid minus 5¢. A partial fill is finished on the next attempt (at most one attempt per token every 30 s). A position under **5 shares** cannot be sold (Polymarket's minimum order) and is only reported.
- 📩 **Telegram messages:** 🛡️ *Auto stop loss is on* (when it goes on duty: after switching on or a restart, with how many positions it watches) · 🚪 **Early sale** (the bid and trigger, entry → sold price, shares, result before fees) · 🛑 could not sell (the reason, repeated at most every 10 min) · ⚠️ no fill seen · 🧩 position too small · 🛑 **NOT protecting you** (the checks stopped for 60 s, or the wallet could not be read for 2 min; repeated every 30 min) and ✅ when it is checking again. Three warnings for a stop that looks on but is not protecting: ⚠️ **may be watching the wrong wallet** (the wallet has never held a position, open or closed; repeated every 6 h) · ⚠️ **does NOT cover** a soccer total in the wallet that never alerted and is not live (once per position every 6 h) · 🚨 **problem in the stop logic** (an independent check over every open Under in the wallet, watched or not: if its best bid sits at or under its stop for 90 s and it is still held, whatever the reason: a guard on the book, a sale that keeps failing, or a market the stop does not cover; it says which one and repeats every 10 min).
- 🔎 **A sale with no reply is checked against the wallet.** If a sell reports no fill, or gets no answer within 25 s, the bot reads the wallet three times, 3 s apart. Shares gone means it **was** sold: reported as an early sale with the price marked estimated (the bid). Shares still there means it tries again after 30 s. A second sale is never sent while the first is unsettled.
- 🧪 **Simulation** (Settings → Auto Stop Loss): replays the recorded alerts at 20–60% (every 5, plus the current one) and shows, for each percent, how many stops it would have fired, the average profit per share and the difference from holding to the end. It uses each alert's lowest bid, assumes a stop sells at its trigger price (a little generous: the real sale is at the bid, after the dwell) and only counts finished alerts that have a lowest bid. Only the highest and lowest bid are stored, not which came first, so an alert that dipped to the trigger and also reached the 92–95¢ window is shown as a range (cautious … generous, marked `+n?`). Fewer than 30 alerts get a warning.
- 📊 **Stop History** (Settings → Auto Stop Loss): every stop sale is stored. The screen lists the latest and, for markets with a final result, compares each with **holding to the end**: how much the stop saved on bets that lost, what it cost on bets that went on to win, and the net. A **📅 Last 7 days** line sums up the latest week on its own.
- 🛑 **Limits:** it protects against a falling bid, not against the bot or Polymarket being down. If the bot is stopped or cannot read the wallet, no stop runs. It does not place buys and does not redeem winnings.
- 🪵 **Log:** `journalctl -u football_monitor | grep AutoSell`. It records only what explains an outcome, and nothing while all is quiet: going on or off duty; the positions it watches and the wallet positions it ignores (when that changes); a stop arming and the reason it disarmed (spread, thin bid, price back); the last look; each sell sent and what came back (shares, money, order id); what the wallet showed after an unfilled sell; every failure as `Type: message at file.py:line` (key-like text hidden, no traceback); a repeating failure once, then every 5 minutes, then when it recovers.
- 🔁 **Same wallet as the Under trader?** Don't. Both would act on the same shares.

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

At **09:00**, a summary of yesterday's alerts. No alerts, no report.

**📋 Layout:** alerts grouped by league → match. **One line per market**: time, line, ask, result.

- 🔁 **Rearmed market:** still one line, with the first alert's time and ask, and no mark. Counts once in the stats.

**🏁 Results:**

| Mark | Meaning |
| --- | --- |
| ✅ | Win: the Under won, **or** the bid reached the 92–95¢ sell window |
| ❌ | Loss: the Under lost and never reached 92¢ |
| ⏳ | Pending: no result yet |
| 🎯 N¢ (+M min) | Best possible sell price in the 92–95¢ window, and minutes from the alert until the bid reached it |
| ✗ | A pending alert that hasn't reached 92¢ yet |
| ⏱67' | The match minute when the alert was sent (left out when Polymarket showed none) |

*Examples:*

```text
18:42 ⏱67' U5.5 @ 81¢ → ✅ +13¢ · 🎯 94¢ (+18 min)   went Over, but could sell at 94¢ → win
20:05 U6.5 @ 85¢ → ✅ +15¢                      Under won
21:10 U5.5 @ 80¢ → ❌ -80¢                      went Over, never reached 92¢
22:30 U7.5 @ 84¢ → ⏳ · ✗                       still pending
19:05 U6.5 @ 85¢ → ✅ +8¢ · 🎯 93¢ (+35 min)   rearmed, alerted twice → still one line
```

- 💰 **The ¢ after the result:** Under won = 100¢ − ask, sale at 🎯 = 🎯 − ask, loss = −ask. There's no daily P&L total.
- 📊 **Bottom of the report:** 7-day win rate overall, then each Under line (🥇🥈🥉 on the three best win rates, same ties and rules as All-Time Statistics) and each alerted price range (<84¢ / 84–87¢ / 88¢+) on its own row.
- ⚠️ Bids are checked every 10 s, so a very short spike can be missed.
- 🔄 Results (WON / LOST) are looked up **every hour** for alerts of the last 30 days that have none yet, and again when **All-Time Statistics** is opened, so a finished match is not "pending" until the next report. The daily report still tries too.

## 📐 Under probability model (shadow mode)

A statistical engine that says whether an alert is a real edge. **It only logs: nothing is sent and no order is placed.**

- **Model** (`goals_model.py`): the pre-game expected total is a Gamma prior on the scoring rate (strength `a`); goals seen so far update it (posterior rate `(a+G)/(b+t)`); the remaining goals are negative binomial (dispersion `r`), with Poisson computed as a benchmark.
- **Engine** (`under_engine.py`): `evaluate(...)` returns ENTER (edge at least 5 points), WATCH (positive edge below it) or SKIP, with a quarter-Kelly size capped at 5% of the bankroll. It never raises. `format_message` builds the Telegram text (marked `UNPROVEN SEGMENT` until a segment is proven).
- **Config**: every number is in `under_model.json` (a, r, 93 minutes, threshold, Kelly fraction, cap, fee, spread, `shadow_mode`). A missing or broken file gives the defaults.
- **Shadow log** (`under_shadow.py`): after each alert a background task reads the pre-game total from the ladder's kickoff prices, evaluates, and writes one row to `shadow_evaluations` (inputs, fair values, edge, decision, the message that would have been sent). Join it to `alert_log` on `token_id` and `alert_sent_at = sent_at` for the outcome. A failure is only logged.
- **Fit** (offline): `scripts/build_match_dataset.py` builds the per-match table (pre-game total, dated goals, final total) and `scripts/fit_goals_model.py` fits `r` by maximum likelihood and `a` by replay log loss, with a time-based train/test split. First fit on 347 tracked-league matches (23.11 to 17.12.2026): the log loss kept falling as `a` grew (flat from about 128), so the data prefer the pre-game total over in-game updating, and `r` came out near 40, close to Poisson. The defaults of the build prompt (`a=8`, `r=6`) scored worse on the newer matches (0.3474 against 0.3412). Goal times are dated by the latest minute they can have happened (5-minute resolution in most matches). No league has 300 matches, so the model is pooled.
- **Not proven yet**: the edge itself. It needs the alerts logged from now on, tested out of sample.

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
| [`common.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/football_monitor/common.py) | Telegram sending, API health, error alerts |

**💾 State**

- `config_state.json`: leagues, halftime-alert leagues, limits, cooldown, schedule, auto-sell switch and stop percent. Saved atomically. Not reloaded if edited by hand.
- `live_under_alerts.sqlite3`: claimed alerts, rearms, `halftime_alerted` (matches already announced), `halftime_log` (their Over 0.5 price and result), `alert_log` (each alert's line, ask, the match time Polymarket showed when it was sent, the peak bid and **low bid** after it, and the goals so far: see below), `stop_sales` (every Auto Stop Loss sale), sent reports, league tags (`league_tags`, including ones added with **Add tag**). **Keep it when moving servers.**

**Goals so far in each alert.** Polymarket's score field updates too slowly to be trusted, so `alert_log` keeps it only as received (`score`) and takes the real count from the market: Under (n − 0.5) pays 0 from the n-th goal, so its price collapses to about zero (0.05¢; the bot treats 0.2¢ or less as lost, since a live line in a lopsided game can trade as low as 0.4¢). When an alert is sent the bot reads the order books of the match's whole-game totals ladder (one extra request, only at an alert) and stores `goals_low` (goals proven by collapsed lines), `goals_high` (the most the live lines allow; equal to `goals_low` when exact) and `ladder` (the JSON `{line: Under price}` it used, so the inference can be redone). A failed read leaves them empty and never blocks the alert. The logic is `goal_inference.py`; `scripts/reconstruct_goals.py` runs the same function on Polymarket's price history to rebuild the goals of older alerts (alerts before this column existed have none) and check them against the settled scores. Caveat: a cup tie's final score in Polymarket can include a penalty shootout, which the totals ignore.

**Match minute.** `alert_log.match_minute` is the minute of the match when the alert was sent: Polymarket's clock (`elapsed`) when it showed one, else the time since kickoff. `elapsed` itself is empty for about a third of alerts; `match_minute` is only empty when neither is known. The Automatic Trader's U5.5 wait and later research use it.

**Research columns in `alert_log`** (all empty for alerts sent before they existed): `kickoff` (Polymarket's kickoff time, unix seconds); `bid`, `bid_size`, `ask_size` (the order book top when the alert was sent: best bid and the shares at the best bid and the best ask, so the spread is `ask − bid`); `final_score` and `final_goals` (the final score, e.g. `2-1`, and its goal total, filled in with the outcome by the daily refresh; empty when Polymarket shows no final score for the match).
- `.env`: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and for the Auto Stop Loss `SOCCER_SELL_PRIVATE_KEY`, `SOCCER_SELL_WALLET_ADDRESS` (the key can sell everything in that wallet). 🔐 Never commit it.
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
