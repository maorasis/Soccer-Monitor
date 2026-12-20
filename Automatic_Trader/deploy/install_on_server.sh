#!/usr/bin/env bash
# One-time install of the Under trader service. Run ON the server as ubuntu, after the code is in
# /home/ubuntu/soccer_monitor/Automatic_Trader (a normal deploy from main puts it there).
#   bash /home/ubuntu/soccer_monitor/Automatic_Trader/deploy/install_on_server.sh
# It never starts the bot: you fill .env first, then run: sudo systemctl start automatic_trader
set -euo pipefail
DIR=/home/ubuntu/soccer_monitor/Automatic_Trader
[ -d "$DIR" ] || { echo "Missing $DIR: deploy main first."; exit 2; }
UV=$(command -v uv || true)
for candidate in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv" /usr/local/bin/uv; do
    [ -n "$UV" ] || { [ -x "$candidate" ] && UV=$candidate; } || true
done
[ -n "$UV" ] || { echo "uv not found"; exit 2; }
cd "$DIR"
"$UV" sync --frozen
if [ ! -f .env ]; then
    cp .env.example .env
    echo "Created $DIR/.env: fill it in (nano .env)."
fi
chmod 600 .env
sed "s#__UV__#$UV#" deploy/automatic_trader.service | sudo tee /etc/systemd/system/automatic_trader.service >/dev/null
sudo mkdir -p /etc/systemd/system/automatic_trader.service.d
sudo cp ../scripts/systemd/notify-on-failure.conf /etc/systemd/system/automatic_trader.service.d/
sudo systemctl daemon-reload
sudo systemctl enable automatic_trader
echo
echo "Installed. Next: fill $DIR/.env, then: sudo systemctl start automatic_trader"
echo "Logs: journalctl -u automatic_trader -f"
