// GridPrint recording check: page logic. Decodes the file in the browser, downloads the station log for the
// chosen window, and hands both to check-worker.js (a port of analysis/match.py). The file is never uploaded.
'use strict';
(function () {
const $ = id => document.getElementById(id);
const base = location.pathname.replace(/\/check\/?$/, '').replace(/\/$/, '');
const PKT = 5 * 3600, FS = 8000, MAX_H = 12;
const pad = n => String(n).padStart(2, '0');
const pktParts = u => { const d = new Date((u + PKT) * 1000); return { y: d.getUTCFullYear(), mo: d.getUTCMonth() + 1, d: d.getUTCDate(), h: d.getUTCHours(), mi: d.getUTCMinutes(), s: d.getUTCSeconds(), ms: d.getUTCMilliseconds() }; };
const toLocalInput = u => { const p = pktParts(u); return `${p.y}-${pad(p.mo)}-${pad(p.d)}T${pad(p.h)}:${pad(p.mi)}`; };
const fromLocalInput = v => { const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(v || ''); return m ? Date.UTC(+m[1], m[2] - 1, +m[3], +m[4], +m[5]) / 1000 - PKT : NaN; };
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const fmtDay = u => { const p = pktParts(u); return `${p.d} ${MONTHS[p.mo - 1]} ${p.y}`; };
const fmtTime = (u, tenths) => { const p = pktParts(u); return `${pad(p.h)}:${pad(p.mi)}:${pad(p.s)}${tenths ? '.' + Math.floor(p.ms / 100) : ''}`; };
const fmtSize = b => b > 1e6 ? (b / 1e6).toFixed(1) + ' MB' : Math.max(1, Math.round(b / 1e3)) + ' KB';

let file = null, busy = false;

// ---------- stations ----------
fetch(base + '/api/stations', { credentials: 'same-origin' }).then(r => {
  if (r.status === 401) { location.href = base + '/login'; return []; }
  return r.json();
}).then(list => {
  const sel = $('station'); sel.textContent = '';
  (list || []).forEach(s => { const o = document.createElement('option'); o.value = s.station; o.textContent = s.station; sel.appendChild(o); });
  const isb = [...sel.options].find(o => o.value === 'isb-01'); if (isb) sel.value = 'isb-01';
}).catch(() => {});

// ---------- file ----------
function pick(f) {
  if (!f) return;
  file = f;
  $('fname').textContent = f.name; $('fsize').textContent = fmtSize(f.size);
  const lm = f.lastModified ? f.lastModified / 1000 : Date.now() / 1000;
  $('fdate').textContent = f.lastModified ? `${fmtDay(lm)}, ${fmtTime(lm)} PKT (may be when it was copied, not recorded)` : 'unknown';
  $('finfo').classList.add('on');
  const now = Date.now() / 1000;
  $('from').value = toLocalInput(Math.min(lm, now) - 3 * 3600);
  $('to').value = toLocalInput(Math.min(lm + 3 * 3600, now));
  $('run').disabled = false;
  $('res').classList.remove('on'); $('err').classList.remove('on');
}
$('file').addEventListener('change', e => pick(e.target.files[0]));
const drop = $('drop');
['dragenter', 'dragover'].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.add('over'); }));
['dragleave', 'drop'].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.remove('over'); }));
drop.addEventListener('drop', e => pick(e.dataTransfer.files[0]));

// ---------- decoding: any file the browser can play -> mono samples at 8000/s ----------
async function decode(f) {
  if (f.size > 400e6) throw new Error('That file is over 400 MB. Trim it, or save just the audio, and try again.');
  const buf = await f.arrayBuffer();
  let ab;
  try { ab = await new OfflineAudioContext(1, 1, FS).decodeAudioData(buf.slice(0)); }
  catch (e1) {
    try { const AC = window.AudioContext || window.webkitAudioContext; const ac = new AC(); ab = await ac.decodeAudioData(buf.slice(0)); ac.close && ac.close(); }
    catch (e2) { throw new Error("This browser can't read the sound in that file. Try Chrome, or convert it to .mp4, .m4a or .wav."); }
  }
  const n = ab.length, ch = ab.numberOfChannels, mono = new Float32Array(n);
  for (let c = 0; c < ch; c++) { const d = ab.getChannelData(c); for (let i = 0; i < n; i++) mono[i] += d[i] / ch; }
  if (ab.sampleRate === FS) return mono;
  // resample: three moving averages (low-pass near 3.5 kHz), then linear interpolation to 8000/s
  let x = mono; const w = Math.max(1, Math.round(ab.sampleRate / (2 * 3500)));
  for (let pass = 0; pass < 3; pass++) {
    const y = new Float32Array(x.length); let s = 0;
    for (let i = 0; i < x.length; i++) { s += x[i]; if (i >= w) s -= x[i - w]; y[i] = s / Math.min(i + 1, w); }
    x = y;
  }
  const r = ab.sampleRate / FS, out = new Float32Array(Math.floor(x.length / r));
  for (let i = 0; i < out.length; i++) { const p = i * r, a = Math.floor(p), b = Math.min(a + 1, x.length - 1); out[i] = x[a] + (x[b] - x[a]) * (p - a); }
  return out;
}

