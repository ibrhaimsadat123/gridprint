// GridPrint recording check: the matcher, run in a Web Worker so the page stays responsive.
// A JavaScript port of analysis/match.py version 5 (same steps, same numbers, same verdicts).
// tools/parity_test.py runs both on the same input and fails if they disagree. The recording never leaves the browser.
//
//   in : {audio: Float32Array (mono, 8000 samples/s), csv: station log text of the day to search,
//         from, to (unix s, optional: trim that log),
//         claim (unix s of the claimed start, or null for a blind search), window (s either side of the claim, default 300),
//         otherCsvs: [log text of OTHER days] (claimed mode: wrong times for sure, so the bar is set by 12 h or more)}
//   out: progress messages, then {type:'done', result} or {type:'error', message}
'use strict';

const FS = 8000, FB = 20;                 // input rate; samples per second after shifting each hum line to 0 Hz
const HS = [1, 2, 3, 4, 5, 6, 7, 8];      // hum lines used: h x 50 Hz
const CHUNK_S = 60;                       // seconds added up in step; longer recordings are cut into pieces this long
const VERDICTS = [[3.0, 'MATCH'], [2.0, 'LIKELY'], [1.3, 'POSSIBLE']];   // -log10 of the chance of a coincidence
const MIN_LOG_S = 2 * 3600 + 600;         // blind search needs about 2 h of usable log
const PEAK_GAP = 30, N_PEAKS = 41;        // seconds between two "different" candidate times; candidates for the blind verdict
const MIN_NULL_S = 12 * 3600;             // claimed-time mode: wrong-time log needed (seconds), across days
const WINDOWS_NOTCH = 99.80;              // Hz: Windows audio adds a steady comb at k x 99.80 Hz
const READING_LAG = 0.5;                  // each reading is the average over the second BEFORE its timestamp (match.py)
const COMBS = ['mix', 'h2', 'hw'];        // three ways of weighing the hum lines, as in match.py
const LN2 = Math.log(2);

// ---------- FFT: iterative radix-2 for powers of 2, Bluestein for any other length (match.py uses exact lengths) ----------
// per length: bit-reversal table and one contiguous twiddle table per stage (entries half..2*half-1 for a stage of size 2*half)
const plans = new Map();
function plan(n) {
  let p = plans.get(n);
  if (!p) {
    const rev = new Uint32Array(n);
    for (let i = 1, j = 0; i < n; i++) { let bit = n >> 1; for (; j & bit; bit >>= 1) j ^= bit; j ^= bit; rev[i] = j; }
    const c = new Float64Array(n), s = new Float64Array(n);
    for (let half = 1; half < n; half <<= 1) for (let k = 0; k < half; k++) { const a = Math.PI * k / half; c[half + k] = Math.cos(a); s[half + k] = -Math.sin(a); }
    if (plans.size > 4) plans.clear();
    p = { rev, c, s };
    plans.set(n, p);
  }
  return p;
}
function fft(re, im, inverse) {
  const n = re.length, { rev, c, s } = plan(n);
  for (let i = 1; i < n; i++) { const j = rev[i]; if (i < j) { let t = re[i]; re[i] = re[j]; re[j] = t; t = im[i]; im[i] = im[j]; im[j] = t; } }
  const sg = inverse ? -1 : 1;
  for (let half = 1; half < n; half <<= 1) {
    const len = half << 1;
    for (let i = 0; i < n; i += len) {
      for (let k = 0; k < half; k++) {
        const wr = c[half + k], wi = sg * s[half + k], a = i + k, b = a + half;
        const xr = re[b] * wr - im[b] * wi, xi = re[b] * wi + im[b] * wr;
        re[b] = re[a] - xr; im[b] = im[a] - xi; re[a] += xr; im[a] += xi;
      }
    }
  }
  if (inverse) { const q = 1 / n; for (let i = 0; i < n; i++) { re[i] *= q; im[i] *= q; } }
}
const pow2 = n => { let p = 1; while (p < n) p <<= 1; return p; };
const bsCache = new Map();
function chirp(n, inverse) {
  const key = n + (inverse ? 'i' : 'f');
  let c = bsCache.get(key);
  if (!c) {
    const M = pow2(2 * n - 1), wr = new Float64Array(n), wi = new Float64Array(n), br = new Float64Array(M), bi = new Float64Array(M);
    const sg = inverse ? 1 : -1;
    for (let k = 0; k < n; k++) {
      const a = Math.PI * ((k * k) % (2 * n)) / n;          // k^2 mod 2n keeps the angle exact for long inputs
      wr[k] = Math.cos(a); wi[k] = sg * Math.sin(a);
    }
    for (let k = 0; k < n; k++) { br[k] = wr[k]; bi[k] = -wi[k]; if (k) { br[M - k] = wr[k]; bi[M - k] = -wi[k]; } }
    fft(br, bi, false);
    if (bsCache.size > 6) bsCache.clear();
    c = { M, wr, wi, br, bi };
    bsCache.set(key, c);
  }
  return c;
}
// DFT of any length, like numpy/scipy fft/ifft (inverse divides by n). Returns new arrays.
function dft(re, im, inverse) {
  const n = re.length;
  if ((n & (n - 1)) === 0) { const r = Float64Array.from(re), i = Float64Array.from(im); fft(r, i, inverse); return { re: r, im: i }; }
  const { M, wr, wi, br, bi } = chirp(n, inverse);
  const ar = new Float64Array(M), ai = new Float64Array(M);
  for (let k = 0; k < n; k++) { ar[k] = re[k] * wr[k] - im[k] * wi[k]; ai[k] = re[k] * wi[k] + im[k] * wr[k]; }
  fft(ar, ai, false);
  for (let k = 0; k < M; k++) { const r = ar[k] * br[k] - ai[k] * bi[k]; ai[k] = ar[k] * bi[k] + ai[k] * br[k]; ar[k] = r; }
  fft(ar, ai, true);
  const or = new Float64Array(n), oi = new Float64Array(n), s = inverse ? 1 / n : 1;
  for (let k = 0; k < n; k++) { or[k] = (ar[k] * wr[k] - ai[k] * wi[k]) * s; oi[k] = (ar[k] * wi[k] + ai[k] * wr[k]) * s; }
  return { re: or, im: oi };
}
// numpy.fft.fftfreq(n, d), computed the same way so band edges fall on the same bins
function fftfreq(n, d) {
  const val = 1.0 / (n * d), N = Math.floor((n - 1) / 2) + 1, f = new Float64Array(n);
  for (let k = 0; k < n; k++) f[k] = (k < N ? k : k - n) * val;
  return f;
}

