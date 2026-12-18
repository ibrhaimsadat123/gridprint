// GridPrint recording check: page logic. Reads the file in the browser as soon as it is picked, downloads the
// station log from /api/log, and hands both to check-worker.js (a port of analysis/match.py v5).
// Two ways to check: "check a time I know" (claimed time, the default when the file carries a date: the claimed day's
// log plus at least 12 h of other days to compare with) and "search a window" (blind, 2.5 to 12 h).
// The file itself is never uploaded.
'use strict';
(function () {
const $ = id => document.getElementById(id);
const base = location.pathname.replace(/\/check\/?$/, '').replace(/\/$/, '');
const PKT = 5 * 3600, FS = 8000, MAX_H = 12, HS = [1, 2, 3, 4, 5, 6, 7, 8];
// match.py needs 24 stretches of 5 min for a verdict, and the 2 next to the answer don't count: 26 x 5 min = 2 h 10 min
// of log on top of the recording (a 50 min a1 video needs about 3 h 5 min; 28 Nov 05:51 to 09:00 is enough)
const EXTRA_S = 26 * 300;
const LOG_START = Date.UTC(2026, 10, 26, 19) / 1000;   // 27 Nov 2026 00:00 PKT, the first day in isb-01's log
const DAY0 = Date.UTC(2026, 10, 27, 19) / 1000;        // 28 Nov 2026 00:00 PKT, the first full station day (other days go back to here)
const CLAIM_PAD = 3 * 3600;                            // claimed mode: the claimed day's log, claim -3 h to claim + recording + 3 h
const NULL_NEED = 12 * 3600 * 1.15;                    // wrong-time log wanted (match.py MIN_NULL_S = 12 h, plus a margin)
const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;
const pad = n => String(n).padStart(2, '0');
const parts = u => { const d = new Date((u + PKT) * 1000); return { y: d.getUTCFullYear(), mo: d.getUTCMonth() + 1, d: d.getUTCDate(), h: d.getUTCHours(), mi: d.getUTCMinutes(), s: d.getUTCSeconds(), ms: d.getUTCMilliseconds() }; };
const toInput = (u, secs) => { const p = parts(u); return `${p.y}-${pad(p.mo)}-${pad(p.d)}T${pad(p.h)}:${pad(p.mi)}` + (secs ? ':' + pad(p.s) : ''); };
const fromInput = v => { const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?/.exec(v || ''); return m ? Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0)) / 1000 - PKT : NaN; };
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const day = u => { const p = parts(u); return `${p.d} ${MON[p.mo - 1]} ${p.y}`; };
const hm = u => { const p = parts(u); return `${pad(p.h)}:${pad(p.mi)}`; };
const hms = (u, tenths) => { const p = parts(u); return `${pad(p.h)}:${pad(p.mi)}:${pad(p.s)}${tenths ? '.' + Math.floor(p.ms / 100) : ''}`; };
const size = b => b > 1e6 ? (b / 1e6).toFixed(1) + ' MB' : Math.max(1, Math.round(b / 1e3)) + ' KB';
const mmss = s => { const r = Math.round(s); return `${Math.floor(r / 60)}:${pad(r % 60)}`; };
const span = s => { const m = Math.round(s / 60), h = Math.floor(m / 60), r = m % 60; return h ? h + ' h' + (r ? ' ' + r + ' min' : '') : r + ' min'; };

let file = null, audio = null, decoding = null, busy = false, preset = '3', lastR = null;
let mode = 'claim', modeTouched = false, claimTouched = false, claimSrc = '', win = 300;

// ---------- stations ----------
fetch(base + '/api/stations', { credentials: 'same-origin' }).then(r => {
  if (r.status === 401) { location.href = base + '/login'; return []; }
  return r.json();
}).then(list => {
  const sel = $('station'); sel.textContent = '';
  (list || []).forEach(s => { const o = document.createElement('option'); o.value = s.station; o.textContent = s.station; sel.appendChild(o); });
  if ([...sel.options].some(o => o.value === 'isb-01')) sel.value = 'isb-01';
  refresh();
}).catch(() => {});