// ---------- run ----------
function stage(t, p) { $('stage').textContent = t; $('pbar').style.width = Math.round(p * 100) + '%'; }
function fail(m) { $('errmsg').textContent = m; $('err').classList.add('on'); $('prog').classList.remove('on'); busy = false; $('run').disabled = !file; }

$('run').addEventListener('click', async () => {
  if (!file || busy) return;
  const t0 = fromLocalInput($('from').value), t1 = fromLocalInput($('to').value), station = $('station').value;
  $('err').classList.remove('on'); $('res').classList.remove('on');
  if (!isFinite(t0) || !isFinite(t1) || t1 <= t0) return fail('Pick a search window: "to" has to be after "from".');
  if (t1 - t0 > MAX_H * 3600 + 60) return fail(`The search window can be at most ${MAX_H} hours. Narrow it down.`);
  if (!station) return fail('No station to compare with yet.');
  busy = true; $('run').disabled = true; $('prog').classList.add('on');
  try {
    stage('Reading the sound in your file (on this device)', .03);
    const audio = await decode(file);
    const dur = audio.length / FS;
    if (dur < 8) throw new Error('That recording is shorter than 8 seconds. GridPrint needs more sound to work with.');
    stage(`Got ${Math.round(dur)} s of sound. Downloading the ${station} log for that window`, .12);
    const r = await fetch(`${base}/api/log?station=${encodeURIComponent(station)}&from=${Math.floor(t0)}&to=${Math.ceil(t1)}`, { credentials: 'same-origin' });
    if (r.status === 401) { location.href = base + '/login'; return; }
    if (!r.ok) throw new Error('Could not download the station log (' + r.status + ').');
    const csv = await r.text();
    stage('Searching every possible start time', .2);
    const result = await new Promise((resolve, reject) => {
      const w = new Worker(base + '/static/check-worker.js');
      w.onmessage = e => {
        const m = e.data;
        if (m.type === 'progress') stage(m.stage === 'log' ? 'Cleaning up the station log' : `Searching every possible start time (hum line ${m.h * 50} Hz)`, .2 + .78 * (m.p || 0));
        else if (m.type === 'done') { w.terminate(); resolve(m.result); }
        else if (m.type === 'error') { w.terminate(); reject(new Error(m.message)); }
      };
      w.onerror = e => { w.terminate(); reject(new Error('The matcher stopped: ' + (e.message || 'unknown error'))); };
      w.postMessage({ audio, csv, from: t0, to: t1 }, [audio.buffer]);
    });
    stage('Done', 1);
    show(result);
  } catch (e) { fail(e.message || String(e)); return; }
  $('prog').classList.remove('on'); busy = false; $('run').disabled = false;
});

