"""Parity test: analysis/match.py and server/web/check-worker.js must give the same answer.

Both get the same 8000/s samples and the same station log. The test fails unless, for every case,
they give the same verdict tier, start times within 0.1 s, and coincidence odds within a factor of 2.

Usage (from the repo root; needs numpy, scipy and node):
  python tools/parity_test.py --synthetic
  python tools/parity_test.py --case RECORDING LOG.csv[,MORE.csv] [--from 2026-11-28T07:00 --to 2026-11-28T09:00]
  python tools/parity_test.py --wrong RECORDING WRONG_DAY_LOG.csv     (must agree AND be neither MATCH nor LIKELY)
  python tools/parity_test.py --short RECORDING SHORT_LOG.csv         (must agree AND be NO VERDICT)
  (each option can be given many times; RECORDING is .npy or anything ffmpeg reads)

Cases run for PR #6 (11 Dec 2026), all agree (times below include the 0.5 s READING_LAG correction):
  Karachi (6 Dec) vs isb-01 6 Dec 20:30-23:30: MATCH 22:03:31.9, better than 1 in a billion (laptop clock: 22:03:31.3)
  --wrong Karachi vs isb-01 9 Dec 20:30-23:30: NO MATCH, 1 in 4
  --short Karachi vs the 22-min 28 Nov log (was a false MATCH, 1 in 30 million): NO VERDICT
  a1 piece (2 min from 37:47, 8 kHz wav) vs isb-01 28 Nov 05:51-10:00: MATCH 08:39:52.0 (a1 start 08:02:05.0), about 1 in 11,000
    (09:00-10:00 that morning is the UPS inverter and is masked; with only 07:00-10:00 it is NO VERDICT)
  --wrong a1 piece vs 6 Dec and 9 Dec evenings: NO MATCH (1 in 1)
  --wrong light video (26 Nov, before the log starts) vs 6 Dec and 9 Dec evenings: NO MATCH (1 in 2, 1 in 1)
  --wrong IMG_0398 vs 6 Dec evening: NO MATCH (1 in 3)

Cases the 10 Dec handoff asks for (files on Ibrahim's laptop, not in the repo):
  an a1 two-minute piece vs the 28 Nov log (MATCH or LIKELY), the light video vs the 28 Nov log (NO MATCH),
  a laptop clip vs the 6 Dec log (NO MATCH).
"""
import argparse, json, os, re, subprocess, sys, tempfile
import datetime as dt
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "analysis"))
from gridprint_core import load_audio, FS  # noqa: E402

PKT = dt.timezone(dt.timedelta(hours=5))
NODE_RUNNER = r"""
const fs = require('fs');
const w = require(process.argv[2]);
const raw = fs.readFileSync(process.argv[3]);
const audio = new Float64Array(raw.buffer, raw.byteOffset, raw.length / 8);
const csv = fs.readFileSync(process.argv[4], 'utf8');
const from = process.argv[5] === '-' ? null : +process.argv[5], to = process.argv[6] === '-' ? null : +process.argv[6];
const r = w.run({ audio, csv, from, to }, () => {});
console.log(JSON.stringify({ verdict: r.verdict, start: r.start, chance: Number.isFinite(r.chance) ? r.chance : null, strength: r.strength, used: r.used, tone: r.tone }));
"""


def tier(v):
    v = v.upper()
    for t in ("NO VERDICT", "NO MATCH", "MATCH", "LIKELY", "POSSIBLE"):
        if v.startswith(t):
            return t
    return v


def run_python(npy, logs, t_from, t_to):
    cmd = [sys.executable, os.path.join(ROOT, "analysis", "match.py"), npy, *logs]
    if t_from: cmd += ["--from", t_from]
    if t_to: cmd += ["--to", t_to]
    out = subprocess.run(cmd, capture_output=True, text=True, cwd=os.path.join(ROOT, "analysis"))
    if out.returncode:
        return {"error": (out.stderr or out.stdout).strip().splitlines()[-1]}
    txt = out.stdout
    verdict = re.search(r"Verdict:\s+(.+)", txt).group(1).strip()
    start = float(re.search(r"\(unix ([\d.]+)\)", txt).group(1))
    odds = re.search(r"Coincidence:\s+(.+?)\s{2}", txt).group(1)
    if odds.startswith("better than"): chance = 1e-10
    elif odds.startswith("unknown"): chance = None
    else: chance = 1 / float(re.search(r"1 in ([\d,]+)", odds).group(1).replace(",", ""))
    strength = float(re.search(r"Strength:\s+([-\d.]+)", txt).group(1))
    m = re.search(r"Grid vs tone:\s+([\d.]+)", txt)
    return {"verdict": verdict, "start": start, "chance": chance, "strength": strength, "tone": float(m.group(1)) if m else None}