// ---------- picking a file ----------
async function pick(f) {
  if (!f || busy) return;
  file = f; audio = null; lastR = null;
  $('drop').hidden = true; $('finfo').classList.add('on');
  $('fname').textContent = f.name;
  const ext = (f.name.split('.').pop() || '').slice(0, 4).toUpperCase();
  $('fext').textContent = ext || 'FILE';
  $('fmeta').textContent = `${size(f.size)} · reading…`;
  $('wmsg').hidden = false; $('wmsg').textContent = 'Reading the sound on this device';
  clearCanvas($('wv'));
  $('res').classList.remove('on'); $('err').classList.remove('on');
  $('c2').classList.remove('dim');
  const ft = fileTime(f);
  if (!claimTouched) { $('claimT').value = ft ? toInput(ft.t, true) : ''; claimSrc = ft ? ft.src : ''; }
  if (!modeTouched) setMode(ft || claimTouched ? 'claim' : 'search');
  if (preset) applyPreset(preset); else refresh();      // keep a window the person typed by hand
  const job = decoding = decode(f, p => { if (job === decoding) $('wmsg').textContent = `Reading the sound on this device: ${Math.round(p * 100)}%`; });
  try {
    const a = await job;
    if (job !== decoding) return;                       // a newer file was picked meanwhile
    audio = a;
    const dur = a.length / FS;
    const lm = f.lastModified ? f.lastModified / 1000 : null;
    $('fmeta').textContent = `${size(f.size)} · ${mmss(dur)} of sound` + (lm ? ` · file date ${day(lm)}, ${hm(lm)} PKT` : '');
    $('wmsg').hidden = true; drawWave();
    if (claimSrc === 'date' && !claimTouched) {          // a saved date can't be later than now minus the recording
      const c = fromInput($('claimT').value), latest = Date.now() / 1000 - dur;
      if (isFinite(c) && c > latest) $('claimT').value = toInput(latest, true);
    }
    if (dur < 8) showErr('That recording is shorter than 8 seconds. GridPrint needs more sound to work with.');
  } catch (e) {
    if (job !== decoding) return;
    $('fmeta').textContent = size(f.size);
    $('wmsg').textContent = 'Could not read the sound';
    showErr(e.message || String(e));
  }
  refresh();
}
$('file').addEventListener('change', e => pick(e.target.files[0]));
$('change').addEventListener('click', () => { if (!busy) { $('file').value = ''; $('file').click(); } });
const drop = $('drop');
['dragenter', 'dragover'].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.add('over'); }));
['dragleave', 'drop'].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.remove('over'); }));
drop.addEventListener('drop', e => pick(e.dataTransfer.files[0]));
document.addEventListener('dragover', e => e.preventDefault());
document.addEventListener('drop', e => { e.preventDefault(); if (e.dataTransfer.files[0] && !drop.contains(e.target)) pick(e.dataTransfer.files[0]); });

// ---------- decoding: anything the browser can play -> mono samples at 8000/s ----------
// MP4 / MOV (phone videos, incl. iPhone .MOV with an extra spatial-audio track): read only the AAC sound frames
// (movaudio.js, about 1 to 12% of the file), decode them with WebCodecs and resample as they stream, so a 1 GB video
// never sits in memory. Everything else (wav, mp3, ogg, opus, webm ...) goes through decodeAudioData as before.
async function decode(f, onProgress) {
  if (await isMp4(f)) {
    let why = null;
    try { return await decodeMp4(f, onProgress); }
    catch (e) { why = e; }
    if (!why.fallback) {
      if (f.size <= 400e6) { try { return await decodeWhole(f); } catch (e2) { /* report the MP4 reason below */ } }
      throw why;
    }
    if (f.size > 400e6) throw new Error('This browser can’t read the sound in a video this large. Use Chrome or Edge on a computer.');
  }
  return decodeWhole(f);
}

async function isMp4(f) {
  const h = new Uint8Array(await f.slice(0, 12).arrayBuffer());
  const tag = String.fromCharCode(h[4], h[5], h[6], h[7]);
  return h.length >= 8 && ['ftyp', 'moov', 'mdat', 'wide', 'free', 'skip'].includes(tag);
}

const fallback = msg => Object.assign(new Error(msg), { fallback: true });
async function decodeMp4(f, onProgress) {
  const read = async (o, n) => new Uint8Array(await f.slice(o, o + n).arrayBuffer());
  let t;
  try { t = await MovAudio.findAacTrack(read, f.size); }
  catch (e) { throw new Error(/No AAC/.test(e.message) ? 'This video’s sound is in a format the page can’t read yet (' + e.message.replace(/^.*found: /, '').replace(/\).*$/, '') + '). Save it as .mp4 or .m4a and try again.' : /No sound/.test(e.message) ? 'This video has no sound track.' : 'Could not read this video file: ' + e.message); }
  const seconds = t.count * 1024 / t.sampleRate;
  const cfg = { codec: t.codec, sampleRate: t.sampleRate, numberOfChannels: t.channels, description: t.asc };
  const webcodecs = typeof AudioDecoder !== 'undefined' && (await AudioDecoder.isConfigSupported(cfg).catch(() => ({}))).supported;
  if (!webcodecs) {
    // older browsers: wrap the AAC frames as ADTS and decode them in one go (whole sound in memory, so keep it short)
    if (seconds > 20 * 60) throw fallback('too long without WebCodecs');
    const parts = [];
    for await (const fr of MovAudio.frames(read, t)) { parts.push(MovAudio.adts(t, fr.length), fr); }
    const buf = await new Blob(parts).arrayBuffer();
    const mono = await decodeBuffer(buf);
    return mono.subarray(Math.min(mono.length, Math.round(t.skipSeconds * FS)));
  }
  const rs = makeResampler(t.sampleRate, FS, seconds);
  let toSkip = Math.round(t.skipSeconds * t.sampleRate), err = null, plane = null;
  const dec = new AudioDecoder({
    output: ad => {
      try {
        const n = ad.numberOfFrames, ch = ad.numberOfChannels, mono = new Float32Array(n);
        if (!plane || plane.length < n) plane = new Float32Array(n);
        for (let c = 0; c < ch; c++) { ad.copyTo(plane, { planeIndex: c, format: 'f32-planar' }); for (let i = 0; i < n; i++) mono[i] += plane[i] / ch; }
        let x = mono; if (toSkip > 0) { const k = Math.min(toSkip, n); x = mono.subarray(k); toSkip -= k; }
        rs.push(x);
      } catch (e) { err = err || e; } finally { ad.close(); }
    },
    error: e => { err = err || e; },
  });
  dec.configure(cfg);
  let i = 0;
  for await (const fr of MovAudio.frames(read, t)) {
    dec.decode(new EncodedAudioChunk({ type: 'key', timestamp: Math.round(i * 1024 / t.sampleRate * 1e6), data: fr }));
    i++;
    if (dec.decodeQueueSize > 200) await new Promise(r => dec.addEventListener('dequeue', r, { once: true }));
    if (onProgress && (i & 1023) === 0) onProgress(i / t.count);
    if (err) break;
  }
  if (!err) await dec.flush().catch(e => { err = err || e; });
  if (dec.state !== 'closed') dec.close();
  if (err) throw new Error('The browser could not decode this video’s sound (' + (err.message || err) + '). Try Chrome or Edge.');
  return rs.finish();
}

