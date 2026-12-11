// movaudio.js (served copy of docs/handoff/movaudio.js, tested on real iPhone files by Ibrahim's Claude).
// Same code, with the ES exports turned into one global, MovAudio, so /check can load it as a plain script.
// tools/build_server.py puts it in front of check.js.
const MovAudio = (() => {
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

async function findAacTrack(read, fileSize) {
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
function adts(t, len) {
  const L = len + 7, ch = t.channels;
  return Uint8Array.of(0xFF, 0xF1, ((t.objectType - 1) << 6) | (t.sri << 2) | (ch >> 2), ((ch & 3) << 6) | (L >> 11), (L >> 3) & 0xFF, ((L & 7) << 5) | 0x1F, 0xFC);
}

// Read every AAC frame in order, coalescing neighbouring frames into one read (iPhone files store
// the audio in chunks between video chunks, so this is a few hundred reads instead of 100k+).
async function* frames(read, t, maxRead = 4 << 20) {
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

return { findAacTrack, adts, frames };
})();
if (typeof module !== 'undefined') module.exports = MovAudio;
