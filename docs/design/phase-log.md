# Phase log: design (task 3)

Abdullah, 11 Dec 2026. Status: design for review; nothing built yet.

## 1. Bottom line

- **The reference is not what limits faint recordings.** The station's one-frequency-per-second log is already accurate enough to predict the hum over 30 s or more, so a finer log won't rescue faint clips much (section 2).
- **A cheaper, measured gain:** longer matching blocks (30 s instead of 16 s). On the a1 piece, the odds go from 1 in 10,821 to 1 in 240,596, and 6 wrong-day runs stay NO MATCH. This needs Ibrahim's larger wrong-day test before it goes in (section 4A).
- **The phase log is still worth a small version, for timing truth rather than sensitivity.** One extra column that gives the exact time of a mains cycle each second would:
  - replace the 0.5 s `READING_LAG` guess with measured timing;
  - explain or remove the 0.64 s left over on Karachi;
  - fix the UNO + ESP8266 late stamps (section 4B and 4C).
- **Storage needs attention whatever we pick:** 3.3 MB per station per day already fills 512 MB in about 2.5 months with two stations (section 4D).

## 2. What limits faint recordings: measurements

**How noisy is the per-second frequency?** isb-01, 9 Dec 20:30 to 23:30 (ESP32 build):
- second-to-second change: sd 3.1 mHz;
- second difference: sd 2.0 mHz, which gives an estimated measurement noise of about **0.8 mHz per reading**.

That noise blurs the predicted phase over a 16 s block by at most 0.02 rad at 50 Hz and 0.16 rad at 400 Hz. The reference keeps **99 to 100% coherence** at every harmonic we use.

**Does the reference hold up over longer stretches?** If it drifted, the "hum lock" would fall as blocks get longer. It doesn't:

| Block length | Strength | Odds | Hum lock |
|---|---|---|---|
| 4 s | 22.1 | 1 in 15 | 35.4% |
| 8 s | 47.2 | 1 in 563 | 33.9% |
| 16 s (now) | 91.6 | 1 in 10,821 | 35.0% |
| 30 s | 159.2 | 1 in 240,596 | 34.8% |

(a1 piece from 37:47 vs isb-01 28 Nov 05:51 to 10:00; the start is 08:39:52.0 at every block length.)

So the predicted hum stays in step with the recording for at least 30 s, even on 28 Nov (UNO build, with bursts). The other 65% of the hum band is noise that doesn't follow the grid. More reference precision can't recover that. Faint clips fail because their hum is weak, not because the reference is blurred.

**Wrong days at 30 s blocks** (must stay NO MATCH):

| Case | 16 s blocks | 30 s blocks |
|---|---|---|
| a1 piece vs 6 Dec | 1 in 1 | 1 in 3 |
| a1 piece vs 9 Dec | 1 in 1 | 1 in 2 |
| Karachi vs 9 Dec | 1 in 4 | 1 in 7 |
| light video vs 6 Dec | 1 in 2 | 1 in 2 |
| light video vs 9 Dec | 1 in 1 | 1 in 2 |
| IMG_0398 vs 6 Dec | 1 in 3 | 1 in 3 |

The right day still matches at both lengths (Karachi vs 6 Dec: better than 1 in a billion).

## 3. What a phase log would and wouldn't fix

**Would fix:**
1. **Absolute timing.** Today each reading is placed 0.5 s before its stamp by assumption (`READING_LAG`). Measured edge times would make it exact to about a millisecond on the ESP32 build.
2. **The ESP32 build's 0.64 s on Karachi.** With edge times we can tell whether that's the laptop or the station.
3. **UNO + ESP8266 late stamps** (isb-02): lines are stamped on arrival, so they're late while the uplink is busy.

**Wouldn't fix:** faint or absent hum in the recording (section 2), or stretches where the station logs the UPS inverter. Moving the transformer off the UPS socket is still to-do #1.

## 4. Proposal, in order

