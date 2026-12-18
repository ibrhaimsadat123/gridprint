"""Shared GridPrint 1-minute benchmark. Every method is graded here, the same way.

A method is a Python file defining:
    locate(rec_path, log_path) -> dict(best_unix=float, conf=float)
  best_unix: start time it believes (unix seconds). conf: higher = more sure. Nothing else.
Usage: python3 run.py path/to/method.py [--kinds phone,laptop] [--jobs 1] [--quick]
Writes results/<method>.json and prints:
  right-day accuracy (|error| <= 1 s), and for the decision threshold that allows at most
  1 false alarm per 100 wrong-day searches (and 0 of them): how many right-day clips are confidently correct.
--quick uses every 3rd clip. Keep --jobs 1: the machine has 2 cores and other agents share it.
"""
import argparse, importlib.util, json, os, sys, time, numpy as np
from concurrent.futures import ProcessPoolExecutor
HERE = os.path.dirname(os.path.abspath(__file__))

def _load(path):
    spec = importlib.util.spec_from_file_location("method", path); m = importlib.util.module_from_spec(spec)
    sys.path.insert(0, os.path.dirname(os.path.abspath(path))); spec.loader.exec_module(m); return m

def _one(args):
    path, c = args
    m = _load(path); t = time.time()
    try: r = m.locate(c["rec"], c["log"])
    except Exception as e: r = dict(best_unix=float("nan"), conf=float("-inf"), error=repr(e))
    r["secs"] = time.time() - t; return {**c, **r}

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("method"); ap.add_argument("--kinds", default="phone,laptop,laptop_hard")
    ap.add_argument("--jobs", type=int, default=1); ap.add_argument("--quick", action="store_true"); a = ap.parse_args()
    cases = [c for c in json.load(open(os.path.join(HERE, "cases.json")))["cases"] if c["kind"] in a.kinds.split(",")]
    if a.quick:
        recs = sorted({c["rec"] for c in cases})[::3]; cases = [c for c in cases if c["rec"] in recs]
    with ProcessPoolExecutor(a.jobs) as ex: res = list(ex.map(_one, [(a.method, c) for c in cases]))
    os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
    name = os.path.splitext(os.path.basename(a.method))[0]
    json.dump(res, open(os.path.join(HERE, "results", name + ".json"), "w"), indent=1)
    report(res, name)

def report(res, name):
    wrong = np.array([r["conf"] for r in res if r["test"] == "wrong_day"])
    print(f"== {name}: {len(res)} searches, median {np.median([r['secs'] for r in res]):.1f} s each")
    for kind in sorted({r["kind"] for r in res}):
        R = [r for r in res if r["kind"] == kind and r["test"] == "right_day"]
        ok = np.array([abs(r["best_unix"] - r["true_unix"]) <= 1.0 for r in R]); conf = np.array([r["conf"] for r in R])
        line = f"  {kind:12s} right time {ok.sum()}/{len(R)}"
        for fa in (0.01, 0.0):
            thr = np.quantile(wrong, 1 - fa) if fa else wrong.max()
            line += f" | confident+correct at <= {fa*100:.0f}% false alarms: {int(((conf > thr) & ok).sum())}/{len(R)}"
        print(line)
    print(f"  wrong-day searches: {len(wrong)}, highest conf {wrong.max():.3g}")

if __name__ == "__main__": main()
