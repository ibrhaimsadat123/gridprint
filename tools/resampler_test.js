// /check: the streaming resampler (MP4/MOV path) must give the same 8000/s samples as the whole-file one.
// Run from the repo root: node tools/resampler_test.js   (exits 1 on failure)
const fs = require('fs');
const src = fs.readFileSync(__dirname + '/../server/web/check.js', 'utf8');
const grab = name => src.slice(src.indexOf('function ' + name), src.indexOf('\n}\n', src.indexOf('function ' + name)) + 3);
const FS = 8000; eval(grab('makeResampler') + grab('resampleWhole'));
let ok = true;
for (const sr of [48000, 44100, 22050, 16000]) {
  const n = sr * 37 + 123, x = new Float32Array(n); let seed = 1;
  for (let i = 0; i < n; i++) { seed = (seed * 16807) % 2147483647; x[i] = Math.sin(i * 2 * Math.PI * 100 / sr) * 0.3 + (seed / 2147483647 - 0.5); }
  const whole = resampleWhole(x, sr), rs = makeResampler(sr, FS, 10);
  for (let p = 0; p < n;) { const k = 1 + Math.floor(Math.random() * 5000); rs.push(x.subarray(p, p + k)); p += k; }
  const st = rs.finish(); let mx = 0;
  for (let i = 0; i < whole.length; i++) mx = Math.max(mx, Math.abs(whole[i] - st[i]));
  const pass = whole.length === st.length && mx < 1e-4; ok = ok && pass;
  console.log(`${pass ? 'PASS' : 'FAIL'} ${sr} Hz: ${whole.length} vs ${st.length} samples, max difference ${mx.toExponential(2)}`);
}
process.exit(ok ? 0 : 1);