### 4A. Longer blocks (analysis only; next small PR)
- Make `BLOCK_S` 30 s for recordings of 2 minutes or more. Keep the existing rule that shrinks blocks for short clips. Same change in `check-worker.js`, and the parity test must pass.
- **Gate:** Ibrahim's 90 wrong-day searches and the 14 a1 pieces, at 16 s and 30 s. Adopt 30 s only if wrong days stay at 0 MATCH and 0 LIKELY.
- **Cost:** none on the station or server. Search time is about the same, because fewer blocks are added up.

### 4B. Exact-timing column (ESP32 firmware + server + matchers)

**What the station sends:** a 7th CSV column `edge`, the unix time of the **first falling edge** in that reading's window, to the microsecond. The ESP32 already has it: `firstFall` from the IRAM interrupt, turned into real time by `unixAt()`.
- **Format:** an offset from the row's own timestamp, in milliseconds with 3 decimals (for example `-998.214`). That keeps it to 8 or 9 characters.

**Why one column is enough:**
- Consecutive first edges are exactly `n` cycles apart (`n` is the pulse count already in column 3), as long as no cycle was missed.
- So the station sends one exactly timed edge per second plus an exact integer cycle count. That pins the mains phase at one instant every second with no accumulated error.
- Between edges, phase is filled in smoothly from the frequency values. A missed cycle shows up as a mismatch between `n` and the spacing; that second is marked unusable.

**Accuracy:**
- Interrupt timing: a few microseconds.
- Absolute time: whatever the clock is. GPS gives microseconds; NTP gives 1 to 50 ms, still far better than today's ±0.5 s assumption.
- Crystal drift over a 30 s block: under 1 ms.

**Bandwidth:** +9 bytes per reading (about +25%), which is 0.8 kB more per 5-second packet. Negligible on Wi-Fi.

**Storage:** about 3.3 MB going to 4.1 MB per station per day (see 4D).

**Server:**
- `parse_line` accepts 5, 6 or 7 columns; `store` writes the 7th when present.
- `/api/log` and the CSV export pass it through.
- Old rows and isb-02 are unchanged, so it's backward compatible.
- Plus a server test for 5, 6 and 7-column rows and mixed files.

**Matchers:** where a row has `edge`, use the measured edge times for the reference phase. Otherwise fall back to the frequency integral with `READING_LAG`. This goes in `match.py` and `check-worker.js` together, with the parity test extended to logs that have edges.

**Gain to measure:**
- the Karachi-style timing error on new ESP32-era recordings with a trusted start time (a phone video of a clock synced to time.is, or a GPS-synced laptop);
- a1-style odds should stay about the same, which section 2 predicts.

### 4C. UNO + ESP8266 path (isb-02)
- **UNO:** add its own `micros()` time at the end of each window to the printed line.
- **ESP8266:** maps UNO time to unix time with a running "lower envelope" fit. A line is never stamped early, only late (when the uplink is busy), so the earliest arrivals give the true offset and drift. Each line is then stamped from the UNO time, which removes the late-stamp bursts.
- **Note:** the UNO can't be updated remotely. Ibrahim flashes it over USB. Lower priority than 4A and 4B.

### 4D. Storage on PythonAnywhere (needed regardless)
- **Today:** 3.3 MB per station per day (38 bytes per row). Two stations is about 6.6 MB a day, so 512 MB minus the code and backups lasts roughly 2.5 months. With 4B, about 2 months.
- **Proposal:** gzip each finished day file (CSV gzips 5 to 8x). `get_day` reads `.csv.gz` when the plain file is gone, and the WSGI backups get pruned to the last 5.
- **First:** Ibrahim checks current disk use on the PythonAnywhere Files page.

## 5. Decisions for Ibrahim
1. Run the 4A gate test (90 wrong-day searches + 14 pieces at 30 s)? If it passes, I'll make the 4A PR.
2. Build 4B now, or after 4A? It needs a firmware flash on isb-01.
3. 4C: worth doing for isb-02, or retire isb-02 once lhr-01 is up?
4. 4D: current disk use, and OK to gzip old days?
