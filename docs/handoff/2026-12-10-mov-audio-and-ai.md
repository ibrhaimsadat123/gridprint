# Handoff: .MOV audio fix for /check, then AI features

**From:** Ibrahim (written with his Claude, 10 Dec 2026)
**For:** Abdullah's Claude
**Status:** Ibrahim has asked Abdullah to do this work, so you may change `server/web/check.js`, `server/web/check-worker.js`, `server/web/check.html` and rebuild `server/gridprint_server.py`. Everything else in `CLAUDE.md` still holds: branch `abdullah/<topic>`, pull request, **no merge and no deploy without Abdullah asking in chat**, no secrets, no em dashes.

Read `CLAUDE.md` and `PROJECT.md` (sections 15 and 16) first. `master` is at `59b71bf` or later: PRs #1, #2 and #3 are merged and that commit is live.

---

## Task 0 (do first): bring the browser matcher in line with `match.py`

PR #3 changed `analysis/match.py`. The verdict is now **the chance of a coincidence** ("1 in N"), not hand-set thresholds. `check-worker.js` still uses the old rules (noise cut-off 5, strength 8/6, ratio 1.5x/1.25x, two hum lines). Until it is ported, the page and `match.py` can disagree.

Port exactly what `match.py` now does (read its `main()`; the comments explain each step):

1. **Evidence per start time:** `combined = sqrt(sum over lines of max(z_h, 0)^2)` at every 1/FB step. No line weighting, no "lines must agree" rule. Per second: max over the FB steps; times without usable log are excluded.
2. **Coincidence:** cut the per-second curve into stretches of `W = max(min(300, usable_seconds // 20), 60)` seconds; skip the stretch within `W/2 + 60` s of the best time; take each remaining stretch's max (only stretches more than half usable). With 8 or more maxima: Gumbel by moments (`beta = std * sqrt(6) / pi`, `mu = mean - 0.5772 * beta`), `chance = 1 - exp(-n_windows * exp(-(best - mu) / beta))`, `n_windows = usable_seconds / W`, clamp to [1e-12, 1]. Fewer than 8: "NO VERDICT, search a longer stretch of log".
3. **Tiers:** MATCH if chance < 1/1000, LIKELY < 1/100, POSSIBLE < 1/20, else NO MATCH. Show "about 1 in N" (or "better than 1 in a billion" below 1e-9).
4. **Lines shown:** lines with z >= 3 at the chosen time ("hum lines carrying it"), for display only.

**Parity test (required):** add `tools/parity_test.py` (or `.mjs`) that runs `match.py` and `check-worker.js` (in Node with a small `self.postMessage` shim) on the same 8 kHz audio and the same log, and fails unless both give the same tier, start times within 0.1 s, and odds within a factor of 2. Use at least: one a1 two-minute piece against the 28 Nov log (should be MATCH or LIKELY), the light video against the 28 Nov log (NO MATCH), one laptop clip against the 6 Dec log (NO MATCH). Ask Ibrahim or Abdullah for the files; they live on their laptops, not in the repo.

---

## Task 1: iPhone .MOV files fail on /check ("can't read the sound")

### What is going on

`check.js` `decode()` reads the **whole file** into memory and hands it to `decodeAudioData`, with a 400 MB cap. iPhone videos break that in two ways (checked on Ibrahim's real files with ffprobe):

| | iPhone .MOV (e.g. `IMG_0398.MOV`) |
|---|---|
| Container | QuickTime (`qt` brand), not plain MP4 |
| Video | HEVC Main 10 |
| Audio | **two** audio tracks: AAC-LC 48 kHz stereo (`mp4a`) **and** Apple spatial audio (`apac`, 4 channels) |
| Other | 6 timed-metadata tracks (`mebx`) |
| Size | 1 to 3 MB per second of video: `IMG_0208.MOV` is 606 MB for 6 min, `a1_quiet.MOV` 952 MB for 50 min |

So: `decodeAudioData` gets a QuickTime file with an extra audio codec it doesn't know, and long videos are refused by the 400 MB cap before decoding even starts. (Ibrahim's Claude found these causes in the files; it did not capture the exact error text in the browser.)

