# GridPrint: find when a recording was made from the mains hum it picked up
#
# For every possible start time, the station log predicts the exact wobble of each hum line
# (100, 200, 300 ... Hz). We ask how much of the recording that prediction explains.
# Like a GPS receiver looking for a code it already knows, the right start time lights up
# even when the hum is far too faint to measure on its own.
#
# Version 5 (Dec 2026), built so a ONE-MINUTE phone clip gets a confident answer:
#   - each hum line is "whitened": every moment is weighted by 1 / (how loud the band is right then),
#     so speech and bangs don't swamp it; then a whole minute is added up in step (coherently)
#   - score = how much of the line the prediction explains, on a scale that pulls a near-perfect
#     fit away from look-alike times; three ways of weighing the hum lines, the most telling one wins
#   - the fake 99.80 Hz comb that Windows adds to laptop recordings is cut out
#   - verdict ("blind" search): how far the best time stands above the runner-up, compared with how the
#     other top peaks are spaced (an exact test, no extrapolation)
#   - claimed-time mode (--claim): "was it recorded at about this time?" Far less to rule out than a
#     blind search, so 1 minute is enough on a phone. Wrong times elsewhere in the log set the bar.
# Long recordings are cut into one-minute pieces whose scores are added up.
#
# Usage:
#   python match.py VIDEO_OR_AUDIO STATION_LOG.csv [MORE_LOGS.csv ...]
#   options:  --claim "2026-12-18 10:08:48"   claimed start time (PKT); checks it +- --window seconds
#             --window 300                    (default 300 = 5 minutes)
#             --other-days DAY1.csv DAY2.csv  logs of other days, so wrong times add up to 12 h or more
#             --from 2026-11-28T08:00 --to 2026-11-28T14:00   search only this window (PKT)
#             --plot result.png
# Benchmark (bench of 57 one-minute clips x right and wrong days, 18 Dec 2026):
#   blind, phone: right time 30/33, confident 24/33; laptop never confident at 1 minute.
#   claimed time +-5 min, phone: MATCH 29/33. Laptop needs about 2 minutes (claimed) or 4 (blind).
#
# Station logs are the CSVs from the explorer (Export, or /data/<station>/<day>.csv):
#   unix_time,frequency_hz,pulses,avg_pulse_width_us,status[,d2_low_pct]

import argparse
import datetime as dt
import numpy as np
from scipy.fft import next_fast_len, fft, ifft
from gridprint_core import load_audio, FS

FB = 20            # samples per second after shifting each hum line down to 0 Hz
HS = (1, 2, 3, 4, 5, 6, 7, 8)   # hum lines used: h x 50 Hz
CHUNK_S = 60       # seconds added up in step; longer recordings are cut into pieces this long
VERDICTS = [(3.0, "MATCH"),        # -log10 of the chance: better than 1 in 1,000
            (2.0, "LIKELY"),       # better than 1 in 100
            (1.3, "POSSIBLE")]     # better than 1 in 20: check by hand
MIN_LOG_S = 2 * 3600 + 600         # blind search needs about 2 hours of usable log (enough wrong peaks)
PEAK_GAP = 30      # seconds between two "different" candidate times
N_PEAKS = 41       # candidate times used by the blind verdict
MIN_NULL_S = 12 * 3600          # claimed-time mode: wrong-time log needed (seconds), across days
WINDOWS_NOTCH = 99.80              # Hz: Windows audio adds a steady comb at k x 99.80 Hz (k = 1..8)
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
# Same steps as the website (server/web/check-worker.js), so both give the same answer:
# mix the line down to 0 Hz, average 20 samples (8000 -> 400 /s), low-pass FIR, keep every 10th (-> 40 /s).

def _fir(n=201, fc=15.0, fs=400.0):
    m = np.arange(n) - (n - 1) / 2
    h = np.where(m == 0, 2 * fc / fs, np.sin(2 * np.pi * fc / fs * m) / (np.pi * np.where(m == 0, 1, m)))
    h *= 0.54 - 0.46 * np.cos(2 * np.pi * np.arange(n) / (n - 1))
    return h / h.sum()


