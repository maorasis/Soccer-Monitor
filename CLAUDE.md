# Working preferences

- **One branch at a time.** Do all work on a single branch and push all changes together. Don't split work across parallel branches.
- **Clear commit messages.** Every commit has a short subject line and a description that covers each change briefly and clearly. There is no fixed line limit: a commit that changes the project end to end describes every substantial change.

# Project notes

- Three bots: `soccer_monitor/` (live Under alerts), `reem_trading/` (copy trading, its own `pyproject.toml` and `.venv`), `sma_bot/`.
- Tests: from `soccer_monitor/` run `uv run python -m unittest`; from `reem_trading/` run `uv run python -m unittest discover -s tests`. CI runs both.
- The wikis are the source of truth for docs: `soccer_monitor/wiki/Home.md` and `reem_trading/Wiki.md`. Update them together with the code.
- The Oracle server runs the live bots. Never change its checkout (`/home/ubuntu/soccer_monitor`) or restart services without being asked.