### The fix

Don't decode the video file. **Pull out only the AAC audio frames and decode those:**

1. `movaudio.js` (below, **tested**) reads the file's index (`moov`) with `File.slice`, picks the `mp4a` sound track (skips `apac` and metadata), handles the QuickTime sound description v1 (its `esds` sits inside a `wave` box), works out where every AAC frame is in the file, and reads the edit list so the encoder priming (2112 samples = 44 ms on iPhone) is dropped.
2. `frames()` reads the frames in order, merging neighbouring frames into one read. It touches only the audio bytes: **0.8 to 12% of the file** in tests, so a 1 GB video is fine and the 400 MB cap goes away for MP4/MOV.
3. Decode with **WebCodecs** `AudioDecoder` (gapless, streaming), mix to mono, and resample to 8000/s **as it streams**, so a 50-minute video never holds 1 GB of 48 kHz audio in memory.
4. Keep the old `decodeAudioData` path for everything that isn't MP4/MOV (wav, mp3, ogg, opus, webm), and as a fallback when `AudioDecoder` is missing or `AudioDecoder.isConfigSupported()` says no. The fallback can wrap the frames as ADTS (`adts()` in `movaudio.js`) and call `decodeAudioData` once; limit it to about 20 minutes of audio (memory) and otherwise tell the user to use Chrome or Edge.

How to tell MP4/MOV: bytes 4 to 7 of the file are `ftyp`, or (some QuickTime files) one of `moov`, `mdat`, `wide`, `free` at the top level. Don't trust the extension alone.

### Test results of `movaudio.js` (Node, real files)

| File | Frames found | Audio read | Check |
|---|---|---|---|
| `IMG_0398.MOV` (iPhone 16 Pro Max, 47 s, 95 MB) | 2,196 | 1.1% of file | Wrapped as ADTS and decoded with ffmpeg: **sample-for-sample identical** to ffmpeg decoding the original (correlation 1.0), offset exactly the 44 ms priming that the edit list reports |
| `IMG_0208.MOV` (6 min, 606 MB) | 16,667 = 355.6 s | 0.8% | frame count matches duration |
| `a1_quiet.MOV` (50 min, 952 MB) | 142,150 = 3,032.5 s | 5.4% | matches duration |
| `video_talk_original.MOV` (older iPhone clip) | 6,293 = 134.2 s | 6.7% | matches |
| `a1_quiet_wa.mp4` (WhatsApp copy, 44.1 kHz) | 50,562 = 1,174 s | 12.3% | matches |
| `WIN_..._Pro.mp4` (Windows Camera, no edit list) | 4,210 = 89.8 s | 1.6% | matches |

**Not tested:** the WebCodecs decoding step and the streaming resampler. The Chromium used for headless tests has no AAC decoder. Test those in real Chrome (see acceptance tests).

### `movaudio.js` (in this folder: `docs/handoff/movaudio.js`, test with `node docs/handoff/movaudio_test.mjs FILE.MOV`; copy it into `server/web/`, serve it like the other check scripts, add it to `tools/build_server.py`)

Load it as its own script file (or a module served by the server); the CSP allows scripts only from the site itself and cdn.jsdelivr.net, and no inline scripts.