FIR = _fir()


def clip_line(audio, h, notch=True):
    """Line h (|f| <= 0.7h Hz around h x 50 Hz) at FB samples/s, and the noise power in the bands just
    outside it (per sample, smoothed over 1 s), used to weight each moment."""
    n1 = len(audio) // 20
    t = np.arange(n1 * 20) / FS
    x = audio[:n1 * 20] * np.exp(-2j * np.pi * 50 * h * t)
    x = x.reshape(n1, 20).mean(axis=1)                             # 400 /s
    y = np.convolve(x, FIR, "same")
    n2 = n1 // 10
    z40 = y[5:5 + n2 * 10:10][:n2]                                 # 40 /s
    L = n2
    Z = fft(z40); fz = np.fft.fftfreq(L, 1 / 40)
    if notch:                                                      # Windows comb at k x 99.80 Hz
        for k in range(1, 9):
            off = WINDOWS_NOTCH * k - 50 * h
            if abs(off) < 0.7 * h:
                Z[np.abs(fz - off) < 0.03] = 0
    zin = ifft(np.where(np.abs(fz) <= 0.7 * h, Z, 0))[::2]          # 20 /s
    lo = 0.7 * h + 0.5
    nref = ifft(np.where((np.abs(fz) > lo) & (np.abs(fz) <= lo + 4.0), Z, 0))
    p = np.convolve(np.abs(nref) ** 2, np.ones(40) / 40, "same")[::2]
    n = min(len(zin), len(p))
    return zin[:n], p[:n]


def weights(z, p, floor=0.3):
    """1 / (how loud this moment is): the larger of the in-band power and the neighbouring-band power
    (both smoothed over 1 s). A loud moment counts little, a quiet one a lot."""
    pin = np.convolve(np.abs(z) ** 2, np.ones(FB) / FB, "same")
    q = np.maximum(pin, p * np.median(pin) / max(np.median(p), 1e-30))
    w = 1.0 / np.maximum(q, floor * np.median(q))
    return w / w.mean()


def line_snr(zw, h):
    """How clearly a steady line shows in band h, without the log: best 3-bin peak over the noise bin."""
    N = len(zw)
    S = np.abs(np.fft.fft(zw * np.hanning(N))) ** 2
    S = S[np.abs(np.fft.fftfreq(N, 1 / FB)) <= 0.7 * h]
    return np.convolve(S, np.ones(3), "same").max() / (np.median(S) / np.log(2) + 1e-30)


def log_i0e(x):
    """log(I0(x) * exp(-x)), x >= 0 (Abramowitz & Stegun 9.8.1/9.8.2; same as the website)."""
    x = np.asarray(x, float); out = np.empty_like(x)
    s = x <= 3.75
    t = (x[s] / 3.75) ** 2
    out[s] = np.log(1 + t * (3.5156229 + t * (3.0899424 + t * (1.2067492 + t * (0.2659732 + t * (0.0360768 + t * 0.0045813)))))) - x[s]
    u = 3.75 / x[~s]
    out[~s] = np.log((0.39894228 + u * (0.01328592 + u * (0.00225319 + u * (-0.00157565 + u * (0.00916281 + u * (-0.02057706 + u * (0.02635537 + u * (-0.01647633 + u * 0.00392377))))))))) - 0.5 * np.log(x[~s])
    return out


def rice(T, d):
    """log-likelihood ratio of a hum line of expected strength d against pure noise, given score T."""
    x = 2 * np.sqrt(d * T)
    return log_i0e(x) + x - d


# ---------- every start time: three scores ----------

COMBS = ("mix", "h2", "hw")   # mix: each line counts if it's there; h2: 100 Hz only (laptops); hw: lines weighted by h (phones)