// Same filter as the whole-file path below (three passes of a moving average, then straight-line resampling),
// but it keeps its state between chunks so a long recording can stream through it.
function makeResampler(sr, fs, secondsHint) {
  const w = Math.max(1, Math.round(sr / (2 * 3500))), r = sr / fs;
  const passes = [0, 1, 2].map(() => ({ s: 0, ring: new Float64Array(w), k: 0, n: 0 }));
  let out = new Float32Array(Math.ceil((secondsHint || 60) * fs) + 1024), nOut = 0, j = 0, prev = 0;
  const put = v => { if (nOut === out.length) { const o = new Float32Array(out.length * 2); o.set(out); out = o; } out[nOut++] = v; };
  return {
    push(x) {
      for (let q = 0; q < x.length; q++) {
        let v = x[q];
        for (const P of passes) { if (P.n >= w) P.s -= P.ring[P.k]; P.ring[P.k] = v; P.s += v; P.k = (P.k + 1) % w; P.n++; v = P.s / Math.min(P.n, w); }
        if (j > 0) for (let p = nOut * r; p < j; p = nOut * r) put(prev + (v - prev) * (p - (j - 1)));   // outputs between samples j-1 and j
        prev = v; j++;
      }
    },
    finish() { const total = Math.floor(j / r); while (nOut < total) put(prev); return out.slice(0, total); },
  };
}

async function decodeWhole(f) {
  if (f.size > 400e6) throw new Error('That file is over 400 MB. Trim it, or save just the audio, and try again.');
  return decodeBuffer(await f.arrayBuffer());
}
async function decodeBuffer(buf) {
  let ab;
  try { ab = await new OfflineAudioContext(1, 1, FS).decodeAudioData(buf.slice(0)); }
  catch (e1) {
    try { const AC = window.AudioContext || window.webkitAudioContext; const ac = new AC(); ab = await ac.decodeAudioData(buf.slice(0)); if (ac.close) ac.close(); }
    catch (e2) { throw new Error("This browser can't read the sound in that file. Try Chrome, or convert it to .mp4, .m4a or .wav."); }
  }
  const n = ab.length, ch = ab.numberOfChannels, mono = new Float32Array(n);
  for (let c = 0; c < ch; c++) { const d = ab.getChannelData(c); for (let i = 0; i < n; i++) mono[i] += d[i] / ch; }
  if (ab.sampleRate === FS) return mono;
  return resampleWhole(mono, ab.sampleRate);
}
function resampleWhole(mono, sr) {
  let x = mono; const w = Math.max(1, Math.round(sr / (2 * 3500)));   // gentle low-pass, then resample
  for (let pass = 0; pass < 3; pass++) {
    const y = new Float32Array(x.length); let s = 0;
    for (let i = 0; i < x.length; i++) { s += x[i]; if (i >= w) s -= x[i - w]; y[i] = s / Math.min(i + 1, w); }
    x = y;
  }
  const r = sr / FS, out = new Float32Array(Math.floor(x.length / r));
  for (let i = 0; i < out.length; i++) { const p = i * r, a = Math.floor(p), b = Math.min(a + 1, x.length - 1); out[i] = x[a] + (x[b] - x[a]) * (p - a); }
  return out;
}

function clearCanvas(cv) { const g = cv.getContext('2d'); g.clearRect(0, 0, cv.width, cv.height); }
function drawWave() {
  if (!audio) return;
  const cv = $('wv'), box = cv.parentElement, W = box.clientWidth, H = box.clientHeight, dpr = Math.min(devicePixelRatio || 1, 2);
  cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
  const g = cv.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
  const cols = Math.max(1, Math.floor(W / 3)), per = Math.max(1, Math.floor(audio.length / cols));
  let peak = 1e-6; const amp = new Float32Array(cols);
  for (let c = 0; c < cols; c++) { let m = 0; for (let i = c * per, e = Math.min(audio.length, (c + 1) * per); i < e; i += 4) m = Math.max(m, Math.abs(audio[i])); amp[c] = m; peak = Math.max(peak, m); }
  g.fillStyle = 'rgba(242,162,58,.85)';
  for (let c = 0; c < cols; c++) { const h = Math.max(1.5, amp[c] / peak * (H - 12)); g.fillRect(c * 3, (H - h) / 2, 2, h); }
}
new ResizeObserver(() => drawWave()).observe($('finfo'));

