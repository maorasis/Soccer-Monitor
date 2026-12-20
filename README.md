# Trading and market alert bots

Each bot keeps its source, service configuration, examples, and documentation in its own folder.

| Folder | Purpose | Start from the repository root |
| --- | --- | --- |
| [`football_monitor/`](football_monitor/README.md) | Live Polymarket soccer Under alerts and a daily alert report | `cd football_monitor && uv run python live_under_monitor.py` |
| [`sma_bot/`](sma_bot/README.md) | S&P 500 150-day simple moving average crossover alerts | `cd sma_bot && uv run python sma_crossover_bot.py` |
| [`reem_copy_bot/`](reem_copy_bot/README.md) | Polymarket copy trading, including resting sell orders | `cd reem_copy_bot && uv run --frozen python copy_bot.py` (read-only check) |

Soccer and SMA dependencies remain shared: `pyproject.toml`, `uv.lock`, and the exported `requirements.txt` live at the root. Run `uv sync` here once; `uv run` inside either bot folder finds this project automatically. Reem has its own `pyproject.toml` and `uv.lock`; run `uv sync --frozen` inside `reem_copy_bot/` for its separate environment.

Put each bot's `.env` and runtime state in its own folder. See the [soccer deployment guide](football_monitor/oracle_daemon_guide.md) before updating an existing server: its working directories and local-state locations have changed.

For updates after a GitHub push, follow the [Oracle Cloud reload guide](ORACLE_RELOAD.md). It covers the initial manually copied deployment, routine soccer/SMA updates, and Reem updates (the automatic deploy restarts Reem without a pause).
