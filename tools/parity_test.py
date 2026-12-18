"""Parity test: analysis/match.py (v5) and server/web/check-worker.js must give the same answer.

Both get the same samples (Float32 mono at 8000/s, exactly what the page hands the worker) and the same station
logs. The test fails unless, for every case, they give the same verdict, start times within 0.1 s, and the same
"1 in N" odds (log10 within 0.05; both "better than 1 in a billion" also counts). In claimed-time mode the blind
search that runs alongside must agree too.

Usage (from the repo root; needs numpy, scipy, ffmpeg and node):
  python tools/parity_test.py --synthetic
  python tools/parity_test.py --case RECORDING LOG.csv[,MORE.csv]          blind search
  python tools/parity_test.py --wrong RECORDING WRONG_DAY_LOG.csv          blind, must agree AND be neither MATCH nor LIKELY
  python tools/parity_test.py --short RECORDING SHORT_LOG.csv              blind, must agree AND be NO VERDICT
  python tools/parity_test.py --claim RECORDING LOG.csv "2026-11-28 08:17:00" OTHER1.csv,OTHER2.csv   (or - for none)
  python tools/parity_test.py --wrong-claim RECORDING LOG.csv "TIME" OTHERS   claimed, must not be MATCH, LIKELY or CONFLICT
  options: --window 300 (claimed mode, seconds either side), --from/--to 2026-11-28T07:00 (blind cases only)
  (each case option can be given many times; RECORDING is .npy or anything ffmpeg reads)

Cases run for match.py v5 + the website port (18 Dec 2026), all agree (E = /home/claude/enf on Ibrahim's Claude box):
  --synthetic                                                     9 of 9
  --case  E/bench/clips/a1_0900.flac E/isb01_28nov_full.csv       NO MATCH 08:17:05.2 (true 08:17:05), about 1 in 6
  --claim E/bench/clips/a1_0900.flac E/isb01_28nov_full.csv "2026-11-28 08:17:00"
          E/isb01_1203_08to14PKT.csv,E/isb01_1209_10to16Z.csv     MATCH 08:17:05.2, about 1 in 3,172
  --claim E/clips/ok120.flac E/isb01_1215.csv "2026-12-15 10:28:00" (same two other days)   LIKELY 10:28:30.8, 1 in 134
  --case  E/clips/ok300.flac E/isb01_1215.csv                     MATCH 10:28:30.8, about 1 in 38,522
  --claim E/clips/ok300.flac E/isb01_1215.csv "2026-12-15 10:30:00" (same two)   MATCH 10:28:30.8, about 1 in 23 million
  --claim E/clips/ok300.flac E/isb01_1215.csv "2026-12-15 08:00:00" (same two)   CLAIM CONTRADICTED (fits 10:28:30.8)
  --wrong E/bench/clips/a1_0900.flac E/isb01_1206_18to24Z.csv     NO MATCH
  --wrong-claim E/bench/clips/a1_0900.flac E/isb01_1206_18to24Z.csv "2026-12-06 23:11:00" (same two other days)   NO EVIDENCE
  --wrong-claim E/clips/ok120.flac E/isb01_1215.csv "2026-12-15 12:00:00" (same two)   NO EVIDENCE
  All in one run: 18 of 18 agree.
"""
import argparse, json, math, os, re, subprocess, sys, tempfile
import datetime as dt
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "analysis"))
from gridprint_core import load_audio, FS  # noqa: E402

PKT = dt.timezone(dt.timedelta(hours=5))
TIERS = ("NO VERDICT", "NO MATCH", "NO EVIDENCE", "CAN'T CHECK", "CLAIM CONTRADICTED", "CONFLICT",
         "MATCH", "LIKELY", "POSSIBLE")
