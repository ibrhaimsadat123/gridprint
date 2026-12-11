// GridPrint recording check: the matcher, run in a Web Worker so the page stays responsive.
// A JavaScript port of analysis/match.py (same steps, same verdict). tools/parity_test.py checks they agree. The recording never leaves the browser.
//
//   in : {audio: Float32Array (mono, 8000 samples/s), csv: station log text, from, to (unix s), harmonics: [1..8]}
//   out: progress messages, then {type:'done', result} or {type:'error', message}
'use strict';

const FS = 8000, FB = 20;            // input rate; samples per second after shifting each hum line to 0 Hz
const COARSE_BLOCKS = 48;
// verdict tiers by the chance of a coincidence ("1 in N"), same as match.py VERDICTS
const VERDICTS = [[1e-3, 'MATCH'], [1e-2, 'LIKELY'], [5e-2, 'POSSIBLE']];
const NULL_WINDOW = 300, NULL_SKIP = 60;   // seconds per stretch of wrong times (never shrunk); seconds left out either side of the best
// each reading is the average over the second BEFORE its timestamp (both stations), as in match.py READING_LAG
const READING_LAG = 0.5;
const MIN_STRETCHES = 24;
// the fit must show the grid's wobble, not just a steady hum (power-cut recordings: flat UPS/inverter hum), as in match.py
const TONE_MIN = 1.0, TONE_BLOCK_S = 30;                  // stretches needed for a verdict (about 2 hours of usable log), as in match.py

// ---------- FFT (iterative radix-2, in place, complex as two Float64Arrays) ----------
const twCache = new Map();
function twiddles(n) {
  let t = twCache.get(n);
  if (!t) {
    t = { c: new Float64Array(n / 2), s: new Float64Array(n / 2) };
    for (let i = 0; i < n / 2; i++) { t.c[i] = Math.cos(2 * Math.PI * i / n); t.s[i] = -Math.sin(2 * Math.PI * i / n); }
    twCache.set(n, t);
  }
  return t;
}
function fft(re, im, inverse) {
  const n = re.length, tw = twiddles(n);
  for (let i = 1, j = 0; i < n; i++) {
    let bit = n >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) { let t = re[i]; re[i] = re[j]; re[j] = t; t = im[i]; im[i] = im[j]; im[j] = t; }
  }
  const sg = inverse ? -1 : 1;
  for (let len = 2; len <= n; len <<= 1) {
    const half = len >> 1, step = n / len;
    for (let i = 0; i < n; i += len) {
      for (let k = 0; k < half; k++) {
        const wr = tw.c[k * step], wi = sg * tw.s[k * step];
        const a = i + k, b = a + half;
        const xr = re[b] * wr - im[b] * wi, xi = re[b] * wi + im[b] * wr;
        re[b] = re[a] - xr; im[b] = im[a] - xi; re[a] += xr; im[a] += xi;
      }
    }
  }
  if (inverse) for (let i = 0; i < n; i++) { re[i] /= n; im[i] /= n; }
}
const pow2 = n => { let p = 1; while (p < n) p <<= 1; return p; };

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
  rows.sort((a, b) => a[0] - b[0]);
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
function predictedHum(log, h) {
  const L = log.n * FB, re = new Float64Array(L), im = new Float64Array(L);
  let ph = 0;
  for (let i = 0; i < L; i++) {
    const x = i / FB, a = Math.min(Math.floor(x), log.n - 1), b = Math.min(a + 1, log.n - 1);
    const f = log.freq[a] + (log.freq[b] - log.freq[a]) * (x - a);
    ph += 2 * Math.PI * h * (f - 50) / FB;
    if (log.valid[Math.floor(i / FB)]) { re[i] = Math.cos(ph); im[i] = Math.sin(ph); }
  }
  return { re, im };
}