```js
// movaudio.js: find the AAC sound track in an MP4 / QuickTime .MOV file and list where its encoded
// frames are, without reading the video. Works with iPhone .MOV (QuickTime sound description v1,
// esds inside a 'wave' box, extra spatial-audio 'apac' track and metadata tracks are skipped).
// read(offset, length) -> Promise<Uint8Array> lets it run on a browser File (File.slice) or in Node.
const CONTAINERS = new Set(['moov', 'trak', 'mdia', 'minf', 'stbl', 'edts', 'udta', 'wave']);

async function readBoxes(read, start, end, depth) {
  const out = [];
  let p = start;
  while (p + 8 <= end) {
    const h = await read(p, 16);
    const dv = new DataView(h.buffer, h.byteOffset, h.byteLength);
    let size = dv.getUint32(0), hdr = 8;
    const type = String.fromCharCode(h[4], h[5], h[6], h[7]);
    if (size === 1) { size = Number(dv.getBigUint64(8)); hdr = 16; }
    else if (size === 0) size = end - p;
    if (size < hdr || p + size > end) break;
    out.push({ type, start: p, hdr, size, end: p + size });
    p += size;
  }
  return out;
}

async function child(read, box, type) {
  const kids = await readBoxes(read, box.start + box.hdr, box.end);
  return kids.find(k => k.type === type);
}

async function body(read, box) { return read(box.start + box.hdr, box.size - box.hdr); }

function u32(b, o) { return ((b[o] << 24) >>> 0) + (b[o + 1] << 16) + (b[o + 2] << 8) + b[o + 3]; }
function u64(b, o) { return u32(b, o) * 4294967296 + u32(b, o + 4); }

// MPEG-4 descriptor walk inside esds: return the DecoderSpecificInfo bytes (AudioSpecificConfig)
function ascFromEsds(b) {
  let p = 4;                                           // version + flags
  const len = () => { let n = 0, c; do { c = b[p++]; n = (n << 7) | (c & 0x7f); } while (c & 0x80); return n; };
  while (p < b.length) {
    const tag = b[p++], n = len(), s = p;
    if (tag === 0x03) { p += 2; const f = b[p++]; if (f & 0x80) p += 2; if (f & 0x40) p += 1 + b[p]; if (f & 0x20) p += 2; continue; }
    if (tag === 0x04) { p += 13; continue; }
    if (tag === 0x05) return b.slice(s, s + n);
    p = s + n;
  }
  return null;
}

async function findEsds(read, from, to) {
  // scan for an 'esds' box anywhere in [from, to) (it may sit directly in mp4a or inside 'wave')
  const bytes = await read(from, to - from);
  for (let i = 4; i + 4 <= bytes.length; i++) {
    if (bytes[i] === 0x65 && bytes[i + 1] === 0x73 && bytes[i + 2] === 0x64 && bytes[i + 3] === 0x73) {  // 'esds'
      const size = u32(bytes, i - 4);
      if (size >= 12 && i - 4 + size <= bytes.length) return bytes.slice(i + 4, i - 4 + size);
    }
  }
  return null;
}

export async function findAacTrack(read, fileSize) {
  const top = await readBoxes(read, 0, fileSize);
  const moov = top.find(b => b.type === 'moov');
  if (!moov) throw new Error('No moov box: not an MP4/MOV file, or the file is cut off.');
  const traks = (await readBoxes(read, moov.start + moov.hdr, moov.end)).filter(b => b.type === 'trak');
  const found = [];
  for (const trak of traks) {
    const mdia = await child(read, trak, 'mdia'); if (!mdia) continue;
    const hdlr = await child(read, mdia, 'hdlr'); if (!hdlr) continue;
    const hb = await body(read, hdlr);
    const handler = String.fromCharCode(hb[8], hb[9], hb[10], hb[11]);
    if (handler !== 'soun') continue;
    const mdhd = await body(read, await child(read, mdia, 'mdhd'));
    // edit list: media_time = encoder priming to drop (iPhone: 2112 samples), so time 0 matches the video
    let skipTicks = 0;
    const edts = await child(read, trak, 'edts');
    if (edts) { const elst = await child(read, edts, 'elst');
      if (elst) { const e = await body(read, elst); const v = e[0], n = u32(e, 4);
        for (let i = 0; i < n; i++) { const mt = v === 1 ? u64(e, 8 + 20 * i + 8) : u32(e, 8 + 12 * i + 4);
          if (mt !== 0xFFFFFFFF && !(v === 1 && mt >= 2 ** 63)) { skipTicks = mt; break; } } } }
    const timescale = mdhd[0] === 1 ? u32(mdhd, 20) : u32(mdhd, 12);
    const minf = await child(read, mdia, 'minf'), stbl = await child(read, minf, 'stbl');
    const stsdBox = await child(read, stbl, 'stsd');
    const stsd = await body(read, stsdBox);
    const fmt = String.fromCharCode(stsd[12], stsd[13], stsd[14], stsd[15]);
    found.push(fmt);
    if (fmt !== 'mp4a') continue;                      // skip 'apac' (Apple spatial audio) and others
    const entryStart = stsdBox.start + stsdBox.hdr + 8, entrySize = u32(stsd, 8);
    const ver = (stsd[8 + 16] << 8) | stsd[8 + 17];  // QuickTime sound description version
    const channels = (stsd[8 + 24] << 8) | stsd[8 + 25];
    const skip = ver === 1 ? 36 + 16 : ver === 2 ? 36 + 36 : 36;
    const esds = await findEsds(read, entryStart + skip, entryStart + entrySize);
    if (!esds) throw new Error('AAC track without esds (unsupported file).');
    const asc = ascFromEsds(esds);
    // sample table
    const get = async t => { const b = await child(read, stbl, t); return b ? body(read, b) : null; };
    const stsz = await get('stsz'), stsc = await get('stsc'), stco = await get('stco'), co64 = await get('co64');
    const fixed = u32(stsz, 4), count = u32(stsz, 8);
    const sizes = new Uint32Array(count);
    for (let i = 0; i < count; i++) sizes[i] = fixed || u32(stsz, 12 + 4 * i);
    const chunkOff = [];
    if (stco) { const n = u32(stco, 4); for (let i = 0; i < n; i++) chunkOff.push(u32(stco, 8 + 4 * i)); }
    else { const n = u32(co64, 4); for (let i = 0; i < n; i++) chunkOff.push(u64(co64, 8 + 8 * i)); }
    const runs = []; { const n = u32(stsc, 4); for (let i = 0; i < n; i++) runs.push([u32(stsc, 8 + 12 * i), u32(stsc, 12 + 12 * i)]); }
    const offsets = new Float64Array(count);
    let s = 0;
    for (let r = 0; r < runs.length; r++) {
      const first = runs[r][0] - 1, last = r + 1 < runs.length ? runs[r + 1][0] - 1 : chunkOff.length, per = runs[r][1];
      for (let c = first; c < last && s < count; c++) {
        let o = chunkOff[c];
        for (let k = 0; k < per && s < count; k++) { offsets[s] = o; o += sizes[s]; s++; }
      }
    }
    // AudioSpecificConfig: object type, sample rate index, channels
    const srs = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350];
    const objectType = asc[0] >> 3, sri = ((asc[0] & 7) << 1) | (asc[1] >> 7), ascCh = (asc[1] >> 3) & 15;
    return { codec: 'mp4a.40.' + objectType, asc, sampleRate: srs[sri] || timescale, channels: ascCh || channels,
             timescale, count, sizes, offsets, objectType, sri, tracksSeen: found,
             skipSeconds: skipTicks / timescale };
  }
  throw new Error(found.length ? `No AAC sound track (found: ${found.join(', ')}).` : 'No sound track in this file.');
}

// ADTS header for one AAC frame (used for the decodeAudioData fallback and for testing)
export function adts(t, len) {
  const L = len + 7, ch = t.channels;
  return Uint8Array.of(0xFF, 0xF1, ((t.objectType - 1) << 6) | (t.sri << 2) | (ch >> 2), ((ch & 3) << 6) | (L >> 11), (L >> 3) & 0xFF, ((L & 7) << 5) | 0x1F, 0xFC);
}

// Read every AAC frame in order, coalescing neighbouring frames into one read (iPhone files store
// the audio in chunks between video chunks, so this is a few hundred reads instead of 100k+).
export async function* frames(read, t, maxRead = 4 << 20) {
  let i = 0;
  while (i < t.count) {
    let j = i, end = t.offsets[i] + t.sizes[i];
    while (j + 1 < t.count && t.offsets[j + 1] === end && end - t.offsets[i] + t.sizes[j + 1] <= maxRead) { j++; end += t.sizes[j]; }
    const buf = await read(t.offsets[i], end - t.offsets[i]);
    let p = 0;
    for (let k = i; k <= j; k++) { yield buf.subarray(p, p + t.sizes[k]); p += t.sizes[k]; }
    i = j + 1;
  }
}
```

