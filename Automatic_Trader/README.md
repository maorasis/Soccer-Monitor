# Automatic_Trader

Automatic trading bot for live soccer **Under** markets on Polymarket. It trades the alerts that
`football_monitor` already produces: it reads that bot's alert database (read only), so no Telegram parsing and no
market lookup are needed (the alert row already holds the Under `token_id`, `condition_id`, line and ask).

Full rules, files and operations: [Wiki.md](Wiki.md).

| Part | Status |
| --- | --- |
| 1. Decision engine, order lifecycle, state, daily report, `/menu` control panel | Built and unit-tested (no live order has been sent) |
| 2. Polymarket wallet connection | Not built yet |

```powershell
uv sync
uv run python -m unittest discover -s tests
uv run python trader.py --check   # read-only: wallet balance and alert database
uv run python trader.py           # LIVE: places real orders
```

Copy `.env.example` to `.env` first. The bot has no dry-run mode: once credentials are present it trades.