// ---------- recording -> each hum line shifted to 0 Hz, FB samples/s (match.py hum_line) ----------
const FIR = (() => {                                   // low-pass at 400 samples/s, cut-off 8 Hz, 201 taps (Hamming)
  const N = 201, fc = 8 / 400, h = new Float64Array(N); let s = 0;
  for (let i = 0; i < N; i++) { const m = i - (N - 1) / 2; h[i] = (m === 0 ? 2 * fc : Math.sin(2 * Math.PI * fc * m) / (Math.PI * m)) * (0.54 - 0.46 * Math.cos(2 * Math.PI * i / (N - 1))); s += h[i]; }
  for (let i = 0; i < N; i++) h[i] /= s;
  return h;
})();
function humLine(audio, h) {
  const w = 2 * Math.PI * 50 * h / FS, n1 = Math.floor(audio.length / 20);
  const r1 = new Float64Array(n1), i1 = new Float64Array(n1);
  let cr = 1, ci = 0; const dr = Math.cos(-w), di = Math.sin(-w);
  for (let k = 0, idx = 0; k < n1; k++) {                // mix down, then average 20 samples -> 400 samples/s
    let sr = 0, si = 0;
    for (let q = 0; q < 20; q++, idx++) {
      const a = audio[idx]; sr += a * cr; si += a * ci;
      const t = cr * dr - ci * di; ci = cr * di + ci * dr; cr = t;
    }
    if ((k & 1023) === 0) { const m = Math.hypot(cr, ci); cr /= m; ci /= m; }   // keep the oscillator on the unit circle
    r1[k] = sr / 20; i1[k] = si / 20;
  }
  const n2 = Math.floor(n1 / 20), half = (FIR.length - 1) / 2;
  const L = pow2(n2), re = new Float64Array(L), im = new Float64Array(L);
  for (let k = 0; k < n2; k++) {                          // FIR low-pass, keep every 20th -> 20 samples/s
    const c = k * 20 + 10; let sr = 0, si = 0;
    for (let q = 0; q < FIR.length; q++) { const p = c + q - half; if (p >= 0 && p < n1) { sr += FIR[q] * r1[p]; si += FIR[q] * i1[p]; } }
    re[k] = sr; im[k] = si;
  }
  // keep only where the grid can be: 49.3 to 50.7 Hz -> +-0.7*h Hz
  fft(re, im, false);
  for (let k = 0; k < L; k++) { const f = (k <= L / 2 ? k : k - L) * FB / L; if (Math.abs(f) > 0.7 * h) { re[k] = 0; im[k] = 0; } }
  fft(re, im, true);
  return { re: re.subarray(0, n2), im: im.subarray(0, n2), n: n2 };
}

// ---------- the search (match.py block_scores + main) ----------
function median(a) { const s = Float64Array.from(a).sort(); const m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; }

// share of hum the grid prediction explains / share the best single steady tone explains, over lines and blocks
function gridOverTone(lines, Es, hs, lag, B) {
  const N = pow2(16 * B), re = new Float64Array(N), im = new Float64Array(N);
  let g = 0, t = 0;
  for (const h of hs) {
    const z = lines[h], E = Es[h], nb = Math.floor(z.n / B);
    for (let b = 0; b < nb; b++) {
      let en = 1e-20, dr = 0, di = 0;
      re.fill(0); im.fill(0);
      for (let q = 0; q < B; q++) {
        const r = z.re[b * B + q], i = z.im[b * B + q], er = E.re[lag + b * B + q], ei = E.im[lag + b * B + q];
        en += r * r + i * i; dr += r * er + i * ei; di += r * ei - i * er; re[q] = r; im[q] = i;
      }
      en *= B; g += (dr * dr + di * di) / en;
      fft(re, im, false);
      let mx = 0;
      for (let k = 0; k < N; k++) { const f = (k < N / 2 ? k : k - N) * FB / N; if (Math.abs(f) <= 0.7 * h) { const p = re[k] * re[k] + im[k] * im[k]; if (p > mx) mx = p; } }
      t += mx / en;
    }
  }
  return t > 0 ? g / t : 0;
}