LIMITS = (3.0, 2.0, 1.3)         # match.py VERDICTS
NODE_RUNNER = r"""
const fs = require('fs');
const w = require(process.argv[2]);
const job = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const raw = fs.readFileSync(job.audio);
const audio = new Float32Array(raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.length));   // what the page sends
const csv = job.logs.map(p => fs.readFileSync(p, 'utf8').replace(/\n+$/, '') + '\n').join('');
const otherCsvs = job.others.map(p => fs.readFileSync(p, 'utf8'));
const r = w.run({ audio, csv, from: job.from, to: job.to, claim: job.claim, window: job.window, otherCsvs }, () => {});
console.log(JSON.stringify({ verdict: r.verdict, start: r.start == null ? null : r.start, logp: r.logp,
  blind_start: r.blind.start, blind_logp: r.blind.enough ? r.blind.logp : null, strength: r.strength, used: r.used }));
"""


def tier(v):
    v = v.upper()
    for t in TIERS:
        if v.startswith(t):
            return t
    return v


def parse_odds(s):
    """match.py odds() text -> log10 of N (None if unknown)."""
    s = s.strip()
    if s.startswith("better than"):
        return 9.0
    if s.startswith("unknown") or s.startswith("no verdict"):
        return None
    return math.log10(float(re.search(r"1 in ([\d,]+)", s).group(1).replace(",", "")))


def shown(logp):
    """The odds as match.py would print them, back as log10 of N, so both sides are rounded the same way."""
    if logp is None:
        return None
    if logp >= 9:
        return 9.0
    return math.log10(float(f"{10 ** max(logp, 0):.0f}"))


def pkt_ts(s):
    return dt.datetime.fromisoformat(s).replace(tzinfo=PKT).timestamp()


def run_python(npy, c, window):
    cmd = [sys.executable, os.path.join(ROOT, "analysis", "match.py"), npy, *c["logs"]]
    if c["from"]: cmd += ["--from", c["from"]]
    if c["to"]: cmd += ["--to", c["to"]]
    if c["claim"]:
        cmd += ["--claim", c["claim"], "--window", str(window)]
        if c["others"]: cmd += ["--other-days", *c["others"]]
    out = subprocess.run(cmd, capture_output=True, text=True, cwd=os.path.join(ROOT, "analysis"))
    if out.returncode:
        return {"error": ((out.stderr or out.stdout).strip().splitlines() or ["python failed"])[-1]}
    txt = out.stdout
    r = {"verdict": re.search(r"Verdict:\s+(.+)", txt).group(1).strip()}
    m = re.search(r"Started at:.*\(unix ([\d.]+)\)", txt)
    r["start"] = float(m.group(1)) if m else None
    m = re.search(r"Coincidence:\s+(.+?)\s{2}", txt)
    r["logp"] = parse_odds(m.group(1)) if m else None
    m = re.search(r"Strength:\s+([-\d.]+)", txt)
    r["strength"] = float(m.group(1)) if m else None
    if c["claim"]:
        m = re.search(r"Blind search: best (\S+ \S+) PKT, (.+), (better than 1 in a billion|about 1 in [\d,]+|unknown)", txt)
        r["blind_start"] = pkt_ts(m.group(1))
        r["blind_logp"] = None if m.group(2).startswith("no verdict") else parse_odds(m.group(3))
    else:
        r["blind_start"], r["blind_logp"] = r["start"], r["logp"]
    return r


def run_js(raw, c, window, tmp):
    job = {"audio": raw, "logs": c["logs"], "others": c["others"], "window": window,
           "from": pkt_ts(c["from"]) if c["from"] else None, "to": pkt_ts(c["to"]) if c["to"] else None,
           "claim": pkt_ts(c["claim"]) if c["claim"] else None}
    jf = os.path.join(tmp, "job.json")
    with open(jf, "w") as fh: json.dump(job, fh)
    runner = os.path.join(tmp, "runner.js")
    with open(runner, "w") as fh: fh.write(NODE_RUNNER)
    out = subprocess.run(["nice", "node", "--max-old-space-size=4096", runner,
                          os.path.join(ROOT, "server", "web", "check-worker.js"), jf], capture_output=True, text=True)
    if out.returncode:
        err = [l for l in out.stderr.strip().splitlines() if l.startswith("Error")] or out.stderr.strip().splitlines() or ["node failed"]
        return {"error": err[0]}
    r = json.loads(out.stdout)
    r["logp"] = shown(r["logp"]) if r["logp"] is not None and tier(r["verdict"]) not in ("NO VERDICT", "CAN'T CHECK") else None
    r["blind_logp"] = shown(r["blind_logp"])
    return r