// ---------- small numpy helpers ----------
function median(a) { const s = Float64Array.from(a).sort(); const m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; }
const roundHalfEven = x => { const r = Math.round(x); return Math.abs(x - Math.trunc(x)) === 0.5 ? 2 * Math.round(x / 2) : r; };
function boxSame(a, M, scale) {           // numpy.convolve(a, ones(M) * scale, "same"), summed directly like numpy
  const n = a.length, out = new Float64Array(n), lo = Math.floor((M - 1) / 2);
  for (let i = 0; i < n; i++) {
    const j0 = Math.max(0, i + lo - M + 1), j1 = Math.min(n - 1, i + lo);
    let s = 0; for (let j = j0; j <= j1; j++) s += a[j] * scale;
    out[i] = s;
  }
  return out;
}
const logaddexp = (x, y) => { const t = x - y; return t > 0 ? x + Math.log1p(Math.exp(-t)) : y + Math.log1p(Math.exp(t)); };

// ---------- station log -> a clean 1-per-second frequency line (match.py load_log) ----------
function loadLog(csv, from, to) {
  const rows = [];
  for (const line of csv.split('\n')) {
    const p = line.trim().split(',');
    const t = parseFloat(p[0]), f = parseFloat(p[1]);
    if (!isFinite(t) || !isFinite(f)) continue;            // header or broken line
    const status = p.length > 4 ? p[4] : 'OK';
    rows.push([t - READING_LAG, f, status === 'OK' && f > 49 && f < 51]);
  }
  rows.sort((a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]);   // like Python's tuple sort (ties: frequency, then usable)
  if (rows.length < 2) throw new Error('The station log for that window is empty.');
  const t = rows.map(r => r[0]);
  // readings held back during a Wi-Fi drop arrive in a burst; spread each burst back over the gap before it
  for (let i = 0; i < t.length;) {
    let j = i;
    while (j + 1 < t.length && t[j + 1] - t[j] < 0.1) j++;
    if (j > i && i > 0) { const k = j - i + 1, a = t[i - 1], b = t[j]; for (let m = 0; m < k; m++) t[i + m] = a + (b - a) * (m + 1) / k; }
    i = j + 1;
  }
  const gt = [], gf = [];
  rows.forEach((r, i) => { if (r[2]) { gt.push(t[i]); gf.push(r[1]); } });
  if (gt.length < 60) throw new Error('Less than a minute of usable station readings in that window.');
  let s0 = Math.ceil(gt[0]), s1 = Math.floor(gt[gt.length - 1]);
  if (from != null) s0 = Math.max(s0, Math.ceil(from));
  if (to != null) s1 = Math.min(s1, Math.floor(to));
  const n = s1 - s0 + 1;
  if (n < 60) throw new Error('The station log does not cover that window.');
  const freq = new Float64Array(n), valid = new Uint8Array(n);
  let j = 0;
  for (let i = 0; i < n; i++) {
    const s = s0 + i;
    while (j + 1 < gt.length && gt[j + 1] <= s) j++;
    const k = Math.min(j + 1, gt.length - 1);
    if (s <= gt[0]) freq[i] = gf[0];
    else if (s >= gt[gt.length - 1]) freq[i] = gf[gt.length - 1];
    else freq[i] = gf[j] + (gf[k] - gf[j]) * (s - gt[j]) / ((gt[k] - gt[j]) || 1);
    valid[i] = Math.min(Math.abs(s - gt[j]), Math.abs(gt[k] - s)) < 5 ? 1 : 0;   // no reading within 5 s: unknown
  }
  // dead flat for 30 s: the station is hearing a UPS inverter, not the grid
  if (n > 30) {
    let sum = 0, sq = 0;
    const flat = new Uint8Array(n);
    for (let i = 0; i < n; i++) {
      sum += freq[i]; sq += freq[i] * freq[i];
      if (i >= 30) { sum -= freq[i - 30]; sq -= freq[i - 30] * freq[i - 30]; }
      if (i >= 29) { const m = sum / 30, sd = Math.sqrt(Math.max(0, sq / 30 - m * m)); if (sd < 0.0006) for (let q = i - 29; q <= i; q++) flat[q] = 1; }
    }
    for (let i = 0; i < n; i++) if (flat[i]) valid[i] = 0;
  }
  return { s0, n, freq, valid };
}

