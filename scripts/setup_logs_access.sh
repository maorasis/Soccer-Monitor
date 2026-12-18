#!/usr/bin/env bash
# One-time setup for the read-only "Read Oracle logs" GitHub workflow.
#
# Run on the owner's computer (where the Oracle SSH access works), from a checkout of this repo,
# the same way as scripts/setup_deploy_access.sh:
#     scripts/setup_logs_access.sh
#     scripts/setup_logs_access.sh -i ~/.ssh/oracle_polymarket_new ubuntu@151.145.94.231
#
# It: creates a separate key (~/.ssh/soccer_monitor_logs); installs scripts/read_oracle_logs.sh on
# the server as ~/bin/soccer-logs; authorizes the key for that one command only
# ("restrict,command=..."); saves the key as the GitHub secret ORACLE_LOGS_SSH_KEY with `gh`, or
# prints how. ORACLE_KNOWN_HOSTS already exists from the deploy setup. It restarts nothing.
set -euo pipefail

REPO_SLUG=maorasis/Soccer-Monitor
KEY="$HOME/.ssh/soccer_monitor_logs"
COMMAND=/home/ubuntu/bin/soccer-logs
if [ $# -gt 0 ]; then SSH=(ssh "$@"); else SSH=(ssh polymarket-new); fi

cd "$(dirname "$0")/.."
[ -f scripts/read_oracle_logs.sh ] || { echo "Run from a checkout of $REPO_SLUG."; exit 1; }

echo "==> 1. Logs key"
if [ -f "$KEY" ]; then echo "Exists: $KEY"
else ssh-keygen -q -t ed25519 -N "" -C "soccer-monitor logs (GitHub Actions, read-only)" -f "$KEY"; echo "Created: $KEY"; fi

echo "==> 2. Install the read command on the server"
tr -d '\r' < scripts/read_oracle_logs.sh | "${SSH[@]}" \
    "mkdir -p ~/bin && cat > $COMMAND.new && chmod 755 $COMMAND.new && mv $COMMAND.new $COMMAND"
echo "Installed: $COMMAND"

echo "==> 3. Authorize the key for that command only"
printf 'restrict,command="%s" %s\n' "$COMMAND" "$(cat "$KEY.pub")" | "${SSH[@]}" \
    'entry=$(cat); mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys
     if grep -qxF "$entry" ~/.ssh/authorized_keys; then echo "Already authorized."
     else printf "%s\n" "$entry" >> ~/.ssh/authorized_keys && echo "Authorized."; fi'

echo "==> 4. GitHub secret"
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
    gh secret set ORACLE_LOGS_SSH_KEY -R "$REPO_SLUG" < "$KEY"
    echo "Saved ORACLE_LOGS_SSH_KEY in $REPO_SLUG."
else
    echo "Add the secret ORACLE_LOGS_SSH_KEY = the whole content of $KEY at https://github.com/$REPO_SLUG/settings/secrets/actions"
fi
echo "Done. Nothing was restarted or changed."