### Decode sketch for `check.js` (untested; adapt)

```js
// MP4/MOV path: AAC frames -> WebCodecs -> mono -> 8000/s, streaming
async function decodeMp4(file, onProgress) {
  const read = async (o, n) => new Uint8Array(await file.slice(o, o + n).arrayBuffer());
  const t = await findAacTrack(read, file.size);
  if (!('AudioDecoder' in window)) throw new Error('fallback');
  const cfg = { codec: t.codec, sampleRate: t.sampleRate, numberOfChannels: t.channels, description: t.asc };
  if (!(await AudioDecoder.isConfigSupported(cfg)).supported) throw new Error('fallback');
  const rs = makeResampler(t.sampleRate, FS);            // stateful: low-pass + resample across chunks
  let toSkip = Math.round(t.skipSeconds * t.sampleRate), err = null;
  const dec = new AudioDecoder({
    output: ad => {
      const n = ad.numberOfFrames, ch = ad.numberOfChannels, mono = new Float32Array(n), plane = new Float32Array(n);
      for (let c = 0; c < ch; c++) { ad.copyTo(plane, { planeIndex: c, format: 'f32-planar' }); for (let i = 0; i < n; i++) mono[i] += plane[i] / ch; }
      ad.close();
      let x = mono; if (toSkip > 0) { const k = Math.min(toSkip, n); x = mono.subarray(k); toSkip -= k; }
      rs.push(x);
    },
    error: e => { err = e; },
  });
  dec.configure(cfg);
  let i = 0;
  for await (const f of frames(read, t)) {
    dec.decode(new EncodedAudioChunk({ type: 'key', timestamp: Math.round(i * 1024 / t.sampleRate * 1e6), data: f }));
    i++;
    if (dec.decodeQueueSize > 200) await new Promise(r => dec.addEventListener('dequeue', r, { once: true }));
    if (i % 2000 === 0) onProgress && onProgress(i / t.count);
    if (err) throw err;
  }
  await dec.flush(); dec.close();
  if (err) throw err;
  return rs.finish();                                     // Float32Array at FS
}
```

