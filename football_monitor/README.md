# Football_Under_Monitor

The [wiki](wiki/Home.md) is the source of truth for the user guide and, at its end, the
internals for maintainers.

`live_under_monitor.py` polls Polymarket every 10 seconds during its configured daily window, which defaults to 14:00 up to 23:00 Israel local time. It looks for the lowest ask, the cheapest offer to sell, on these full-game Under markets in live matches from the enabled leagues.

| Full-game total | Default alert limit |
| --- | ---: |
| Under 5.5 goals | 80¢ |
| Under 6.5 goals | 85¢ |
| Under 7.5 goals | 85¢ |
| Under 8.5 goals | 92¢ |

The first poll at or below the limit triggers a Telegram alert. Tap **🔁 Rearm in 15 min** to allow one follow-up for that exact line; the button turns green and shows when the line can alert again. After the delay, the first scheduled poll that finds the market still live and at or below your current limit sends the follow-up. Use **Edit Cooldown** in Settings to change the delay shown on future alerts. The daily report lists a rearmed market once, with no mark.

**Live Markets** fetches markets and asks when you open the view or change pages. Keep the SQLite alert history file when moving the service to a new host so scheduled rearms survive the move.

## Daily report

On days when at least one alert was sent, the bot sends a summary the next morning at 09:00 in the monitoring timezone. It opens with the day's totals, then lists the alerts grouped by league and, inside each league, by match: one heading per match, and a short line per alert with its time, line (U5.5), ask and whether the Under won, lost or is still pending. Results count one share bought at each alerted ask. Polymarket's " - More Markets" suffix is dropped from match names. No report is sent for a day without alerts.

Each alert also shows the highest bid seen after it while the match was live. If that bid reached the 92–95¢ sell window, it is shown as **🎯 N¢**, the best price inside that window you could have sold at (a bid above 95¢ counts as 95¢). Otherwise it is marked **✗**. The summary counts how many alerts reached the window. An alert is a win (✅) when its Under won **or** its bid reached the 92–95¢ window: a match that went Over after reaching 🎯 shows ✅ with the profit of selling at that price. A won Under never shows ✗, since its price must have passed the window on the way to 100¢. Only a lost Under that never reached the window counts as ❌, shown without ✗ (❌ already says it). So ✗ appears only on pending alerts. The report has no P&L line.

Next to 🎯 the report shows how long after the alert the bid first reached the window, for example **🎯 94¢ (+18 min)**. At the bottom, **📊 Last 7 days** gives the win rate of the last 7 days overall and then one row per line, and **💲 Wins by alert price** gives one row per alerted ask range (<84¢, 84–87¢, 88¢+). Pending alerts are left out of these rates.

Use **Daily Report** in the bot menu to switch the report off or back on. Alerts are still recorded while it is off. A report missed while it was off is not sent later, except that switching it back on the same day still sends the previous day's report.

## Setup & Configuration

Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in the soccer monitor’s `football_monitor/.env` file. Market prices and match status come from Polymarket’s public APIs.

## Changing a threshold in Telegram

1. Send `/menu` to your bot.
2. Tap **Edit Thresholds**.
3. Choose a league.
4. Choose an Under line.
5. Enter the limit in cents, for example `80`.

**Manage Leagues** controls which leagues the monitor checks, including Portugal's Primeira Liga, the Dutch Eredivisie, the Israeli Premier League, the Belgian Pro League and the Swiss Super League. A new installation enables them by default; an existing `config_state.json` keeps its saved league list, so enable them in **Manage Leagues**. League selections and limits are saved in `config_state.json` and apply without a restart.

The main menu also offers **View Thresholds**, including defaults and custom values, and **Live Markets**, showing only active games in enabled leagues whose freshly fetched asks are at or below their current limits. Markets above the limit or without an ask are hidden. The timestamp indicates when prices were fetched; opening the view does not send market alerts. **Send Test Notification** checks the configured alert delivery channel without creating a market alert.

Use **Monitoring Schedule** to set the daily start and end times as `HH:MM-HH:MM` (for example `13:00-23:30`), always in Asia/Jerusalem time. Overnight schedules are supported. Changes are saved and take effect on the next poll; the schedule screen shows the next start when monitoring is inactive.

To set one Under line for every supported league at once, choose **All leagues** in the threshold menu, select the line, and enter the limit in cents. This replaces existing limits for that line, including in disabled leagues; other lines are unchanged.

## Reporting a missing alert

In **Manage Leagues**, tap **Report Missing Alert**, choose the competition, paste a
Polymarket game or market link, and confirm the match. A game link checks its supported
full-game Under lines, including those under More Markets. The report shows current
league matching, market eligibility, price, and any local alert history.

If the bot can tie an unrecognized event tag to the competition, it offers **Add tag**
for your approval. The next scheduled scan reads the approved alias from the
`league_tags` table in `live_under_alerts.sqlite3`. On first startup, the monitor seeds
the table with its built-in aliases. Keep this SQLite file when moving the service to
preserve approved tags as well as alert history and rearms.

## Running the Daemon

Dependencies are declared in the repository root’s `pyproject.toml` and pinned in `uv.lock`. Run these commands from the repository root:

```bash
uv sync
cd football_monitor
uv run python live_under_monitor.py
```

## Deployment

For `systemd` deployment on an Oracle Cloud VM, see
[`oracle_daemon_guide.md`](oracle_daemon_guide.md) for provisioning, service installation, log
access, and day-to-day operations.

## Wiki

[`wiki/Home.md`](wiki/Home.md) is the source of truth: update it together with the code. The GitHub wiki is a published copy of it, in two pages: everything above **Internals** goes to the wiki's **Home** page, and the **Internals** section goes to its **Soccer-Monitors** page. Paste them in the wiki's editor, or commit them to a checkout of `https://github.com/maorasis/Soccer-Monitor.wiki.git`.

## Tests and helper scripts

Run all tests from this folder:

```bash
uv run python -m unittest
```

They run offline and send no messages. GitHub Actions runs them on every push and pull request.

The helper script in [`scripts/`](scripts/) is described in the wiki's Internals section.
