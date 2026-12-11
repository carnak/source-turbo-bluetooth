#!/usr/bin/env bash
# Copy the web monitor to the Raspberry Pi and (re)start it. Safe to re-run, also mid-run:
# the restart only drops the Bluetooth link for ~15 s, which does not stop the machine, and
# an open batch is saved in ~/source-turbo/state/ (it will not restart anything it is unsure of).
# Needs SSH by key to the Pi and no sudo: a systemd user unit, with linger on for that user.
#   SOURCE_TURBO_HOST=pi@raspberrypi.local bash deploy.sh
set -euo pipefail
HOST=${SOURCE_TURBO_HOST:?set SOURCE_TURBO_HOST to user@pi-address, e.g. pi@raspberrypi.local}
cd "$(dirname "$0")"

ssh -o BatchMode=yes "$HOST" 'mkdir -p ~/source-turbo/static ~/.config/systemd/user'
scp -q -o BatchMode=yes server.py engine.py monitor.py requirements.txt "$HOST":source-turbo/
scp -q -o BatchMode=yes static/index.html "$HOST":source-turbo/static/
scp -q -o BatchMode=yes source-turbo.service "$HOST":.config/systemd/user/

ssh -o BatchMode=yes "$HOST" 'set -e
  export PATH="$HOME/.local/bin:$PATH"
  command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh -s -- --quiet
  cd ~/source-turbo
  [ -x .venv/bin/python ] || uv venv -q --python /usr/bin/python3 .venv
  uv pip install -q --python .venv/bin/python -r requirements.txt
  loginctl show-user "$USER" -p Linger | grep -q yes || loginctl enable-linger "$USER"
  systemctl --user daemon-reload
  systemctl --user enable -q source-turbo
  systemctl --user restart source-turbo
  for i in 1 2 3 4 5 6 7 8 9 10; do curl -fs localhost:8080/healthz >/dev/null && break; sleep 1; done
  systemctl --user is-active source-turbo
  curl -fsS localhost:8080/api/status; echo'
echo "Dashboard: http://${HOST#*@}:8080/"