def fmt_t(t):
    return "-" if t is None else dt.datetime.fromtimestamp(t, PKT).strftime("%d %b %H:%M:%S.%f")[:-5]


def fmt_o(lp):
    return "unknown" if lp is None else ("<1e-9" if lp >= 9 else f"1 in {10 ** lp:,.0f}")


def compare(py, js):
    if "error" in py or "error" in js:
        same = "error" in py and "error" in js
        return same, f"python: {py.get('error', 'ok')} | js: {js.get('error', 'ok')}"
    problems = []
    tp, tj = tier(py["verdict"]), tier(js["verdict"])
    if tp != tj:
        # odds a hair apart can sit either side of a tier limit; that is not a porting bug
        a, b = py["logp"], js["logp"]
        near = a is not None and b is not None and any(abs(a - L) < 0.05 and abs(b - L) < 0.05 for L in LIMITS)
        if not near: problems.append("verdict differs")
    for key, tol in (("start", 0.1),):
        a, b = py[key], js[key]
        if (a is None) != (b is None): problems.append(f"{key}: one missing")
        elif a is not None and abs(a - b) > tol: problems.append(f"{key} differs by {abs(a - b):.2f} s")
    for key in ("logp", "blind_logp"):
        a, b = py[key], js[key]
        if (a is None) != (b is None): problems.append(f"{key}: one has odds, the other not")
        elif a is not None and not (a >= 9 and b >= 9) and abs(a - b) > 0.05: problems.append(f"{key} differs")
    if abs(py["blind_start"] - js["blind_start"]) > 0.15:   # python prints this one to 0.1 s
        problems.append("blind best time differs")
    if py["strength"] is not None and abs(py["strength"] - js["strength"]) > 0.01 * max(1.0, abs(py["strength"])):
        problems.append("strength differs")
    line = (f"python {tp} {fmt_t(py['start'])} {fmt_o(py['logp'])} | js {tj} {fmt_t(js['start'])} {fmt_o(js['logp'])}"
            f" | blind {fmt_t(py['blind_start'])} {fmt_o(py['blind_logp'])} vs {fmt_t(js['blind_start'])} {fmt_o(js['blind_logp'])}")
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


def case(name, rec, logs, claim=None, others=(), t_from=None, t_to=None):
    return {"name": name, "rec": rec, "logs": list(logs), "claim": claim, "others": list(others), "from": t_from, "to": t_to}


