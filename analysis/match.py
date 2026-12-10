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
#   options:  --harmonics 2,4,6,8   which hum lines to use (x 50 Hz)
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
NOISE_Z = 5.0       # a hum line whose best start time stands out less than this is just noise
# Verdict thresholds, from tests on real station logs (Dec 2026):
#   real iPhone recording a1 (28 Nov), cut into 2-min pieces: true times scored 1.5x to 2.9x
#   over the next best; laptop clips with no hum and recordings from other days: at most 1.3x.
MATCH_Z, MATCH_RATIO = 8.0, 1.5
MAYBE_Z, MAYBE_RATIO = 6.0, 1.25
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
                rows.append((t, f, status == "OK" and 49.0 < f < 51.0))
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

    # Weight each line by its own evidence. A line with no hum in it only has noise peaks
    # (z about 3 to 5 over a few hours of log); a line that carries the hum stands out.
    # Lines that never rise above noise get no say, so they can't drown the one that works.
    peak = {h: zs[h].max() for h in hs}
    w = {h: max(0.0, peak[h] - NOISE_Z) for h in hs}
    if sum(w.values()) == 0:
        w = {h: 1.0 for h in hs}
    norm = np.sqrt(sum(v * v for v in w.values()))
    combined = sum(w[h] * curves[h] for h in hs) / norm        # at 1/FB s steps
    k = len(combined) // FB
    Z = combined.reshape(k, FB).max(axis=1)
    medZ = np.median(Z[ok]); madZ = 1.4826 * np.median(np.abs(Z[ok] - medZ)) + 1e-12
    Z = (Z - medZ) / madZ
    Z[~ok] = 0
    print("Hum lines used:", ", ".join(f"{50 * h} Hz" for h in hs if w[h] > 0 and len(set(w.values())) > 1) or "all (none stood out)")

    best = int(np.argmax(Z))
    lag = best * FB + int(np.argmax(combined[best * FB:(best + 1) * FB]))
    far = np.abs(np.arange(k) - best) > 30
    second = int(np.argmax(np.where(far, Z, -np.inf)))
    z_score, z2 = Z[best], Z[second]
    margin = z_score / max(z2, 1e-6)
    start = sec[0] + lag / FB

    if z_score >= MATCH_Z and margin >= MATCH_RATIO:
        verdict = "MATCH"
    elif z_score >= MAYBE_Z and margin >= MAYBE_RATIO:
        verdict = "POSSIBLE (check by hand)"
    else:
        verdict = "NO MATCH"

    # A real recording's hum shows up on several hum lines that each point at the same second on their own.
    # If only one line carries the "match", it can be a coincidence: call it possible, not certain.
    # Tested (Dec 2026): Karachi recording vs the right log, 100/200/300/400 Hz all agree;
    # vs the 28 Nov log (a false MATCH before this rule, strength 21.6, 1.63x), only 100 Hz points there.
    agree = [h for h in hs if peak[h] >= NOISE_Z and abs(int(np.argmax(zs[h])) - best) <= 2]
    if verdict == "MATCH" and len(agree) < 2:
        verdict = "POSSIBLE (check by hand: only one hum line agrees)"

    # How much of the hum band follows the grid, block by block, at the chosen time
    used = [h for h in hs if w[h] > 0]
    n_blocks = len(lines[hs[0]]) // B
    per_block = np.zeros(n_blocks)
    for h in used:
        z_line = lines[h]; E = Es[h][lag:lag + len(z_line)]
        for b in range(n_blocks):
            seg = z_line[b * B:(b + 1) * B]; e = E[b * B:(b + 1) * B]
            per_block[b] += w[h] * np.abs(np.vdot(seg, e)) ** 2 / (B * (np.sum(np.abs(seg) ** 2) + 1e-20))
    per_block /= sum(w[h] for h in used)

    when = dt.datetime.fromtimestamp(start, PKT)
    print()
    print(f"Verdict:      {verdict}")
    print(f"Started at:   {when:%Y-%m-%d %H:%M:%S}.{int(when.microsecond / 1e5)} PKT  (unix {start:.2f})")
    print(f"Strength:     {z_score:.1f}  (how far above a typical wrong time)")
    print(f"vs next best: {margin:.2f}x  (next best is {dt.datetime.fromtimestamp(sec[0] + second, PKT):%H:%M:%S}, strength {z2:.1f})")
    print(f"Hum lock:     {per_block.mean() * 100:.1f}% of the hum-band sound follows the grid at that time")
    print(f"Agreeing:     {', '.join(f'{50 * h} Hz' for h in agree) or 'none'}  (hum lines whose own best time is within 2 s)")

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
        ax[0].set_ylabel("strength (z)"); ax[0].set_title(f"Every possible start time  ({verdict}, strength {z_score:.1f})")
        ax[1].plot(np.arange(n_blocks) * BLOCK_S, per_block * 100, lw=0.8)
        ax[1].set_xlabel("seconds into the recording"); ax[1].set_ylabel("hum lock %")
        ax[1].set_title("Lock along the recording at the matched time")
        fig.tight_layout(); fig.savefig(a.plot, dpi=120)
        print("Plot saved:", a.plot)


if __name__ == "__main__":
    main()
