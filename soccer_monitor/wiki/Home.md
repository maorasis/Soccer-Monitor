# ⚽ Football Under Monitor

Telegram bot that alerts when live soccer **Under** markets on Polymarket get cheap.

- 📣 Sends alerts only. **Never places orders.**
- 🖥️ The host must install it and configure your chat first: [Oracle deployment guide](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/oracle_daemon_guide.md).

## 👀 How it works

Every **10 seconds** during monitoring hours, the bot checks the **lowest ask** of live full-game Under markets in enabled leagues.

- 🐢 If Polymarket answers **HTTP 429** (too many requests), the wait between polls doubles each time (20 s, 40 s, at most 60 s) and returns to 10 s after one poll works.
- 🐕 **Watchdog:** if no poll has finished for **5 minutes** inside the monitoring hours, the bot sends `⚠️ Polling stopped` (once), and `✅ Polling is back` when it recovers. Nothing is sent outside the hours. This is separate from the 30-minute API outage alert.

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
| 📋 **View Thresholds** | All limits (✏️ = custom) |
| ⚽ **Live Markets** | Live markets that are **≤ limit** right now. Never sends alerts. |
| ⚙️ **Settings** | 📊 Status (leagues, schedule, limits, report on/off, API health) · 🕒 Monitoring Schedule · ❄️ Edit Cooldown · 🗓 Daily Report · 📈 All-Time Statistics (win rate of all recorded alerts, overall, per Under line, per league and per alert price; results of finished matches are looked up when it opens) · 🔎 Report Missing Alert · 🔔 Send Test Notification |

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
- Changing the delay (Settings → **Edit Cooldown**, 2–1,440 min) affects future alerts only.

## 🕒 Monitoring hours

- Default: **14:00–23:00 Asia/Jerusalem**.
- To change: Settings → Monitoring Schedule → **Change schedule** → send `start-end`.
  - *`13:00-23:30`*
  - *`22:00-02:00` (overnight works) 🌙*
- 24-hour times (`9:00` works as `09:00`), start ≠ end. Always **Asia/Jerusalem** time; there is no timezone to enter. Applies from the next poll.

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

*Examples:*

```text
18:42 U5.5 @ 81¢ → ✅ +13¢ · 🎯 94¢ (+18 min)   went Over, but could sell at 94¢ → win
20:05 U6.5 @ 85¢ → ✅ +15¢                      Under won
21:10 U5.5 @ 80¢ → ❌ -80¢                      went Over, never reached 92¢
22:30 U7.5 @ 84¢ → ⏳ · ✗                       still pending
19:05 U6.5 @ 85¢ → ✅ +8¢ · 🎯 93¢ (+35 min)   rearmed, alerted twice → still one line
```

- 💰 **The ¢ after the result:** Under won = 100¢ − ask, sale at 🎯 = 🎯 − ask, loss = −ask. There's no daily P&L total.
- 📊 **Bottom of the report:** 7-day win rate overall, then each line and each alerted price range (<84¢ / 84–87¢ / 88¢+) on its own row.
- ⚠️ Bids are checked every 10 s, so a very short spike can be missed.
- 🔄 Results (WON / LOST) are looked up **every hour** for alerts of the last 30 days that have none yet, and again when **All-Time Statistics** is opened, so a finished match is not "pending" until the next report. The daily report still tries too.
- 📴 Toggle it in Settings. While the report is off, alerts are still logged, but reports aren't sent later.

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
| [`live_under_monitor.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/live_under_monitor.py) | Polling, alerts, rearms, `main` (fair value is commented out) |
| [`market_discovery.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/market_discovery.py) | Gamma events, league mapping, order books |
| [`market_diagnostics.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/market_diagnostics.py) | "Report Missing Alert" checks |
| [`daily_report.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/daily_report.py) | Alert log, results, peak bids, the report |
| [`bot_ui.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/bot_ui.py) | Telegram control panel (aiogram) |
| [`config_manager.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/config_manager.py) | Leagues and saved settings |
| [`common.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/common.py) | Telegram sending, API health, error alerts |

**💾 State**

- `config_state.json`: leagues, limits, cooldown, schedule, report switch. Saved atomically. Not reloaded if edited by hand.
- `live_under_alerts.sqlite3`: claimed alerts, rearms, `alert_log` (each alert's line, ask, the match time Polymarket showed when it was sent, and the peak bid after it), sent reports, league tags (`league_tags`, including ones added with **Add tag**). **Keep it when moving servers.** The score is deliberately not stored: Polymarket updates it too slowly to be trusted.
- `.env`: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`. 🔐 Never commit it.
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

- [`fetch_and_plot_trades.py`](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/scripts/fetch_and_plot_trades.py): fetches a market's price history and writes a CSV and a plot to the working directory. ⚠️ It calls external services and writes files, so check its constants first. The `1 - price` series is calculated, not fetched.

**🧪 Tests and deployment**

- From `soccer_monitor/`, run `uv run python -m unittest`. Tests run offline. CI runs them on every push and PR.
- 🚀 Deploy: **Actions → Deploy to Oracle** tests the new code, then pulls and restarts on the server ([how it works](https://github.com/maorasis/Soccer-Monitor/blob/main/ORACLE_RELOAD.md#-automatic-deploy-soccer--sma--reem)).
- 📣 Host notices from this bot: `✅ Deployed …` after a successful deploy, and `🛑 <bot> stopped …` when a bot (soccer, SMA or Reem) crashed 5 times in 15 min and systemd stopped restarting it.
- Service: [`soccer_monitor.service`](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/soccer_monitor.service). Dependencies are pinned in [`uv.lock`](https://github.com/maorasis/Soccer-Monitor/blob/main/uv.lock).

📚 [Soccer README](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/README.md) · [Deployment guide](https://github.com/maorasis/Soccer-Monitor/blob/main/soccer_monitor/oracle_daemon_guide.md) · [🤖 Reem bot wiki](https://github.com/maorasis/Soccer-Monitor/blob/main/reem_trading/Wiki.md)