// ---------- the hum line h*50 Hz as the log predicts it, shifted to 0 Hz (match.py predicted_hum) ----------
// Writes samples [from, from + re.length) (or up to the log's end) into re/im; zero where the log can't be trusted.
function predictedHumInto(log, h, re, im, from) {
  const L = log.n * FB, end = Math.min(L, from + re.length);
  let ph = 0;
  for (let i = 0; i < end; i++) {
    const x = i / FB, a = Math.min(Math.floor(x), log.n - 1), b = Math.min(a + 1, log.n - 1);
    const f = log.freq[a] + (log.freq[b] - log.freq[a]) * (x - a);
    ph += 2 * Math.PI * h * (f - 50) / FB;
    if (i >= from && log.valid[Math.floor(i / FB)]) { re[i - from] = Math.cos(ph); im[i - from] = Math.sin(ph); }
  }
  return end - from;
}
function predictedHum(log, h) {
  const L = log.n * FB, re = new Float64Array(L), im = new Float64Array(L);
  predictedHumInto(log, h, re, im, 0);
  return { re, im };
}

// ---------- recording -> each hum line shifted to 0 Hz (match.py clip_line) ----------
const FIR = (() => {                                   // low-pass at 400 samples/s, cut-off 15 Hz, 201 taps (Hamming)
  const N = 201, fc = 15.0, fs = 400.0, h = new Float64Array(N); let s = 0;
  for (let i = 0; i < N; i++) {
    const m = i - (N - 1) / 2;
    h[i] = (m === 0 ? 2 * fc / fs : Math.sin(2 * Math.PI * fc / fs * m) / (Math.PI * m)) * (0.54 - 0.46 * Math.cos(2 * Math.PI * i / (N - 1)));
  }
  for (let i = 0; i < N; i++) s += h[i];
  for (let i = 0; i < N; i++) h[i] /= s;
  return h;
})();
// Line h (|f| <= 0.7h Hz around h x 50 Hz) at FB samples/s, and the noise power just outside it (smoothed over 1 s).
function clipLine(audio, h, notch) {
  const n1 = Math.floor(audio.length / 20);
  const cr = new Float64Array(160), ci = new Float64Array(160);   // 50h Hz at 8000/s repeats every 160 samples
  for (let m = 0; m < 160; m++) { const a = -2 * Math.PI * 50 * h * (m / FS); cr[m] = Math.cos(a); ci[m] = Math.sin(a); }
  const xr = new Float64Array(n1), xi = new Float64Array(n1);
  for (let k = 0, idx = 0; k < n1; k++) {                // mix down, then average 20 samples -> 400 /s
    let sr = 0, si = 0;
    for (let q = 0; q < 20; q++, idx++) { const a = audio[idx], m = idx % 160; sr += a * cr[m]; si += a * ci[m]; }
    xr[k] = sr / 20; xi[k] = si / 20;
  }
  const n2 = Math.floor(n1 / 10), half = (FIR.length - 1) / 2;
  const zr = new Float64Array(n2), zi = new Float64Array(n2);
  for (let k = 0; k < n2; k++) {                          // FIR low-pass ("same"), keep samples 5, 15, 25 ... -> 40 /s
    const c = 5 + 10 * k; let sr = 0, si = 0;
    for (let q = 0; q < FIR.length; q++) { const p = c + half - q; if (p >= 0 && p < n1) { sr += FIR[q] * xr[p]; si += FIR[q] * xi[p]; } }
    zr[k] = sr; zi[k] = si;
  }
  const L = n2, Z = dft(zr, zi, false), fz = fftfreq(L, 1 / 40);
  if (notch) {                                            // Windows comb at k x 99.80 Hz
    for (let k = 1; k < 9; k++) {
      const off = WINDOWS_NOTCH * k - 50 * h;
      if (Math.abs(off) < 0.7 * h) for (let q = 0; q < L; q++) if (Math.abs(fz[q] - off) < 0.03) { Z.re[q] = 0; Z.im[q] = 0; }
    }
  }
  const ir = new Float64Array(L), ii = new Float64Array(L), nr = new Float64Array(L), ni = new Float64Array(L);
  const lo = 0.7 * h + 0.5;
  for (let q = 0; q < L; q++) {
    const a = Math.abs(fz[q]);
    if (a <= 0.7 * h) { ir[q] = Z.re[q]; ii[q] = Z.im[q]; }
    if (a > lo && a <= lo + 4.0) { nr[q] = Z.re[q]; ni[q] = Z.im[q]; }
  }
  const zin = dft(ir, ii, true), nref = dft(nr, ni, true);
  const pw = new Float64Array(L);
  for (let q = 0; q < L; q++) pw[q] = nref.re[q] ** 2 + nref.im[q] ** 2;
  const ps = boxSame(pw, 40, 1 / 40);
  const n = Math.ceil(L / 2), re = new Float64Array(n), im = new Float64Array(n), p = new Float64Array(n);
  for (let q = 0; q < n; q++) { re[q] = zin.re[2 * q]; im[q] = zin.im[2 * q]; p[q] = ps[2 * q]; }   // 20 /s
  return { re, im, p, n };
}

