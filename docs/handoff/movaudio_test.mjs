// Test for movaudio.js (Node 18+): pulls the AAC frames out of an MP4/MOV, wraps them as ADTS
// so ffmpeg can decode them, and prints frame counts and how much of the file was read.
//   node docs/handoff/movaudio_test.mjs IMG_0398.MOV out.aac
//   ffmpeg -i out.aac -ac 1 -ar 8000 -f f32le a.raw   (compare with ffmpeg -i IMG_0398.MOV -map 0:a:0 ...)
import fs from 'fs';
import { findAacTrack, adts, frames } from './movaudio.js';
const [path, outPath = 'out.aac'] = process.argv.slice(2);
const fd = fs.openSync(path, 'r'), size = fs.statSync(path).size;
let bytes = 0;
const read = async (o, n) => { n = Math.max(0, Math.min(n, size - o)); const b = Buffer.alloc(n); fs.readSync(fd, b, 0, n, o); bytes += n; return new Uint8Array(b.buffer, b.byteOffset, n); };
const t = await findAacTrack(read, size);
const out = fs.openSync(outPath, 'w'); let n = 0;
for await (const f of frames(read, t)) { fs.writeSync(out, adts(t, f.length)); fs.writeSync(out, f); n++; }
fs.closeSync(out);
console.log(`${t.codec} ${t.sampleRate} Hz ${t.channels} ch, ${n}/${t.count} frames = ${(n * 1024 / t.sampleRate).toFixed(1)} s,`,
  `priming ${t.skipSeconds.toFixed(3)} s, read ${(100 * bytes / size).toFixed(1)}% of the file`);