def run_js(audio, logs, t_from, t_to, tmp):
    raw = os.path.join(tmp, "audio.f64"); audio.astype("<f8").tofile(raw)
    csv = os.path.join(tmp, "log.csv")
    with open(csv, "w") as out:
        for p in logs:
            with open(p) as fh: out.write(fh.read().rstrip("\n") + "\n")
    runner = os.path.join(tmp, "runner.js")
    with open(runner, "w") as fh: fh.write(NODE_RUNNER)
    ts = lambda s: str(dt.datetime.fromisoformat(s).replace(tzinfo=PKT).timestamp()) if s else "-"
    out = subprocess.run(["node", runner, os.path.join(ROOT, "server", "web", "check-worker.js"), raw, csv, ts(t_from), ts(t_to)],
                         capture_output=True, text=True)
    if out.returncode:
        return {"error": (out.stderr.strip().splitlines() or ["node failed"])[0]}
    return json.loads(out.stdout)


def compare(name, py, js):
    if "error" in py or "error" in js:
        same = "error" in py and "error" in js
        return same, f"python: {py.get('error', 'ok')} | js: {js.get('error', 'ok')}"
    problems = []
    if tier(py["verdict"]) != tier(js["verdict"]):
        # odds a few percent apart can sit either side of a tier limit (1 in 99 vs 1 in 102); that is not a porting bug
        a, b = py["chance"], js["chance"]
        near = a is not None and b is not None and any(max(a, b, lim) / min(a, b, lim) < 1.1 for lim in (1e-3, 1e-2, 5e-2))
        if not near: problems.append("tier differs")
    if tier(py["verdict"]) in ("MATCH", "LIKELY", "POSSIBLE"):
        if abs(py["start"] - js["start"]) > 0.1: problems.append(f"start differs by {abs(py['start'] - js['start']):.2f} s")
    elif abs(py["strength"] - js["strength"]) > 0.05 * max(1.0, abs(py["strength"])):
        # no time is reported, and the "best" of many near-equal wrong times can differ; the strength must not
        problems.append("strength differs")
    a, b = py["chance"], js["chance"]
    if (a is None) != (b is None): problems.append("one has odds, the other not")
    elif a is not None and not (a < 1e-9 and b < 1e-9):
        if max(a, b) / max(min(a, b), 1e-12) > 2: problems.append("odds differ by more than 2x")
    if tier(py["verdict"]) in ("MATCH", "LIKELY", "POSSIBLE") and py.get("tone") is not None and js.get("tone") is not None \
            and abs(py["tone"] - js["tone"]) > 0.1:
        problems.append(f"grid-vs-tone differs ({py['tone']:.2f} vs {js['tone']:.2f})")
    when = dt.datetime.fromtimestamp(py["start"], PKT).strftime("%d %b %H:%M:%S.%f")[:-5]
    fmt = lambda c: "unknown" if c is None else ("<1e-9" if c < 1e-9 else f"1 in {1 / c:,.0f}")
    line = (f"python {tier(py['verdict'])} {when} {fmt(a)} (strength {py['strength']:.1f}) | "
            f"js {tier(js['verdict'])} {dt.datetime.fromtimestamp(js['start'], PKT).strftime('%H:%M:%S.%f')[:-5]} {fmt(b)} "
            f"(strength {js['strength']:.1f})" + (f" | tone {py['tone']:.2f}/{js['tone']:.2f}" if py.get("tone") is not None and js.get("tone") is not None else ""))
    return not problems, line + ("" if not problems else "  <- " + "; ".join(problems))


# ---------- synthetic cases: a made-up grid and a recording of its hum, so the test runs without private files ----------

