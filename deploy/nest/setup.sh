#!/usr/bin/env bash
# GridPrint: move from PythonAnywhere to Hack Club Nest (new Nest: your own Debian container, you are root).
# Run ON NEST, after `ssh <you>@hackclub.app`:
#   apt-get update && apt-get install -y curl
#   curl -fsSL https://raw.githubusercontent.com/ibrhaimsadat123/gridprint/master/deploy/nest/setup.sh -o setup.sh
#   bash setup.sh
# (download first, then run: piping into bash breaks the password question)
# Safe to run again. It asks for your PythonAnywhere password (to copy the data); nothing secret is printed.
set -euo pipefail
PA=ibrahimsadat123@ssh.pythonanywhere.com
WSGI=/var/www/ibrahimsadat123_pythonanywhere_com_wsgi.py
PORT=8080
REPO="$HOME/gridprint"

echo "== 1/5 tools"
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq git rsync python3 openssh-client ca-certificates >/dev/null
echo "ok"

echo "== 2/5 code"
if [ -d "$REPO/.git" ]; then git -C "$REPO" pull -q; else git clone -q https://github.com/ibrhaimsadat123/gridprint "$REPO"; fi
echo "ok"

echo "== 3/5 data, accounts and secrets from PythonAnywhere (type your PythonAnywhere password when asked)"
if [ "${SKIP_COPY:-}" != "1" ]; then
  mkdir -p "$HOME/gp-import"; chmod 700 "$HOME/gp-import"
  # PythonAnywhere prints a login banner that breaks rsync/scp, so pack everything on their side into one
  # stream between two markers, and unpack only what sits between the markers. One connection = one password.
  rm -rf "$HOME/gp-import"; mkdir -p "$HOME/gp-import"; chmod 700 "$HOME/gp-import"
  ssh -T -o StrictHostKeyChecking=accept-new "$PA" \
    "echo BEGINDATA; tar czf - gridprint-data gridprint-auth -C / ${WSGI#/} | base64 -w0; echo; echo ENDDATA" \
    > "$HOME/gp-import/raw.txt"
  sed -n '/^BEGINDATA$/,/^ENDDATA$/p' "$HOME/gp-import/raw.txt" | sed '1d;$d' | base64 -d | tar xz -C "$HOME/gp-import"
  rm -f "$HOME/gp-import/raw.txt"
  [ -d "$HOME/gp-import/gridprint-data" ] || { echo "!! nothing copied; send this output to Claude"; exit 1; }
  du -sh "$HOME/gp-import/gridprint-data" "$HOME/gp-import/gridprint-auth" | sed 's|.*/gp-import/|copied |'
  rsync -a "$HOME/gp-import/gridprint-data/" "$HOME/gridprint-data/"
  rsync -a "$HOME/gp-import/gridprint-auth/" "$HOME/gridprint-auth/"
  chmod 700 "$HOME/gridprint-auth"
  python3 "$REPO/deploy/nest/import_env.py" "$HOME/gp-import/${WSGI#/}"
fi

echo "== 4/5 service"
cat > /etc/systemd/system/gridprint.service <<UNIT
[Unit]
Description=GridPrint server
After=network-online.target

[Service]
Environment=PORT=$PORT
Environment=GRIDPRINT_BIND=0.0.0.0
Environment=HOME=$HOME
ExecStart=/usr/bin/python3 $REPO/deploy/nest/run.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable -q gridprint
systemctl restart gridprint

echo "== 5/5 check"
sleep 3
systemctl is-active gridprint
curl -s -o /dev/null -w "GridPrint answers on port $PORT -> %{http_code} (200 is good)\n" "http://127.0.0.1:$PORT/gridprint/login"
echo
echo "Last step, in the browser: dashboard.hackclub.app > Domains > add  gridprint.$(hostname).hackclub.app  with Target Port $PORT"