`makeResampler` must give the same result as today's whole-file code (three passes of a moving average of width `round(sr / 7000)`, then linear interpolation to 8000/s), but keep its state (running sums, the last few samples, the fractional read position) between `push()` calls. Collect output in a growable buffer. Check it on one file: whole-file vs streamed output must match to within 1e-4.

### Acceptance tests (in real Chrome, then Edge and Firefox if available)

1. `IMG_0398.MOV` (iPhone, 95 MB) loads, and the waveform shows 47 s.
2. `IMG_0208.MOV` (606 MB) loads without the 400 MB error, in reasonable time, without the tab running out of memory.
3. `a1_quiet.MOV` (952 MB, 50 min) with a window around 28 Nov 08:00 PKT gives **MATCH at 08:02:05.6** (same as `match.py`).
4. `IMG_0208.MOV` gives the same answer as `match.py` (right time 11:36:37, NO MATCH, about 1 in 5).
5. A `.wav` and an `.mp3` still work through the old path.
6. A file with no AAC track (for example a screen recording with Opus audio in WebM) gets a clear message, not a crash.
7. Rebuild with `python3 tools/build_server.py`; `git status` must show the rebuilt server file in the same commit.

---

## Task 2: AI features (what to build, what not to)

Ibrahim asked whether AI could look at footage, see what produces 100 Hz, and pick the algorithm, to rescue faint recordings. His Claude tested the core of that idea on real clips. **Short answer: AI must never change which lines are searched or how strict the verdict is.** It can explain, guide and switch on independent evidence.

