#!/usr/bin/env bash
# Redeploy the soccer and SMA bots on the Oracle server from origin/main.
#
# Runs ON the server as ubuntu. A copy lives at /home/ubuntu/bin/soccer-deploy: the
# "Deploy to Oracle" GitHub workflow logs in with a key that can run only that command
# (authorized_keys "restrict,command=..."; see scripts/setup_deploy_access.sh), and each
# deploy refreshes the copy from the new code. It can also be run by hand on the server.
# Same steps as ORACLE_RELOAD.md section 3, plus checks so it can run unattended:
#   - stops before any change if tracked files have local edits, the update is not a
#     fast-forward, or reem_trading is running (Reem must be paused from Telegram first);
#   - runs the soccer tests on the new code before the live bots are stopped;
#   - never resets, cleans or stashes, and never reads .env or state files.
# Starts by switching to main's version of this script if it differs from the server copy.
# Exit codes: 0 deployed (or already up to date), 2 stopped before any change,
# 3 tests failed (nothing changed), 4 update failed, 5 a service did not start.
set -euo pipefail

REPO=${DEPLOY_REPO:-/home/ubuntu/soccer_monitor}   # overridable only for a local dry run
CHECK=${DEPLOY_CHECK:-/home/ubuntu/deploy-check}
SELF=${DEPLOY_SELF:-/home/ubuntu/bin/soccer-deploy}
SERVICES=(soccer_monitor sma_crossover_bot)

step() { printf '\n==> %s\n' "$*"; }
stop() { echo "STOP: $2"; exit "$1"; }

# Wrapped in a function: bash reads all of it before running, so neither a command that
# reads stdin nor the self-update below can change what runs midway.
main() {
    cd "$REPO"
    git fetch --quiet origin main

    # Run main's version of this script, so a fix to it applies on the next deploy
    # without reinstalling the server copy. Once only (DEPLOY_BOOTSTRAPPED).
    if [ -z "${DEPLOY_BOOTSTRAPPED:-}" ] && [ -d "$(dirname "$SELF")" ] \
            && git cat-file -e FETCH_HEAD:scripts/deploy_oracle.sh 2>/dev/null \
            && ! git show FETCH_HEAD:scripts/deploy_oracle.sh | cmp -s - "$SELF"; then
        echo "Updating the deploy command from main."
        git show FETCH_HEAD:scripts/deploy_oracle.sh > "$SELF.new"
        chmod 755 "$SELF.new" && mv "$SELF.new" "$SELF"
        DEPLOY_BOOTSTRAPPED=1 exec "$SELF"
    fi

    step "Preflight"
    # Only edits to tracked files block the update. Untracked files (e.g. a manual backup)
    # are listed but don't: git pull refuses by itself if it would overwrite one.
    if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
        git status --short --untracked-files=no
        stop 2 "local edits to tracked files in $REPO. Nothing was changed."
    fi
    untracked=$(git status --porcelain | grep '^??' || true)
    [ -z "$untracked" ] || printf 'Untracked files (left alone):\n%s\n' "$untracked"
    if systemctl is-active --quiet reem_trading; then
        stop 2 "reem_trading is running. Pause it in Telegram and stop it first (ORACLE_RELOAD.md section 4)."
    fi
    before=$(git rev-parse --short HEAD)
    target=$(git rev-parse --short FETCH_HEAD)
    echo "Running: $before   main: $target"
    git merge-base --is-ancestor HEAD FETCH_HEAD || stop 2 "main is not a fast-forward of the server checkout."
    if [ "$before" = "$target" ]; then
        systemctl is-active "${SERVICES[@]}" || true
        echo "Already up to date. Nothing to deploy."
        exit 0
    fi
    git log --oneline --no-merges -20 HEAD..FETCH_HEAD

    step "Test the new code (live bots still running)"
    git worktree remove --force "$CHECK" 2>/dev/null || true
    git worktree add --quiet --detach "$CHECK" FETCH_HEAD
    trap 'cd "$REPO" && git worktree remove --force "$CHECK" 2>/dev/null || true' EXIT
    python="$REPO/venv/bin/python"
    if ! git diff --quiet HEAD FETCH_HEAD -- requirements.txt; then
        echo "requirements.txt changed: testing in a temporary environment."
        python3 -m venv "$CHECK/.venv-test"
        "$CHECK/.venv-test/bin/python" -m pip install -q -r "$CHECK/requirements.txt"
        python="$CHECK/.venv-test/bin/python"
    fi
    (cd "$CHECK/soccer_monitor" && "$python" -m unittest 2>&1 | tail -4) || stop 3 "tests failed. Nothing was changed."

    step "Stop ${SERVICES[*]} (soccer_monitor can take ~90 s)"
    sudo systemctl stop "${SERVICES[@]}"

    step "Update"
    if ! git pull --ff-only --quiet origin main; then
        sudo systemctl start "${SERVICES[@]}"
        stop 4 "git pull failed. The old code was restarted."
    fi
    if [ -d "$(dirname "$SELF")" ] && [ -f scripts/deploy_oracle.sh ]; then  # refresh the copy the deploy key runs (atomic rename)
        cp "$REPO/scripts/deploy_oracle.sh" "$SELF.new" && chmod 755 "$SELF.new" && mv "$SELF.new" "$SELF"
    fi
    "$REPO/venv/bin/python" -m pip install -q -r requirements.txt \
        || stop 4 "dependency install failed. Services left stopped (ORACLE_RELOAD.md section 6)."
    sudo install -m 644 soccer_monitor/soccer_monitor.service sma_bot/sma_crossover_bot.service /etc/systemd/system/
    sudo systemctl daemon-reload

    step "Start and verify"
    sudo systemctl start "${SERVICES[@]}"
    sleep 20
    failed=0
    for service in "${SERVICES[@]}"; do
        state=$(systemctl is-active "$service" || true)
        echo "$service: $state"
        [ "$state" = active ] || failed=1
    done
    sudo journalctl -u soccer_monitor -u sma_crossover_bot --since "-3 min" --no-pager | tail -30
    [ "$failed" = 0 ] || stop 5 "a service is not running. Check: sudo journalctl -u SERVICE -n 80"
    echo
    echo "DEPLOYED $before -> $(git rev-parse --short HEAD)"
}

main "$@" </dev/null
