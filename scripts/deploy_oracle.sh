#!/usr/bin/env bash
# Redeploy the soccer and SMA bots on the Oracle server from origin/main.
#
# Runs ON the server as ubuntu. A copy lives at /home/ubuntu/bin/soccer-deploy: the
# "Deploy to Oracle" GitHub workflow logs in with a key that can run only that command
# (authorized_keys "restrict,command=..."; see scripts/setup_deploy_access.sh), and each
# deploy refreshes the copy from the new code. It can also be run by hand on the server.
# Same steps as ORACLE_RELOAD.md section 3, plus checks so it can run unattended:
#   - stops before any change if tracked files have local edits or the update is not a
#     fast-forward;
#   - Reem (ORACLE_RELOAD.md section 4): if reem_trading is running it must already be paused
#     from Telegram (read-only check of its saved pause flag), else nothing changes. It is
#     then stopped with the other bots, updated, and started again still paused;
#   - runs the soccer (and Reem) tests on the new code before any bot is stopped;
#   - never resets, cleans or stashes, never reads .env, and only reads Reem's pause flag.
# Starts by switching to main's version of this script if it differs from the server copy.
# Exit codes: 0 deployed (or already up to date), 2 stopped before any change,
# 3 tests failed (nothing changed), 4 update failed, 5 a service did not start.
set -euo pipefail

REPO=${DEPLOY_REPO:-/home/ubuntu/soccer_monitor}   # overridable only for a local dry run
CHECK=${DEPLOY_CHECK:-/home/ubuntu/deploy-check}
SELF=${DEPLOY_SELF:-/home/ubuntu/bin/soccer-deploy}
SERVICES=(soccer_monitor sma_crossover_bot)
REEM_SERVICE=reem_trading

step() { printf '\n==> %s\n' "$*"; }

# Reem's saved pause flag ("1" = paused), read-only. Empty if it can't be read.
reem_paused() {
    python3 - "$REPO/reem_trading/copy_state.sqlite3" <<'PY' 2>/dev/null || true
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
row = db.execute("SELECT value FROM controls WHERE name = 'paused'").fetchone()
print(row[0] if row else "")
PY
}

find_uv() {
    local candidate
    for candidate in uv "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" /usr/local/bin/uv; do
        command -v "$candidate" 2>/dev/null && return 0
    done
    return 1
}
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
    reem=0
    if systemctl is-active --quiet "$REEM_SERVICE"; then
        [ "$(reem_paused)" = 1 ] \
            || stop 2 "reem_trading is running and not paused. Send /pause to Reem's bot, wait for the reply, then deploy again."
        echo "reem_trading is running and paused: it will be stopped, updated and started again, still paused."
        reem=1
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
    reem_deps_changed=0
    if [ "$reem" = 1 ]; then
        git diff --quiet HEAD FETCH_HEAD -- reem_trading/pyproject.toml reem_trading/uv.lock || reem_deps_changed=1
        if [ "$reem_deps_changed" = 1 ]; then
            uv=$(find_uv) || stop 2 "Reem's dependencies changed but uv was not found. Nothing was changed."
            echo "Reem's dependencies changed: they will be synced with $uv."
        else
            echo "Reem tests (its dependencies are unchanged):"
            (cd "$CHECK/reem_trading" && "$REPO/reem_trading/.venv/bin/python" -m unittest discover -s tests 2>&1 | tail -4) \
                || stop 3 "Reem tests failed. Nothing was changed."
        fi
        services=("$REEM_SERVICE" "${SERVICES[@]}")
    else
        services=("${SERVICES[@]}")
    fi

    step "Stop ${services[*]} (each can take up to ~2 min)"
    sudo systemctl stop "${services[@]}"

    step "Update"
    if ! git pull --ff-only --quiet origin main; then
        sudo systemctl start "${SERVICES[@]}"
        [ "$reem" = 0 ] || sudo systemctl start "$REEM_SERVICE"
        stop 4 "git pull failed. The old code was restarted."
    fi
    if [ -d "$(dirname "$SELF")" ] && [ -f scripts/deploy_oracle.sh ]; then  # refresh the copy the deploy key runs (atomic rename)
        cp "$REPO/scripts/deploy_oracle.sh" "$SELF.new" && chmod 755 "$SELF.new" && mv "$SELF.new" "$SELF"
    fi
    "$REPO/venv/bin/python" -m pip install -q -r requirements.txt \
        || stop 4 "dependency install failed. Services left stopped (ORACLE_RELOAD.md section 6)."
    sudo install -m 644 soccer_monitor/soccer_monitor.service sma_bot/sma_crossover_bot.service /etc/systemd/system/
    if [ "$reem" = 1 ]; then
        sudo install -m 644 reem_trading/reem_trading.service /etc/systemd/system/
        if [ "$reem_deps_changed" = 1 ] && ! (cd reem_trading && "$uv" sync --frozen --quiet); then
            sudo systemctl daemon-reload
            sudo systemctl start "${SERVICES[@]}"
            stop 4 "Reem's dependency sync failed. Soccer and SMA were started; reem_trading is left stopped."
        fi
    fi
    sudo systemctl daemon-reload

    step "Start and verify"
    sudo systemctl start "${SERVICES[@]}"
    [ "$reem" = 0 ] || sudo systemctl start "$REEM_SERVICE"
    sleep 20
    failed=0
    for service in "${services[@]}"; do
        state=$(systemctl is-active "$service" || true)
        echo "$service: $state"
        [ "$state" = active ] || failed=1
    done
    journal=(-u soccer_monitor -u sma_crossover_bot)
    [ "$reem" = 0 ] || journal+=(-u "$REEM_SERVICE")
    sudo journalctl "${journal[@]}" --since "-3 min" --no-pager | tail -30
    [ "$failed" = 0 ] || stop 5 "a service is not running. Check: sudo journalctl -u SERVICE -n 80"
    echo
    echo "DEPLOYED $before -> $(git rev-parse --short HEAD)"
    if [ "$reem" = 1 ]; then
        echo "Reem's bot is running again and still paused (saved flag: $(reem_paused))."
        echo "Check /status in Telegram, then send /resume confirm when ready."
    fi
}

main "$@" </dev/null
