# Working preferences

- **One branch at a time.** Do all work on a single branch and push all changes together. Don't split work across parallel branches.
- **Clear commit messages.** Every commit has a short subject line and a description that covers each change briefly and clearly. There is no fixed line limit: a commit that changes the project end to end describes every substantial change.

# Project notes

- Four bots: `soccer_monitor/` (live Under alerts), `reem_trading/` (copy trading, its own `pyproject.toml` and `.venv`), `sma_bot/`, `Under_Bot_Trader/` (auto-trades the Under alerts, own `pyproject.toml` and `.venv`; tests: from `Under_Bot_Trader/` run `uv run python -m unittest discover -s tests`; docs: `Under_Bot_Trader/Wiki.md`).
- Tests: from `soccer_monitor/` run `uv run python -m unittest`; from `reem_trading/` run `uv run python -m unittest discover -s tests`. CI runs both.
- The wikis are the source of truth for docs: `soccer_monitor/wiki/Home.md` and `reem_trading/Wiki.md`. Update them together with the code.
- The Oracle server runs the live bots. Never change its checkout (`/home/ubuntu/soccer_monitor`) or restart services without being asked.

# Redeploy to Oracle (only when the user asks)

Cloud sessions can't SSH (port 22 is blocked), so deploys go through the **Deploy to Oracle** GitHub workflow (`.github/workflows/deploy-oracle.yml`). It runs `scripts/deploy_oracle.sh` on the server: preflight checks, tests on the new code, then pull, dependencies, and a restart of `soccer_monitor`. `sma_crossover_bot` is paused until the user says otherwise: every deploy stops and disables it (even when nothing else changed) and never starts or restarts it. `reem_trading` is restarted only if its own code changed, without a `/pause`: it gets SIGUSR1, exits keeping its open orders, and starts on the new code. `under_trader` (Under_Bot_Trader) is handled the same way only if its service is installed and running and its own code changed: its tests run on the new code, it is stopped (resting sell orders stay on Polymarket) and started on the new code; a stopped or not installed one is never started by a deploy.

1. Make sure the changes are merged into `main`.
2. Trigger it: `gh api -X POST repos/maorasis/Soccer-Monitor/actions/workflows/deploy-oracle.yml/dispatches -f ref=main`
3. Find the run: `gh api "repos/maorasis/Soccer-Monitor/actions/workflows/deploy-oracle.yml/runs?per_page=1" --jq '.workflow_runs[0] | {id, status, conclusion, html_url}'`
4. When it finishes, read the log: `gh api repos/maorasis/Soccer-Monitor/actions/runs/<id>/jobs --jq '.jobs[0].id'`, then `gh api repos/maorasis/Soccer-Monitor/actions/jobs/<job_id>/logs`. Report the result and the exit code. A successful deploy also posts `✅ Deployed …` to the soccer bot's Telegram chat; a bot that systemd stops restarting posts `🛑 … stopped`.
   - Exit codes: 0 deployed or up to date; 2 stopped before any change (edits to tracked files on the server, not a fast-forward, or Reem's code changed while an older Reem without the SIGUSR1 handler runs unpaused); 3 tests failed (nothing changed); 4 update failed; 5 a service did not start.
- Access: secrets `ORACLE_SSH_KEY` and `ORACLE_KNOWN_HOSTS`, set once by `scripts/setup_deploy_access.sh`. The key can run only the deploy command on the server.
- Reem's bot shares the checkout. No `/pause` is needed (`reem_trading/copy_bot.py` handles SIGUSR1). Only if the running Reem predates that handler: a paused Reem restarts still paused (remind the user to check `/status` and send `/resume confirm`); an unpaused one stops the deploy (exit 2) until the user sends `/pause` once. When Reem restarts, tell the user to expect its 🔄 Upgraded message.

# Read Oracle logs (read-only, when you need the bots' real logs or trades)

The **Read Oracle logs** workflow (`.github/workflows/read-oracle-logs.yml`) runs `scripts/read_oracle_logs.sh` on the server with its own key, which can run only that command. It prints the matching journal lines of the bot services and Reem's operations, fills and Telegram notices, and changes nothing. One-time setup by the owner: `scripts/setup_logs_access.sh` (secret `ORACLE_LOGS_SSH_KEY`; `ORACLE_KNOWN_HOSTS` is shared with the deploy).

1. Trigger: `gh api -X POST repos/maorasis/Soccer-Monitor/actions/workflows/read-oracle-logs.yml/dispatches -f ref=main -f 'inputs[term]=Monaco' -f 'inputs[hours]=48'` (the workflow must be on `main` first).
2. Find the run and read its log like the deploy steps above.
