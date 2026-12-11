# GridPrint: find when a recording was made, even when the hum is buried
#
# Old way (compare.py): measure the hum's frequency in the recording, then slide that
# line along the station log. Fails once speech or noise hides the hum.
#
# This way: for every possible start time, use the station log to predict the hum's
# exact wobble, then ask how much of the recording that prediction explains.
# Like a GPS receiver looking for a code it already knows, the right start time
# lights up even when the hum is far too faint to measure on its own.
#
# Usage:
#   python match.py VIDEO_OR_AUDIO  STATION_LOG.csv [MORE_LOGS.csv ...]
#   options:  --harmonics 1,2,3,4,5,6,7,8   which hum lines to use (x 50 Hz)
#             --from 2026-11-28T08:00 --to 2026-11-28T14:00   search only this window (PKT)
#             --plot result.png
#             --block 16          seconds added up in step (default 16)
#
# Station logs are the CSVs from the explorer (Export, or /data/<station>/<day>.csv):
#   unix_time,frequency_hz,pulses,avg_pulse_width_us,status[,d2_low_pct]

import argparse
import datetime as dt
import numpy as np
from scipy.signal import resample_poly
from scipy.fft import next_fast_len, rfft, irfft, fft, ifft
from gridprint_core import load_audio, FS

FB = 20          # samples per second after shifting each hum line down to 0 Hz
BLOCK_S = 16     # seconds added up "in step". Longer tells similar-looking times apart better,
                 # but needs a log with no timing errors (bursts/gaps are masked out below)
COARSE_BLOCKS = 48  # quietest blocks per hum line used in the search (speed)
# The fit must show the GRID's wobble, not just a steady hum. A recording made across a power cut holds a stretch of
# dead-flat UPS/inverter hum; on a wrong day it can fit a calm stretch near the inverter's frequency (a1 pieces over
# the 28 Nov cut gave false MATCHes that way). So at the chosen time, the hum the grid prediction explains is compared
# with what the best single steady tone explains, in TONE_BLOCK_S blocks (whatever the search's block length: shorter
# blocks hold too little wobble to tell), over the hum lines carrying the fit. Real grid hum: the grid wins clearly
# (a1 piece 1.94, Karachi 1.38). Flat-hum fits on a wrong day: the tone wins (0.59 to 0.62). Below TONE_MIN (the grid
# fitting no better than a steady tone) the verdict is held at POSSIBLE.
TONE_MIN = 1.0
TONE_BLOCK_S = 30
# The verdict is the chance that a start time this good turns up by pure coincidence somewhere in the
# searched log ("1 in N"). Tiers (see "Verdict" in main for how the chance is worked out):
VERDICTS = [(1e-3, "MATCH"),                       # better than 1 in 1,000
            (1e-2, "LIKELY"),                      # 1 in 100 to 1 in 1,000
            (5e-2, "POSSIBLE (check by hand)")]    # 1 in 20 to 1 in 100; otherwise NO MATCH
NULL_WINDOW = 300   # seconds per stretch of wrong times used to measure coincidence (always; never shrunk)
NULL_SKIP = 60      # seconds either side of the best time left out of that measurement
MIN_STRETCHES = 24  # stretches needed to judge coincidence (about 2 hours of usable log). With fewer, the
                    # fit rests on too few maxima: a1 pieces vs 22 min of a wrong day gave 7 false MATCH in 15
# Each station reading is the AVERAGE frequency over the second BEFORE its timestamp: isb-01 (ESP32) counts the
# cycles since the previous reading and stamps when the second ends; isb-02 (UNO) prints at the end of its
# 1-second window and the ESP8266 uplink stamps the line on arrival (a few ms later). So a reading belongs
# half a second before its stamp. Without this, every match came out about 0.5 s late (a1 pieces, UNO build on 28 Nov:
# 0.4 to 0.7 s, never early; after: -0.2 to +0.3 s). ESP32 build: only Karachi checked so far.
# The phase log (task 3) will replace this with exact cycle timing.
READING_LAG = 0.5
PKT = dt.timezone(dt.timedelta(hours=5))