// 1 / (how loud this moment is), as in match.py weights
function weights(zr, zi, p, floor = 0.3) {
  const n = zr.length, a2 = new Float64Array(n);
  for (let i = 0; i < n; i++) a2[i] = zr[i] * zr[i] + zi[i] * zi[i];
  const pin = boxSame(a2, FB, 1 / FB);
  const mpin = median(pin), mp = Math.max(median(p), 1e-30), q = new Float64Array(n);
  for (let i = 0; i < n; i++) q[i] = Math.max(pin[i], p[i] * mpin / mp);
  const fl = floor * median(q), w = new Float64Array(n);
  let s = 0;
  for (let i = 0; i < n; i++) { w[i] = 1.0 / Math.max(q[i], fl); s += w[i]; }
  const mean = s / n;
  for (let i = 0; i < n; i++) w[i] /= mean;
  return w;
}

// how clearly a steady line shows in band h, without the log (match.py line_snr)
function lineSnr(zr, zi, w, h) {
  const N = zr.length, ar = new Float64Array(N), ai = new Float64Array(N);
  for (let i = 0; i < N; i++) {
    const hn = 0.5 - 0.5 * Math.cos(2.0 * Math.PI * i / (N - 1)), sw = Math.sqrt(w[i]);
    ar[i] = zr[i] * sw * hn; ai[i] = zi[i] * sw * hn;
  }
  const F = dft(ar, ai, false), f = fftfreq(N, 1 / FB), S = [];
  for (let k = 0; k < N; k++) if (Math.abs(f[k]) <= 0.7 * h) S.push(F.re[k] ** 2 + F.im[k] ** 2);
  let mx = -Infinity;
  for (let i = 0; i < S.length; i++) { const v = (i > 0 ? S[i - 1] : 0) + S[i] + (i + 1 < S.length ? S[i + 1] : 0); if (v > mx) mx = v; }
  return mx / (median(S) / LN2 + 1e-30);
}

// log(I0(x) * exp(-x)), x >= 0 (Abramowitz & Stegun 9.8.1/9.8.2; same as match.py)
function logI0e(x) {
  if (x <= 3.75) {
    const t = (x / 3.75) ** 2;
    return Math.log(1 + t * (3.5156229 + t * (3.0899424 + t * (1.2067492 + t * (0.2659732 + t * (0.0360768 + t * 0.0045813)))))) - x;
  }
  const u = 3.75 / x;
  return Math.log(0.39894228 + u * (0.01328592 + u * (0.00225319 + u * (-0.00157565 + u * (0.00916281 + u * (-0.02057706 + u * (0.02635537 + u * (-0.01647633 + u * 0.00392377)))))))) - 0.5 * Math.log(x);
}
function rice(T, d) { const x = 2 * Math.sqrt(d * T); return logI0e(x) + x - d; }