class LogModel:
    """The station log prepared once per search: the predicted hum of every line, in the frequency domain."""

    def __init__(self, sec, freq, valid, n_clip):
        self.sec, self.freq, self.valid = sec, freq, valid
        self.n_fft = next_fast_len(len(sec) * FB + n_clip)
        self.n_lag = len(sec) * FB - n_clip + 1
        self.E = {}

    def line(self, h):
        if h not in self.E:
            E = predicted_hum(self.sec, self.freq, self.valid, h)
            self.E[h] = (fft(E, self.n_fft), fft(np.abs(E) ** 2, self.n_fft))
        return self.E[h]


def chunk_scores(z, w, lsnr, LM, offset):
    """Scores of one piece of the recording (starting `offset` samples in) for every recording start time."""
    N = len(z[HS[0]]); n_lag = LM.n_lag      # N: samples in this piece
    T, G, den = {}, {}, {}
    goodcov = None
    for h in HS:
        EF, E2F = LM.line(h)
        d = ifft(E2F * fft(w[h][::-1], LM.n_fft)).real[N - 1 + offset:N - 1 + offset + n_lag]
        den[h] = np.maximum(d, 1e-3 * N)
        if goodcov is None:
            goodcov = den[h][::7] > 0.7 * N
    if goodcov.sum() < 50:
        return None
    for h in HS:
        EF, _ = LM.line(h)
        tmpl = z[h] * w[h]
        xc = ifft(EF * fft(np.conj(tmpl[::-1]), LM.n_fft))[N - 1 + offset:N - 1 + offset + n_lag]
        t = np.abs(xc) ** 2 / den[h]
        rho2 = np.minimum(t / np.sum(w[h] * np.abs(z[h]) ** 2), 1 - 1e-6)    # share of the line explained
        neff = (1.4 * h / FB) * w[h].sum() ** 2 / np.sum(w[h] ** 2)
        g = -neff * np.log1p(-rho2)                                         # near-perfect fits stand out
        G[h] = g / max(np.median(g[::7][goodcov]) / np.log(2), 1.0)
        T[h] = t / (np.median(t[::7][goodcov]) / np.log(2))                 # ~ Exp(1) at wrong times
    dl = {h: float(np.clip(lsnr[h] - 10.0, 1.0, 60.0)) for h in HS}
    m = np.mean(HS)
    return {"mix": sum(np.logaddexp(np.log(0.5), np.log(0.5) + rice(T[h], dl[h])) for h in HS),
            "h2": T[2],
            "hw": sum(h / m * G[h] for h in HS)}


def score_curves(audio, sec, freq, valid, notch=True):
    """Per-second score curve of each way of weighing the lines (best of the 20 sub-steps in each second),
    for every start time; -inf where the log doesn't cover the recording."""
    lines = {h: clip_line(audio, h, notch) for h in HS}
    N = min(len(lines[h][0]) for h in HS)
    dur = N / FB
    n_chunks = max(1, int(round(dur / CHUNK_S)))
    edges = np.linspace(0, N, n_chunks + 1).astype(int)
    LM = LogModel(sec, freq, valid, N)
    total = {c: np.zeros(LM.n_lag) for c in COMBS}
    for a, b in zip(edges[:-1], edges[1:]):
        z, w, lsnr = {}, {}, {}
        for h in HS:
            zz, pp = lines[h][0][a:b], lines[h][1][a:b]
            z[h], w[h] = zz, weights(zz, pp)
            lsnr[h] = line_snr(zz * np.sqrt(w[h]), h)
        s = chunk_scores(z, w, lsnr, LM, a)
        if s is None:
            continue
        for c in COMBS:
            total[c] += s[c]
    k = LM.n_lag // FB
    n_dur = int(np.ceil(dur))
    cover = np.convolve(valid.astype(float), np.ones(n_dur), "valid")[:k] / n_dur
    ok = cover >= 0.7
    out = {"ok": ok, "dur": dur, "lines": lines, "N": N}
    for c in COMBS:
        A = total[c][:k * FB].reshape(k, FB)
        out[c] = np.where(ok, A.max(1), -np.inf)
        out[c + "_sub"] = A.argmax(1)
    return out


