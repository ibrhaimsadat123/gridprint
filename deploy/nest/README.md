# Moving GridPrint to Hack Club Nest

PythonAnywhere runs out on 27 Dec 2026. Nest is free. New address: `https://gridprint.<nest-username>.hackclub.app/gridprint`.

## 1. Set up the server (Ibrahim, about 5 minutes)

In PowerShell on the laptop:

```
ssh <nest-username>@hackclub.app
apt-get update && apt-get install -y curl
curl -fsSL https://raw.githubusercontent.com/ibrhaimsadat123/gridprint/master/deploy/nest/setup.sh -o setup.sh
bash setup.sh
```

It asks for the PythonAnywhere password once, then copies the readings, the accounts and the secrets straight from PythonAnywhere to Nest. Nothing secret is printed or goes through GitHub. The secrets end up in `~/.config/gridprint/env.json` (0600) on Nest.

Then, in the browser: dashboard.hackclub.app > Domains > add `gridprint.<nest-username>.hackclub.app` with Target Port 8080. (New Nest gives each user their own container where you are root; the dashboard's proxy forwards the site to port 8080, and the server reads the real visitor address and host from X-Forwarded-For / X-Forwarded-Host.)

Running it again is safe: it pulls the newest code and copies the newest readings.

## 2. Point the stations at Nest

The stations still send to PythonAnywhere until this is done.

- **isb-01 (ESP32):** in `secrets.h` change `SERVER_URL` to `https://gridprint.<nest-username>.hackclub.app/gridprint/ingest`, build, and upload the .bin through the **PythonAnywhere** explorer (Admin > Firmware), because isb-01 still checks PythonAnywhere for updates. After it updates, its readings appear on Nest.
- **isb-02 (UNO + ESP8266):** no OTA; reflash over USB with the new URL, or retire it (open question in PR #11).

## 3. Last copy and switch-off

After both stations show up on Nest: on Nest run `setup.sh` once more (copies the last PythonAnywhere readings; files are merged, nothing is lost), check the explorer, then let PythonAnywhere lapse.

## Day to day

- Deploy new code: `cd ~/gridprint && git pull && systemctl restart gridprint`
- Logs: `journalctl -u gridprint -n 50`
- Code runs straight from the repo (`server/gridprint_server.py` via `deploy/nest/run.py`), so there is no WSGI file to edit any more.
