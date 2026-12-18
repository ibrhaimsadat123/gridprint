# GridPrint: notes for Claude (read this first)

This file is for any Claude session working on GridPrint, for either of us:
**Ibrahim Sadat** (started the project; firmware, server, analysis) and **Abdullah Habib**
(co-builder; mechanical engineering, enclosure). Claude has no memory between our chats
and our two Claudes don't share anything, so this file and `PROJECT.md` are the shared memory.
Read both before doing anything, and keep them true.

## What GridPrint is

GridPrint works out when (and roughly where) an audio or video recording was made from
the hum of the power grid (ENF, electric network frequency). The grid's frequency wanders
around 50 Hz (about 49.4 to 50.6 Hz in Pakistan), the same everywhere on one grid, and
recordings near mains pick up a faint hum at 100, 200, 300 Hz and so on. Our own reference
stations log the real grid frequency every second; matching a recording's hum against that
log gives its start time.

- Repo: https://github.com/ibrhaimsadat123/gridprint
- Site and private explorer: https://ibrahimsadat123.pythonanywhere.com/gridprint
  (only `/api/pulse` is public; logs need a logged-in account)

## Map of the repo

| Path | What it is | Owner |
|---|---|---|
| `PROJECT.md` | Full project state, decisions, to-dos, changelog | both |
| `README.md` | Public overview and how to run things | both |
| `analysis/` | Audio side: `gridprint_core.py`, `match.py` (finds the time), `compare.py`, `extract.py`, `hum_test.py` | Ibrahim |
| `gridprint_station_esp32/` | Station firmware (C++, ESP32), remote updates | Ibrahim |
| `server/` | The website, explorer and API (runs on PythonAnywhere) | Ibrahim |
| `hardware/gridprint-station/` | KiCad PCB, schematic, full-assembly STEP | Ibrahim (person-made) |
| `case/` | Enclosure, CadQuery source (`gridprint_case.py`) | Abdullah |
| `BOM.csv`, `JOURNAL.md` | Hack Club Fabricate bill of materials and build journal | Ibrahim |

"Owner" means: the other person asks before changing it.

## Where things stand (Dec 2026)

- **Stations:** isb-01 (ESP32 on a breadboard, Ibrahim's hostel room, live) and isb-02
  (old Arduino UNO + ESP8266, frequency only). lhr-01 (Lahore) will be the first PCB station.
- **Hack Club Fabricate:** the PCB design (project 2069) is **under review**. Reviewers are
  checking the repo right now. See the freeze rule below.
- **Matching:** `analysis/match.py` (version 5, 18 Dec) predicts the hum from the station log for every possible
  start time and checks the recording against it (like a GPS receiver looking for a known code). Each hum line is
  whitened and a whole minute is added up in step; three ways of weighing the lines, the most telling wins; the
  Windows 99.80 Hz comb is cut out. Two modes, both giving the chance of a coincidence ("1 in N"; MATCH better than
  1 in 1,000, LIKELY 1 in 100, POSSIBLE 1 in 20):
  - **blind search** (no time known): how far the best time stands above the runner-up compared with the other top
    peaks. Needs about 2 h 10 min of usable log (`MIN_LOG_S`), else NO VERDICT. Phone: about 1 minute; laptop: about 4.
  - **claimed time** (`--claim`, +- `--window`, default 5 min): the best fit inside the window against wrong times
    elsewhere (rest of the claimed day plus `--other-days`, at least 12 h in all, `MIN_NULL_S`, else CAN'T CHECK).
    Verdicts also NO EVIDENCE (does NOT mean the claim is false), CLAIM CONTRADICTED (it clearly matches another
    time) and CONFLICT (matches both). Phone: about 1 minute; laptop: about 2.
- **Recording check page:** `/check` on the server (signed-in users) runs a JavaScript port of
  `match.py` v5 in the browser (`server/web/check-worker.js`); the file is never uploaded. Keep the
  two in step: a change to the matching in one belongs in the other, and `tools/parity_test.py --synthetic`
  (plus the real-file cases in its docstring) must still pass. Default mode is "Check a time I know" (claimed
  time, prefilled from the file name or date); it downloads the claimed day +-3 h and the same hours on other
  days until about 12 h of usable log. "Search a window" (blind, 2.5 to 12 h) is the other mode.
  MP4/MOV files are read with `server/web/movaudio.js` (AAC frames only) and WebCodecs; other formats
  with `decodeAudioData` (400 MB limit). `node tools/resampler_test.js` checks the streaming resampler.
- **Accounts:** people sign up at `/register` and wait for an admin to approve them in the explorer
  (Admin > Accounts). Built-in accounts in the WSGI file can't be changed from the site.
- **Open handoff for Abdullah's Claude:** `docs/handoff/2026-12-10-mov-audio-and-ai.md` (port the
  "1 in N" verdict to `check-worker.js` with a parity test, fix iPhone .MOV on `/check` with the tested
  `docs/handoff/movaudio.js`, AI features). Start there.
- **Known limits:** many recordings carry no hum at all (for example a laptop on battery in a
  quiet room). "No hum" means "can't tell", never "fake".
- **Open station issue:** isb-01's transformer is on a UPS socket, so during power cuts it
  logs the inverter (dead flat, about 50.04 Hz) instead of the grid. `match.py` masks those
  stretches. Moving the transformer to a non-UPS socket is to-do #1 in `PROJECT.md`.

## Rules (both of us, every session)

1. **Never commit, push, deploy or roll out firmware unless the person in this chat asks.**
2. **Secrets never go in chat, files or commits:** `secrets.h`, the station token, Wi-Fi
   password, setup PIN, the PythonAnywhere WSGI file, password hashes, API keys (Gemini).
   If one is needed, the person hands it over directly, not through Claude.
3. **Git:** run `git pull` first. Work on a branch named `<name>/<topic>`
   (for example `abdullah/case-v2`). Never push to `master`; open a pull request and the
   other person looks at it before it is merged.
4. **Fabricate freeze:** until the design review is finished, do not edit `BOM.csv`,
   `hardware/`, `case/` or `JOURNAL.md`. `BOM.csv` must keep matching the Fabricate BOM exactly.
5. **Person-made design:** schematic, PCB placement and routing are done by a person.
   Claude can review and advise, not draw them.
6. **Live systems, one person at a time, announced first:**
   - Firmware roll-outs to stations (a bad one can take a station offline).
   - Server deploys to PythonAnywhere (back up the WSGI file before every deploy).
   - Station isb-01 itself (nobody unplugs, moves or re-sockets it without telling the other).
7. **Honest credit:** if Abdullah's work goes into the Fabricate project, say so in the journal.
8. **Writing style:** no em dashes in any document.

## How to leave things for the next session

When something important changes (a decision, a fix, a new result, a to-do done), add one
line to the **Changelog** in `PROJECT.md`:

```
- 2026-12-10, Abdullah: case v2 lid with snap fit, branch abdullah/case-v2 (PR open)
```

Keep `PROJECT.md` true rather than long: update the status section instead of piling on.