// ---------- every start time: three scores (match.py LogModel, chunk_scores, score_curves) ----------
// The recording's lines are cut into ~60 s pieces once (prepare); each log is then scored against them.
function prepare(audio, notch) {
  const lines = {};
  for (const h of HS) lines[h] = clipLine(audio, h, notch);
  const N = Math.min(...HS.map(h => lines[h].n)), dur = N / FB;
  const nChunks = Math.max(1, roundHalfEven(dur / CHUNK_S));
  const edges = [];
  for (let i = 0; i < nChunks; i++) edges.push(Math.trunc(i * (N / nChunks)));
  edges.push(N);
  const chunks = [];
  for (let c = 0; c < nChunks; c++) {
    const a = edges[c], b = edges[c + 1], ch = { a, n: b - a, z: {}, w: {}, dl: {} };
    for (const h of HS) {
      const zr = lines[h].re.slice(a, b), zi = lines[h].im.slice(a, b), w = weights(zr, zi, lines[h].p.slice(a, b));
      ch.z[h] = { re: zr, im: zi }; ch.w[h] = w;
      ch.dl[h] = Math.min(Math.max(lineSnr(zr, zi, w, h) - 10.0, 1.0), 60.0);
    }
    chunks.push(ch);
  }
  return { lines, N, dur, chunks };
}

function scoreCurves(rec, log, onProgress) {
  const N = rec.N, nE = log.n * FB, nfft = pow2(nE + N), nLag = nE - N + 1;
  const total = { mix: new Float64Array(nLag), h2: new Float64Array(nLag), hw: new Float64Array(nLag) };
  // |E|^2 is the same for every line: 1 where the log is usable, else 0
  const E2r = new Float64Array(nfft), E2i = new Float64Array(nfft);
  for (let i = 0; i < nE; i++) E2r[i] = log.valid[Math.floor(i / FB)];
  fft(E2r, E2i, false);
  const ER = new Float64Array(nfft), EI = new Float64Array(nfft), Ar = new Float64Array(nfft), Ai = new Float64Array(nfft);
  const den = new Float64Array(nLag), t = new Float64Array(nLag), g = new Float64Array(nLag);
  const skip = rec.chunks.map(() => false), goodcov = rec.chunks.map(() => null);
  const m = HS.reduce((a, b) => a + b, 0) / HS.length;
  HS.forEach((h, hi) => {
    if (onProgress) onProgress(hi / HS.length, h);
    ER.fill(0); EI.fill(0);
    predictedHumInto(log, h, ER, EI, 0);
    fft(ER, EI, false);
    rec.chunks.forEach((ch, ci) => {
      if (skip[ci]) return;
      const n = ch.n, off = ch.a, w = ch.w[h], zr = ch.z[h].re, zi = ch.z[h].im, o = n - 1 + off;
      // den = sum of the weights over usable log at each start time
      Ar.fill(0); Ai.fill(0);
      for (let q = 0; q < n; q++) Ar[n - 1 - q] = w[q];
      fft(Ar, Ai, false);
      for (let q = 0; q < nfft; q++) { const r = E2r[q] * Ar[q] - E2i[q] * Ai[q]; Ai[q] = E2r[q] * Ai[q] + E2i[q] * Ar[q]; Ar[q] = r; }
      fft(Ar, Ai, true);
      for (let L = 0; L < nLag; L++) den[L] = Math.max(Ar[o + L], 1e-3 * n);
      if (h === HS[0]) {
        const gc = new Uint8Array(Math.ceil(nLag / 7)); let cnt = 0;
        for (let i = 0; i < gc.length; i++) { gc[i] = den[i * 7] > 0.7 * n ? 1 : 0; cnt += gc[i]; }
        if (cnt < 50) { skip[ci] = true; return; }
        goodcov[ci] = gc;
      }
      const gc = goodcov[ci];
      // cross-correlation of the weighted line with the prediction
      Ar.fill(0); Ai.fill(0);
      let ez = 0, sw = 0, sw2 = 0;
      for (let q = 0; q < n; q++) {
        Ar[n - 1 - q] = zr[q] * w[q]; Ai[n - 1 - q] = -zi[q] * w[q];          // conj(tmpl[::-1])
        ez += w[q] * (zr[q] * zr[q] + zi[q] * zi[q]); sw += w[q]; sw2 += w[q] * w[q];
      }
      fft(Ar, Ai, false);
      for (let q = 0; q < nfft; q++) { const r = ER[q] * Ar[q] - EI[q] * Ai[q]; Ai[q] = ER[q] * Ai[q] + EI[q] * Ar[q]; Ar[q] = r; }
      fft(Ar, Ai, true);
      const neff = (1.4 * h / FB) * sw * sw / sw2;
      for (let L = 0; L < nLag; L++) {
        const tt = (Ar[o + L] ** 2 + Ai[o + L] ** 2) / den[L];
        t[L] = tt;
        const rho2 = Math.min(tt / ez, 1 - 1e-6);
        g[L] = -neff * Math.log1p(-rho2);
      }
      const ts = [], gs = [];
      for (let i = 0; i < gc.length; i++) if (gc[i]) { ts.push(t[i * 7]); gs.push(g[i * 7]); }
      const tn = median(ts) / LN2, gn = Math.max(median(gs) / LN2, 1.0), dl = ch.dl[h], wh = h / m;
      const mix = total.mix, hw = total.hw, h2 = total.h2, l5 = Math.log(0.5);
      for (let L = 0; L < nLag; L++) {
        const T = t[L] / tn;
        mix[L] += logaddexp(l5, l5 + rice(T, dl));
        hw[L] += wh * (g[L] / gn);
        if (h === 2) h2[L] += T;
      }
    });
  });
  if (onProgress) onProgress(1, null);
  const k = Math.floor(nLag / FB), nDur = Math.ceil(rec.dur);
  const kk = Math.min(k, log.n - nDur + 1);
  const ok = new Uint8Array(kk);
  let run = 0;
  for (let i = 0; i < nDur && i < log.n; i++) run += log.valid[i];
  for (let i = 0; i < kk; i++) { ok[i] = run / nDur >= 0.7 ? 1 : 0; if (i + nDur < log.n) run += log.valid[i + nDur] - log.valid[i]; }
  const out = { ok, k: kk, t0: log.s0 };
  for (const c of COMBS) {
    const A = total[c], S = new Float64Array(kk), sub = new Uint8Array(kk);
    for (let i = 0; i < kk; i++) {
      let b = 0; for (let q = 1; q < FB; q++) if (A[i * FB + q] > A[i * FB + b]) b = q;
      S[i] = ok[i] ? A[i * FB + b] : -Infinity; sub[i] = b;
    }
    out[c] = S; out[c + '_sub'] = sub;
  }
  return out;
}