// ---------- the search window ----------
function applyPreset(p) {
  preset = p;
  document.querySelectorAll('[data-w]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.w === p)));
  const now = Date.now() / 1000;
  const lm = file && file.lastModified ? Math.min(file.lastModified / 1000, now) : now;
  let a, b;
  if (p === 'last12') { b = now; a = now - 12 * 3600; }
  else { const h = +p; a = lm - h * 3600; b = Math.min(lm + h * 3600, now); if (b - a > MAX_H * 3600) a = b - MAX_H * 3600; }
  $('from').value = toInput(a); $('to').value = toInput(b);
  refresh();
}
document.querySelectorAll('[data-w]').forEach(b => b.addEventListener('click', () => applyPreset(b.dataset.w)));
['from', 'to'].forEach(id => $(id).addEventListener('input', () => { preset = ''; document.querySelectorAll('[data-w]').forEach(b => b.setAttribute('aria-pressed', 'false')); refresh(); }));
$('station').addEventListener('change', refresh);

// ---------- claimed time: when the file says it was made ----------
// A time in the file name (WIN_20261215_10_18_30, IMG_20261215_101830, VID-20261215-WA0003 has no time) is the start;
// otherwise the file's saved date (often the end of the recording, and wrong for copied or WhatsApp files).
function fileTime(f) {
  const m = /(20\d\d)[-_.]?(\d\d)[-_.]?(\d\d)[ _T-]+(\d\d)[-_.:]?(\d\d)[-_.:]?(\d\d)(?!\d)/.exec(f.name || '');
  if (m && +m[2] >= 1 && +m[2] <= 12 && +m[3] >= 1 && +m[3] <= 31 && +m[4] < 24 && +m[5] < 60 && +m[6] < 60) {
    const t = Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5], +m[6]) / 1000 - PKT;
    if (t >= LOG_START && t <= Date.now() / 1000 + 86400) return { t, src: 'name' };
  }
  if (f.lastModified) return { t: Math.min(f.lastModified / 1000, Date.now() / 1000), src: 'date' };
  return null;
}
function setMode(m) {
  mode = m;
  document.querySelectorAll('[data-mode]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.mode === m)));
  const claim = m === 'claim';
  $('claimBox').hidden = !claim; $('winBox').hidden = !claim;
  $('fromBox').hidden = claim; $('toBox').hidden = claim; $('spresets').hidden = claim;
  $('run').textContent = claim ? 'Check this time' : 'Find the time';
  refresh();
}
document.querySelectorAll('[data-mode]').forEach(b => b.addEventListener('click', () => { modeTouched = true; setMode(b.dataset.mode); }));
document.querySelectorAll('[data-win]').forEach(b => b.addEventListener('click', () => {
  win = +b.dataset.win;
  document.querySelectorAll('[data-win]').forEach(x => x.setAttribute('aria-pressed', String(x === b)));
  refresh();
}));
$('claimT').addEventListener('input', () => { claimTouched = true; claimSrc = ''; refresh(); });
const winText = w => w >= 120 ? Math.round(w / 60) + ' minutes' : '1 minute';

function needS() { return Math.ceil(((audio ? audio.length / FS : 0) + EXTRA_S) / 300) * 300; }   // rounded up to 5 min
function refresh() {
  if (mode === 'claim') return refreshClaim();
  const a = fromInput($('from').value), b = fromInput($('to').value), st = $('station').value;
  let msg = '', ok = !!file && !!audio && !busy;
  if (!file) { msg = 'Pick a file first.'; ok = false; }
  else if (!isFinite(a) || !isFinite(b) || b <= a) { msg = 'The window’s "to" has to be after its "from".'; ok = false; }
  else if (b - a < needS() - 60) { msg = `Search at least ${span(needS())}${audio ? ' for a recording this long' : ''}. A shorter window can’t tell a real fit from a coincidence.`; ok = false; }
  else if (b - a > MAX_H * 3600 + 60) { msg = `That window is ${span(b - a)}. The most we search at once is ${MAX_H} h.`; ok = false; }
  else if (!st) { msg = 'No station to compare with yet.'; ok = false; }
  else {
    const same = day(a) === day(b);
    msg = `We'll search <b>${day(a)}, ${hm(a)}</b> to <b>${same ? '' : day(b) + ', '}${hm(b)} PKT</b> (${span(b - a)}) in <b>${st}</b>'s log.`;
    if (audio && audio.length / FS > b - a - 10) { msg = 'The window is shorter than the recording. Widen it.'; ok = false; }
    if (audio && audio.length / FS < 8) ok = false;
    if (b < LOG_START) { msg = `Our stations started logging on ${day(LOG_START)}, so a recording from before then can't be dated yet.`; ok = false; }
    else if (ok && preset && preset !== 'last12') msg += ' This uses the file’s saved date, which is often wrong for downloaded, copied or WhatsApp files. If you know roughly when it was made, type that day and time in From and To: any date since ' + day(LOG_START) + ' works.';
  }
  setSummary(msg);
  $('run').disabled = !ok;
  if (file && !audio && !$('err').classList.contains('on')) $('run').textContent = 'Reading your file…';
  else $('run').textContent = 'Find the time';
}
function refreshClaim() {
  const c = fromInput($('claimT').value), st = $('station').value, now = Date.now() / 1000;
  let msg = '', ok = !!file && !!audio && !busy;
  const dur = audio ? audio.length / FS : 0;
  if (!file) { msg = 'Pick a file first.'; ok = false; }
  else if (!isFinite(c)) { msg = 'Type when the recording started, in Pakistan time (PKT). If you don’t know, choose “search a window”.'; ok = false; }
  else if (c < LOG_START) { msg = `Our stations started logging on ${day(LOG_START)}, so a recording from before then can't be checked yet.`; ok = false; }
  else if (c + dur > now + 60) { msg = 'That time is in the future. Check the date and time.'; ok = false; }
  else if (!st) { msg = 'No station to compare with yet.'; ok = false; }
  else {
    msg = `We'll check whether it started between <b>${hms(c - win)}</b> and <b>${hms(c + win)} PKT on ${day(c)}</b> in <b>${st}</b>'s log, and compare that with at least 12 hours of the same station's log on other days, where the recording can't be.`;
    if (audio && dur < 8) ok = false;
    if (claimSrc === 'name') msg += ' The time comes from the file’s name. Change it if you know better.';
    else if (claimSrc === 'date') msg += ' The time comes from the file’s saved date, which is often the END of the recording, and often wrong for downloaded, copied or WhatsApp files. Change it if you know better.';
  }
  setSummary(msg);
  $('run').disabled = !ok;
  $('run').textContent = file && !audio && !$('err').classList.contains('on') ? 'Reading your file…' : 'Check this time';
}
function setSummary(msg) {
  const s = $('summary');
  if (msg.includes('<b>')) {           // only our own text and station ids from our server; still build it safely
    s.textContent = ''; msg.split(/(<b>.*?<\/b>)/).forEach(part => { const m = /^<b>(.*)<\/b>$/.exec(part); if (m) { const b2 = document.createElement('b'); b2.textContent = m[1]; s.appendChild(b2); } else s.appendChild(document.createTextNode(part)); });
  } else s.textContent = msg;
}

// ---------- running the match ----------
function step(id, state) { const li = $(id); li.classList.remove('now', 'done'); if (state) li.classList.add(state); }
function showErr(m) { $('errmsg').textContent = m; $('err').classList.add('on'); }
function fail(m) { showErr(m); $('prog').classList.remove('on'); busy = false; refresh(); }

async function getLog(station, a, b) {                  // at most 12 h per request (server rule)
  const r = await fetch(`${base}/api/log?station=${encodeURIComponent(station)}&from=${Math.floor(a)}&to=${Math.ceil(b)}`, { credentials: 'same-origin' });
  if (r.status === 401) { location.href = base + '/login'; throw new Error('Signed out. Sign in and try again.'); }
  if (!r.ok) throw new Error(`Could not download the station log (error ${r.status}).`);
  return r.text();
}
// Rough count of usable seconds in a log (readings marked OK, on the grid, not dead flat like the UPS inverter),
// so we know when we have fetched enough other days. The worker does the exact check (match.py load_log).
function usableSeconds(csv) {
  const f = [];
  for (const line of csv.split('\n')) {
    const p = line.split(','); const v = parseFloat(p[1]);
    if (isFinite(parseFloat(p[0])) && isFinite(v) && (p.length <= 4 || p[4].trim() === 'OK') && v > 49 && v < 51) f.push(v);
  }
  const flat = new Uint8Array(f.length); let sum = 0, sq = 0;
  for (let i = 0; i < f.length; i++) {
    sum += f[i]; sq += f[i] * f[i];
    if (i >= 30) { sum -= f[i - 30]; sq -= f[i - 30] * f[i - 30]; }
    if (i >= 29) { const m = sum / 30; if (Math.sqrt(Math.max(0, sq / 30 - m * m)) < 0.0006) flat.fill(1, i - 29, i + 1); }
  }
  return f.length - flat.reduce((a, b) => a + b, 0);
}

$('run').addEventListener('click', async () => {
  if (busy || !audio) return;
  const claimMode = mode === 'claim', station = $('station').value, dur = audio.length / FS, now = Date.now() / 1000;
  const claim = claimMode ? fromInput($('claimT').value) : null, W = win;
  let t0, t1;
  if (claimMode) { t1 = Math.min(claim + dur + CLAIM_PAD, now); t0 = Math.max(claim - CLAIM_PAD, t1 - MAX_H * 3600); }
  else { t0 = fromInput($('from').value); t1 = fromInput($('to').value); }
  busy = true; refresh();
  $('err').classList.remove('on'); $('res').classList.remove('on'); $('prog').classList.add('on');
  ['s-read', 's-log', 's-search'].forEach(id => step(id, ''));
  $('lines').innerHTML = HS.map(h => `<span id="hl${h}">${h * 50} Hz</span>`).join('');
  $('pbar').style.width = '0';
  step('s-read', 'done');
  $('prog').scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'center' });
  try {
    step('s-log', 'now');
    $('s-log-t').textContent = claimMode ? `Downloading ${station}'s log around ${hm(claim)} on ${day(claim)}` : `Downloading ${station}'s log for ${span(t1 - t0)}`;
    const csv = await getLog(station, t0, t1);
    const otherCsvs = [];
    if (claimMode) {
      // wrong times for sure: the same clock hours on earlier days (back to the first station day), then later days
      let have = Math.max(0, usableSeconds(csv) - dur - 2 * W - 120);
      const offsets = [];
      for (let d = 1; t1 - d * 86400 > DAY0 && offsets.length < 40; d++) offsets.push(-d);
      for (let d = 1; t0 + d * 86400 < now && offsets.length < 60; d++) offsets.push(d);
      for (const d of offsets) {
        if (have >= NULL_NEED || otherCsvs.length >= 12) break;
        const a = Math.max(t0 + d * 86400, DAY0), b = Math.min(t1 + d * 86400, now);
        if (b - a < dur + 600) continue;
        $('s-log-t').textContent = `Downloading other days to compare with: ${day(a)} (${span(have)} of 12 h so far)`;
        const o = await getLog(station, a, b), u = usableSeconds(o);
        if (u < dur + 600) continue;
        otherCsvs.push(o); have += u - dur;
      }
    }
    step('s-log', 'done'); step('s-search', 'now'); $('pbar').style.width = '12%';
    const copy = audio.slice();                          // keep our copy so the same file can be checked again
    const result = await new Promise((resolve, reject) => {
      const w = new Worker(base + '/static/check-worker.js');
      w.onmessage = e => {
        const m = e.data;
        if (m.type === 'progress') {
          $('pbar').style.width = Math.round(12 + 86 * (m.p || 0)) + '%';
          if (m.h) HS.forEach(h => { const el = $('hl' + h); if (el) el.classList.toggle('done', h < m.h); });
        } else if (m.type === 'done') { w.terminate(); resolve(m.result); }
        else if (m.type === 'error') { w.terminate(); reject(new Error(m.message)); }
      };
      w.onerror = e => { w.terminate(); reject(new Error('The matcher stopped: ' + (e.message || 'unknown error'))); };
      w.postMessage({ audio: copy, csv, from: t0, to: t1, claim, window: W, otherCsvs }, [copy.buffer]);
    });
    HS.forEach(h => { const el = $('hl' + h); if (el) el.classList.add('done'); });
    step('s-search', 'done'); $('pbar').style.width = '100%';
    show(result);
  } catch (e) { fail(e.message || String(e)); return; }
  setTimeout(() => $('prog').classList.remove('on'), reduceMotion ? 0 : 500);
  busy = false; refresh();
});