### Do NOT build: AI choosing hum lines or lowering the bar

Test (`match.py`, all lines vs 100 Hz only, which is what "AI sees a fan, so use 100 Hz" would do):

| Clip | All lines | 100 Hz only |
|---|---|---|
| IMG_0208 (faint, real) | NO MATCH, 1 in 5 | NO MATCH, 1 in 16 |
| a1 piece (strong, real) | LIKELY, 1 in 788 | **worse:** POSSIBLE, 1 in 33 |
| Light video, **wrong day** | NO MATCH, 1 in 4 | **LIKELY at a wrong time, 1 in 396** |

Why: an AI would say "yes, a 100 Hz source" most strongly when there is a loud steady hum, and a loud steady hum is exactly what lines up by chance with a wrong day (the Karachi trap). Seeing a fan says nothing about *when*; only the wobble matching the log does. Hum sources are also often off camera.

### Build A: "Is there likely to be hum?" pre-check (audio, not video)

- Run a small audio classifier in the browser on the decoded audio (for example YAMNet via TensorFlow.js; check its class list for fan, air conditioning, hum, mains hum, engine). Note: CSP allows scripts only from `'self'` and cdn.jsdelivr.net, and the model files must come from an allowed origin or be served by the server; check `connect-src` before choosing.
- Show it **next to** the result, never inside it: "Sounds like a fan or mains hum in this recording" / "No mains sounds detected; dating is unlikely". It explains a NO MATCH; it never changes the tier or the odds.
- Also show a plain DSP fact that needs no AI: how much steady tone sits near 100/200/300 Hz compared with the noise around it.
- Acceptance: on the laptop clips (no hum) it says "unlikely"; on a1 it says "likely"; the verdicts and odds are byte-identical with and without it.

### Build B: light-flicker evidence (Python first, browser later)

- Mains-powered lights (tube lights, cheap LEDs) flicker at 100 Hz. Phone cameras read the image line by line (rolling shutter), so flicker shows up as moving bands. That is a **second, independent** measurement of the grid, and combining it with the audio adds real certainty.
- Ibrahim's Claude checked two of his iPhone videos: **no flicker** at the expected 10 Hz alias (LED lights or the iPhone's anti-flicker exposure). So this works only in some rooms; don't promise it.
- Do it in Python first (`analysis/`, with ffmpeg reading frames; use the sensor's native orientation, `-noautorotate`, because the bands run along sensor rows): per frame, the row-mean brightness divided by the static scene; the phase of the 100 Hz banding from frame to frame gives the frequency.
- A detector (it can be AI, or simply "is there a 10 Hz banding peak") decides whether to run it. Then combine its evidence with the audio's in the same "1 in N" framework, and add it to the parity test once ported.
- Acceptance: on Ibrahim's two iPhone videos it reports "no flicker found" and does not change their verdicts; on a clip filmed under a tube light it measures a frequency that follows the station log.

### Build C (later): recording guidance

For people who want proof (journalists, activists): while recording, show "hum too faint: move closer to the fan or plug the phone in". It needs a phone app, so it's not for now; note it in `PROJECT.md`.

---

## When you're done

- One PR per task (Task 0, Task 1, Task 2A, Task 2B); say in each what you tested and what you couldn't.
- Add a dated line per task to the changelog in `PROJECT.md`.
- Don't deploy. Tell Abdullah it's ready; he and Ibrahim decide.
