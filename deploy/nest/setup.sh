#!/usr/bin/env bash
# GridPrint: move from PythonAnywhere to Hack Club Nest. Run ON NEST, after `ssh <you>@hackclub.app`:
#   curl -fsSL https://raw.githubusercontent.com/ibrhaimsadat123/gridprint/master/deploy/nest/setup.sh | bash
# Safe to run again. It asks for your PythonAnywhere password once (to copy the data); nothing secret is printed.
set -euo pipefail
PA=ibrahimsadat123@ssh.pythonanywhere.com
WSGI=/var/www/ibrahimsadat123_pythonanywhere_com_wsgi.py
DOMAIN="gridprint.$USER.hackclub.app"
REPO="$HOME/gridprint"

echo "== 1/6 code"
if [ -d "$REPO/.git" ]; then git -C "$REPO" pull -q; else git clone -q https://github.com/ibrhaimsadat123/gridprint "$REPO"; fi

echo "== 2/6 data, accounts and secrets from PythonAnywhere (type your PythonAnywhere password if asked)"
if [ "${SKIP_COPY:-}" != "1" ]; then
  mkdir -p "$HOME/gp-import"; chmod 700 "$HOME/gp-import"
  rsync -a --info=stats1 "$PA:gridprint-data" "$PA:gridprint-auth" "$PA:$WSGI" "$HOME/gp-import/"
  rsync -a "$HOME/gp-import/gridprint-data/" "$HOME/gridprint-data/"
  rsync -a "$HOME/gp-import/gridprint-auth/" "$HOME/gridprint-auth/"
  chmod 700 "$HOME/gridprint-auth"
  python3 "$REPO/deploy/nest/import_env.py" "$HOME/gp-import/$(basename $WSGI)"
fi

echo "== 3/6 port"
PORT=$(cat "$HOME/.config/gridprint/port" 2>/dev/null || true)
if [ -z "$PORT" ]; then
  PORT=$(nest get_port 2>/dev/null | grep -oE '[0-9]{4,5}' | head -1 || true)
  [ -z "$PORT" ] && PORT=$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')
  echo "$PORT" > "$HOME/.config/gridprint/port"
fi
echo "port $PORT"

echo "== 4/6 service"
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/gridprint.service" <<UNIT
[Unit]
Description=GridPrint server
After=network.target

[Service]
Environment=PORT=$PORT
ExecStart=/usr/bin/python3 $REPO/deploy/nest/run.py
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable -q gridprint
systemctl --user restart gridprint

echo "== 5/6 web address $DOMAIN"
if ! grep -q "$DOMAIN" "$HOME/Caddyfile" 2>/dev/null; then
  nest caddy add "$DOMAIN" --proxy "localhost:$PORT" || { echo "!! nest caddy add failed; send this output to Claude"; exit 1; }
fi
systemctl --user reload caddy || systemctl --user restart caddy

echo "== 6/6 check"
sleep 3
systemctl --user is-active gridprint
curl -s -o /dev/null -w "local  /gridprint/login -> %{http_code}\n" "http://127.0.0.1:$PORT/gridprint/login"
curl -s -o /dev/null -w "public /gridprint/login -> %{http_code}\n" "https://$DOMAIN/gridprint/login" || true
echo "Done. Site: https://$DOMAIN/gridprint"
echo "Stations still send to PythonAnywhere until their firmware points here. Run SKIP_COPY=0 again just before switching to copy the newest readings."