// ---------- the result ----------
// odds as match.py prints them: "-log10 of the chance" -> "about 1 in N"
function odds(lp) { return lp == null || !isFinite(lp) ? 'unknown' : lp >= 9 ? 'better than 1 in a billion' : 'about 1 in ' + Math.round(Math.pow(10, Math.max(lp, 0))).toLocaleString('en-US'); }
const CHIP = { 'MATCH': 'Match', 'LIKELY': 'Likely', 'POSSIBLE': 'Possible, check by hand', 'NO MATCH': 'No match', 'NO VERDICT': 'No verdict',
  'NO EVIDENCE': 'No evidence either way', "CAN'T CHECK": 'Can’t check', 'CLAIM CONTRADICTED': 'Claim contradicted', 'CONFLICT': 'Conflict' };
const hasTime = v => v === 'MATCH' || v === 'LIKELY' || v === 'POSSIBLE';
const shownTime = r => hasTime(r.verdict) ? r.start : r.verdict === 'CLAIM CONTRADICTED' ? r.blind.start : null;
function show(r) {
  lastR = r;
  const v = r.verdict, claim = r.mode === 'claim', t = shownTime(r);
  const cls = v === 'MATCH' ? 'm' : v === 'CLAIM CONTRADICTED' ? 'x' : hasTime(v) || v === 'CONFLICT' ? 'p' : 'n';
  const res = $('res'); res.classList.remove('m', 'p', 'n', 'x'); res.classList.add(cls);
  $('chip').textContent = CHIP[v] || v;
  const when = $('when'); when.textContent = '';
  if (t == null) when.append('Can’t tell');
  else {
    when.append(hms(t, true) + ' PKT');
    const sm = document.createElement('small');
    sm.textContent = v === 'CLAIM CONTRADICTED' ? `${day(t)}: when it fits instead (not the time you gave)` : `${day(t)}: when the recording started`;
    when.appendChild(sm);
  }
  const lm = file && file.lastModified ? file.lastModified / 1000 : null;
  const o = odds(r.logp), lit = hasTime(v) ? r.used : [];   // lines at a random wrong time mean nothing
  const yours = claim ? `${hms(r.claim)} PKT on ${day(r.claim)}, give or take ${winText(r.window)}` : '';
  let say;
  if (claim) {
    if (v === 'MATCH') say = `Yes. The hum fits the grid at ${hms(r.start)} PKT on ${day(r.start)}, inside the time you gave (${yours}). The chance that a wrong time in a window this size fits this well by coincidence is ${o}.`;
    else if (v === 'LIKELY') say = `Probably. The best fit inside the time you gave is ${hms(r.start)} PKT. The chance of a coincidence this good is ${o}: strong, but short of a match (better than 1 in 1,000).`;
    else if (v === 'POSSIBLE') say = `Maybe. The best fit inside the time you gave is ${hms(r.start)} PKT, but a coincidence this good has a chance of ${o}, so don’t rely on it. A longer recording would help.`;
    else if (v === 'NO EVIDENCE') say = `Nothing inside the time you gave (${yours}) fits better than coincidence would (${o}). This does NOT mean the claim is false. The hum may be too weak or missing (phones often filter it out, and a laptop on battery hears little of it), or our station was on backup power. A longer recording made near a charger or socket gives the hum more to work with.`;
    else if (v === 'CLAIM CONTRADICTED') say = `The hum does not fit the time you gave (${yours}). It fits ${hms(r.blind.start)} PKT on ${day(r.blind.start)} instead, and clearly so: the chance of a coincidence that good is ${odds(r.blind.logp)}. Either the recording was made then, or the time you gave is wrong.`;
    else if (v === 'CONFLICT') say = `The hum fits the time you gave, but it also fits ${hms(r.blind.start)} PKT on ${day(r.blind.start)} clearly. A recording has only one start time, so neither answer can be trusted. Try a longer piece of the recording.`;
    else if (!r.claimCovered) say = 'Our station has no usable log for that time (it may have been off, or on backup power, which it can’t use), so this time can’t be checked. Try “search a window” on another day if you are not sure of the date.';
    else say = `To judge a fit we compare it with at least 12 hours of the station’s log at times the recording can’t be, but we could only gather about ${span(r.nullSeconds || 0)}. Try again later, or use “search a window”.`;
  } else {
    if (v === 'MATCH') say = `The hum in this recording fits the grid at ${hms(r.start)} PKT on ${day(r.start)}, give or take about a second. The chance that the best time stands out this much from the runner-up by luck is ${o}.`;
    else if (v === 'LIKELY') say = `Most likely started at ${hms(r.start)} PKT on ${day(r.start)}. The chance of standing out this much by luck is ${o}: strong, but short of a match (better than 1 in 1,000).`;
    else if (v === 'POSSIBLE') say = `The best guess is ${hms(r.start)} PKT on ${day(r.start)}, but the chance of standing out this much by luck is ${o}, so don’t rely on it. If you know roughly when it was made, “check a time I know” is far more sensitive.`;
    else if (v === 'NO VERDICT') say = 'Too little station log in this window to tell a real fit from a coincidence (for example, the station was off or on backup power for part of it). Search a longer window: at least 2 hours 10 minutes more than the recording.';
    else say = `No time in the window stands out from the rest (${o}). That doesn’t make it fake: the recording may carry too little hum, or it was made outside this window or while our station was on backup power. If you know roughly when it was made, “check a time I know” needs far less hum.`;
  }
  if (t != null && lm) {
    const d = Math.min(Math.abs(lm - t), Math.abs(lm - (t + r.duration)));   // iPhone dates the start, others the end
    if (d > 120) { const away = d < 7200 ? Math.round(d / 60) + ' minutes' : d < 172800 ? Math.round(d / 3600) + ' hours' : Math.round(d / 86400) + ' days'; say += ` The file’s own date is ${away} away from that, which is normal for copied or forwarded files.`; }
  }
  $('say').textContent = say;
  $('agree').innerHTML = HS.map(h => `<span class="${lit.includes(h * 50) ? 'on' : ''}">${h * 50} Hz</span>`).join('');
  $('st1').textContent = o.replace('better than ', '< ').replace('about ', '');
  $('st1l').textContent = claim ? 'chance a wrong time in your window fits this well (match: better than 1 in 1,000)' : 'chance the best time stands out this much by luck (match: better than 1 in 1,000)';
  $('st2').textContent = r.score != null && isFinite(r.score) ? r.score.toFixed(1) : 'n/a';
  $('st3').textContent = hasTime(v) ? String(lit.length) : 'n/a';
  $('st4').textContent = Math.round(r.lock * 100) + '%';
  $('figcap').textContent = claim
    ? 'The shaded band is the time you gave. A real match is a tall spike inside it, taller than anything at the wrong times around it and on the other days we compared with.'
    : 'A real match is one tall, lonely spike. The odds above say how often the best of many wrong times stands out that much by chance.';
  res.classList.add('on');
  drawCurve();
  const lock = $('lock'); lock.textContent = '';
  const mx = Math.max(0.05, ...r.trace);
  r.trace.forEach((x, i) => { const b = document.createElement('i'); b.style.height = Math.max(4, x / mx * 100) + '%'; b.title = `${mmss(i * r.traceStep)} to ${mmss((i + 1) * r.traceStep)}: ${Math.round(x * 100)}%`; lock.appendChild(b); });
  $('lockcap').textContent = `How much of the strongest hum line follows the grid, every ${r.traceStep} s through the recording${hasTime(v) ? '' : claim ? ' (at the best time inside the time you gave)' : ' (at the best time found, which may be a coincidence)'}. A stretch that drops to nothing can mean the hum was drowned out there, or the clip was edited.`;
  res.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'start' });
}

