# GridPrint: full project context (handover file)

This file is the single source of context for GridPrint. A new Claude session (or any developer) should read it once and be able to continue without the earlier chat history. It covers what the project is, what exists, how every part works, what went wrong and how it was fixed, how to test and deploy, and what comes next.

Last updated: 10 Dec 2026 (added match.py, and sections 15 to 16 for working with Abdullah). Older sections still describe the 6 Dec state unless they say otherwise.

---

## 0. Quick start for a new session

1. Read this whole file and `CLAUDE.md`. The code is at https://github.com/ibrhaimsadat123/gridprint (branch `master`). Two people work on it now: see **section 15** for the rules and **section 16** for the changelog.
2. Ibrahim's rules: casual and direct; wants depth and original ideas; **no em-dashes in documents**; he is still new to git and tooling, so explain commands step by step; **commit or push only when he asks**; never print or commit secrets.
3. The most recent work in progress is **section 13: the Fabricate PCB**. The open to-dos for the live station are in **section 12**.
4. Things that are deliberately **not** in GitHub (and must not be pasted into chat): `secrets.h` (Wi-Fi, station token, setup PIN; it lives only on Ibrahim's laptop), the PythonAnywhere WSGI header (token, password hashes), site passwords, the Gemini key.

---

## 1. Who and what

- **Builders:** Ibrahim Sadat (B.S. Mathematics, NUST Islamabad, first year, 18, birthday 26 March, turns 19 in March 2027) and his roommate Abdullah Habib (mechanical engineering).
- **Context:** GridPrint started as Ibrahim's Hack Club Crossroads project. It is open source. Funding is tight; current funding plan is **Hack Club Fabricate** (section 13).
- **GitHub:** https://github.com/ibrhaimsadat123/gridprint (username spelling `ibrhaimsadat123`).
- **Live site:** https://ibrahimsadat123.pythonanywhere.com/gridprint (PythonAnywhere free account `ibrahimsadat123`, note the different spelling). **Renew before 27 Dec 2026** or the web app is disabled.
- **Laptop:** Windows, project folder `C:\Users\LENOVO\Desktop\gridprint\` (subfolders `gridprint_station_esp32\`, `server\`). Arduino IDE 2 with **ESP32 board package 4.0.0**.

### The idea in one paragraph

Every grid runs at a nominal 50 Hz (Pakistan) but the real frequency wanders by tens of mHz second to second. That wander is the same everywhere on one synchronous grid and cannot be faked afterwards. Recordings made near mains pick it up as a faint hum (and harmonics at 100 to 300 Hz). This is **ENF (Electric Network Frequency) analysis**. GridPrint logs the true grid frequency with hardware reference stations, extracts the hum from a recording, and slides it along the log to find **when** (and with more stations, **where**) the recording was made. The stations now also measure power quality: exact power cuts, RoCoF, harmonics/THD and mains voltage.

---

## 2. Current status (6 Dec 2026)

| Piece | State |
|---|---|
| Phase 0: can a mic hear the grid? | Done (two laptops, correlation 0.99; phone video matched to the station at fit 0.92, WhatsApp copy at 0.995). |
| Station **isb-01** (Islamabad hostel room) | **ESP32, firmware 2.2.1, live and healthy.** Last 12 h: 100 % coverage, every harmonics reading arrived. On a breadboard. |
| Station **isb-02** | Old v1 hardware (Arduino UNO + WiFi / ESP8266 uplink, frequency only). Cannot do remote updates. |
| Station **lhr-01** (Lahore) | Not built yet. Will be the first PCB station (section 13). |
| Server + private explorer | Live. Harmonics panel, mains voltage panel, exact cut times, RoCoF, remote firmware admin. |
| Remote firmware updates | **Working**: isb-01 updated itself from 2.2.0 to 2.2.1 over the internet on 5 Dec. |
| Voltage calibration | Not done yet (values are estimates, about 10 % accuracy). |
| GPS on isb-01 | Antenna connected but **0 satellites**; being diagnosed (section 12). |
| `match.py` (time-finding tool) | **Version 5 (18 Dec)**: one-minute phone clips; blind search or claimed time (`--claim`). The `/check` page runs a JS port of it (`check-worker.js`, parity tested). See CLAUDE.md "Matching". |
| Fabricate PCB | **Just started**: decisions made, waiting for KiCad install and module photos (section 13). |

---

## 3. Repository map

```
README.md                        public README with dev journal and screenshots
PROJECT.md                       this file
CLAUDE.md                        short rules and orientation for any Claude session (Ibrahim's or Abdullah's)
analysis/ (gridprint_core.py, match.py, hum_test.py, compare.py, extract.py)   audio side; match.py finds when a recording was made
gridprint_station_esp32/         CURRENT station firmware (ESP32)
  gridprint_station_esp32.ino    firmware 2.2.1 (~1,000 lines)
  partitions.csv                 flash layout: two 1.5 MB program slots + 960 KB offline storage
  secrets.example.h              template; the real secrets.h is gitignored
gridprint_station_uno/           old v1 ATmega firmware (isb-02)
gridprint_uplink/                old v1 ESP8266 uplink (isb-02)
server/gridprint_server.py       the whole backend + all pages in ONE file (Python stdlib only)
server/web/                      editable page sources injected into the server file
tools/build_server.py            injects server/web/* into server/gridprint_server.py
tools/wiring/gen_bb.py           generates the isb-01 v2 breadboard diagram (HTML/SVG)
docs/                            README screenshots
```

---

## 4. Station hardware: isb-01 v2 (ESP32, breadboard)

**Nothing at 230 V touches the breadboard.** Mains stops at a boxed 230 V to 12 V AC transformer (reads ~14.2 V AC unloaded).

Signal paths (breadboard rows refer to the 830-point board in `tools/wiring/gen_bb.py`):

- **Cycle pulses (frequency):** transformer A (a5) -> R1 3.3 kOhm (b5 to b10) -> PC817 LED (pin 1 at e10, dot), PC817 pin 2 (e11) -> transformer B (a11). D1 (1N4007) reverse across the LED (stripe on d10, d10 to d11). PC817 pin 4 (collector, f10) -> g10 -> **D27** (internal pull-up). PC817 pin 3 (emitter, f11 -> g11) -> GND.
- **Transformer B must be tied to GND** (jumper c11 -> top minus rail). This was missing on 5 Dec and cost hours: without it the harmonics divider has no return path (frequency still works).
- **Mains wave (harmonics + voltage):** transformer A -> e5 -> a20 -> R2a/R2b/R2c 10 k each (b20-b24, c24-c28, d28-d32) -> e32; R3 1 k from a32 to GND; C1 1 uF electrolytic (minus on e32, plus on f32); R4 10 k f32 to 3V3, R5 10 k f32 to GND (centres the wave at 1.65 V); i32 -> **D34**. Measured: centre 1.65 to 1.68 V, wave ~300 to 345 mV rms at the pin, swing ~1.2 to 2.2 V.
- **Status LEDs:** D25 -> 330 Ohm -> LED A (Wi-Fi) -> GND; D33 -> 330 Ohm -> LED B (setup/update) -> GND (100 Ohm for blue/white LEDs).
- **GPS (NEO-M8 type):** PPS -> D26, GPS TX -> RX2 (GPIO16), GPS RX -> TX2 (GPIO17), VCC -> 3V3, GND.
- **Power:** phone charger -> J5019 module (charger + boost) with an 18650 cell; J5019 OUT (set to 5.0 V) -> ESP32 VIN; C2 470 uF across 5 V. **Rule:** keep J5019 OUT off the rails while the laptop USB is connected (it once flattened the cell to 2.6 V).
- **Breadboard gotcha:** full-size boards often have the power rails **split in the middle**; bridge them.
- **Important open problem:** isb-01's transformer is plugged into a **UPS-backed socket**, so during load-shedding the station measures the home inverter (dead flat 50.046 Hz) instead of the grid. Move the transformer to a **non-UPS** socket; the ESP32 itself should run on its battery/UPS.

---

## 5. Station firmware 2.2.1 (`gridprint_station_esp32.ino`)

Arduino IDE: ESP32 board package **4.0.0**, board "ESP32 Dev Module". `partitions.csv` in the sketch folder overrides the Partition Scheme menu (leave the menu on Huge APP). If upload stalls at "Connecting...", hold BOOT. (On the laptop there is also a harmless leftover `partitions.csv.disabled`.)

### Architecture

- **Core 1:** IRAM interrupts on D27 (every grid cycle, microsecond timestamps; they keep running during flash writes) and D26 (GPS PPS). `measureTask` (priority 3) builds one reading per second, and every 10th second runs the harmonics burst inline. `gpsTask` parses NMEA.
- **Core 0:** `netTask` (uploads, offline storage, Wi-Fi, setup hotspot control, remote updates), `portalTask` (setup web page), `ledTask`.
- Queue between them: 120 readings (2 min).
- Wi-Fi down 10 min and nobody on the hotspot -> restart.

### What it sends (POST `/gridprint/ingest`, headers `X-Station`, `X-Token`, `X-FW`)

- One line per second: `unix_time,frequency_hz,pulses,avg_pulse_width_us,status,d2_low_pct` (status OK / GLITCH / OUTAGE).
- After every power cut longer than 100 ms: `#OUT,unix_last_cycle_before,unix_first_cycle_after` (millisecond-exact, from the interrupt).
- Every 10 s: `#HAR,unix,thd_pct,h2,h3,h4,h5,h6,h7,wave_mv_rms`.
- Online: a packet every 5 s over one kept-alive HTTPS connection. Offline: 10-minute files in flash in a compact binary format, uploaded oldest first when back.

### Harmonics (every 10 s)

Samples D34 at 4 kHz on a fixed time grid for exactly 10 grid cycles (~0.2 s), Hann window, DFT at exact multiples (1 to 15) of the frequency measured that second, takes out the 1.65 V centre using the window sums. Short pauses of the core (~0.7 ms, from Wi-Fi/flash) are filled by straight-line interpolation (tested: THD within 0.1 %); a pause over 2.5 ms skips that measurement. Corrects for the coupling capacitor's high-pass: `C1_UF = 1.0` gives `HP_HZ = 1/(2 pi * 5970 * C1)`. Waves under 50 mV are not sent ("no mains wave on D34, check C1 and the 3 x 10k chain"). Runs inside `measureTask` with ~256 bytes of state (no task or buffer of its own).

### Setup hotspot (replaced Bluetooth in 2.2)

Press **BOOT** (or Wi-Fi fails for 45 s): the station opens Wi-Fi `GridPrint-<station>`, password `gridprint` + `BLE_PIN` from `secrets.h` (e.g. `gridprint4821`). Phones get a captive setup page (or browse to 192.168.4.1): live frequency, THD, Wi-Fi, server, GPS, queue; change Wi-Fi; rename the station (restarts, drops unsent readings so they are not filed under the new name). Uploads keep running the whole time (AP + STA). Closes 5 minutes after the last phone leaves (2 minutes if Wi-Fi works). While a phone is connected it stops retrying the old Wi-Fi (retries make the radio hop channels).

### Remote firmware updates

Upload a `.bin` on the explorer's Admin page. The server reads the version out of the file itself (`GRIDPRINT_FW=<version>;` tag) and offers it in the reply to the station's next upload if the station reports a different version. The station downloads `/gridprint/fw.bin` (token), checks MD5 with `Update.setMD5`, writes the spare slot, restarts. **Trial:** the new version is kept once it uploads successfully after 60 s; if it restarts 3 times without uploading, or Wi-Fi works for 10 minutes without reaching the server, it switches back to the previous slot and marks that version bad. Stations on firmware older than 2.1 send no version and are never offered anything.

**How to do a remote update:** raise `FW_VERSION`, Sketch > Export Compiled Binary, then upload `build/<folder>/gridprint_station_esp32.ino.bin` (not `.merged`, `.bootloader` or `.partitions`) in Admin > Station firmware, pick a station or all, "Upload and roll out". LED B flickers fast while it installs.

### Flash layout (`partitions.csv`, 4 MB)

nvs 0x9000 (20 KB), otadata 0xe000 (8 KB), app0 0x10000 and app1 0x190000 (1.5 MB each; the program is 1.28 MB), spiffs/LittleFS 0x310000 (960 KB, ~16 h offline). No coredump partition (prints a harmless "No core dump partition found" at boot).

### Compact offline format (`GPB1`)

File starts with `GPB1`, then little-endian records: `R` reading (u32 sec, u16 ms, u24 freq x 10000, u16 width, u16 packed = pulses | status<<7 | d2<<9) = 14 bytes; `O` cut (two u32+u16 times) = 13 bytes; `H` harmonics (u32 sec, u16 ms, 7 x u16 in 0.01 %, u16 mV) = 23 bytes. The server's `decode_gpb()` turns them back into the same text lines (round trip tested exact).

### LEDs

- LED A (Wi-Fi): steady = uploading; slow blink = searching for Wi-Fi; double blink = Wi-Fi works but no server for 60 s+.
- LED B: off = normal; slow blink = setup hotspot open; steady = a phone is on it; fast flicker = firmware update (do not unplug).
- Power cut (station on battery): both dark except a short flash every ~5 s.

### Serial status line (every minute)

`# isb-01 | fw 2.2.1 | wifi ok | server ok | setup hotspot off | sent 60 | saved 0 | queue 0 | flash files 0 (944 KB free) | time NTP | gps sats 0 | crystal +0.0 ppm | heap 143100/77812`

---

## 6. Server: `server/gridprint_server.py`

One file, Python standard library only, WSGI (`application`) on PythonAnywhere or standalone. Earlier architecture notes (security, backup detection, insight orb, AI reports, front-end design system) still hold; summary:

- Env vars: `GRIDPRINT_TOKEN`, `GRIDPRINT_DATA`, `GRIDPRINT_AUTH`, `GRIDPRINT_USERS` (PBKDF2 hashes), `GRIDPRINT_INSECURE_COOKIES=1` (local only). On PythonAnywhere these are in the **header** of the WSGI file `/var/www/ibrahimsadat123_pythonanywhere_com_wsgi.py`, followed by the server code. Never copy that header anywhere.
- Accounts: two admins (Ibrahim, Abdullah) and one guest viewer. Earlier passwords and the Gemini key were pasted into a chat once; **whether they were rotated is unknown, ask Ibrahim**.
- Security: PBKDF2, hashed session tokens, HttpOnly/Secure/SameSite cookies, lockouts, same-origin + `X-CSRF` header on POSTs, strict CSP (no inline scripts, SRI-pinned CDN files).

### Data on the server

- `DATA/<station>/<YYYY-MM-DD>.csv` readings (PKT days); `DATA/<station>/cuts.log` exact cuts (deduplicated); `DATA/<station>/harm/<day>.csv` harmonics (`unix,thd,h2..h7,mv`, rows under 50 mV ignored).
- `AUTH/`: sessions, settings, `firmware.bin` + `firmware.json` (current rollout), `firmware_seen.json` (version each station reports), `voltage_cal.json` (volts per mV per station).

### Routes added in this session

- `POST /ingest`: accepts text or `GPB1` binary; reads `X-FW`; stores `#OUT`/`#HAR`; replies `{"ok":true,"stored":n,"fw":{"v","size","md5"}}` (fw only when an update is offered).
- `GET /gridprint/fw.bin` (station token + `X-Station`).
- Admin: `GET /api/admin/firmware`, `POST /api/admin/firmware` (raw .bin body, header `X-Targets: all` or `isb-01,lhr-01`, max 1.5 MB, must start with 0xE9 and contain the tag), `POST /api/admin/firmware/cancel`, `POST /api/admin/calibrate` (`{"station","volts"}`: takes the last ~6 wave readings, stores k = volts / mV).
- `GET /api/range` now also returns `cuts`, `harm` (bucketed THD/h2..h7/mv + stats + `volt` block: k, calibrated, mean/min/max with times, sag_s below 207 V, swell_s above 253 V) and RoCoF stats (`rocof_max`, `rocof_t`, `rocof_fast` = seconds over 0.05 Hz/s; seconds next to cuts/glitches are excluded).
- Leftover from Bluetooth days, now unused: `/gridprint/phone` (Web Bluetooth relay page) and `POST /api/relay`.

### Explorer panels added

Exact cut times in the events table (millisecond durations; sub-second cuts appear as "Short power interruption"); RoCoF rows in stats; **Power quality: harmonics** panel (THD + 3rd/5th/7th chart synced to the frequency chart, 5 % and 8 % guide lines, average/worst/95th percentile); **Mains voltage** panel (230 V, 207/253 V lines, stats, admin calibration box); **Admin > Station firmware** (upload, roll out, per-station versions).

Voltage default factor `VOLT_K_DEFAULT = 0.706` V per mV (estimate from isb-01's transformer). Calibrate once per station with a known reading (UPS/stabiliser display or a plug-in voltage meter is safest; multimeter on AC 750 V range with care).

---

## 7. Deploying the server (how it was done in this session)

The live code is the WSGI file: secret header + server code. **Always back up first.** Method used from a browser session logged into pythonanywhere.com:

1. Fetch the live file: `GET /user/ibrahimsadat123/files/var/www/ibrahimsadat123_pythonanywhere_com_wsgi.py?raw=1` (normalise CRLF to LF).
2. Save a backup with `POST /user/ibrahimsadat123/files/home/ibrahimsadat123/wsgi_backup_<date>_before_<what>.py` (FormData field `new_contents`, header `X-CSRFToken` = the `csrftoken` cookie).
3. Apply exact string replacements generated with `difflib` grouped opcodes against the previous server version (each old chunk must occur exactly once), save the result to the WSGI path the same way, re-fetch and compare.

   Update (11 Dec 2026): the `new_contents` POST now returns 200 without saving, and returns 404 for a new file. What works: the Files page upload form, `POST` to the directory (`/user/ibrahimsadat123/files/home/ibrahimsadat123/` for the backup, `/files/var/www/` for the WSGI file) with FormData fields `csrfmiddlewaretoken` and `file` (a File with the exact filename; it overwrites). Always re-fetch with a cache-buster and compare.
4. Web tab > **Reload** button, wait ~10 s, check `/gridprint`, `/gridprint/api/pulse`, and an authed `/api/range`.

The saved file comes back with CRLF line endings; Python does not care. Backups made on 4 to 6 Dec (later ones are in the changelog): `wsgi_backup_2026-12-04_before_phone.py`, `..._2026-12-05_before_v2p2.py`, `..._before_v2p3.py`, `..._before_ota.py`, `..._before_voltage.py`.

Simple human way: open the WSGI file in the PythonAnywhere editor, keep the header lines, paste the new `server/gridprint_server.py` below, Save, Reload.

Rebuild after editing page sources: `python3 tools/build_server.py` (the committed server file is always the built result; it equals what is live as of this file).

---

## 8. What the data shows (Pakistan, Islamabad, early Dec 2026)

- Frequency swings widely: about 49.39 to 50.63 Hz, often 0.5 Hz within 10 minutes; std ~0.2 Hz.
- Real grid RoCoF is small (max ~0.017 Hz/s). A 0.40 Hz/s spike at 19:07:54 on 5 Dec was the **UPS switching over**, not the grid.
- THD ~3 % at night, ~4.7 % average in the evening (max ~6.6 %); 3rd and 5th harmonics dominate (household electronics plus inverters).
- Voltage (uncalibrated estimate): ~241 V at night, down to ~200 to 212 V in the morning/evening peaks.
- Home UPS/inverter output runs at a dead-flat ~50.045 Hz (crystal); the server's `BackupDetector` marks those spans as "on backup power".

---

## 9. Problems hit and how they were solved (this session)

| Problem | Cause | Fix |
|---|---|---|
| Missing cycles during flash writes | non-IRAM interrupts paused | v2 part 1: IRAM GPIO ISRs (`gpio_install_isr_service(ESP_INTR_FLAG_IRAM)`) |
| Cuts before the clock was set were lost | converted to unix time too early | queue raw timer values, convert in netTask after NTP |
| Fake RoCoF spikes after cuts | partial seconds around cuts | RoCoF skips the first/last second around any cut or glitch |
| Harmonics wave 0 to 1 mV | **transformer B not grounded** (row 11 jumper missing) | added c11 -> GND; two capacitors had been suspected wrongly |
| Station crashed (abort) when a phone connected over Bluetooth | out of memory (BLE + Wi-Fi + HTTPS) | Bluetooth removed in 2.2, replaced by the setup hotspot (heap 66 KB -> 143 KB) |
| Remote-update layout did not fit | program was 2.01 MB with Bluetooth | without Bluetooth 1.28 MB; slots 1.5 MB. **Always check "Sketch uses X bytes" against the slot size** |
| `else` attached to the wrong `if` | bug in the upload path | fixed (printed false "upload failed") |
| Compile error "HarmSums was not declared" | Arduino IDE auto-declares functions at the top | structs used by functions live near the top of the sketch |
| Harmonics skipped due to ~0.7 ms pauses | Wi-Fi/flash freezing core 1 | straight-line fill-in of missed grid points (tested) |
| Split breadboard rails | full-size breadboard | bridge rails; the PCB will use a ground plane |
| Battery flattened to 2.6 V | ESP32 ran from J5019 OUT while on laptop USB | keep OUT off the rails when USB is connected |

---

## 10. Testing tips

- Firmware maths was tested on the host by extracting functions into a C++ harness with stubs (simulated 50.07 Hz wave with known harmonics and pauses); the `GPB1` encoder was round-tripped through the server decoder. No ESP32 toolchain in the cloud workspace: Ibrahim compiles in Arduino IDE.
- Server: run locally with env vars (see the older notes in git history of this file), POST lines to `/gridprint/ingest` with `X-Token`, call `range_query()` directly in Python for quick checks; `node --check` the extracted app JS.
- Meter checks for a new station (DC 20 V range, black on GND): j32 (or across C1) ~1.65 V; e32 ~0 V DC. AC readings under 1 V are meaningless on cheap meters' 200 V range.

---

## 11. Rules that must keep holding

- Never commit or paste: `secrets.h`, the station token, Wi-Fi password, setup PIN, password hashes, the WSGI header, the Gemini key.
- Public pages expose only `/api/pulse`. Keep scripts external (CSP) and CDN files SRI-pinned.
- Back up the WSGI file before every deploy.
- No em-dashes in documents. Commit/push only when Ibrahim asks.
- Before proposing a feature, put cheaper/sturdier alternatives on the table (lesson from Bluetooth vs hotspot).

---

## 12. Open to-dos for isb-01 (priority order)

1. **Move the transformer to a non-UPS socket** (so load-shedding shows as real cuts, not "on backup"). ESP32 stays on battery/UPS.
2. **Battery test** with the 18650 + J5019 during a real cut.
3. **GPS:** press BOOT, open the setup page, read the GPS row. "no data (check wiring)" -> swap TX/RX (GPS TX -> GPIO16), try VCC on 5 V if the module has a regulator. "searching, 0 sats" -> antenna at/outside a window, ceramic side up, u.FL pressed in, allow 15 to 30 min for the first fix.
4. **Calibrate voltage** in the Mains voltage panel with one known reading.
5. **Server small fix:** make RoCoF ignore the seconds next to backup (UPS switch-over) spans.
6. Renew PythonAnywhere before **27 Dec 2026**; confirm whether old passwords/Gemini key were rotated.
7. **Known issue, UNO + ESP8266 timestamps (isb-02, and isb-01 before 5 Dec):** the ESP8266 uplink stamps each serial line when it reads it, so while it is busy sending, lines wait and get stamped late (bursts: 28 Nov, still the UNO build, 780 in 7.5 h). Fix inside the phase-log work (task 3). The ESP32 firmware (isb-01 since 5 Dec) stamps when measured: 6 and 9 Dec have no bursts.
8. Later: `match.py` (Ibrahim types it, pieces given one at a time), a clip-without-power-cut test against a full day, public verify page, light-flicker experiment, move hosting to Hack Club Nest.

---

## 13. In progress: Hack Club Fabricate PCB (funding)

- **Fabricate** (https://fabricate.hackclub.com): "Design any hardware project and we'll pay for it", **up to $500**, ages 13 to 18 **anywhere**, ends **31 Jan 2027**, prizes after building (3D printers, soldering irons). Ibrahim qualifies until he turns 19 (26 Mar 2027). Hack Club programs fund parts **before** buying; they do not reimburse past purchases.
- **Goal:** design a GridPrint station PCB + enclosure, get it funded, build lhr-01 and isb-03 on it.
- **Design decisions made:**
  1. ESP32 DevKit V1 (30-pin, rows 0.9" / 22.86 mm apart) plugs into female headers (no SMD soldering, swappable).
  2. **No 230 V on the PCB.** The transformer stays separate; 12 V AC enters through a 2-pin screw terminal.
  3. J5019 charger/boost and GPS plug into headers; an 18650 holder on the board.
  4. Solid ground plane; transformer B tied to ground in copper (designs out the row 11 bug and split rails).
  5. Labelled test points: 3V3, 5V, GND, D34 wave.
  6. About 80 x 60 mm, 2 layers, JLCPCB.
  7. Same circuit as section 4 (R1 3.3k, PC817, 1N4007, 3 x 10k + 1k divider, 1 uF, 2 x 10k bias, LEDs with 330 Ohm, C2 470 uF).
- **Waiting on Ibrahim:** install **KiCad 9**; sign up on Fabricate and start the project "GridPrint station"; send photos/measurements of the **J5019** (pin labels, board size), the **GPS module** (pin labels) and the transformer's output connection.
- **Next steps for Claude:** KiCad schematic file from the breadboard circuit; BOM with prices for 3 stations (this is also the funding request, aim $300 to $500 incl. a soldering station); then guide the layout in KiCad step by step so the design is genuinely Ibrahim's; then a printable enclosure; then the Fabricate submission with the repo and live data as proof.

---

## 14. Prompt for a new Claude session

> I'm Ibrahim Sadat. Read PROJECT.md in https://github.com/ibrhaimsadat123/gridprint first (or the copy I paste below); it has the full context of my GridPrint project. Keep my rules: no em-dashes in documents, never expose secrets, explain commands step by step, commit and push only when I ask. Let's continue with: <next task, e.g. "the Fabricate PCB schematic" or "GPS on isb-01">.

---

## 15. Working together (Ibrahim + Abdullah, from 10 Dec 2026)

Abdullah Habib (mechanical engineering, enclosure) now works on GridPrint with his own Claude. Claude sessions don't share memory, so **this file and `CLAUDE.md` are the shared memory**. Every session, for either of us, reads both first and keeps them true.

**Who owns what** (the other person asks before changing it):

| Area | Owner |
|---|---|
| `case/`, mechanical | Abdullah |
| `gridprint_station_esp32/` and other firmware, `server/`, `analysis/`, `tools/` | Ibrahim |
| `hardware/` (KiCad, STEP), `BOM.csv`, `JOURNAL.md` (Fabricate) | Ibrahim |
| `PROJECT.md`, `CLAUDE.md`, `README.md` | both |

**Git:** `git pull` before starting. Work on a branch named `<name>/<topic>` (for example `abdullah/case-v2`). Never push straight to `master`; open a pull request and the other person looks at it before merging.

**Fabricate freeze:** until the design review of project 2069 is finished, nobody edits `BOM.csv`, `hardware/`, `case/` or `JOURNAL.md`. `BOM.csv` must keep matching the Fabricate BOM exactly.

**Live systems, one person at a time and announced first:**
- firmware roll-outs to stations (a bad one can take a station offline);
- server deploys to PythonAnywhere (back up the WSGI file first, section 7);
- station isb-01 itself (nobody unplugs, moves or re-sockets it without telling the other).

**Accounts and secrets:** each of us has our own explorer account; passwords are never shared. Secrets (section 0, point 4) are handed over in person, never through Claude, chat or commits.

**Credit:** if Abdullah's work goes into the Fabricate project, it is said in the journal.

## 16. Changelog

One line per important change, newest first: date, who, what.

- 2026-12-18, Ibrahim: merged PR #13 (match.py v5, one-minute clips, claimed-time mode on /check; approved by Abdullah in person) and deployed master 145ad58 to PythonAnywhere; WSGI backup ~/wsgi_backup_2026-12-18_before_pr13.py. Checked: live code = header + master, compiles, `/gridprint`, `/api/pulse`, `/check` 200, served worker is v5 with the 99.80 Hz notch. PR #12 (power-cut guard) is superseded for the verdict; its flat-hum idea can be revisited on top of v5.
- 2026-12-18, Ibrahim: `/check` now runs `match.py` v5 (branch `ibrahim/one-minute`, not deployed). `check-worker.js` is a line-by-line port: whitened one-minute pieces, three line weightings, Windows 99.80 Hz notch, isolation verdict for a blind search (NO VERDICT under 2 h 10 min of usable log), and the claimed-time mode (wrong times = rest of the claimed day plus at least 12 h of other days, else CAN'T CHECK; verdicts MATCH / LIKELY / POSSIBLE / NO EVIDENCE / CLAIM CONTRADICTED / CONFLICT). The page's default is now "Check a time I know" (time prefilled from the file name or saved date, give or take 1, 5 or 30 min); it downloads the claimed day +-3 h plus the same hours on earlier (then later) days until about 12 h of usable wrong-time log. "Search a window" is still there. Also fixed in the worker: log rows with equal timestamps now sort like Python (ties by frequency), which had shifted a few readings. `tools/parity_test.py` rewritten for v5 (blind and claimed, Float32 input like the page): synthetic 9 of 9, real 9 of 9 (a1_0900 claimed MATCH 08:17:05.2 1 in 3,172; ok120 claimed LIKELY 1 in 134; ok300 blind MATCH 1 in 38,522; wrong-day and false claims NO MATCH / NO EVIDENCE). Needs a real-browser check before deploy.
- 2026-12-16, Ibrahim: move to Hack Club Nest started (PythonAnywhere ends 27 Dec). `deploy/nest/` has the setup script, launcher and steps; the server now takes the real client address from X-Forwarded-For when a local proxy (Caddy) forwards the request. Also merged PR #8. Laptop clip WIN_20261215_10_18_30 (23 min, 15 Dec): MATCH at 10:18:30.5 PKT vs file time 10:18:31, 1 in 39 million.
- 2026-12-11, Abdullah: `/check` file-date note compares the file's date with both the start and the end of the matched recording (iPhone dates the start; a1 showed "51 minutes away"). Branch `abdullah/check-file-date`.
- 2026-12-11, Ibrahim: merged PR #7 and deployed 3682c8d; WSGI backup ~/wsgi_backup_2026-12-11_before_pr7.py
- 2026-12-11, Ibrahim: merged PR #9 and deployed master 16dc5d7 (half-second fix; PR #7 MOV audio was already live); WSGI backup ~/wsgi_backup_2026-12-11_before_pr9.py. Checked: live code equals master, `/gridprint` and `/api/pulse` OK, served `check-worker.js` has `READING_LAG`. a1 inverter pieces (20:00, 24:00 over 08:22 to 08:28, UPS inverter at a flat 50.045 Hz still marked OK) both give NO MATCH. Next: task 3 phase-log design doc (Abdullah).
- 2026-12-11, Abdullah: half-second fix: each station reading is the average over the second BEFORE its timestamp (UNO + ESP8266 and ESP32 builds alike), so `match.py` and `check-worker.js` shift readings 0.5 s earlier (`READING_LAG`). UNO path proven by a1 (28 Nov, isb-01 still the UNO build): Ibrahim's 14 pieces went from about 0.5 s late to -0.2..+0.3 s, 12 of 14 found, no verdict changed. ESP32 path: only Karachi so far (1.14 s -> 0.64 s after the laptop clock; the 0.64 s is unexplained). Parity 12 of 12. PR #9.
- 2026-12-11, Abdullah: Task 1 on branch `abdullah/mov-audio`: `/check` reads MP4/MOV by pulling only the AAC frames (`server/web/movaudio.js`, served copy of the tested `docs/handoff/movaudio.js`, built in front of `check.js`), decodes them with WebCodecs and resamples while streaming; no 400 MB limit for MP4/MOV. Tested in Chrome: IMG_0398 loads (0:47), a 550 MB test video loads in 4 s; page-decoded sound gives the same verdicts as `match.py` on the files. `/check` window minimum is now the recording plus 2 h 10 min. `tools/resampler_test.js`. Full a1_quiet acceptance still to run (952 MB file not here).
- 2026-12-11, Ibrahim: merged PR #6 and deployed b323d28; WSGI backup ~/wsgi_backup_2026-12-11_before_pr6.py
- 2026-12-11, Abdullah (fix approved by Ibrahim): short-log false MATCH fixed in `match.py` AND `check-worker.js`: stretches are always 300 s and a verdict needs `MIN_STRETCHES` = 24 (about 2 h of usable log besides the answer), else NO VERDICT. Karachi vs 22 min of 28 Nov was MATCH 1 in 30 million, now NO VERDICT; vs 3 h of 6 Dec MATCH 22:03:32.4; vs 3 h of 9 Dec NO MATCH. `/check` needs the recording length plus 2 h 15 min. Parity test: 16 runs, all agree, incl. real files: a1 piece vs 28 Nov MATCH 08:39:52.5 (1 in 11,000); light video, IMG_0398 and a1 vs wrong days NO MATCH. Laptop clip not run (no file). PR #6.
- 2026-12-11, Abdullah: Task 0 done on branch `abdullah/verdict-port`: `check-worker.js` uses `match.py`'s "1 in N" verdict, `/check` shows the odds, new `tools/parity_test.py`. PR #6.
- 2026-12-10, Ibrahim: merged PRs #1, #2, #3 and deployed `master` (59b71bf) to PythonAnywhere; WSGI backup `~/wsgi_backup_2026-12-10_before_accounts_odds.py`. Handoff for Abdullah: `docs/handoff/2026-12-10-mov-audio-and-ai.md` (verdict port + parity test, iPhone .MOV fix with tested `movaudio.js`, AI features).
- 2026-12-10, Ibrahim: `match.py` verdict is now the chance of a coincidence ("1 in N", look-elsewhere corrected): MATCH better than 1 in 1,000, LIKELY 1 in 100 to 1,000, POSSIBLE 1 in 20 to 100. Replaces the hand-set thresholds and line weighting (and supersedes the two-lines rule in PR #1). 63-case test: no false MATCH/LIKELY, a1 full match better than 1 in a billion. `check-worker.js` must follow. Branch `ibrahim/odds-verdict`.
- 2026-12-10, Ibrahim: accounts. Anyone can sign up at `/register`; the account waits until an admin approves it (explorer > Admin > Accounts: approve, reject, disable, make admin, delete). Everyone can change their own password (Account button). Registered accounts live in `AUTH_DIR/users.json`; built-in ones in the WSGI file still work and can't be changed from the site. Branch `ibrahim/accounts`, not deployed.
- 2026-12-10, Abdullah (approved by Ibrahim): `match.py` now needs 2+ agreeing hum lines for a MATCH (Karachi vs the 28 Nov log was a false MATCH; now POSSIBLE). Re-check the iPhone a1 pieces with it.
- 2026-12-10, Abdullah: recording check page `/check` (browser-only JS port of `match.py`, same two-line rule), new `/api/log` for signed-in users (max 12 h), CSP `worker-src 'self'`; PR #1, deployed before merge (see below).
- 2026-12-10, Abdullah: deployed recording check (/check, PR #1 at 945790f) to PythonAnywhere before merge; this also put earlier `master` server changes live. WSGI backup ~/wsgi_backup_2026-12-10_before_check.py
- 2026-12-10, Abdullah: /check fix: a typed window is no longer overwritten when a file is picked; warns that file dates are often wrong (downloaded, copied, WhatsApp); refuses windows before 27 Nov 2026 (log start). Not deployed yet.
- 2026-12-10, Ibrahim: added `CLAUDE.md` and sections 15 to 16 for working with Abdullah.
- 2026-12-10, Ibrahim: added `analysis/match.py` (predicts the hum from the station log for every start time; real iPhone video a1 matched to within 0.6 s). Masks UPS-inverter stretches and timestamp bursts in the log.
- 2026-12-08, Ibrahim: shipped the PCB design to Hack Club Fabricate (project 2069, under review).