// ---------- result ----------
function show(r) {
  const chip = $('chip'), v = r.verdict;
  chip.className = 'chip ' + (v === 'MATCH' ? 'm' : v === 'POSSIBLE' ? 'p' : 'n');
  chip.textContent = v === 'MATCH' ? 'MATCH' : v === 'POSSIBLE' ? 'POSSIBLE, CHECK BY HAND' : 'NO MATCH';
  const when = $('when'); when.textContent = '';
  if (v === 'NO MATCH') {
    when.append('Can’t tell');
  } else {
    when.append(fmtTime(r.start, true) + ' PKT');
    const sm = document.createElement('small'); sm.textContent = `${fmtDay(r.start)}: when the recording started`; when.appendChild(sm);
  }
  const lm = file && file.lastModified ? file.lastModified / 1000 : null;
  let say;
  if (v === 'MATCH') say = `The hum in this recording follows the grid at one moment only. It started at ${fmtTime(r.start)} PKT on ${fmtDay(r.start)}, give or take about a second, and ${r.agree.length} separate hum lines (${r.agree.join(', ')} Hz) agree on it.`;
  else if (v === 'POSSIBLE') say = `The best guess is ${fmtTime(r.start)} PKT on ${fmtDay(r.start)}, but it doesn’t stand out enough to be sure${r.agree.length < 2 ? ' (only one hum line points there)' : ''}. Compare it by hand in the explorer, or try a different window.`;
  else say = 'No grid hum in this recording matched anything in the window. That doesn’t mean it’s fake: the recording may carry no usable hum, or it was made outside this window or while our station was on backup power.';
  if (v !== 'NO MATCH' && lm) { const d = Math.abs(lm - (r.start + r.duration)); if (d > 120) { const away = d < 7200 ? Math.round(d / 60) + ' minutes' : d < 172800 ? Math.round(d / 3600) + ' hours' : Math.round(d / 86400) + ' days'; say += ` The file’s own date is ${away} away from that, which is normal for copied or forwarded files.`; } }
  $('say').textContent = say;
  $('st1').textContent = r.strength.toFixed(1);
  $('st2').textContent = isFinite(r.margin) ? r.margin.toFixed(2) + 'x' : 'n/a';
  $('st3').textContent = String(r.agree.length);
  $('st4').textContent = Math.round(r.lock * 100) + '%';
  $('res').classList.add('on');
  drawCurve(r);
  const lock = $('lock'); lock.textContent = '';
  const mx = Math.max(0.05, ...r.trace);
  r.trace.forEach((x, i) => { const b = document.createElement('i'); b.style.height = Math.max(3, x / mx * 100) + '%'; b.title = `${i * r.traceStep}-${(i + 1) * r.traceStep} s: ${Math.round(x * 100)}%`; lock.appendChild(b); });
  $('lockcap').textContent = `How much of the hum follows the grid, every ${r.traceStep} s through the recording. A stretch that drops to nothing in the middle can mean the hum was drowned out there, or the clip was edited.`;
  $('res').scrollIntoView({ behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth', block: 'start' });
}

let lastR = null;
function drawCurve(r) {
  lastR = r;
  const fig = $('fig'), cv = $('cv'), W = fig.clientWidth, H = fig.clientHeight, dpr = Math.min(devicePixelRatio || 1, 2);
  cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
  const g = cv.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
  const c = r.curve, n = c.length, top = Math.max(10, ...c) * 1.08, L = 34, B = 22;
  const span = r.logSeconds, X = i => L + (i * r.curveSeconds / n) / Math.max(1, span) * (W - L - 8), Y = z => H - B - Math.max(0, z) / top * (H - B - 8);
  g.font = '11px IBM Plex Sans, sans-serif'; g.fillStyle = '#8494B2'; g.strokeStyle = 'rgba(132,148,178,.18)'; g.lineWidth = 1;
  [0, 8].forEach(z => { const y = Y(z); g.beginPath(); g.moveTo(L, y); g.lineTo(W - 8, y); g.stroke(); g.fillText(String(z), 8, y + 4); });
  g.setLineDash([4, 4]); g.strokeStyle = 'rgba(61,214,140,.5)'; g.beginPath(); g.moveTo(L, Y(8)); g.lineTo(W - 8, Y(8)); g.stroke(); g.setLineDash([]);
  const ticks = W < 520 ? 3 : 6;
  for (let i = 0; i <= ticks; i++) { const u = r.logStart + span * i / ticks, x = L + i / ticks * (W - L - 8); const p = pktParts(u); g.fillText(`${pad(p.h)}:${pad(p.mi)}`, Math.min(W - 40, Math.max(L, x - 14)), H - 6); }
  g.strokeStyle = '#F2A23A'; g.lineWidth = 1.4; g.beginPath();
  c.forEach((z, i) => { const x = X(i), y = Y(z); i ? g.lineTo(x, y) : g.moveTo(x, y); }); g.stroke();
  if (r.verdict !== 'NO MATCH') {
    const bx = L + (r.start - r.logStart) / Math.max(1, span) * (W - L - 8);
    g.fillStyle = r.verdict === 'MATCH' ? '#3DD68C' : '#F2A23A'; g.beginPath(); g.arc(bx, Y(r.strength), 5, 0, 7); g.fill();
  }
}
new ResizeObserver(() => { if (lastR && $('res').classList.contains('on')) drawCurve(lastR); }).observe($('fig'));
})();