function drawCurve() {
  const r = lastR; if (!r || !$('res').classList.contains('on')) return;
  const fig = $('fig'), cv = $('cv'), W = fig.clientWidth, H = fig.clientHeight, dpr = Math.min(devicePixelRatio || 1, 2);
  cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
  const g = cv.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
  const c = r.curve, n = c.length, lo = Math.min(...c), top = lo + Math.max(1e-9, Math.max(...c) - lo) * 1.1, L = 12, R = 10, B = 22, sp = Math.max(1, r.logSeconds);
  const X = t => L + t / sp * (W - L - R), Y = z => H - B - Math.max(0, z - lo) / (top - lo) * (H - B - 10);
  const col = getComputedStyle($('res')).getPropertyValue('--rc').trim() || '#F2A23A';
  g.font = '11px "IBM Plex Sans", sans-serif'; g.fillStyle = '#8494B2'; g.strokeStyle = 'rgba(132,148,178,.16)'; g.lineWidth = 1;
  g.beginPath(); g.moveTo(L, Y(lo)); g.lineTo(W - R, Y(lo)); g.stroke();
  const ticks = W < 520 ? 3 : 6;
  for (let i = 0; i <= ticks; i++) { const t = sp * i / ticks, x = X(t); g.fillText(hm(r.logStart + t), Math.min(W - R - 30, Math.max(L, x - 14)), H - 6); }
  if (r.mode === 'claim' && r.claim != null) {           // the claimed window
    const a = X(r.claim - r.window - r.logStart), b = X(r.claim + r.window - r.logStart);
    g.fillStyle = 'rgba(132,148,178,.16)'; g.fillRect(Math.max(L, a), 10, Math.max(2, Math.min(W - R, b) - Math.max(L, a)), H - B - 10);
  }
  // area under the curve, then the line
  const grad = g.createLinearGradient(0, 10, 0, H - B); grad.addColorStop(0, 'rgba(242,162,58,.35)'); grad.addColorStop(1, 'rgba(242,162,58,0)');
  g.beginPath(); g.moveTo(X(0), Y(lo));
  c.forEach((z, i) => g.lineTo(X(i * r.curveSeconds / n), Y(z)));
  g.lineTo(X((n - 1) * r.curveSeconds / n), Y(lo)); g.closePath(); g.fillStyle = grad; g.fill();
  g.strokeStyle = '#F2A23A'; g.lineWidth = 1.4; g.beginPath();
  c.forEach((z, i) => { const x = X(i * r.curveSeconds / n), y = Y(z); i ? g.lineTo(x, y) : g.moveTo(x, y); }); g.stroke();
  const t = shownTime(r);
  if (t != null) {
    const i = Math.min(n - 1, Math.max(0, Math.round((t - r.logStart) / r.curveSeconds * n)));
    let z = c[i]; for (let q = Math.max(0, i - 1); q <= Math.min(n - 1, i + 1); q++) z = Math.max(z, c[q]);
    const bx = X(t - r.logStart), by = Y(z);
    g.fillStyle = col; g.beginPath(); g.arc(bx, by, 5.5, 0, 7); g.fill();
    g.strokeStyle = col; g.globalAlpha = .4; g.beginPath(); g.arc(bx, by, 10, 0, 7); g.stroke(); g.globalAlpha = 1;
    const label = hms(t), tw = g.measureText(label).width;
    g.fillStyle = '#F4F1EA'; g.fillText(label, Math.min(W - R - tw, Math.max(L, bx - tw / 2)), Math.max(12, by - 14));
  }
}
new ResizeObserver(() => drawCurve()).observe($('fig'));