def synthetic_cases(tmp):
    t0 = 1795800000                                   # 27 Nov 2026, 22:20 PKT
    right = os.path.join(tmp, "grid_a.csv"); wrong = os.path.join(tmp, "grid_b.csv")
    fa = fake_log(right, t0, 3 * 3600, 1); fake_log(wrong, t0, 3 * 3600, 2)
    short = os.path.join(tmp, "grid_short.csv"); fake_log(short, t0 + 3700, 22 * 60, 5)
    others = []
    for k, seed in ((1, 6), (2, 7)):                   # two earlier "days", 6.5 h each: wrong times for claimed mode
        p = os.path.join(tmp, f"grid_day{k}.csv"); fake_log(p, t0 - k * 86400, int(6.5 * 3600), seed); others.append(p)
    recs = {}
    for key, hum, seed in (("clear", 0.004, 3), ("faint", 0.0007, 4)):
        recs[key] = os.path.join(tmp, key + ".npy")
        np.save(recs[key], fake_recording(fa, 4000.3, 180, hum, seed))
    when = lambda s: dt.datetime.fromtimestamp(s, PKT).strftime("%Y-%m-%d %H:%M:%S")
    true = t0 + 4000.3 + 0.5                          # log second 0 is the reading stamped t0 + 1, i.e. t0 + 0.5
    return [
        case("clear hum, right log", recs["clear"], [right]),
        case("faint hum, right log", recs["faint"], [right]),
        case("wrong: clear hum, wrong log", recs["clear"], [wrong]),
        case("short: clear hum, 22 min wrong log", recs["clear"], [short]),
        case("claim: clear hum, claimed 2 min early", recs["clear"], [right], when(true - 120), others),
        case("claim: faint hum, claimed 3 min late", recs["faint"], [right], when(true + 180), others),
        case("wrong-claim: clear hum, claimed 1 h late", recs["clear"], [right], when(true + 3600), others),
        case("wrong-claim: clear hum, wrong day", recs["clear"], [wrong], when(true), others),
        case("cant: clear hum, no other days", recs["clear"], [right], when(true), []),
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--synthetic", action="store_true")
    ap.add_argument("--case", nargs=2, action="append", metavar=("RECORDING", "LOGS"), default=[])
    ap.add_argument("--wrong", nargs=2, action="append", metavar=("RECORDING", "LOGS"), default=[],
                    help="recording vs a log from the wrong day: must not be MATCH or LIKELY")
    ap.add_argument("--short", nargs=2, action="append", metavar=("RECORDING", "LOGS"), default=[],
                    help="recording vs a log too short to judge coincidence: must be NO VERDICT")
    ap.add_argument("--claim", nargs=4, action="append", metavar=("RECORDING", "LOGS", "TIME", "OTHERS"), default=[],
                    help='claimed-time mode; TIME in PKT like "2026-11-28 08:17:00"; OTHERS comma-separated or -')
    ap.add_argument("--wrong-claim", nargs=4, action="append", metavar=("RECORDING", "LOGS", "TIME", "OTHERS"), default=[],
                    help="claimed-time mode with a false claim: must not be MATCH, LIKELY or CONFLICT")
    ap.add_argument("--window", type=int, default=300)
    ap.add_argument("--from", dest="t_from"); ap.add_argument("--to", dest="t_to")
    a = ap.parse_args()
    tmp = tempfile.mkdtemp()
    cases = synthetic_cases(tmp) if a.synthetic else []
    for kind, items in (("", a.case), ("wrong", a.wrong), ("short", a.short)):
        for rec, logs in items:
            cases.append(case((kind + ": " if kind else "") + os.path.basename(rec), rec, logs.split(","), t_from=a.t_from, t_to=a.t_to))
    for kind, items in (("claim", a.claim), ("wrong-claim", a.wrong_claim)):
        for rec, logs, when, others in items:
            cases.append(case(f"{kind}: {os.path.basename(rec)} at {when}", rec, logs.split(","), when,
                              [] if others == "-" else others.split(",")))
    if not cases:
        ap.error("give --synthetic and/or some cases")
    failed = 0
    for c in cases:
        audio = load_audio(c["rec"]).astype(np.float32)       # the page hands the worker Float32 samples
        npy = os.path.join(tmp, "case.npy"); np.save(npy, audio)
        raw = os.path.join(tmp, "case.f32"); audio.astype("<f4").tofile(raw)
        py, js = run_python(npy, c, a.window), run_js(raw, c, a.window, tmp)
        ok, line = compare(py, js)
        tiers = {tier(r["verdict"]) for r in (py, js) if "verdict" in r}
        name = c["name"]
        if name.startswith("wrong: ") and tiers & {"MATCH", "LIKELY"}:
            ok, line = False, line + "  <- wrong day must not be MATCH or LIKELY"
        if name.startswith("short: ") and tiers != {"NO VERDICT"}:
            ok, line = False, line + "  <- short log must be NO VERDICT"
        if name.startswith("wrong-claim: ") and tiers & {"MATCH", "LIKELY", "CONFLICT"}:
            ok, line = False, line + "  <- a false claim must not be MATCH, LIKELY or CONFLICT"
        if name.startswith("cant: ") and tiers != {"CAN'T CHECK"}:
            ok, line = False, line + "  <- under 12 h of wrong-time log must be CAN'T CHECK"
        print(("PASS " if ok else "FAIL ") + name + ": " + line, flush=True)
        failed += not ok
    print(f"\n{len(cases) - failed} of {len(cases)} cases agree")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