# ---------- how sure: blind search ----------

def top_peaks(S, m, gap=PEAK_GAP):
    """The m best start times at least `gap` seconds apart: values and positions."""
    from scipy.ndimage import maximum_filter1d
    Sf = np.where(np.isfinite(S), S, -1e300)
    mf = maximum_filter1d(Sf, 2 * gap + 1, mode="constant", cval=-1e300)
    cand = np.where((Sf == mf) & np.isfinite(S))[0]
    cand = cand[np.argsort(-Sf[cand], kind="stable")]
    taken = []
    for c in cand:
        if all(abs(c - t) > gap for t in taken):
            taken.append(c)
            if len(taken) >= m:
                break
    return Sf[taken], np.array(taken, int)


def isolation_logp(vals, m=N_PEAKS - 1):
    """-log10 of the chance that the best time stands this far above the runner-up if it were just another
    wrong time. Top peaks of a noise curve have an exponential-type tail: the gaps i*(X_i - X_(i+1)) are
    then independent Exp(beta) (Renyi), so gap_1 / (mean of gaps 2..m) follows F(2, 2(m-1)) exactly."""
    m = min(m, len(vals) - 1)
    if m < 8:
        return 0.0
    i = np.arange(2, m + 1)
    beta = np.mean(i * (vals[1:m] - vals[2:m + 1])) + 1e-12
    n = m - 1
    return float(n * np.log10(1 + (vals[0] - vals[1]) / (n * beta)))


def blind(C, t0):
    """Best start time over the whole log, and how sure (best of the three line weightings, charged x3)."""
    best = None
    for c in COMBS:
        vals, pos = top_peaks(C[c], N_PEAKS)
        if len(pos) == 0:
            continue
        lp = isolation_logp(vals) - np.log10(len(COMBS))
        b = int(pos[0])
        t = t0 + b + C[c + "_sub"][b] / FB
        if best is None or lp > best["logp"]:
            second = t0 + int(pos[1]) if len(pos) > 1 else None
            best = dict(logp=lp, start=t, comb=c, score=float(vals[0]),
                        second=second, second_score=float(vals[1]) if len(vals) > 1 else float("nan"))
    return best


# ---------- how sure: claimed time ----------

def _gpd_fit(ex):
    ex = np.sort(np.asarray(ex, float)); n = len(ex)
    b0 = ex.mean(); b1 = np.sum(ex * np.arange(n) / (n - 1)) / n
    den = b0 - 2 * b1
    if den <= 1e-12:
        return 0.0, max(b0, 1e-9)
    k = b0 / den - 2
    return float(np.clip(-k, -0.5, 0.5)), max(2 * b0 * b1 / den, 1e-9)


def tail_logp(null_peaks, null_seconds, x, n_search, n_exc=100):
    """-log10 P(some wrong time among n_search seconds scores >= x). The rate of wrong-time peaks above x
    comes from the null peaks (generalised Pareto tail above the n_exc-th best)."""
    pk = np.sort(np.asarray(null_peaks, float))[::-1]
    n_exc = min(n_exc, len(pk) - 1)
    if n_exc < 10:
        return 0.0
    u = pk[n_exc]
    if x <= u:
        lam = np.sum(pk >= x) / null_seconds
    else:
        xi, sig = _gpd_fit(pk[:n_exc] - u)
        y = x - u
        if abs(xi) < 1e-6:
            ls = -y / sig
        else:
            zz = 1 + xi * y / sig
            ls = -np.inf if zz <= 0 else -np.log(zz) / xi
        lam = n_exc / null_seconds * np.exp(ls)
    mu = lam * n_search
    if mu > 1e-6:
        return float(-np.log10(max(-np.expm1(-mu), 1e-300)))
    return float(-np.log10(max(mu, 1e-300)))


