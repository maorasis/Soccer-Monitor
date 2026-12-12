#!/usr/bin/env bash
# One-time setup for the "Reem DB query" GitHub workflow. Same idea as setup_deploy_access.sh.
#
# Run on the owner's computer (where the Oracle SSH access works), from a checkout of this repo:
#     scripts/setup_db_query_access.sh                       # uses the `polymarket-new` SSH shortcut
#     scripts/setup_db_query_access.sh -i ~/.ssh/oracle_polymarket_new ubuntu@151.145.94.231
#
# It: creates a dedicated key (~/.ssh/soccer_monitor_dbquery), installs scripts/reem_db_query.sh on the
# server as ~/bin/reem-db-query, authorizes the key for that one read-only command ("restrict,command=..."),
# and saves the key as the GitHub secret ORACLE_DB_SSH_KEY. ORACLE_KNOWN_HOSTS (already set by
# setup_deploy_access.sh) is reused. Changes no bot and restarts nothing. Safe to run again.
set -euo pipefail

HOST=151.145.94.231
REPO_SLUG=maorasis/Soccer-Monitor
KEY="$HOME/.ssh/soccer_monitor_dbquery"
COMMAND=/home/ubuntu/bin/reem-db-query
if [ $# -gt 0 ]; then SSH=(ssh "$@"); else SSH=(ssh polymarket-new); fi

cd "$(dirname "$0")/.."
[ -f scripts/reem_db_query.sh ] || { echo "Run from a checkout of $REPO_SLUG."; exit 1; }

echo "==> 1. Key"
if [ -f "$KEY" ]; then echo "Exists: $KEY"
else ssh-keygen -q -t ed25519 -N "" -C "soccer-monitor reem db query (GitHub Actions)" -f "$KEY"; echo "Created: $KEY"; fi

echo "==> 2. Install the command on the server"
tr -d '\r' < scripts/reem_db_query.sh | "${SSH[@]}" \
    "mkdir -p ~/bin && cat > $COMMAND.new && chmod 755 $COMMAND.new && mv $COMMAND.new $COMMAND"

echo "==> 3. Authorize the key for that command only"
printf 'restrict,command="%s" %s\n' "$COMMAND" "$(cat "$KEY.pub")" | "${SSH[@]}" \
    'entry=$(cat); mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys
     if grep -qxF "$entry" ~/.ssh/authorized_keys; then echo "Already authorized."
     else printf "%s\n" "$entry" >> ~/.ssh/authorized_keys && echo "Authorized."; fi'

echo "==> 4. GitHub secret"
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
    gh secret set ORACLE_DB_SSH_KEY -R "$REPO_SLUG" < "$KEY"
    echo "Saved ORACLE_DB_SSH_KEY in $REPO_SLUG."
else
    echo "Add the secret ORACLE_DB_SSH_KEY (whole content of $KEY) at https://github.com/$REPO_SLUG/settings/secrets/actions"
fi
echo "Done. Nothing was deployed or restarted."
