#!/usr/bin/env bash
# Redeploy the bots on the Oracle server from origin/main.
#
# Runs ON the server as ubuntu. A copy lives at /home/ubuntu/bin/soccer-deploy: the
# "Deploy to Oracle" GitHub workflow logs in with a key that can run only that command
# (authorized_keys "restrict,command=..."; see scripts/setup_deploy_access.sh), and each
# deploy refreshes the copy from the new code. It can also be run by hand on the server.
# Same steps as ORACLE_RELOAD.md sections 3 and 4, plus checks so it can run unattended:
#   - stops before any change if tracked files have local edits or the update is not a
#     fast-forward;
#   - football_monitor is always restarted on the new code. sma_crossover_bot is PAUSED until
#     further notice: every deploy makes sure it is stopped and disabled (so it can't
#     message or come back after a reboot) and never starts or restarts it (see SMA_SERVICE below);
#   - reem_copy_bot is DORMANT while reem_copy_bot/copy_bot.py on main says DORMANT = True:
#     every deploy makes sure it is stopped and disabled. The first deploy of DORMANT = False
#     enables and starts it again;
#   - reem_copy_bot, if running, is restarted only when its own code changed, and needs no
#     /pause: it gets SIGUSR1 ("restart for an upgrade"), finishes its cycle and exits
#     without cancelling its open orders, which the new code keeps managing. It is stopped
#     last and started first, so it is down only for the pull. Running code older than
#     that signal still needs /pause (read-only check of its saved pause flag);
#   - runs the soccer (and Reem) tests on the new code before any bot is stopped;
#   - installs the failure notices (scripts/systemd): a bot that systemd stops restarting
#     sends a Telegram message, and a successful deploy sends a short one too, through the
#     soccer bot (scripts/notify_telegram.sh, the only reader of football_monitor/.env);
#   - automatic_trader (Automatic_Trader) is handled only if its service is installed and running
#     (deploy/install_on_server.sh) and only when its own code changed: its tests run on the
#     new code, it is stopped (its resting sell orders stay on Polymarket and it picks up its
#     positions from its database), then started on the new code after the pull. A stopped
#     or not installed automatic_trader is never started by a deploy;
#   - never resets, cleans or stashes, and only reads Reem's pause flag.
# Starts by switching to main's version of this script if it differs from the server copy.
# Exit codes: 0 deployed (or already up to date), 2 stopped before any change,
# 3 tests failed (nothing changed), 4 update failed, 5 a service did not start.
set -euo pipefail

REPO=${DEPLOY_REPO:-/home/ubuntu/soccer_monitor}   # overridable only for a local dry run
CHECK=${DEPLOY_CHECK:-/home/ubuntu/deploy-check}
SELF=${DEPLOY_SELF:-/home/ubuntu/bin/soccer-deploy}
SERVICES=(football_monitor)
# The SMA bot is paused by the owner until further notice: the deploy stops and disables it
# (see main) and must never start or restart it. It stays listed so its unit file stays current.
SMA_SERVICE=sma_crossover_bot
REEM_SERVICE=reem_copy_bot
UNDER_SERVICE=automatic_trader
# Files under Automatic_Trader/ that the running bot uses: changing only docs, tests or deploy files doesn't restart it.
UNDER_CODE=(Automatic_Trader ':(exclude)Automatic_Trader/*.md' ':(exclude)Automatic_Trader/tests'
            ':(exclude)Automatic_Trader/deploy' ':(exclude)Automatic_Trader/.env.example' ':(exclude)Automatic_Trader/setup_telegram.py')
REEM_STOP_SECONDS=150   # the service allows 120 s (TimeoutStopSec)
# Files under reem_copy_bot/ that the running bot doesn't use: changing only these doesn't restart it.
REEM_CODE=(reem_copy_bot ':(exclude)reem_copy_bot/*.md' ':(exclude)reem_copy_bot/tests'
           ':(exclude)reem_copy_bot/scripts' ':(exclude)reem_copy_bot/.env.example')

step() { printf '\n==> %s\n' "$*"; }
stop() { echo "STOP: $2"; exit "$1"; }