def claimed(C, t0, t_claim, W, others=()):
    """Best start time inside [claim - W, claim + W] and how unlikely a wrong time would do this well.
    Wrong times: the rest of the claimed day's log (outside the window, +- 60 s) PLUS the whole of every
    other day's log in `others` (score curves of the same recording against other days: it can't be on two
    days). One day alone is not enough: with only the claimed day, a strong phone clip's look-alike stretches
    made 1.7% of false claims reach "1 in 1,000" (bench, 18 Dec). With 3 other 6-hour days it is calibrated."""
    best = None
    for c in COMBS:
        S = C[c]
        ctr = int(round(t_claim - t0))
        lo, hi = max(0, ctr - W), min(len(S), ctr + W + 1)
        if hi <= lo:
            continue
        seg = S[lo:hi]
        if not np.isfinite(seg).any():
            continue
        b = lo + int(np.argmax(seg))
        vals, pos = top_peaks(S, 1500)
        keep = (pos < lo - 60) | (pos > hi + 60)
        nul = [vals[keep]]
        n_null = np.isfinite(S).sum() - np.isfinite(S[max(0, lo - 60):hi + 60]).sum()
        for O in others:
            nul.append(top_peaks(O[c], 1500)[0]); n_null += np.isfinite(O[c]).sum()
        if n_null < MIN_NULL_S:
            continue
        lp = tail_logp(np.concatenate(nul), n_null, S[b], np.isfinite(seg).sum()) - np.log10(len(COMBS))
        if best is None or lp > best["logp"]:
            best = dict(logp=lp, start=t0 + b + C[c + "_sub"][b] / FB, comb=c, score=float(S[b]))
    return best


def tier(logp):
    return next((name for lim, name in VERDICTS if logp >= lim), "NO MATCH")


def odds(logp):
    if logp is None or not np.isfinite(logp):
        return "unknown"
    if logp >= 9:
        return "better than 1 in a billion"
    return f"about 1 in {10 ** max(logp, 0):,.0f}"