# ---------- station log -> a clean 1-per-second frequency line ----------

def load_log(paths):
    rows = []
    for p in paths:
        with open(p) as fh:
            for line in fh:
                parts = line.strip().split(",")
                try:
                    t, f = float(parts[0]), float(parts[1])
                except (ValueError, IndexError):
                    continue                      # header or broken line
                status = parts[4] if len(parts) > 4 else "OK"
                rows.append((t - READING_LAG, f, status == "OK" and 49.0 < f < 51.0))
    rows.sort()
    t = np.array([r[0] for r in rows]); f = np.array([r[1] for r in rows])
    good = np.array([r[2] for r in rows])

    # Readings held back during a Wi-Fi drop arrive in a burst, all stamped within a few ms.
    # Spread each burst back over the gap before it.
    i = 0
    while i < len(t):
        j = i
        while j + 1 < len(t) and t[j + 1] - t[j] < 0.1:
            j += 1
        if j > i and i > 0:
            k = j - i + 1
            t[i:j + 1] = t[i - 1] + (t[j] - t[i - 1]) * np.arange(1, k + 1) / k
        i = j + 1

    t, f = t[good], f[good]
    sec = np.arange(np.ceil(t[0]), np.floor(t[-1]) + 1)
    freq = np.interp(sec, t, f)
    valid = np.ones(len(sec), bool)
    # no reading within 5 s -> we don't know the grid there
    nearest = np.minimum(np.abs(sec - t[np.clip(np.searchsorted(t, sec), 0, len(t) - 1)]),
                         np.abs(sec - t[np.clip(np.searchsorted(t, sec) - 1, 0, len(t) - 1)]))
    valid &= nearest < 5
    # dead flat for 30 s -> the station is hearing the UPS inverter, not the grid.
    # The inverter holds its frequency to about 0.0002 Hz; the real grid, even on a calm
    # stretch, still wanders by 0.0008 Hz or more (checked on 6, 9 Dec and 28 Nov logs).
    if len(freq) > 30:
        from numpy.lib.stride_tricks import sliding_window_view
        sd = sliding_window_view(freq, 30).std(axis=1)
        flat = np.zeros(len(freq), bool)
        for k in np.where(sd < 0.0006)[0]:
            flat[k:k + 30] = True
        valid &= ~flat
    return sec, freq, valid


def predicted_hum(sec, freq, valid, h):
    """The hum line h*50 Hz as the log says it should look, shifted to 0 Hz, FB samples/s.
    Zero wherever the log can't be trusted, so those times score nothing."""
    tt = sec[0] + np.arange(len(sec) * FB) / FB
    f = np.interp(tt, sec, freq)
    phase = 2 * np.pi * h * np.cumsum(f - 50) / FB
    e = np.exp(1j * phase)
    e[~np.repeat(valid, FB)] = 0
    return e


# ---------- recording -> each hum line shifted to 0 Hz ----------