# The folders and the systemd services were renamed (soccer_monitor -> football_monitor,
# reem_trading -> reem_copy_bot, Under_Bot_Trader / under_trader -> Automatic_Trader / automatic_trader).
# Until the first deploy of the renamed code has run, the server still has the old names:
# bot_dir picks whichever folder exists in the checkout right now, service_name whichever
# unit is installed.
bot_dir() { if [ -d "$REPO/$1" ]; then echo "$1"; else echo "$2"; fi; }
service_name() {
    if [ -f "/etc/systemd/system/$1.service" ] || ! [ -f "/etc/systemd/system/$2.service" ]; then echo "$1"; else echo "$2"; fi
}

# One-time move after the first pull of the renamed code, idempotent (a no-op once the old
# folders are gone). git moved the tracked files; what git doesn't track (.env, databases,
# .venv, logs) is still in the old folders and is moved next to the code.
migrate_renamed_folders() {
    local pair old new entry moved=0
    for pair in soccer_monitor:football_monitor reem_trading:reem_copy_bot Under_Bot_Trader:Automatic_Trader; do
        old=${pair%%:*} new=${pair##*:}
        [ -d "$old" ] && [ -d "$new" ] || continue
        for entry in "$old"/* "$old"/.[!.]*; do
            [ -e "$entry" ] || [ -L "$entry" ] || continue
            [ -e "$new/$(basename "$entry")" ] || { mv "$entry" "$new/"; moved=1; echo "Moved $entry -> $new/"; }
        done
        # What is left is only bytecode caches (the code itself was moved by git): drop them and the empty folders.
        find "$old" -depth -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
        find "$old" -depth -type d -empty -delete 2>/dev/null || true
        [ ! -d "$old" ] || echo "WARNING: $old still has files that were not moved (they already exist in $new): check them by hand."
    done
    [ "$moved" = 0 ] || echo "Folder rename applied: untracked files moved to the new folders."
}

# The .env files can name the old folders (Automatic_Trader's ALERTS_DB points at the soccer
# bot's database). Rewrites those paths to the new folders; idempotent, so it runs every deploy.
fix_env_paths() {
    local env
    for env in football_monitor/.env reem_copy_bot/.env Automatic_Trader/.env; do
        [ -f "$env" ] || continue
        if grep -q -E "$REPO/(soccer_monitor|reem_trading|Under_Bot_Trader)/" "$env"; then
            sed -i -e "s#$REPO/soccer_monitor/#$REPO/football_monitor/#g" -e "s#$REPO/reem_trading/#$REPO/reem_copy_bot/#g" \
                -e "s#$REPO/Under_Bot_Trader/#$REPO/Automatic_Trader/#g" "$env"
            echo "Updated the old folder paths in $env"
        fi
    done
}

# One-time systemd rename, idempotent: the installed unit (and its failure-notice drop-in) is
# moved to the new name with the folder paths updated, and enabled again only if the old one
# was enabled. A service that is still running is left alone with a warning.
migrate_renamed_services() {
    local pair old new enabled dir=${SYSTEMD_DIR:-/etc/systemd/system}
    for pair in soccer_monitor:football_monitor reem_trading:reem_copy_bot under_trader:automatic_trader; do
        old=${pair%%:*} new=${pair##*:}
        [ -f "$dir/$old.service" ] || continue
        if systemctl is-active --quiet "$old"; then
            echo "WARNING: $old is still running, so it was not renamed to $new. Stop it and deploy again."
            continue
        fi
        enabled=$(systemctl is-enabled "$old" 2>/dev/null || true)
        sudo systemctl disable "$old" 2>/dev/null || true
        sudo sed -e "s#$REPO/soccer_monitor#$REPO/football_monitor#g" -e "s#$REPO/reem_trading#$REPO/reem_copy_bot#g" \
            -e "s#$REPO/Under_Bot_Trader#$REPO/Automatic_Trader#g" "$dir/$old.service" | sudo tee "$dir/$new.service" >/dev/null
        if [ -d "$dir/$old.service.d" ]; then
            sudo mkdir -p "$dir/$new.service.d"
            sudo cp "$dir/$old.service.d/"* "$dir/$new.service.d/" 2>/dev/null || true
            sudo rm -rf "$dir/$old.service.d"
        fi
        sudo rm -f "$dir/$old.service"
        sudo systemctl daemon-reload
        sudo systemctl reset-failed "$old" 2>/dev/null || true
        if [ "$enabled" = enabled ]; then sudo systemctl enable "$new" 2>/dev/null || true; fi
        echo "Service renamed: $old -> $new ($enabled)"
    done
    sudo systemctl daemon-reload
}

# Reem's bot is put to sleep in its code: is this revision's copy_bot.py marked dormant?
reem_dormant() { git grep -q '^DORMANT = True' "$1" -- reem_copy_bot/copy_bot.py; }

# Reem's saved pause flag ("1" = paused), read-only. Empty if it can't be read.
reem_paused() {
    python3 - "$REPO/$(bot_dir reem_copy_bot reem_trading)/copy_state.sqlite3" <<'PY' 2>/dev/null || true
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

# Stop Reem without cancelling its open orders: SIGUSR1 when its running code handles it,
# else a plain stop, which keeps the orders only because it is paused (checked in preflight).
stop_reem() {
    if [ "$reem_mode" = signal ]; then
        sudo systemctl kill --kill-who=main --signal=SIGUSR1 "$REEM_SERVICE"
        local waited=0
        while systemctl is-active --quiet "$REEM_SERVICE" && [ "$waited" -lt "$REEM_STOP_SECONDS" ]; do
            sleep 2; waited=$((waited + 2))
        done
        # Already flagged to keep its orders: a stop after the signal changes nothing about them.
        if systemctl is-active --quiet "$REEM_SERVICE"; then sudo systemctl stop "$REEM_SERVICE"; fi
    else
        sudo systemctl stop "$REEM_SERVICE"
    fi
}

# The failure notice for every installed bot (scripts/systemd). daemon-reload applies it
# to running bots without restarting them.
install_failure_notices() {
    sudo install -m 644 scripts/systemd/bot-failure-notify@.service /etc/systemd/system/
    local service
    for service in "${SERVICES[@]}" "$SMA_SERVICE" "$REEM_SERVICE" "$UNDER_SERVICE"; do
        [ -f "/etc/systemd/system/$service.service" ] || continue
        sudo install -D -m 644 scripts/systemd/notify-on-failure.conf "/etc/systemd/system/$service.service.d/notify-on-failure.conf"
    done
    sudo systemctl daemon-reload
}

# Wrapped in a function: bash reads all of it before running, so neither a command that
# reads stdin nor the self-update below can change what runs midway.
main() {
    cd "$REPO"
    SERVICES=("$(service_name football_monitor soccer_monitor)")
    REEM_SERVICE=$(service_name reem_copy_bot reem_trading)
    UNDER_SERVICE=$(service_name automatic_trader under_trader)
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

    step "SMA bot paused"
    # Idempotent, and independent of the code update: a running or enabled SMA bot is switched off.
    if systemctl cat "$SMA_SERVICE" >/dev/null 2>&1; then
        sudo systemctl disable --now "$SMA_SERVICE" 2>/dev/null || true
        echo "$SMA_SERVICE: $(systemctl is-active "$SMA_SERVICE" || true) (paused)"
    fi

    # Idempotent like the SMA pause: a dormant Reem is switched off whatever else this deploy does.
    if reem_dormant FETCH_HEAD && systemctl cat "$REEM_SERVICE" >/dev/null 2>&1; then
        step "Reem bot dormant"
        sudo systemctl disable --now "$REEM_SERVICE" 2>/dev/null || true
        echo "$REEM_SERVICE: $(systemctl is-active "$REEM_SERVICE" || true) (dormant)"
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
    before=$(git rev-parse --short HEAD)
    target=$(git rev-parse --short FETCH_HEAD)
    echo "Running: $before   main: $target"
    git merge-base --is-ancestor HEAD FETCH_HEAD || stop 2 "main is not a fast-forward of the server checkout."
    if [ "$before" = "$target" ]; then
        systemctl is-active "${SERVICES[@]}" "$REEM_SERVICE" "$UNDER_SERVICE" || true
        echo "Already up to date. Nothing to deploy."
        exit 0
    fi
    git log --oneline --no-merges -20 HEAD..FETCH_HEAD

    reem=0 reem_mode=
    if reem_dormant FETCH_HEAD; then
        :
    elif reem_dormant HEAD; then
        reem=1 reem_mode=wake
        echo "Reem's bot is woken up: it will be enabled and started on the new code."
    elif systemctl is-active --quiet "$REEM_SERVICE"; then
        if git diff --quiet HEAD FETCH_HEAD -- "${REEM_CODE[@]}"; then
            echo "Reem's code is unchanged: reem_copy_bot keeps running, untouched."
        elif grep -q SIGUSR1 "$(bot_dir reem_copy_bot reem_trading)/copy_bot.py"; then  # the running code (checkout = HEAD)
            reem=1 reem_mode=signal
            echo "Reem's code changed: reem_copy_bot will restart on it, keeping its open orders (no /pause needed)."
        elif [ "$(reem_paused)" = 1 ]; then
            reem=1 reem_mode=paused
            echo "Reem's code changed and it is paused: it will restart on the new code, still paused."
        else
            stop 2 "Reem's code changed and its running version can't restart without cancelling its orders. Send /pause to Reem's bot this one time, then deploy again."
        fi
    fi

    under=0
    if systemctl is-active --quiet "$UNDER_SERVICE"; then
        if git diff --quiet HEAD FETCH_HEAD -- "${UNDER_CODE[@]}"; then
            echo "Under trader's code is unchanged: automatic_trader keeps running, untouched."
        else
            under=1
            echo "Under trader's code changed: automatic_trader will restart on it (open sell orders stay on Polymarket)."
        fi
    fi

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
    (cd "$CHECK/football_monitor" && "$python" -m unittest 2>&1 | tail -4) || stop 3 "tests failed. Nothing was changed."
    reem_deps_changed=0
    if [ "$reem" = 1 ]; then
        git diff --quiet HEAD FETCH_HEAD -- reem_copy_bot/pyproject.toml reem_copy_bot/uv.lock || reem_deps_changed=1
        if [ "$reem_deps_changed" = 1 ]; then
            uv=$(find_uv) || stop 2 "Reem's dependencies changed but uv was not found. Nothing was changed."
            echo "Reem's dependencies changed: they will be synced with $uv."
        else
            echo "Reem tests (its dependencies are unchanged):"
            (cd "$CHECK/reem_copy_bot" && "$REPO/reem_copy_bot/.venv/bin/python" -m unittest discover -s tests 2>&1 | tail -4) \
                || stop 3 "Reem tests failed. Nothing was changed."
        fi
    fi

    under_deps_changed=0
    if [ "$under" = 1 ]; then
        git diff --quiet HEAD FETCH_HEAD -- Automatic_Trader/pyproject.toml Automatic_Trader/uv.lock || under_deps_changed=1
        if [ "$under_deps_changed" = 1 ]; then
            uv=${uv:-$(find_uv)} || stop 2 "Under trader's dependencies changed but uv was not found. Nothing was changed."
            echo "Under trader's dependencies changed: they will be synced with $uv."
        else
            echo "Under trader tests (its dependencies are unchanged):"
            (cd "$CHECK/Automatic_Trader" && "$REPO/Automatic_Trader/.venv/bin/python" -m unittest discover -s tests 2>&1 | tail -4) \
                || stop 3 "Under trader tests failed. Nothing was changed."
        fi
    fi

    step "Stop ${SERVICES[*]} (football_monitor can take ~90 s)"
    sudo systemctl stop "${SERVICES[@]}"
    if [ "$reem" = 1 ] && [ "$reem_mode" != wake ]; then
        step "Stop $REEM_SERVICE ($reem_mode: open orders stay on Polymarket)"
        stop_reem
    fi

    if [ "$under" = 1 ]; then
        step "Stop $UNDER_SERVICE (open sell orders stay on Polymarket)"
        sudo systemctl stop "$UNDER_SERVICE"
    fi

    step "Update"
    if ! git pull --ff-only --quiet origin main; then
        [ "$under" = 0 ] || sudo systemctl start "$UNDER_SERVICE"
        [ "$reem" = 0 ] || sudo systemctl start "$REEM_SERVICE"
        sudo systemctl start "${SERVICES[@]}"
        stop 4 "git pull failed. The old code was restarted."
    fi
    if [ -d "$(dirname "$SELF")" ] && [ -f scripts/deploy_oracle.sh ]; then  # refresh the copy the deploy key runs (atomic rename)
        cp "$REPO/scripts/deploy_oracle.sh" "$SELF.new" && chmod 755 "$SELF.new" && mv "$SELF.new" "$SELF"
    fi
    migrate_renamed_folders
    fix_env_paths
    migrate_renamed_services
    SERVICES=(football_monitor) REEM_SERVICE=reem_copy_bot UNDER_SERVICE=automatic_trader
    install_failure_notices
    reem_note=
    if [ "$reem" = 1 ]; then  # Reem first: it doesn't use the soccer environment, so it's back right away
        sudo install -m 644 reem_copy_bot/reem_copy_bot.service /etc/systemd/system/
        sudo systemctl daemon-reload
        if [ "$reem_deps_changed" = 1 ] && ! (cd reem_copy_bot && "$uv" sync --frozen --quiet); then
            reem_note="Reem's dependency sync failed; it was started anyway. Check it in Telegram and the log."
        fi
        sudo systemctl reset-failed "$REEM_SERVICE" 2>/dev/null || true
        [ "$reem_mode" != wake ] || sudo systemctl enable "$REEM_SERVICE"
        sudo systemctl start "$REEM_SERVICE"
    fi
    under_note=
    if [ "$under" = 1 ]; then
        if [ "$under_deps_changed" = 1 ] && ! (cd Automatic_Trader && "$uv" sync --frozen --quiet); then
            under_note="Under trader's dependency sync failed; it was started anyway. Check it in Telegram and the log."
        fi
        sudo systemctl reset-failed "$UNDER_SERVICE" 2>/dev/null || true
        sudo systemctl start "$UNDER_SERVICE"
    fi
    "$REPO/venv/bin/python" -m pip install -q -r requirements.txt \
        || stop 4 "dependency install failed. Soccer left stopped (ORACLE_RELOAD.md section 6)."
    sudo install -m 644 football_monitor/football_monitor.service sma_bot/sma_crossover_bot.service /etc/systemd/system/
    sudo systemctl daemon-reload

    step "Start and verify"
    # A bot that crashed 5 times in 15 minutes is "failed" and refuses a start until reset.
    sudo systemctl reset-failed "${SERVICES[@]}" 2>/dev/null || true
    sudo systemctl start "${SERVICES[@]}"
    sleep 20
    services=("${SERVICES[@]}")
    [ "$reem" = 0 ] || services+=("$REEM_SERVICE")
    [ "$under" = 0 ] || services+=("$UNDER_SERVICE")
    failed=0
    for service in "${services[@]}"; do
        state=$(systemctl is-active "$service" || true)
        echo "$service: $state"
        [ "$state" = active ] || failed=1
    done
    journal=(-u "${SERVICES[0]}")
    [ "$reem" = 0 ] || journal+=(-u "$REEM_SERVICE")
    [ "$under" = 0 ] || journal+=(-u "$UNDER_SERVICE")
    sudo journalctl "${journal[@]}" --since "-3 min" --no-pager | tail -30
    [ -z "$reem_note" ] || echo "WARNING: $reem_note"
    [ -z "$under_note" ] || echo "WARNING: $under_note"
    [ "$failed" = 0 ] || stop 5 "a service is not running. Check: sudo journalctl -u SERVICE -n 80"
    after=$(git rev-parse --short HEAD)
    echo
    echo "DEPLOYED $before -> $after"
    reem_text="Reem untouched"
    ! reem_dormant HEAD || reem_text="Reem dormant"
    if [ "$reem" = 1 ]; then
        if [ "$(reem_paused)" = 1 ]; then
            reem_text="Reem restarted, still paused"
            echo "Reem's bot restarted on the new code and is paused. Check /status, then send /resume confirm when ready."
        else
            reem_text="Reem restarted, orders kept"
            echo "Reem's bot restarted on the new code and is copying again; its open orders were kept."
        fi
    fi
    [ "$under" = 0 ] || reem_text="$reem_text · Under trader restarted"
    "$REPO/scripts/notify_telegram.sh" "✅ Deployed · soccer restarted · $reem_text" || true
}

main "$@" </dev/null
