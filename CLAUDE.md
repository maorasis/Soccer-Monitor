# Working preferences

- **One branch at a time.** Do all work on a single branch and push all changes together. Don't split work across parallel branches.
- **Clear commit messages.** Every commit has a short subject line and a description that covers each change briefly and clearly. There is no fixed line limit: a commit that changes the project end to end describes every substantial change.

# Project notes

- Four bots: `football_monitor/` (live Under alerts), `reem_copy_bot/` (copy trading, its own `pyproject.toml` and `.venv`), `sma_bot/`, `Automatic_Trader/` (auto-trades the Under alerts, own `pyproject.toml` and `.venv`; tests: from `Automatic_Trader/` run `uv run python -m unittest discover -s tests`; docs: `Automatic_Trader/Wiki.md`).
- Folder names (renamed from `soccer_monitor/`, `reem_trading/`, `Under_Bot_Trader/`): `football_monitor/`, `reem_copy_bot/`, `Automatic_Trader/`. The systemd services and their unit files were renamed the same way (`football_monitor`, `reem_copy_bot`, `automatic_trader`; were `soccer_monitor`, `reem_trading`, `under_trader`); the server checkout path `/home/ubuntu/soccer_monitor` and the deploy key name are unchanged. The first deploy after the rename moves the untracked files (`.env`, databases, `.venv`) from the old folders to the new ones and renames the installed systemd units (`migrate_renamed_folders` and `migrate_renamed_services` in `scripts/deploy_oracle.sh`).
- Tests: from `football_monitor/` run `uv run python -m unittest`; from `reem_copy_bot/` run `uv run python -m unittest discover -s tests`. CI runs both.
- The wikis are the source of truth for docs: `football_monitor/wiki/Home.md` and `reem_copy_bot/Wiki.md`. Update them together with the code.
- The Oracle server runs the live bots. Never change its checkout (`/home/ubuntu/soccer_monitor`) or restart services without being asked.

# Redeploy to Oracle (only when the user asks)

Cloud sessions can't SSH (port 22 is blocked), so deploys go through the **Deploy to Oracle** GitHub workflow (`.github/workflows/deploy-oracle.yml`). It runs `scripts/deploy_oracle.sh` on the server: preflight checks, tests on the new code, then pull, dependencies, and a restart of `football_monitor`. `sma_crossover_bot` is paused until the user says otherwise: every deploy stops and disables it (even when nothing else changed) and never starts or restarts it. `reem_copy_bot` is dormant while `reem_copy_bot/copy_bot.py` says `DORMANT = True` (the owner's switch): every deploy stops and disables it, and the first deploy of `DORMANT = False` enables and starts it. Do not wake it unless the user asks. When awake, it is restarted only if its own code changed, without a `/pause`: it gets SIGUSR1, exits keeping its open orders, and starts on the new code. `automatic_trader` (Automatic_Trader) is handled the same way only if its service is installed and running and its own code changed: its tests run on the new code, it is stopped (resting sell orders stay on Polymarket) and started on the new code; a stopped or not installed one is never started by a deploy.

1. Make sure the changes are merged into `main`.
2. Trigger it: `gh api -X POST repos/maorasis/Soccer-Monitor/actions/workflows/deploy-oracle.yml/dispatches -f ref=main`
3. Find the run: `gh api "repos/maorasis/Soccer-Monitor/actions/workflows/deploy-oracle.yml/runs?per_page=1" --jq '.workflow_runs[0] | {id, status, conclusion, html_url}'`
4. When it finishes, read the log: `gh api repos/maorasis/Soccer-Monitor/actions/runs/<id>/jobs --jq '.jobs[0].id'`, then `gh api repos/maorasis/Soccer-Monitor/actions/jobs/<job_id>/logs`. Report the result and the exit code. A successful deploy also posts `✅ Deployed …` to the soccer bot's Telegram chat; a bot that systemd stops restarting posts `🛑 … stopped`.
   - Exit codes: 0 deployed or up to date; 2 stopped before any change (edits to tracked files on the server, not a fast-forward, or Reem's code changed while an older Reem without the SIGUSR1 handler runs unpaused); 3 tests failed (nothing changed); 4 update failed; 5 a service did not start.
- Access: secrets `ORACLE_SSH_KEY` and `ORACLE_KNOWN_HOSTS`, set once by `scripts/setup_deploy_access.sh`. The key can run only the deploy command on the server.
- Reem's bot shares the checkout. No `/pause` is needed (`reem_copy_bot/copy_bot.py` handles SIGUSR1). Only if the running Reem predates that handler: a paused Reem restarts still paused (remind the user to check `/status` and send `/resume confirm`); an unpaused one stops the deploy (exit 2) until the user sends `/pause` once. When Reem restarts, tell the user to expect its 🔄 Upgraded message.