def hum_line(audio, h):
    t = np.arange(len(audio)) / FS
    z = resample_poly(audio * np.exp(-2j * np.pi * 50 * h * t), 1, FS // FB)
    # keep only where the grid can be: 49.3 to 50.7 Hz -> +-0.7*h Hz
    Z = fft(z); fz = np.fft.fftfreq(len(z), 1 / FB)
    Z[np.abs(fz) > 0.7 * h] = 0
    return ifft(Z)


# ---------- is it the grid, or just a steady hum? ----------

def grid_over_tone(lines, Es, hs, lag, B):
    """Sum over hum lines and blocks of the share of hum the grid prediction explains, divided by the share the best
    single steady tone (in the line's band) explains. Above 1: the recording follows the grid's wobble."""
    g = t = 0.0
    n_fft = 1 << int(np.ceil(np.log2(16 * B)))            # fine frequency steps (same size as check-worker.js)
    for h in hs:
        z = lines[h]; E = Es[h][lag:lag + len(z)]
        band = np.abs(np.fft.fftfreq(n_fft, 1 / FB)) <= 0.7 * h
        for b in range(len(z) // B):
            seg = z[b * B:(b + 1) * B]; en = B * (np.sum(np.abs(seg) ** 2) + 1e-20)
            g += np.abs(np.vdot(seg, E[b * B:(b + 1) * B])) ** 2 / en
            t += np.max(np.abs(np.fft.fft(seg, n_fft)[band]) ** 2) / en
    return g / t if t > 0 else 0.0


# ---------- the search ----------

def block_scores(z, E, blocks, B, EF=None, n_fft=None):
    """For every start offset (in 1/FB s steps), the fraction of each block's energy that the
    predicted hum explains, summed over the chosen blocks."""
    n_lag = len(E) - len(z) + 1
    total = np.zeros(n_lag)
    for b in blocks:
        seg = z[b * B:(b + 1) * B]
        energy = np.sum(np.abs(seg) ** 2) + 1e-20
        S = fft(np.conj(seg[::-1]), n_fft)
        xc = ifft(EF * S)[B - 1 + b * B: B - 1 + b * B + n_lag]   # sum_n E[L+bB+n] conj(seg[n])
        total += np.abs(xc) ** 2 / (B * energy)                  # 0 (nothing) .. 1 (all hum)
    return total


def main():
    global BLOCK_S
    ap = argparse.ArgumentParser()
    ap.add_argument("recording")
    ap.add_argument("logs", nargs="+")
    ap.add_argument("--harmonics", default="1,2,3,4,5,6,7,8")
    ap.add_argument("--from", dest="t_from")
    ap.add_argument("--to", dest="t_to")
    ap.add_argument("--plot")
    ap.add_argument("--block", type=int, default=BLOCK_S, help="seconds added up in step")
    a = ap.parse_args()
    hs = [int(x) for x in a.harmonics.split(",")]

    sec, freq, valid = load_log(a.logs)
    if a.t_from or a.t_to:
        lo = dt.datetime.fromisoformat(a.t_from).replace(tzinfo=PKT).timestamp() if a.t_from else sec[0]
        hi = dt.datetime.fromisoformat(a.t_to).replace(tzinfo=PKT).timestamp() if a.t_to else sec[-1]
        keep = (sec >= lo) & (sec <= hi)
        sec, freq, valid = sec[keep], freq[keep], valid[keep]
    print(f"Station log: {len(sec) / 3600:.1f} h, usable (real grid, no gaps): {valid.mean() * 100:.0f}%")

    audio = load_audio(a.recording)
    dur = len(audio) / FS
    print(f"Recording: {dur:.0f} s")
    if dur < 8:
        raise SystemExit("Too short: need at least 8 seconds of recording.")
    if dur > len(sec) - 10:
        raise SystemExit("The recording is longer than the log window.")

    BLOCK_S = a.block
    if dur < 4 * BLOCK_S:                     # short clip: smaller blocks so there are at least 4
        BLOCK_S = max(2, int(dur // 4))
        print(f"Short recording: using {BLOCK_S} s blocks")
    B = BLOCK_S * FB
    n_dur = int(np.ceil(dur))

    # Search every start time, one hum line (50, 100, 150 ... Hz) at a time.
    # Each line gets its own score curve, turned into "how unusual is this start time"
    # (z: 0 = typical wrong time). Uses the quietest blocks (least speech on top).
    print("Searching ...")
    curves, zs, lines, Es = {}, {}, {}, {}
    ok = None
    for h in hs:
        lines[h] = hum_line(audio, h)
        Es[h] = predicted_hum(sec, freq, valid, h)
        z_line, E = lines[h], Es[h]
        n_blocks = len(z_line) // B
        energy = np.array([np.sum(np.abs(z_line[b * B:(b + 1) * B]) ** 2) for b in range(n_blocks)])
        pick = np.argsort(energy)[:COARSE_BLOCKS]
        n_fft = next_fast_len(len(E) + B)
        c = block_scores(z_line, E, pick, B, fft(E, n_fft), n_fft) / len(pick)
        k = len(c) // FB
        c = c[:k * FB]
        if ok is None:
            # only start times where the log covers (almost) the whole recording can count
            cover = np.convolve(valid.astype(float), np.ones(n_dur), "valid")[:k] / n_dur
            ok = cover >= 0.7
            if ok.sum() < 60:
                raise SystemExit("Less than a minute of usable log covers a recording this long. "
                                 "Use a log from when the station was on the real grid.")
            print(f"Start times with a usable log: {ok.sum()} of {k}")
        per_sec = c.reshape(k, FB).max(axis=1)
        med = np.median(per_sec[ok]); mad = 1.4826 * np.median(np.abs(per_sec[ok] - med)) + 1e-12
        zc = (c - med) / mad
        zc[~np.repeat(ok, FB)] = 0
        curves[h], zs[h] = zc, zc.reshape(k, FB).max(axis=1)

    # Evidence at each start time: add up every hum line at that exact instant (positive part, squared,
    # then square-rooted so it is in z units). One very strong line counts fully; several moderate lines
    # that agree add up; lines with no hum add only a small, steady amount. No line is picked or dropped.
    combined = np.sqrt(sum(np.maximum(curves[h], 0) ** 2 for h in hs))   # at 1/FB s steps
    k = len(combined) // FB
    S = combined[:k * FB].reshape(k, FB).max(axis=1)
    S[~ok] = -np.inf
    best = int(np.argmax(S))
    lag = best * FB + int(np.argmax(combined[best * FB:(best + 1) * FB]))
    start = sec[0] + lag / FB
    far = np.abs(np.arange(k) - best) > 30
    second = int(np.argmax(np.where(far, S, -np.inf)))
    s_best, s2 = S[best], S[second]

    # Verdict: how likely is a score this high at SOME wrong time in this search, by pure chance?
    # Cut the rest of the log into stretches of NULL_WINDOW s and take the best score in each: that is
    # what wrong times reach with this recording and this grid. Fit a Gumbel (the standard law for
    # "best of many") to those, and scale it to the number of stretches searched (the look-elsewhere
    # effect: the more hours you search, the more chances a coincidence gets).
    # Tested Dec 2026 (63 cases): real a1 times came out between 1 in 170 and far beyond 1 in a billion;
    # 45 recordings that can't match (incl. 36 strong-hum a1 pieces against other days) were spread like
    # honest odds, none better than 1 in 45.
    # Stretches are always NULL_WINDOW long, and a verdict needs MIN_STRETCHES of them (Dec 11 fix): with
    # shorter stretches from a short log, a1 pieces vs wrong days gave false MATCHes (7 of 15 at 22 min,
    # 1 of 15 at 1 hour, 0 of 15 at 2 hours). Note: the stretches next to the best time don't count, so
    # an exactly 2 hour log gives 21 and no verdict; it takes about 2 h 15 min plus the recording.
    W = NULL_WINDOW
    maxima = []
    for s0 in range(0, k - W + 1, W):
        if abs(s0 + W / 2 - best) < W / 2 + NULL_SKIP:
            continue
        seg = S[s0:s0 + W]; fin = np.isfinite(seg)
        if fin.mean() > 0.5:
            maxima.append(seg[fin].max())
    if len(maxima) >= MIN_STRETCHES:
        mx = np.array(maxima)
        beta = max(mx.std(ddof=1) * np.sqrt(6) / np.pi, 1e-9); mu = mx.mean() - 0.5772 * beta
        n_windows = ok.sum() / W
        chance = 1 - np.exp(-n_windows * np.exp(-(s_best - mu) / beta))
        chance = float(min(max(chance, 1e-12), 1.0))
    else:
        chance = float("nan")                          # too little log to judge coincidence
    verdict = next((name for lim, name in VERDICTS if chance < lim), "NO MATCH")
    if not np.isfinite(chance):
        verdict = "NO VERDICT (search at least 2 hours of station log)"

    # Which hum lines carry it, and how much of the hum band follows the grid, block by block
    used = [h for h in hs if curves[h][lag] >= 3]
    print("Hum lines carrying it:", ", ".join(f"{50 * h} Hz" for h in used) or "none clearly")
    wl = {h: max(curves[h][lag], 0) for h in hs}
    if not used:
        used, wl = list(hs), {h: 1.0 for h in hs}
    n_blocks = len(lines[hs[0]]) // B
    per_block = np.zeros(n_blocks)
    for h in used:
        z_line = lines[h]; E = Es[h][lag:lag + len(z_line)]
        for b in range(n_blocks):
            seg = z_line[b * B:(b + 1) * B]; e = E[b * B:(b + 1) * B]
            per_block[b] += wl[h] * np.abs(np.vdot(seg, e)) ** 2 / (B * (np.sum(np.abs(seg) ** 2) + 1e-20))
    per_block /= sum(wl[h] for h in used) or 1
    carrying = [h for h in hs if curves[h][lag] >= 3]
    tone = grid_over_tone(lines, Es, carrying, lag, max(2, min(TONE_BLOCK_S, int(dur // 2))) * FB) if carrying else 0.0
    print(f"Grid vs tone: {tone:.2f} (hum explained by the grid / by a steady tone; under {TONE_MIN} holds the verdict at POSSIBLE)")
    if carrying and tone < TONE_MIN and (verdict.startswith("MATCH") or verdict.startswith("LIKELY")):
        verdict = "POSSIBLE (check by hand: a steady hum fits as well as the grid)"
    Z = np.where(np.isfinite(S), S, 0)                 # for the plot

    when = dt.datetime.fromtimestamp(start, PKT)
    print()
    print(f"Verdict:      {verdict}")
    print(f"Started at:   {when:%Y-%m-%d %H:%M:%S}.{int(when.microsecond / 1e5)} PKT  (unix {start:.2f})")
    odds = "unknown" if not np.isfinite(chance) else ("better than 1 in a billion" if chance < 1e-9 else f"about 1 in {1 / chance:,.0f}")
    print(f"Coincidence:  {odds}  (chance that some wrong time in this search scores this well)")
    print(f"Strength:     {s_best:.1f}  (next best {s2:.1f} at {dt.datetime.fromtimestamp(sec[0] + second, PKT):%H:%M:%S})")
    print(f"Hum lock:     {per_block.mean() * 100:.1f}% of the hum-band sound follows the grid at that time")

    # Where in the recording the lock holds. A long stretch that drops to the noise level
    # in the middle of a recording can mean the hum was masked there, or the clip was edited.
    step = max(1, round(30 / BLOCK_S))
    trace = [per_block[i:i + step].mean() for i in range(0, n_blocks, step)]
    print(f"Lock per {step * BLOCK_S} s:", " ".join(f"{v * 100:.0f}%" for v in trace))
    floor = None
    per_sec = Z

    if a.plot:
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(2, 1, figsize=(11, 6))
        x = [dt.datetime.fromtimestamp(sec[0] + i, PKT) for i in range(len(Z))]
        ax[0].plot(x, Z, lw=0.6)
        ax[0].axvline(when, color="r", lw=1)
        ax[0].set_ylabel("strength (z)"); ax[0].set_title(f"Every possible start time  ({verdict}, coincidence {odds})")
        ax[1].plot(np.arange(n_blocks) * BLOCK_S, per_block * 100, lw=0.8)
        ax[1].set_xlabel("seconds into the recording"); ax[1].set_ylabel("hum lock %")
        ax[1].set_title("Lock along the recording at the matched time")
        fig.tight_layout(); fig.savefig(a.plot, dpi=120)
        print("Plot saved:", a.plot)


if __name__ == "__main__":
    main()
