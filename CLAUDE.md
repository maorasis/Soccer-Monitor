# Working preferences

- **One branch at a time.** Do all work on a single branch and push all changes together. Don't split work across parallel branches.
- **Clear commit messages.** Every commit has a short subject line and a description that covers each change briefly and clearly. There is no fixed line limit: a commit that changes the project end to end describes every substantial change.

# Project notes

- Three bots: `soccer_monitor/` (live Under alerts), `reem_trading/` (copy trading, its own `pyproject.toml` and `.venv`), `sma_bot/`.
- Tests: from `soccer_monitor/` run `uv run python -m unittest`; from `reem_trading/` run `uv run python -m unittest discover -s tests`. CI runs both.
- The wikis are the source of truth for docs: `soccer_monitor/wiki/Home.md` and `reem_trading/Wiki.md`. Update them together with the code.
- The Oracle server runs the live bots. Never change its checkout (`/home/ubuntu/soccer_monitor`) or restart services without being asked.

# Redeploy to Oracle (only when the user asks)

Cloud sessions can't SSH (port 22 is blocked), so deploys go through the **Deploy to Oracle** GitHub workflow (`.github/workflows/deploy-oracle.yml`). It runs `scripts/deploy_oracle.sh` on the server: preflight checks, tests on the new code, then pull, dependencies, and a restart of `soccer_monitor` and `sma_crossover_bot`. If `reem_trading` is running it must already be paused; it is then restarted with the new code, still paused.

1. Make sure the changes are merged into `main`.
2. Trigger it: `gh api -X POST repos/maorasis/Soccer-Monitor/actions/workflows/deploy-oracle.yml/dispatches -f ref=main`
3. Find the run: `gh api "repos/maorasis/Soccer-Monitor/actions/workflows/deploy-oracle.yml/runs?per_page=1" --jq '.workflow_runs[0] | {id, status, conclusion, html_url}'`
4. When it finishes, read the log: `gh api repos/maorasis/Soccer-Monitor/actions/runs/<id>/jobs --jq '.jobs[0].id'`, then `gh api repos/maorasis/Soccer-Monitor/actions/jobs/<job_id>/logs`. Report the result and the exit code.
   - Exit codes: 0 deployed or up to date; 2 stopped before any change (edits to tracked files on the server, not a fast-forward, or Reem running unpaused); 3 tests failed (nothing changed); 4 update failed; 5 a service did not start.
- Access: secrets `ORACLE_SSH_KEY` and `ORACLE_KNOWN_HOSTS`, set once by `scripts/setup_deploy_access.sh`. The key can run only the deploy command on the server.
- Reem's bot shares the checkout. Before deploying while it runs, the user sends `/pause` in Telegram; an unpaused Reem stops the deploy (exit 2). After a deploy, remind the user to check `/status` and send `/resume confirm`.
