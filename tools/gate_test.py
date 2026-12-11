"""Gate test for match.py: recordings against their right day and against wrong days, at one or more block lengths.

Prints a table per block length: right-day verdicts and timing errors, wrong-day verdicts (any MATCH or LIKELY there
is a false positive), and the grid-vs-tone figure, so a change can be judged the way PR #11's gate was.

Usage (from the repo root; needs numpy, scipy):
  python tools/gate_test.py --right-log 28nov_0550_0900.csv --start 2026-11-28T08:02:05 \\
      --wrong-log 29nov.csv --wrong-log 1dec.csv ... --blocks 16,30 pieces/a1_0000s.wav pieces/a1_0240s.wav ...
A recording's offset into the original is read from its name (..._0480s.wav = 480 s in), so its expected start is
--start + offset. Recordings without an offset are run against the wrong days only.
"""
import argparse, os, re, subprocess, sys
import datetime as dt

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKT = dt.timezone(dt.timedelta(hours=5))
TIERS = ("MATCH", "LIKELY", "POSSIBLE", "NO MATCH", "NO VERDICT")


def run(rec, log, block):
    out = subprocess.run([sys.executable, "match.py", os.path.abspath(rec), os.path.abspath(log), "--block", str(block)],
                         capture_output=True, text=True, cwd=os.path.join(ROOT, "analysis"))
    txt = out.stdout
    if out.returncode or "Verdict:" not in txt:
        return {"tier": "ERROR", "why": (out.stderr or txt).strip().splitlines()[-1:]}
    v = re.search(r"Verdict:\s+(.+)", txt).group(1)
    tier = next(t for t in ("NO VERDICT", "NO MATCH", "MATCH", "LIKELY", "POSSIBLE") if v.startswith(t))
    odds = re.search(r"Coincidence:\s+(.+?)\s{2}", txt).group(1)
    m = re.search(r"Grid vs tone:\s+([\d.]+)", txt)
    return {"tier": tier, "capped": "steady hum" in v, "start": float(re.search(r"\(unix ([\d.]+)\)", txt).group(1)),
            "odds": odds.replace("about ", "").replace("better than ", "< "), "tone": float(m.group(1)) if m else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("recordings", nargs="+")
    ap.add_argument("--right-log"); ap.add_argument("--start", help="PKT start of the original recording")
    ap.add_argument("--wrong-log", action="append", default=[])
    ap.add_argument("--blocks", default="16,30")
    a = ap.parse_args()
    t0 = dt.datetime.fromisoformat(a.start).replace(tzinfo=PKT).timestamp() if a.start else None
    for block in [int(b) for b in a.blocks.split(",")]:
        print(f"\n===== block {block} s =====")
        if a.right_log and t0 is not None:
            counts = dict.fromkeys(TIERS, 0); errs = []
            print("Right day:")
            for rec in a.recordings:
                m = re.search(r"_(\d+)s\.\w+$", rec)
                if not m:
                    continue
                r = run(rec, a.right_log, block); counts[r["tier"]] = counts.get(r["tier"], 0) + 1
                err = r["start"] - (t0 + int(m.group(1))) if "start" in r else None
                if err is not None and abs(err) < 2:
                    errs.append(err)
                print(f"  {os.path.basename(rec):22} {r['tier']:10} {r.get('odds', ''):>16}  error {err:+.2f} s  tone {r.get('tone') or 0:.2f}"
                      + ("  (held: steady hum)" if r.get("capped") else ""))
            print("  " + ", ".join(f"{t} {counts[t]}" for t in TIERS) +
                  (f" | {len(errs)} at the right time, error {min(errs):+.2f} to {max(errs):+.2f} s" if errs else ""))
        if a.wrong_log:
            counts = dict.fromkeys(TIERS, 0); worst = []
            print("Wrong days (any MATCH or LIKELY is a false positive):")
            for rec in a.recordings:
                for log in a.wrong_log:
                    r = run(rec, log, block); counts[r["tier"]] = counts.get(r["tier"], 0) + 1
                    if r["tier"] in ("MATCH", "LIKELY", "POSSIBLE") or r.get("capped"):
                        print(f"  {os.path.basename(rec):22} vs {os.path.basename(log):28} {r['tier']:10} {r.get('odds', ''):>16}  tone {r.get('tone') or 0:.2f}"
                              + ("  (held: steady hum)" if r.get("capped") else ""))
            print(f"  {sum(counts.values())} searches: " + ", ".join(f"{t} {counts[t]}" for t in TIERS))


if __name__ == "__main__":
    main()
