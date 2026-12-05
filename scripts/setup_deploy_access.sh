#!/usr/bin/env bash
# One-time setup for the "Deploy to Oracle" GitHub workflow.
#
# Run on the owner's computer (where the Oracle SSH access works), from a checkout of this repo.
# On Windows, run it with Git Bash: "C:\Program Files\Git\bin\bash.exe" scripts/setup_deploy_access.sh
#     scripts/setup_deploy_access.sh                       # uses the `polymarket-new` SSH shortcut
#     scripts/setup_deploy_access.sh -i ~/.ssh/oracle_polymarket_new ubuntu@151.145.94.231
#
# It:
#   1. creates a dedicated deploy key, ~/.ssh/soccer_monitor_deploy (your own key is never copied);
#   2. installs scripts/deploy_oracle.sh on the server as ~/bin/soccer-deploy;
#   3. authorizes the deploy key for that one command only ("restrict,command=..."): it cannot
#      open a shell, forward ports or run anything else;
#   4. saves the key and the server's host key as GitHub secrets (with `gh`), or prints how to.
# It deploys nothing and restarts nothing. Safe to run again.
set -euo pipefail

HOST=151.145.94.231
REPO_SLUG=maorasis/Soccer-Monitor
KEY="$HOME/.ssh/soccer_monitor_deploy"
COMMAND=/home/ubuntu/bin/soccer-deploy
if [ $# -gt 0 ]; then SSH=(ssh "$@"); else SSH=(ssh polymarket-new); fi

cd "$(dirname "$0")/.."
[ -f scripts/deploy_oracle.sh ] || { echo "Run from a checkout of $REPO_SLUG."; exit 1; }

echo "==> 1. Deploy key"
if [ -f "$KEY" ]; then
    echo "Exists: $KEY"
else
    ssh-keygen -q -t ed25519 -N "" -C "soccer-monitor deploy (GitHub Actions)" -f "$KEY"
    echo "Created: $KEY"
fi

echo "==> 2. Install the deploy command on the server"
# tr: a Windows checkout may have CRLF line endings, which bash on the server can't run.
tr -d '\r' < scripts/deploy_oracle.sh | "${SSH[@]}" \
    "mkdir -p ~/bin && cat > $COMMAND.new && chmod 755 $COMMAND.new && mv $COMMAND.new $COMMAND"
echo "Installed: $COMMAND"

echo "==> 3. Authorize the deploy key for that command only"
printf 'restrict,command="%s" %s\n' "$COMMAND" "$(cat "$KEY.pub")" | "${SSH[@]}" \
    'entry=$(cat); mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys
     if grep -qxF "$entry" ~/.ssh/authorized_keys; then echo "Already authorized."
     else printf "%s\n" "$entry" >> ~/.ssh/authorized_keys && echo "Authorized."; fi'

# Read over the SSH connection you already trust, not from an unauthenticated scan.
known_host="$HOST $("${SSH[@]}" 'cat /etc/ssh/ssh_host_ed25519_key.pub' | awk '{print $1" "$2}')"

echo "==> 4. GitHub secrets"
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
    gh secret set ORACLE_SSH_KEY -R "$REPO_SLUG" < "$KEY"
    printf '%s\n' "$known_host" | gh secret set ORACLE_KNOWN_HOSTS -R "$REPO_SLUG"
    echo "Saved ORACLE_SSH_KEY and ORACLE_KNOWN_HOSTS in $REPO_SLUG."
else
    cat <<EOF
gh is not installed or not logged in. Add two secrets at
https://github.com/$REPO_SLUG/settings/secrets/actions → New repository secret:
  ORACLE_SSH_KEY      = the whole content of $KEY
  ORACLE_KNOWN_HOSTS  = $known_host
EOF
fi
echo "Done. Nothing was deployed or restarted."