// ---------- how sure: blind search (match.py top_peaks, isolation_logp, blind) ----------
function topPeaks(S, m, gap = PEAK_GAP) {
  const n = S.length, Sf = new Float64Array(n);
  for (let i = 0; i < n; i++) Sf[i] = isFinite(S[i]) ? S[i] : -1e300;
  const cand = [];
  for (let i = 0; i < n; i++) {
    if (!isFinite(S[i])) continue;
    let mx = -1e300;
    for (let j = Math.max(0, i - gap); j <= Math.min(n - 1, i + gap); j++) if (Sf[j] > mx) mx = Sf[j];
    if (Sf[i] === mx) cand.push(i);
  }
  cand.sort((a, b) => Sf[b] - Sf[a]);                    // stable, like argsort(kind="stable")
  const taken = [];
  for (const c of cand) {
    if (taken.every(t => Math.abs(c - t) > gap)) { taken.push(c); if (taken.length >= m) break; }
  }
  return { vals: taken.map(i => Sf[i]), pos: taken };
}

function isolationLogp(vals, m = N_PEAKS - 1) {
  m = Math.min(m, vals.length - 1);
  if (m < 8) return 0.0;
  let s = 0;
  for (let i = 2; i <= m; i++) s += i * (vals[i - 1] - vals[i]);
  const beta = s / (m - 1) + 1e-12, n = m - 1;
  return n * Math.log10(1 + (vals[0] - vals[1]) / (n * beta));
}

function blind(C) {
  let best = null;
  for (const c of COMBS) {
    const { vals, pos } = topPeaks(C[c], N_PEAKS);
    if (!pos.length) continue;
    const lp = isolationLogp(vals) - Math.log10(COMBS.length), b = pos[0];
    const t = C.t0 + b + C[c + '_sub'][b] / FB;
    if (best === null || lp > best.logp) {
      best = { logp: lp, start: t, comb: c, score: vals[0],
        second: pos.length > 1 ? C.t0 + pos[1] : null, secondScore: vals.length > 1 ? vals[1] : NaN };
    }
  }
  return best;
}

// ---------- how sure: claimed time (match.py _gpd_fit, tail_logp, claimed) ----------
function gpdFit(ex) {
  ex = Float64Array.from(ex).sort();
  const n = ex.length;
  let b0 = 0, b1 = 0;
  for (let i = 0; i < n; i++) { b0 += ex[i]; b1 += ex[i] * i / (n - 1); }
  b0 /= n; b1 /= n;
  const den = b0 - 2 * b1;
  if (den <= 1e-12) return [0.0, Math.max(b0, 1e-9)];
  const k = b0 / den - 2;
  return [Math.min(Math.max(-k, -0.5), 0.5), Math.max(2 * b0 * b1 / den, 1e-9)];
}