def hum_lock(C, sec, freq, valid, start):
    """Share of each line's band that follows the grid at that start time (display only), per 30 s."""
    lag = int(round((start - sec[0]) * FB))
    tr, used = [], []
    B = 30 * FB
    for h in HS:
        z = C["lines"][h][0][:C["N"]]
        E = predicted_hum(sec, freq, valid, h)[lag:lag + len(z)]
        if len(E) < len(z):
            continue
        v = [abs(np.vdot(z[i:i + B], E[i:i + B])) ** 2 / (len(z[i:i + B]) * (np.sum(abs(z[i:i + B]) ** 2) + 1e-20))
             for i in range(0, len(z) - FB, B)]
        tr.append(v)
        if np.mean(v) > 0.05:
            used.append(50 * h)
    return used, np.max(np.array([t[:min(map(len, tr))] for t in tr]), axis=0) if tr else np.array([])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("recording")
    ap.add_argument("logs", nargs="+")
    ap.add_argument("--claim", help='claimed start time, PKT, e.g. "2026-12-18 10:08:48"')
    ap.add_argument("--window", type=int, default=300, help="seconds either side of the claim (default 300)")
    ap.add_argument("--other-days", nargs="*", default=[], metavar="LOG",
                    help="with --claim: logs of OTHER days (wrong times for sure); needed for 12 h of comparison")
    ap.add_argument("--from", dest="t_from")
    ap.add_argument("--to", dest="t_to")
    ap.add_argument("--no-notch", action="store_true", help="keep the 99.80 Hz Windows comb")
    ap.add_argument("--plot")
    a = ap.parse_args()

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
    print("Searching ...")
    C = score_curves(audio, sec, freq, valid, notch=not a.no_notch)
    if C["ok"].sum() < 60:
        raise SystemExit("Less than a minute of usable log covers a recording this long. "
                         "Use a log from when the station was on the real grid.")
    print(f"Start times with a usable log: {C['ok'].sum()} of {len(C['ok'])}")
    t0 = sec[0]
    fmt = lambda t: (lambda w: f"{w:%Y-%m-%d %H:%M:%S}.{int(w.microsecond / 1e5)} PKT")(dt.datetime.fromtimestamp(t, PKT))

    B = blind(C, t0)
    enough = C["ok"].sum() >= MIN_LOG_S
    if a.claim:
        tc = dt.datetime.fromisoformat(a.claim).replace(tzinfo=PKT).timestamp()
        others = []
        for p in a.other_days:
            s2, f2, v2 = load_log([p])
            if len(s2) * FB > len(C["lines"][HS[0]][0]) + FB:
                others.append(score_curves(audio, s2, f2, v2, notch=not a.no_notch))
        R = claimed(C, t0, tc, a.window, others)
        print()
        print(f"Claimed:      {fmt(tc)}  (+- {a.window} s)")
        if R is None:
            print("Verdict:      CAN'T CHECK (no usable station log at the claimed time, or under 12 h of log to compare "
                  "against: add other days with --other-days)")
        else:
            v = tier(R["logp"])
            elsewhere = abs(B["start"] - tc) > a.window + 30
            if v in ("MATCH", "LIKELY") and elsewhere and enough and B["logp"] >= 3:
                v = "CONFLICT (matches at the claimed time AND clearly elsewhere; trust neither)"
            elif v == "NO MATCH" and elsewhere and enough and B["logp"] >= 3:
                v = f"CLAIM CONTRADICTED (it matches at {fmt(B['start'])} instead)"
            elif v == "NO MATCH":
                v = "NO EVIDENCE (this does not mean the claim is false: the hum may be too weak)"
            print(f"Verdict:      {v}")
            print(f"Started at:   {fmt(R['start'])}  (unix {R['start']:.2f}), best inside the claimed window")
            print(f"Coincidence:  {odds(R['logp'])}  (chance that a wrong time in a window this size scores this well)")
        print(f"Blind search: best {fmt(B['start'])}, {tier(B['logp']) if enough else 'no verdict (under 2 h of log)'}, {odds(B['logp'])}")
        start = R["start"] if R else B["start"]
    else:
        v = tier(B["logp"]) if enough else "NO VERDICT (search at least 2 hours of station log)"
        print()
        print(f"Verdict:      {v}")
        print(f"Started at:   {fmt(B['start'])}  (unix {B['start']:.2f})")
        print(f"Coincidence:  {odds(B['logp']) if enough else 'unknown'}  (chance that the best time stands out this much from the runner-up by luck)")
        start = B["start"]
    if B.get("second"):
        print(f"Strength:     {B['score']:.1f}  (next best {B['second_score']:.1f} at {dt.datetime.fromtimestamp(B['second'], PKT):%H:%M:%S})")
    used, trace = hum_lock(C, sec, freq, valid, start)
    print("Hum lines carrying it:", ", ".join(f"{u} Hz" for u in used) or "none clearly")
    if len(trace):
        print(f"Hum lock:     {np.mean(trace) * 100:.1f}% of the best hum line follows the grid at that time")
        print("Lock per 30 s:", " ".join(f"{v * 100:.0f}%" for v in trace))
    if dur < 120:
        print("Tip: phones need about 1 minute; laptops (Windows) about 2 minutes with --claim, 4 minutes blind.")

    if a.plot:
        import matplotlib.pyplot as plt
        S = C[B["comb"]]
        fig, ax = plt.subplots(1, 1, figsize=(11, 4))
        x = [dt.datetime.fromtimestamp(t0 + i, PKT) for i in range(len(S))]
        ax.plot(x, np.where(np.isfinite(S), S, np.nan), lw=0.6)
        ax.axvline(dt.datetime.fromtimestamp(start, PKT), color="r", lw=1)
        ax.set_ylabel("score"); ax.set_title(f"Every possible start time ({B['comb']})")
        fig.tight_layout(); fig.savefig(a.plot, dpi=120)
        print("Plot saved:", a.plot)


if __name__ == "__main__":
    main()