// ---------- copy and reset ----------
$('copy').addEventListener('click', async () => {
  const r = lastR; if (!r) return;
  const name = file ? file.name : 'recording', st = $('station').value;
  const claimTxt = r.mode === 'claim' ? `claimed ${hms(r.claim)} PKT on ${day(r.claim)} +- ${winText(r.window)}` : '';
  const t = r.mode === 'claim'
    ? (hasTime(r.verdict)
      ? `GridPrint: "${name}" ${claimTxt}: ${r.verdict}, started at ${hms(r.start, true)} PKT (coincidence ${odds(r.logp)}, station ${st})`
      : r.verdict === 'CLAIM CONTRADICTED'
        ? `GridPrint: "${name}" ${claimTxt}: CLAIM CONTRADICTED, it fits ${hms(r.blind.start, true)} PKT on ${day(r.blind.start)} instead (coincidence ${odds(r.blind.logp)}, station ${st})`
        : `GridPrint: "${name}" ${claimTxt}: ${r.verdict} (station ${st})`)
    : !hasTime(r.verdict)
      ? `GridPrint: ${r.verdict === 'NO VERDICT' ? 'no verdict (window too short)' : 'no match'} for "${name}" in ${st}'s log (${$('summary').textContent})`
      : `GridPrint: "${name}" started at ${hms(r.start, true)} PKT on ${day(r.start)} (${r.verdict}, coincidence ${odds(r.logp)}, station ${st})`;
  try { await navigator.clipboard.writeText(t); $('copy').textContent = 'Copied'; }
  catch (e) { $('copy').textContent = 'Copy blocked'; }
  setTimeout(() => { $('copy').textContent = 'Copy result'; }, 1600);
});
$('again').addEventListener('click', () => {
  if (busy) return;
  file = null; audio = null; lastR = null; decoding = null; claimTouched = false; modeTouched = false; claimSrc = ''; $('claimT').value = '';
  $('file').value = ''; $('finfo').classList.remove('on'); $('drop').hidden = false;
  $('res').classList.remove('on'); $('err').classList.remove('on'); $('c2').classList.add('dim');
  refresh(); window.scrollTo({ top: 0, behavior: reduceMotion ? 'auto' : 'smooth' });
});
refresh();
})();