function tailLogp(nullPeaks, nullSeconds, x, nSearch, nExc = 100) {
  const pk = Float64Array.from(nullPeaks).sort().reverse();
  nExc = Math.min(nExc, pk.length - 1);
  if (nExc < 10) return 0.0;
  const u = pk[nExc];
  let lam;
  if (x <= u) {
    let c = 0; for (const v of pk) if (v >= x) c++;
    lam = c / nullSeconds;
  } else {
    const ex = []; for (let i = 0; i < nExc; i++) ex.push(pk[i] - u);
    const [xi, sig] = gpdFit(ex), y = x - u;
    let ls;
    if (Math.abs(xi) < 1e-6) ls = -y / sig;
    else { const zz = 1 + xi * y / sig; ls = zz <= 0 ? -Infinity : -Math.log(zz) / xi; }
    lam = nExc / nullSeconds * Math.exp(ls);
  }
  const mu = lam * nSearch;
  if (mu > 1e-6) return -Math.log10(Math.max(-Math.expm1(-mu), 1e-300));
  return -Math.log10(Math.max(mu, 1e-300));
}

const countFinite = (S, a = 0, b = S.length) => { let c = 0; for (let i = Math.max(0, a); i < Math.min(S.length, b); i++) if (isFinite(S[i])) c++; return c; };

function claimed(C, tClaim, W, others) {
  let best = null, nullMax = 0, covered = false;
  for (const c of COMBS) {
    const S = C[c], ctr = roundHalfEven(tClaim - C.t0);
    const lo = Math.max(0, ctr - W), hi = Math.min(S.length, ctr + W + 1);
    if (hi <= lo) continue;
    let b = -1;
    for (let i = lo; i < hi; i++) if (isFinite(S[i]) && (b < 0 || S[i] > S[b])) b = i;
    if (b < 0) continue;
    covered = true;
    const { vals, pos } = topPeaks(S, 1500), nul = [];
    pos.forEach((p, i) => { if (p < lo - 60 || p > hi + 60) nul.push(vals[i]); });
    let nNull = countFinite(S) - countFinite(S, lo - 60, hi + 60);
    for (const O of others) { for (const v of topPeaks(O[c], 1500).vals) nul.push(v); nNull += countFinite(O[c]); }
    nullMax = Math.max(nullMax, nNull);
    if (nNull < MIN_NULL_S) continue;
    const lp = tailLogp(nul, nNull, S[b], countFinite(S, lo, hi)) - Math.log10(COMBS.length);
    if (best === null || lp > best.logp) best = { logp: lp, start: C.t0 + b + C[c + '_sub'][b] / FB, comb: c, score: S[b] };
  }
  return { best, nullSeconds: nullMax, covered };
}

const tier = logp => { for (const [lim, name] of VERDICTS) if (logp >= lim) return name; return 'NO MATCH'; };

// ---------- which hum lines carry it, and how much of each follows the grid, per 30 s (match.py hum_lock, display only) ----------
function humLock(rec, log, start) {
  const lag = roundHalfEven((start - log.s0) * FB), N = rec.N, B = 30 * FB, tr = [], used = [];
  const er = new Float64Array(N), ei = new Float64Array(N);
  for (const h of HS) {
    const z = rec.lines[h];
    er.fill(0); ei.fill(0);
    if (lag < 0 || predictedHumInto(log, h, er, ei, lag) < N) continue;
    const v = [];
    for (let i = 0; i < N - FB; i += B) {
      let dr = 0, di = 0, en = 0;
      const e = Math.min(N, i + B);
      for (let q = i; q < e; q++) {
        const r = z.re[q], m = z.im[q];
        dr += r * er[q] + m * ei[q]; di += r * ei[q] - m * er[q]; en += r * r + m * m;   // vdot(z, E) = sum conj(z) * E
      }
      v.push((dr * dr + di * di) / ((e - i) * (en + 1e-20)));
    }
    tr.push(v);
    if (v.reduce((a, b) => a + b, 0) / v.length > 0.05) used.push(50 * h);
  }
  if (!tr.length) return { used, trace: [] };
  const n = Math.min(...tr.map(v => v.length)), trace = [];
  for (let i = 0; i < n; i++) trace.push(Math.max(...tr.map(v => v[i])));
  return { used, trace };
}