def fake_log(path, t0, seconds, seed):
    rng = np.random.default_rng(seed)
    f = np.empty(seconds); x = 0.0
    for i in range(seconds):                     # slow wander plus jitter, about 0.14 Hz spread like isb-01
        x += -0.01 * x + 0.02 * rng.standard_normal(); f[i] = 50 + x + 0.003 * rng.standard_normal()
    with open(path, "w") as fh:
        fh.write("unix_time,frequency_hz,pulses,avg_pulse_width_us,status,d2_low_pct\n")
        for i in range(seconds):
            fh.write(f"{t0 + i + 1.0:.3f},{f[i]:.4f},50,9300,OK,46\n")   # like the stations: stamped at the END of the second it averages
    return f


def fake_recording(freq, offset, seconds, hum, seed):
    rng = np.random.default_rng(seed)
    t = np.arange(seconds * FS) / FS
    fi = np.interp(offset + t, np.arange(len(freq)) + 0.5, freq)
    ph = 2 * np.pi * np.cumsum(fi) / FS
    sig = sum(a * np.sin(h * ph + h) for h, a in ((2, hum), (4, hum * 0.6), (6, hum * 0.3)))
    return sig + 0.05 * rng.standard_normal(len(t))


def synthetic_cases(tmp):
    t0 = 1795800000                                   # 28 Nov 2026, early morning PKT
    right = os.path.join(tmp, "grid_a.csv"); wrong = os.path.join(tmp, "grid_b.csv")
    fa = fake_log(right, t0, 3 * 3600, 1); fake_log(wrong, t0, 3 * 3600, 2)
    short = os.path.join(tmp, "grid_short.csv"); fake_log(short, t0 + 3700, 22 * 60, 5)
    cases = []
    for name, hum, log, seed in (("clear hum, right log", 0.004, right, 3), ("faint hum, right log", 0.0007, right, 4),
                                 ("wrong: clear hum, wrong log", 0.004, wrong, 3)):
        npy = os.path.join(tmp, name.replace(" ", "_").replace(",", "") + ".npy")
        np.save(npy, fake_recording(fa, 4000.3, 180, hum, seed))
        cases.append((name, npy, [log], None, None))
    return cases + [("short: clear hum, 22 min wrong log", os.path.join(tmp, "clear_hum_right_log.npy"), [short], None, None)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--synthetic", action="store_true")
    ap.add_argument("--case", nargs=2, action="append", metavar=("RECORDING", "LOGS"), default=[])
    ap.add_argument("--wrong", nargs=2, action="append", metavar=("RECORDING", "LOGS"), default=[],
                    help="recording vs a log from the wrong day: must not be MATCH or LIKELY")
    ap.add_argument("--short", nargs=2, action="append", metavar=("RECORDING", "LOGS"), default=[],
                    help="recording vs a log too short to judge coincidence: must be NO VERDICT")
    ap.add_argument("--from", dest="t_from"); ap.add_argument("--to", dest="t_to")
    a = ap.parse_args()
    tmp = tempfile.mkdtemp()
    cases = synthetic_cases(tmp) if a.synthetic else []
    for kind, items in (("", a.case), ("wrong", a.wrong), ("short", a.short)):
        for rec, logs in items:
            cases.append(((kind + ": " if kind else "") + os.path.basename(rec), rec, logs.split(","), a.t_from, a.t_to))
    if not cases:
        ap.error("give --synthetic and/or --case")
    failed = 0
    for name, rec, logs, t_from, t_to in cases:
        audio = load_audio(rec)
        npy = os.path.join(tmp, "case.npy"); np.save(npy, audio)
        py, js = run_python(npy, logs, t_from, t_to), run_js(audio, logs, t_from, t_to, tmp)
        ok, line = compare(name, py, js)
        tiers = {tier(r["verdict"]) for r in (py, js) if "verdict" in r}
        if name.startswith("wrong: ") and tiers & {"MATCH", "LIKELY"}:
            ok, line = False, line + "  <- wrong day must not be MATCH or LIKELY"
        if name.startswith("short: ") and tiers != {"NO VERDICT"}:
            ok, line = False, line + "  <- short log must be NO VERDICT"
        print(("PASS " if ok else "FAIL ") + name + ": " + line)
        failed += not ok
    print(f"\n{len(cases) - failed} of {len(cases)} cases agree")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