function run(msg, post) {
  const hs = msg.harmonics || [1, 2, 3, 4, 5, 6, 7, 8];
  post({ type: 'progress', stage: 'log', p: 0 });
  const log = loadLog(msg.csv, msg.from, msg.to);
  const usable = log.valid.reduce((a, b) => a + b, 0) / log.n;
  const audio = msg.audio, dur = audio.length / FS;
  if (dur < 8) throw new Error('Too short: GridPrint needs at least 8 seconds of sound.');
  if (dur > log.n - 10) throw new Error('The recording is longer than the search window. Widen the window.');
  let BLOCK_S = 16;
  if (dur < 4 * BLOCK_S) BLOCK_S = Math.max(2, Math.floor(dur / 4));
  const B = BLOCK_S * FB, nDur = Math.ceil(dur);

  const curves = {}, lines = {}, Es = {};
  let ok = null, k = 0;
  hs.forEach((h, hi) => {
    post({ type: 'progress', stage: 'search', p: hi / hs.length, h });
    const z = humLine(audio, h), E = predictedHum(log, h);
    lines[h] = z; Es[h] = E;
    const nBlocks = Math.floor(z.n / B);
    const energy = [];
    for (let b = 0; b < nBlocks; b++) { let e = 0; for (let q = b * B; q < (b + 1) * B; q++) e += z.re[q] ** 2 + z.im[q] ** 2; energy.push([e, b]); }
    const pick = energy.sort((a, c) => a[0] - c[0]).slice(0, COARSE_BLOCKS).map(x => x[1]);
    const nFFT = pow2(E.re.length + B), nLag = E.re.length - z.n + 1;
    const ER = new Float64Array(nFFT), EI = new Float64Array(nFFT);
    ER.set(E.re); EI.set(E.im); fft(ER, EI, false);
    const total = new Float64Array(nLag), SR = new Float64Array(nFFT), SI = new Float64Array(nFFT);
    pick.forEach((b, bi) => {
      SR.fill(0); SI.fill(0); let en = 1e-20;
      for (let q = 0; q < B; q++) { const r = z.re[b * B + q], i = z.im[b * B + q]; en += r * r + i * i; SR[B - 1 - q] = r; SI[B - 1 - q] = -i; }  // conj(seg[::-1])
      fft(SR, SI, false);
      for (let q = 0; q < nFFT; q++) { const r = ER[q] * SR[q] - EI[q] * SI[q], i = ER[q] * SI[q] + EI[q] * SR[q]; SR[q] = r; SI[q] = i; }
      fft(SR, SI, true);
      const o = B - 1 + b * B;
      for (let L = 0; L < nLag; L++) total[L] += (SR[o + L] ** 2 + SI[o + L] ** 2) / (B * en);
      if ((bi & 7) === 7) post({ type: 'progress', stage: 'search', p: (hi + bi / pick.length) / hs.length, h });
    });
    for (let L = 0; L < nLag; L++) total[L] /= pick.length;
    k = Math.floor(nLag / FB);
    const c = total.subarray(0, k * FB);
    if (!ok) {
      ok = new Uint8Array(k); let run = 0;
      for (let i = 0; i < nDur && i < log.n; i++) run += log.valid[i];
      for (let i = 0; i < k; i++) { ok[i] = run / nDur >= 0.7 ? 1 : 0; if (i + nDur < log.n) run += log.valid[i + nDur] - log.valid[i]; }
      if (ok.reduce((a, b) => a + b, 0) < 60) throw new Error('Less than a minute of usable station log covers a recording this long. Pick a window when the station was on the real grid.');
    }
    const perSec = new Float64Array(k);
    for (let i = 0; i < k; i++) { let m = -Infinity; for (let q = 0; q < FB; q++) m = Math.max(m, c[i * FB + q]); perSec[i] = m; }
    const okv = []; for (let i = 0; i < k; i++) if (ok[i]) okv.push(perSec[i]);
    const med = median(okv), mad = 1.4826 * median(okv.map(v => Math.abs(v - med))) + 1e-12;
    const zc = new Float64Array(k * FB);
    for (let i = 0; i < k * FB; i++) { zc[i] = ok[Math.floor(i / FB)] ? (c[i] - med) / mad : 0; }
    curves[h] = zc;
  });

  // Evidence at each start time (match.py): add up every hum line at that exact instant (positive part, squared,
  // then square-rooted so it is in z units). No line is picked, weighted or dropped.
  const combined = new Float64Array(k * FB);
  for (let i = 0; i < k * FB; i++) { let s = 0; for (const h of hs) { const v = curves[h][i]; if (v > 0) s += v * v; } combined[i] = Math.sqrt(s); }
  const S = new Float64Array(k);
  for (let i = 0; i < k; i++) { let m = -Infinity; for (let q = 0; q < FB; q++) m = Math.max(m, combined[i * FB + q]); S[i] = ok[i] ? m : -Infinity; }
  let best = 0; for (let i = 1; i < k; i++) if (S[i] > S[best]) best = i;
  let sub = 0; for (let q = 1; q < FB; q++) if (combined[best * FB + q] > combined[best * FB + sub]) sub = q;
  const lag = best * FB + sub;
  let second = -1; for (let i = 0; i < k; i++) if (Math.abs(i - best) > 30 && (second < 0 || S[i] > S[second])) second = i;
  const sBest = S[best], s2 = second >= 0 && isFinite(S[second]) ? S[second] : 0;

  // Verdict (match.py): the chance that a score this high turns up at SOME wrong time in this search by pure
  // coincidence. Best score per stretch of W wrong seconds, Gumbel fitted by moments, scaled to the number of
  // stretches searched (the more hours searched, the more chances a coincidence gets).
  let okSum = 0; for (let i = 0; i < k; i++) okSum += ok[i];
  const W = NULL_WINDOW, maxima = [];
  for (let s0 = 0; s0 + W <= k; s0 += W) {
    if (Math.abs(s0 + W / 2 - best) < W / 2 + NULL_SKIP) continue;
    let m = -Infinity, fin = 0;
    for (let i = s0; i < s0 + W; i++) if (isFinite(S[i])) { fin++; if (S[i] > m) m = S[i]; }
    if (fin / W > 0.5) maxima.push(m);
  }
  let chance = NaN;
  if (maxima.length >= MIN_STRETCHES) {
    const n = maxima.length, mean = maxima.reduce((a, b) => a + b, 0) / n;
    const sd = Math.sqrt(maxima.reduce((a, b) => a + (b - mean) ** 2, 0) / (n - 1));
    const beta = Math.max(sd * Math.sqrt(6) / Math.PI, 1e-9), mu = mean - 0.5772 * beta;
    chance = 1 - Math.exp(-(okSum / W) * Math.exp(-(sBest - mu) / beta));
    chance = Math.min(Math.max(chance, 1e-12), 1);
  }
  let verdict = 'NO MATCH';
  for (const [lim, name] of VERDICTS) if (chance < lim) { verdict = name; break; }
  if (!isFinite(chance)) verdict = 'NO VERDICT';

  // which hum lines carry it (display only), and how much of the hum band follows the grid, block by block
  let used = hs.filter(h => curves[h][lag] >= 3);
  const wl = {}; hs.forEach(h => { wl[h] = Math.max(curves[h][lag], 0); });
  const carrying = used.map(h => 50 * h);
  if (!used.length) { used = hs.slice(); hs.forEach(h => { wl[h] = 1; }); }
  const nBlocks = Math.floor(lines[hs[0]].n / B), perBlock = new Float64Array(nBlocks);
  const wsum = used.reduce((a, h) => a + wl[h], 0) || 1;
  used.forEach(h => {
    const z = lines[h], E = Es[h];
    for (let b = 0; b < nBlocks; b++) {
      let dr = 0, di = 0, en = 1e-20;
      for (let q = b * B; q < (b + 1) * B; q++) {
        const er = E.re[lag + q], ei = E.im[lag + q], r = z.re[q], i = z.im[q];
        dr += r * er + i * ei; di += r * ei - i * er; en += r * r + i * i;   // vdot(seg, e) = sum conj(seg)*e
      }
      perBlock[b] += wl[h] * (dr * dr + di * di) / (B * en) / wsum;
    }
  });
  // is it the grid, or just a steady hum? (match.py grid_over_tone)
  const toneLines = hs.filter(h => curves[h][lag] >= 3);
  const tone = toneLines.length ? gridOverTone(lines, Es, toneLines, lag, Math.max(2, Math.min(TONE_BLOCK_S, Math.floor(dur / 2))) * FB) : 0;
  let toneCapped = false;
  if (toneLines.length && tone < TONE_MIN && (verdict === 'MATCH' || verdict === 'LIKELY')) { verdict = 'POSSIBLE'; toneCapped = true; }
  const step = Math.max(1, Math.round(30 / BLOCK_S)), trace = [];
  for (let i = 0; i < nBlocks; i += step) { let s = 0, c = 0; for (let q = i; q < Math.min(nBlocks, i + step); q++) { s += perBlock[q]; c++; } trace.push(s / c); }
  const Z = S.map(v => isFinite(v) ? v : 0);

  // the strength curve, shrunk to at most 1200 points for the chart
  const pts = Math.min(1200, k), curve = [];
  for (let i = 0; i < pts; i++) { const a = Math.floor(i * k / pts), b = Math.max(a + 1, Math.floor((i + 1) * k / pts)); let m = -Infinity; for (let q = a; q < b; q++) m = Math.max(m, Z[q]); curve.push(+m.toFixed(2)); }

  return {
    verdict, chance, tone, toneCapped, start: log.s0 + lag / FB, strength: sBest, secondStart: log.s0 + Math.max(0, second), secondStrength: s2,
    lock: perBlock.reduce((a, b) => a + b, 0) / Math.max(1, nBlocks), trace, traceStep: step * BLOCK_S,
    used: carrying, duration: dur, logStart: log.s0, logSeconds: log.n, usable, curve, curveSeconds: k
  };
}

if (typeof self !== 'undefined' && typeof importScripts === 'function') {
  self.onmessage = e => {
    try { const result = run(e.data, m => self.postMessage(m)); self.postMessage({ type: 'done', result }); }
    catch (err) { self.postMessage({ type: 'error', message: err && err.message ? err.message : String(err) }); }
  };
}
if (typeof module !== 'undefined') module.exports = { run, loadLog, humLine, predictedHum, fft };