// ---------- the whole check (match.py main) ----------
function run(msg, post) {
  post = post || (() => {});
  const claim = msg.claim == null ? null : +msg.claim, W = Math.round(msg.window || 300);
  const others = claim == null ? [] : (msg.otherCsvs || []);
  const nLogs = 1 + others.length;
  post({ type: 'progress', stage: 'log', p: 0 });
  const log = loadLog(msg.csv, msg.from, msg.to);
  let usableS = 0; for (let i = 0; i < log.n; i++) usableS += log.valid[i];
  const audio = msg.audio, dur0 = audio.length / FS;
  if (dur0 < 8) throw new Error('Too short: GridPrint needs at least 8 seconds of sound.');
  if (dur0 > log.n - 10) throw new Error('The recording is longer than the station log we have for it. Widen the window.');
  post({ type: 'progress', stage: 'prepare', p: 0.02 });
  const rec = prepare(audio, msg.notch !== false);
  const prog = i => (p, h) => post({ type: 'progress', stage: 'search', p: 0.04 + 0.94 * (i + p) / nLogs, h, log: i, logs: nLogs });
  const C = scoreCurves(rec, log, prog(0));
  let okSum = 0; for (let i = 0; i < C.k; i++) okSum += C.ok[i];
  if (okSum < 60) throw new Error('Less than a minute of usable station log covers a recording this long. Pick a time when the station was on the real grid.');
  const B = blind(C), enough = okSum >= MIN_LOG_S;
  const res = {
    mode: claim == null ? 'blind' : 'claim', duration: rec.dur, logStart: log.s0, logSeconds: log.n, usable: usableS / log.n,
    blind: { start: B.start, logp: B.logp, tier: enough ? tier(B.logp) : 'NO VERDICT', enough, comb: B.comb },
    strength: B.score, secondStart: B.second, secondStrength: B.secondScore,
  };
  let start = B.start, comb = B.comb;
  if (claim != null) {
    const O = [];
    others.forEach((csv, i) => {
      let l2 = null;
      try { l2 = loadLog(csv, null, null); } catch (e) { l2 = null; }
      if (l2 && l2.n * FB > rec.lines[HS[0]].n + FB) O.push(scoreCurves(rec, l2, prog(i + 1)));
    });
    const R = claimed(C, claim, W, O);
    res.claim = claim; res.window = W; res.otherDays = O.length; res.nullSeconds = R.nullSeconds; res.claimCovered = R.covered;
    if (!R.best) {
      res.verdict = "CAN'T CHECK"; res.logp = null;
    } else {
      let v = tier(R.best.logp);
      const elsewhere = Math.abs(B.start - claim) > W + 30;
      if ((v === 'MATCH' || v === 'LIKELY') && elsewhere && enough && B.logp >= 3) v = 'CONFLICT';
      else if (v === 'NO MATCH' && elsewhere && enough && B.logp >= 3) v = 'CLAIM CONTRADICTED';
      else if (v === 'NO MATCH') v = 'NO EVIDENCE';
      res.verdict = v; res.logp = R.best.logp; res.start = R.best.start; res.score = R.best.score;
      start = R.best.start; comb = R.best.comb;
    }
  } else {
    res.verdict = enough ? tier(B.logp) : 'NO VERDICT';
    res.logp = enough ? B.logp : null;
    res.start = B.start; res.score = B.score;
  }
  res.comb = comb;
  const hl = humLock(rec, log, start);
  res.used = hl.used; res.trace = hl.trace; res.traceStep = 30;
  res.lock = hl.trace.length ? hl.trace.reduce((a, b) => a + b, 0) / hl.trace.length : 0;
  res.chance = res.logp == null ? NaN : Math.pow(10, -Math.max(res.logp, 0));
  // the score curve of the weighting that decided, shrunk to at most 1200 points for the chart
  const S = C[comb], k = S.length;
  let lo = Infinity; for (let i = 0; i < k; i++) if (isFinite(S[i]) && S[i] < lo) lo = S[i];
  if (!isFinite(lo)) lo = 0;
  const pts = Math.min(1200, k), curve = [];
  for (let i = 0; i < pts; i++) {
    const a = Math.floor(i * k / pts), b = Math.max(a + 1, Math.floor((i + 1) * k / pts));
    let m = -Infinity; for (let q = a; q < b; q++) m = Math.max(m, S[q]);
    curve.push(+(isFinite(m) ? m : lo).toFixed(2));
  }
  res.curve = curve; res.curveSeconds = k; res.curveLo = lo;
  res.curveAt = isFinite(S[Math.round(start - log.s0)]) ? S[Math.round(start - log.s0)] : lo;
  return res;
}

if (typeof self !== 'undefined' && typeof importScripts === 'function') {
  self.onmessage = e => {
    try { const result = run(e.data, m => self.postMessage(m)); self.postMessage({ type: 'done', result }); }
    catch (err) { self.postMessage({ type: 'error', message: err && err.message ? err.message : String(err) }); }
  };
}
if (typeof module !== 'undefined') module.exports = { run, loadLog, clipLine, predictedHum, fft, dft, prepare, scoreCurves, blind, claimed, topPeaks, tailLogp, isolationLogp };
