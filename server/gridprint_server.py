"""GridPrint server v4: receives readings from GridPrint Stations, stores them, and serves a
login-protected live + history explorer with AI (Gemini) reports.

Standard library only. Two ways to run:
  * stand-alone:   GRIDPRINT_TOKEN=... GRIDPRINT_USERS='[...]' PORT=12345 python3 gridprint_server.py
  * WSGI host:     point the host at `application` (PythonAnywhere, Nest + gunicorn, ...)

Two kinds of accounts:
  * Built-in: listed in GRIDPRINT_USERS (the WSGI file). Make a password hash with
        python3 gridprint_server.py hash
    and add {"user": "<login name>", "name": "<display name>", "role": "admin"|"viewer", "hash": "<hash>"}.
    Always active; the website can't change or remove them, so admins can never lock themselves out.
  * Registered: anyone can sign up at /register. The account starts "pending" and can't sign in until
    an admin approves it (explorer > Admin > Accounts). Kept in AUTH_DIR/users.json (0600).
Login names are case-insensitive; passwords are not.

Security model
  * Every page, API, data file and script needs a valid session, except: the public pages, the login
    and sign-up pages (GET/POST /login, /register), and POST /ingest (stations, which use their X-Token).
  * Sign-up: max 5 per IP per hour, max 50 waiting for approval, max 500 accounts; a hidden honeypot
    field turns away simple bots. New accounts are viewers and can do nothing until approved.
  * Passwords: PBKDF2-HMAC-SHA256, 310 000 iterations, per-user salt. Never stored in plain text.
  * Sessions: 256-bit random token in an HttpOnly, Secure, SameSite=Strict cookie scoped to /gridprint.
    Only a SHA-256 of the token is kept on disk. Viewer sessions last 12 h (idle); admins can tick
    "remember me" for 30 days. Admins can see and revoke sessions.
  * Brute force: 5 failed logins per account or 20 per IP in 15 min locks further attempts for 15 min.
  * CSRF: SameSite=Strict + Origin check on every POST + per-session CSRF token on admin actions.
  * Headers: strict Content-Security-Policy (no inline scripts), HSTS, no framing, no sniffing,
    no referrer, no caching of private data.
"""
from types import SimpleNamespace
import base64
import bisect
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from array import array
from collections import OrderedDict
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("PORT", "8080"))
TOKEN = os.environ.get("GRIDPRINT_TOKEN", "")
DATA = os.path.expanduser(os.environ.get("GRIDPRINT_DATA", "~/gridprint-data"))
AUTH_DIR = os.path.expanduser(os.environ.get("GRIDPRINT_AUTH", "~/gridprint-auth"))
SECURE_COOKIES = os.environ.get("GRIDPRINT_INSECURE_COOKIES") != "1"     # "1" only for local http testing
PREFIX = "/gridprint"
HEADER = "unix_time,frequency_hz,pulses,avg_pulse_width_us,status,d2_low_pct\n"   # d2_low_pct: optional 6th column (newer firmware)
STATION_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
STATUS = {"OK": 0, "GLITCH": 1, "OUTAGE": 2}
STATUS_NAME = ["OK", "GLITCH", "OUTAGE"]
MAX_SPAN = 31 * 86400
CHECK_MAX_SPAN = 12 * 3600 + 60      # recording check: longest log window one request may ask for
GAP_MIN = 90                    # seconds without any reading before we call it a gap
HERE = os.path.dirname(os.path.abspath(__file__))
COOKIE = "gp_session"
VIEWER_TTL = 12 * 3600          # idle timeout for normal sessions
REMEMBER_TTL = 30 * 86400       # absolute lifetime for "remember me" (admins only)
PBKDF2_ITER = 310_000
UPLOT_CDN = "https://cdn.jsdelivr.net/npm/uplot@1.6.31/dist/"
UPLOT_JS_SRI = "sha384-XMP23k7YSCFr13Xrkxh4IO0v1W+8fB6AP+3Vycxphp2Z0V2vocAZHyuGaFCysrtM"
UPLOT_CSS_SRI = "sha384-IfV0B7MIOYuO95kO9G5ySKPz/85zqFNOAs8iy4tkK5zd9izhJAB8b7lHrwYqqmYE"

lock = threading.RLock()
last_seen = {}                                   # station -> unix time of newest reading


# ================================================================== storage
def day_name(t):
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")


def day_path(station, day):
    return os.path.join(DATA, station, day + ".csv")


def parse_line(line):
    p = line.strip().split(",")
    if len(p) not in (5, 6):
        return None
    try:
        t = float(p[0]); f = float(p[1]); n = int(p[2]); w = float(p[3])
        d2 = int(p[5]) if len(p) == 6 else 255          # % of the second pin D2 was LOW; 255 = not reported
    except ValueError:
        return None
    if not (1.6e9 < t < 4e9) or p[4] not in STATUS or not math.isfinite(f) or not math.isfinite(w):
        return None
    if not (0 <= d2 <= 100 or d2 == 255):
        return None
    return t, f, n, w, STATUS[p[4]], d2


_cuts = {}                     # station -> sorted list of (start, end) exact power cuts, loaded on first use


def cuts_for(station):
    c = _cuts.get(station)
    if c is None:
        c = []
        try:
            with open(os.path.join(DATA, station, "cuts.log")) as fh:
                for ln in fh:
                    p = ln.split(",")
                    if len(p) == 2:
                        c.append((float(p[0]), float(p[1])))
        except (OSError, ValueError):
            pass
        c.sort(); _cuts[station] = c
    return c


def store_cuts(station, body):
    """Lines '#OUT,start,end' from v2 stations: a power cut timed to the millisecond (last grid cycle
    before it, first one after it). Kept in data/<station>/cuts.log; the same cut sent twice is stored once."""
    new = []
    for ln in body.splitlines():
        if not ln.startswith("#OUT,"):
            continue
        p = ln[5:].split(",")
        try:
            a, b = float(p[0]), float(p[1])
        except (ValueError, IndexError):
            continue
        if 1.6e9 < a < b < 4e9 and b - a < 30 * 86400:
            new.append((a, b))
    if not new:
        return
    with lock:
        c = cuts_for(station)
        add = [x for x in new if not any(abs(x[0] - y[0]) < 0.05 for y in c)]
        if add:
            os.makedirs(os.path.join(DATA, station), exist_ok=True)
            with open(os.path.join(DATA, station, "cuts.log"), "a") as fh:
                for a, b in add:
                    fh.write(f"{a:.3f},{b:.3f}\n")
            c.extend(add); c.sort()


# ------------------------------------------------------------------ harmonics (v2 stations, every 10 s)
# '#HAR,unix,thd,h2,h3,h4,h5,h6,h7,wave_mv' -> data/<station>/harm/<day>.csv (one file per UTC day)
HARM_COLS = ("thd", "h2", "h3", "h4", "h5", "h6", "h7", "mv")
_harm_cache = {}               # path -> (size, rows)


def store_harm(station, body):
    by_day = {}
    for ln in body.splitlines():
        if not ln.startswith("#HAR,"):
            continue
        p = ln[5:].split(",")
        if len(p) != 9:
            continue
        try:
            v = [float(x) for x in p]
        except ValueError:
            continue
        if not (1.6e9 < v[0] < 4e9) or not all(math.isfinite(x) and 0 <= x < 1e5 for x in v[1:]):
            continue
        if v[8] < 50:              # under 50 mV at the pin: no real wave reached the sensor, only noise
            continue
        by_day.setdefault(day_name(v[0]), []).append(v)
    if not by_day:
        return
    with lock:
        for day, rows in by_day.items():
            path = os.path.join(DATA, station, "harm", day + ".csv")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a") as fh:
                for v in rows:
                    fh.write(f"{v[0]:.3f}," + ",".join(f"{x:.2f}" for x in v[1:8]) + f",{v[8]:.0f}\n")


def harm_rows(station, t0, t1):
    out = []
    for day in days_between(t0, t1):
        path = os.path.join(DATA, station, "harm", day + ".csv")
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        c = _harm_cache.get(path)
        if not c or c[0] != size:
            rows = []
            with open(path) as fh:
                for ln in fh:
                    try:
                        rows.append(tuple(float(x) for x in ln.split(",")))
                    except ValueError:
                        pass
            rows.sort()
            c = (size, rows); _harm_cache[path] = c
            if len(_harm_cache) > 40:
                _harm_cache.pop(next(iter(_harm_cache)))
        out.extend(x for x in c[1] if t0 <= x[0] <= t1 and len(x) == 9 and x[8] >= 50)
    return out


# ------------------------------------------------------------------ mains voltage (from the harmonics data)
# The 50 Hz part of the wave at D34 (wave_mv) follows the socket voltage, through the transformer and the
# divider. Volts per mV differ a little per station (transformer, resistors), so an admin calibrates each
# station once against a known voltage. Until then a typical factor gives an estimate: a 230:12 V
# transformer reads ~14.2 V unloaded on ~242 V mains, which gave ~343 mV at isb-01, i.e. ~0.706 V per mV.
VOLT_K_DEFAULT = 0.706
V_NOM, V_LOW, V_HIGH = 230.0, 207.0, 253.0          # 230 V +/- 10 %


def volt_k(station):
    c = _read_json("voltage_cal.json", {}).get(station)
    return (c["k"], True) if isinstance(c, dict) and c.get("k") else (VOLT_K_DEFAULT, False)


def volt_calibrate(station, volts):
    now = time.time()
    rows = harm_rows(station, now - 180, now + 5)
    if len(rows) < 3:
        return None, "No recent wave readings from this station (it needs to have run for 3 minutes)."
    mv = sum(x[8] for x in rows[-6:]) / len(rows[-6:])
    k = volts / mv
    with lock:
        c = _read_json("voltage_cal.json", {})
        c[station] = {"k": k, "volts": volts, "mv": round(mv, 1), "t": now}
        _write_json("voltage_cal.json", c)
    return {"k": round(k, 4), "mv": round(mv, 1)}, None


BK_EDGE_S = 10          # seconds either side of a backup (UPS) stretch that belong to the switch-over


def harm_query(station, t0, t1, bucket, bks=()):
    """Harmonics in the range, averaged into buckets (at least 10 s, one station reading), plus stats.
    The chart shows everything; the stats use only grid readings (not the UPS's output during load-shedding)."""
    rows = harm_rows(station, t0, t1)
    if not rows:
        return None
    on_ups = lambda t: any(a - BK_EDGE_S <= t <= b + BK_EDGE_S for a, b, _, _ in bks)
    b = max(10, bucket)
    T = []; cols = [[] for _ in HARM_COLS]; acc = None; n = 0; key = None
    for x in rows:
        k = int(x[0] // b)
        if k != key and n:
            T.append(round((key + 0.5) * b, 1))
            for i in range(len(HARM_COLS)): cols[i].append(round(acc[i] / n, 2))
            if k - key > 3:                    # station silent: a null point so the chart line breaks
                T.append(round((key + 1.5) * b, 1))
                for i in range(len(HARM_COLS)): cols[i].append(None)
            n = 0
        if n == 0:
            key = k; acc = [0.0] * len(HARM_COLS)
        for i in range(len(HARM_COLS)): acc[i] += x[i + 1]
        n += 1
    T.append(round((key + 0.5) * b, 1))
    for i in range(len(HARM_COLS)): cols[i].append(round(acc[i] / n, 2))
    all_rows = rows
    rows = [x for x in rows if not on_ups(x[0])] or all_rows     # grid only (if anything is left)
    ups_n = len(all_rows) - len(rows) if rows is not all_rows else 0
    thd = [x[1] for x in rows]; worst = max(rows, key=lambda x: x[1])
    mean = lambda i: round(sum(x[i] for x in rows) / len(rows), 2)
    k, cal = volt_k(station)
    vs = [(x[8] * k, x[0]) for x in rows]
    vmin = min(vs); vmax = max(vs)
    volt = {"k": round(k, 4), "calibrated": cal, "nominal": V_NOM, "low": V_LOW, "high": V_HIGH,
            "mean": round(sum(v for v, _ in vs) / len(vs), 1), "min": round(vmin[0], 1), "min_t": vmin[1],
            "max": round(vmax[0], 1), "max_t": vmax[1],
            "sag_s": 10 * sum(1 for v, _ in vs if v < V_LOW), "swell_s": 10 * sum(1 for v, _ in vs if v > V_HIGH)}
    out = {"t": T, **{c: cols[i] for i, c in enumerate(HARM_COLS)}, "bucket": b, "volt": volt,
           "stats": {"n": len(rows), "ups_n": ups_n, "thd_mean": mean(1), "thd_max": round(worst[1], 2), "thd_max_t": worst[0],
                     "thd_p95": round(sorted(thd)[int(0.95 * (len(thd) - 1))], 2),
                     "h3": mean(3), "h5": mean(5), "h7": mean(7), "h2": mean(2), "mv": mean(8)}}
    return out


def decode_gpb(raw):
    """Offline files from v2.2+ stations are compact binary ("GPB1" + records); turn them back into the
    same text lines a live upload carries. Unknown or cut-off records end the decoding."""
    import struct
    out = []; i = 4; n = len(raw)
    tm = lambda sec, ms: f"{sec}.{ms:03d}"
    while i < n:
        tag = raw[i:i + 1]
        if tag == b"R" and i + 14 <= n:
            sec, ms = struct.unpack_from("<IH", raw, i + 1)
            f = int.from_bytes(raw[i + 7:i + 10], "little") / 10000
            w, packed = struct.unpack_from("<HH", raw, i + 10)
            pulses, st, d2 = packed & 0x7F, (packed >> 7) & 3, packed >> 9
            out.append(f"{tm(sec, ms)},{f:.4f},{pulses},{w},{STATUS_NAME[min(st, 2)]},{d2}"); i += 14
        elif tag == b"O" and i + 13 <= n:
            a, ams, b, bms = struct.unpack_from("<IHIH", raw, i + 1)
            out.append(f"#OUT,{tm(a, ams)},{tm(b, bms)}"); i += 13
        elif tag == b"H" and i + 23 <= n:
            sec, ms = struct.unpack_from("<IH", raw, i + 1)
            v = struct.unpack_from("<8H", raw, i + 7)
            out.append(f"#HAR,{tm(sec, ms)}," + ",".join(f"{x / 100:.2f}" for x in v[:7]) + f",{v[7]}"); i += 23
        else:
            break
    return "\n".join(out) + "\n"


def store(station, body):
    store_cuts(station, body)
    store_harm(station, body)
    rows = sorted(r for r in (parse_line(x) for x in body.splitlines()) if r)
    by_day = {}
    for r in rows:
        by_day.setdefault(day_name(r[0]), []).append(r)
    with lock:
        for day, rs in by_day.items():
            path = day_path(station, day)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            new = not os.path.exists(path)
            with open(path, "a") as fh:
                if new:
                    fh.write(HEADER)
                for t, f, n, w, s, d2 in rs:
                    fh.write(f"{t:.3f},{f:.4f},{n},{w:.0f},{STATUS_NAME[s]}" + (f",{d2}\n" if d2 != 255 else "\n"))
        if rows:
            last_seen[station] = max(last_seen.get(station, 0), rows[-1][0])
    return len(rows)


class Day:
    """One day file, parsed into compact arrays and kept up to date incrementally."""
    __slots__ = ("path", "offset", "t", "f", "s", "p")

    def __init__(self, path):
        self.path = path; self.offset = 0
        self.t = array("d"); self.f = array("f"); self.s = array("B"); self.p = array("B")

    def refresh(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self.offset:
            self.__init__(self.path)
        if size == self.offset:
            return
        with open(self.path, "rb") as fh:
            fh.seek(self.offset)
            chunk = fh.read(size - self.offset)
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        self.offset += end + 1
        unsorted = False
        for line in chunk[:end].decode("utf-8", "ignore").splitlines():
            r = parse_line(line)
            if r:
                if self.t and r[0] < self.t[-1]:
                    unsorted = True
                self.t.append(r[0]); self.f.append(r[1]); self.s.append(r[4]); self.p.append(r[5])
        if unsorted:
            order = sorted(range(len(self.t)), key=self.t.__getitem__)
            self.t = array("d", (self.t[i] for i in order))
            self.f = array("f", (self.f[i] for i in order))
            self.s = array("B", (self.s[i] for i in order))
            self.p = array("B", (self.p[i] for i in order))


_days = OrderedDict()


def get_day(station, day):
    path = day_path(station, day)
    if not os.path.exists(path):
        return None
    with lock:
        d = _days.get(path)
        if d is None:
            d = _days[path] = Day(path)
        _days.move_to_end(path)
        while len(_days) > 10:
            _days.popitem(last=False)
        d.refresh()
        return d


def days_between(t0, t1):
    d = datetime.fromtimestamp(t0, tz=timezone.utc).date()
    end = datetime.fromtimestamp(t1, tz=timezone.utc).date()
    while d <= end:
        yield d.strftime("%Y-%m-%d")
        d += timedelta(days=1)


def select(station, t0, t1):
    for day in days_between(t0, t1):
        d = get_day(station, day)
        if not d or not d.t:
            continue
        i = bisect.bisect_left(d.t, t0)
        j = bisect.bisect_right(d.t, t1)
        t, f, s, pp = d.t, d.f, d.s, d.p
        for k in range(i, j):
            yield t[k], f[k], s[k], pp[k]


# ================================================================== backup (inverter/UPS) detection
class BackupDetector:
    """The real grid never holds still: it wanders by several mHz every minute. An inverter or UPS makes its
    own 50 Hz from a crystal, so the reading goes flat (within ~2 mHz). We look at 30-second blocks; four or
    more flat blocks in a row at the same level (2 minutes) mean the socket is on backup power."""
    B, NEED, TOL, MINN = 30, 4, 0.003, 15

    def __init__(self):
        self.blk = None; self.raw = []; self.prev_raw = []; self.last_closed = None
        self.run = []; self.run_mean = None; self.run_prev = []; self.spans = []

    @staticmethod
    def _med(raw):
        v = sorted(f for _, f in raw); return v[len(v) // 2]

    def _flat(self, raw):
        if len(raw) < self.MINN:
            return False
        v = sorted(f for _, f in raw); k = 2 if len(v) >= 20 else 1        # ignore one or two stray readings
        return v[-1 - k] - v[k] <= self.TOL

    def feed(self, t, f):
        b = int(t // self.B)
        if self.blk is not None and b != self.blk:
            self._close(self.raw, self.blk); self.raw = []
        self.blk = b; self.raw.append((t, f))

    def _close(self, raw, blk):
        contiguous = self.last_closed is not None and blk == self.last_closed + 1
        self.last_closed = blk
        if self.run and not contiguous:
            self._end(None)
        med = self._med(raw) if raw else None
        if raw and self._flat(raw) and (not self.run or abs(med - self.run_mean) <= self.TOL):
            if not self.run:
                self.run_mean = med; self.run_prev = self.prev_raw if contiguous else []
            self.run.append(raw)
        else:
            if self.run:
                self._end(raw)
            if raw and self._flat(raw):                                   # a flat block at a new level starts a new run
                self.run_mean = med; self.run_prev = self.prev_raw if contiguous else []; self.run = [raw]
        self.prev_raw = raw

    def _bounds(self, nxt):
        m = self.run_mean; start = self.run[0][0][0]; end = self.run[-1][-1][0]
        for t, f in reversed(self.run_prev):                             # walk back to the exact switch-over second
            if abs(f - m) > self.TOL: break
            start = t
        for t, f in (nxt or []):
            if abs(f - m) > self.TOL: break
            end = t
        return start, end

    def _end(self, nxt):
        if len(self.run) >= self.NEED:
            a, b = self._bounds(nxt)
            self.spans.append((a, b, round(self.run_mean, 4), False))
        self.run = []

    def current(self):
        """Closed spans plus the one still running (if the socket is on backup right now)."""
        out = list(self.spans)
        if self.run and len(self.run) + (1 if self._flat(self.raw) else 0) >= self.NEED:
            a, b = self._bounds(self.raw)
            out.append((a, b, round(self.run_mean, 4), True))
        return out


_bk_cache = {}


def day_backup_spans(station, day):
    d = get_day(station, day)
    if not d or not d.t:
        return []
    with lock:
        c = _bk_cache.get((station, day))
        if c is None or c["t"] is not d.t or c["n"] > len(d.t):
            c = _bk_cache[(station, day)] = {"t": d.t, "n": 0, "det": BackupDetector()}
        det, t, f, s = c["det"], d.t, d.f, d.s
        for k in range(c["n"], len(t)):
            if s[k] == 0:
                det.feed(t[k], f[k])
        c["n"] = len(t)
        if len(_bk_cache) > 40:
            _bk_cache.pop(next(iter(_bk_cache)))
        return det.current()


def backup_spans(station, t0, t1):
    out = []
    for day in days_between(t0, t1):
        for a, b, m, live in day_backup_spans(station, day):
            if b >= t0 and a <= t1:
                out.append((a, b, m, live))
    return out


def scan_last_seen():
    if not os.path.isdir(DATA):
        return
    for station in os.listdir(DATA):
        folder = os.path.join(DATA, station)
        if not os.path.isdir(folder) or not STATION_RE.match(station):
            continue
        files = sorted(x for x in os.listdir(folder) if x.endswith(".csv"))
        if files:
            d = get_day(station, files[-1][:-4])
            if d and d.t:
                last_seen[station] = d.t[-1]


# ================================================================== queries
ROCOF_FAST = 0.05     # Hz per second: a change this fast between two seconds counts as a fast change


def range_query(station, t0, t1, points):
    points = max(20, min(6000, points))
    bucket = max(1, math.ceil((t1 - t0) / points))
    T, MEAN, MIN, MAX, OUT, GL, D2 = [], [], [], [], [], [], []
    ok_n = 0; ok_sum = 0.0; ok_sq = 0.0; lo = hi = None; lo_t = hi_t = None
    total = 0; outage_s = 0; glitches = 0
    rc_w = []; rc_max = None; rc_max_t = None; rc_n = 0   # RoCoF: change between normal seconds, skipping the
    # first and last second around any cut or glitch (those seconds only hold part of a second of cycles)
    events = []; ev_start = ev_last = None; ev_d2 = []
    cur = None; b_sum = 0.0; b_n = 0; b_lo = b_hi = None; b_out = b_gl = b_cnt = 0; b_d2 = []
    bks = backup_spans(station, t0, t1); bk_i = 0; backup_s = 0      # inverter/UPS stretches: shown, but kept out of grid stats
    gaps = []; gap_s = 0; prev_t = None; prev_kind = "ok"            # stretches with NO readings at all (station had no power / no link)
    gap_min = max(GAP_MIN, 2 * bucket + 1)

    def flush():
        T.append(cur)
        if b_n:
            MEAN.append(round(b_sum / b_n, 4)); MIN.append(round(b_lo, 4)); MAX.append(round(b_hi, 4))
        else:
            MEAN.append(None); MIN.append(None); MAX.append(None)
        OUT.append(round(b_out / b_cnt, 3) if b_cnt else 0)
        GL.append(b_gl)
        D2.append(round(sum(b_d2) / len(b_d2)) if b_d2 else None)     # D2 low % during non-OK seconds (sensor diagnosis)

    def ev_close():
        events.append((ev_start, ev_last, round(sum(ev_d2) / len(ev_d2)) if ev_d2 else None))

    for t, f, s, d2 in select(station, t0, t1):
        total += 1
        if prev_t is not None and t - prev_t > GAP_MIN:
            gap_s += int(t - prev_t)
            if t - prev_t > gap_min:
                gaps.append((prev_t, t, prev_kind, False))
                if cur is not None:                                     # a null point so the chart breaks the line
                    flush(); cur = None
                T.append(round((prev_t + t) / 2, 3)); MEAN.append(None); MIN.append(None); MAX.append(None)
                OUT.append(0); GL.append(0); D2.append(None)
        while bk_i < len(bks) and bks[bk_i][1] < t:
            bk_i += 1
        on_bk = s == 0 and bk_i < len(bks) and bks[bk_i][0] <= t
        # the seconds around a switch to or from backup hold the switch-over itself (a jump between the grid
        # and the UPS's own frequency), not grid behaviour: keep them out of RoCoF
        near_bk = any(a - BK_EDGE_S <= t <= b + BK_EDGE_S for a, b, _, _ in bks[max(0, bk_i - 1):bk_i + 2])
        prev_t = t; prev_kind = "backup" if on_bk else "outage" if s == 2 else "ok"
        if s != 0 or near_bk or (rc_w and not 0.5 < t - rc_w[-1][0] < 1.5):
            rc_w = []
        if on_bk:
            backup_s += 1
        elif s == 0:
            rc_w.append((t, f))
            if len(rc_w) >= 4:
                (ta, fa), (tb, fb) = rc_w[-3], rc_w[-2]
                rc = (fb - fa) / (tb - ta)
                if rc_max is None or abs(rc) > abs(rc_max): rc_max, rc_max_t = rc, tb
                if abs(rc) >= ROCOF_FAST: rc_n += 1
                del rc_w[0]
            ok_n += 1; ok_sum += f; ok_sq += f * f
            if lo is None or f < lo: lo, lo_t = f, t
            if hi is None or f > hi: hi, hi_t = f, t
        elif s == 2:
            outage_s += 1
            if ev_start is None or t - ev_last > 3:
                if ev_start is not None:
                    ev_close()
                ev_start = t; ev_d2 = []
            ev_last = t
            if d2 != 255:
                ev_d2.append(d2)
        else:
            glitches += 1
        key = t0 + ((t - t0) // bucket) * bucket if bucket > 1 else round(t, 3)
        if key != cur:
            if cur is not None:
                flush()
            cur = key; b_sum = 0.0; b_n = 0; b_lo = b_hi = None; b_out = b_gl = b_cnt = 0; b_d2 = []
        b_cnt += 1
        if s == 0:
            b_sum += f; b_n += 1
            if b_lo is None or f < b_lo: b_lo = f
            if b_hi is None or f > b_hi: b_hi = f
        elif s == 2:
            b_out += 1
        else:
            b_gl += 1
        if s != 0 and d2 != 255:
            b_d2.append(d2)
    if cur is not None:
        flush()
    if ev_start is not None:
        ev_close()
    end = min(t1, time.time())                                          # still silent right now: the station is offline
    if prev_t is not None and end - prev_t > max(GAP_MIN, 2 * bucket + 1):
        gaps.append((prev_t, end, prev_kind, True)); gap_s += int(end - prev_t)
    mean = ok_sum / ok_n if ok_n else None
    std = math.sqrt(max(0.0, ok_sq / ok_n - mean * mean)) if ok_n else None
    return {
        "station": station, "from": t0, "to": t1, "bucket": bucket,
        "t": T, "mean": MEAN, "min": MIN, "max": MAX, "out": OUT, "gl": GL, "d2": D2,
        "stats": {"readings": total, "ok": ok_n, "mean": mean, "std": std, "min": lo, "max": hi,
                  "min_t": lo_t, "max_t": hi_t, "outage_s": outage_s, "glitches": glitches, "backup_s": backup_s,
                  "gap_s": gap_s, "coverage": round(total / max(1.0, t1 - t0), 4),
                  "rocof_max": None if rc_max is None else round(rc_max, 4), "rocof_t": rc_max_t, "rocof_fast": rc_n},
        "cuts": [[round(a, 3), round(b, 3)] for a, b in cuts_for(station) if b >= t0 and a <= t1][-300:],
        "harm": harm_query(station, t0, t1, bucket, bks),
        "events": [[round(a, 1), round(b, 1), c] for a, b, c in events[-300:]],
        "backup": [[round(a, 1), round(b, 1), m, live] for a, b, m, live in bks[-200:]],
        "gaps": [[round(a, 1), round(b, 1), k, live] for a, b, k, live in gaps[-300:]],
        "last_seen": last_seen.get(station),
    }


def export_csv(station, t0, t1):
    out = [HEADER]
    for day in days_between(t0, t1):
        path = day_path(station, day)
        if not os.path.exists(path):
            continue
        with open(path) as fh:
            for line in fh:
                try:
                    t = float(line.split(",", 1)[0])
                except ValueError:
                    continue
                if t0 <= t <= t1:
                    out.append(line if line.endswith("\n") else line + "\n")
    return "".join(out).encode()


# ================================================================== accounts & sessions
def norm_user(u):
    return " ".join((u or "").split()).casefold()[:64]


def hash_password(pw, salt=None, it=PBKDF2_ITER):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, it)
    return f"pbkdf2_sha256${it}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def check_password(pw, stored):
    try:
        algo, it, salt, dk = stored.split("$")
        it = int(it)
        if algo != "pbkdf2_sha256" or not 100_000 <= it <= 5_000_000:
            return False
        cand = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), it)
        return hmac.compare_digest(cand, base64.b64decode(dk))
    except Exception:
        return False


_DUMMY_HASH = hash_password(secrets.token_hex(8))   # equal timing for unknown usernames


def load_users():
    try:
        raw = json.loads(os.environ.get("GRIDPRINT_USERS", "[]"))
    except ValueError:
        raw = []
    users = {}
    for u in raw:
        if u.get("role") in ("admin", "viewer") and u.get("hash") and u.get("user"):
            users[norm_user(u["user"])] = {"name": u.get("name") or u["user"], "role": u["role"], "hash": u["hash"]}
    return users


USERS = {}                 # built-in accounts from GRIDPRINT_USERS (read once at start)

# Registered accounts: AUTH_DIR/users.json, {login: {user, name, role, hash, status, created, ...}}.
# status: "pending" (signed up, waiting for an admin), "active", "disabled".
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")
PW_MIN = 10
MAX_ACCOUNTS, MAX_PENDING = 500, 50
_signups = {}              # ip -> recent sign-up times


def accounts_file():
    a = _read_json("users.json", {})
    return a if isinstance(a, dict) else {}


def account(nu, reg=None):
    """The account for a normalised login name (built-in or registered), with "status" and "builtin", or None."""
    if nu in USERS:
        return dict(USERS[nu], user=nu, status="active", builtin=True)
    a = (accounts_file() if reg is None else reg).get(nu)
    return dict(a, builtin=False) if isinstance(a, dict) else None


def active_account(nu, reg=None):
    a = account(nu, reg)
    return a if a and a.get("status") == "active" else None


def register(username, name, pw, pw2, note, ip):
    """Sign-up. Returns None when the pending account was created, otherwise an error code for the page."""
    username = username.strip()
    if not USERNAME_RE.match(username):
        return "name"
    nu = norm_user(username)
    if len(pw) < PW_MIN or len(pw) > 256:
        return "short"
    if pw != pw2:
        return "same"
    if nu in pw.casefold():
        return "weak"
    now = time.time()
    with lock:
        recent = [t for t in _signups.get(ip, []) if now - t < 3600]
        if len(recent) >= 5:
            return "slow"
        _signups[ip] = recent + [now]
        reg = accounts_file()
        if nu in USERS or nu in reg:
            return "taken"
    h = hash_password(pw)                              # slow on purpose; done outside the lock
    with lock:
        reg = accounts_file()
        if nu in USERS or nu in reg:
            return "taken"
        if len(reg) >= MAX_ACCOUNTS or sum(1 for v in reg.values() if v.get("status") == "pending") >= MAX_PENDING:
            return "full"
        reg[nu] = {"user": username, "name": " ".join(name.split())[:48] or username, "role": "viewer",
                   "hash": h, "status": "pending", "created": now, "note": " ".join(note.split())[:300], "ip": ip[:45]}
        _write_json("users.json", reg)
    return None


def account_admin(target, action, by):
    """Admin actions on a registered account. Returns an error message or None."""
    nu, me = norm_user(target), norm_user(by)
    if nu in USERS:
        return "Built-in accounts come from the WSGI file and can only be changed there."
    if nu == me:
        return "You can't change your own account here."
    with lock:
        reg = accounts_file(); rec = reg.get(nu)
        if not rec:
            return "No such account."
        if action in ("approve", "enable"):
            rec["status"] = "active"
            rec.setdefault("approved_by", by); rec.setdefault("approved_at", time.time())
        elif action == "disable":
            rec["status"] = "disabled"
        elif action == "make_admin":
            rec["role"] = "admin"
        elif action == "make_viewer":
            rec["role"] = "viewer"
        elif action == "delete":
            del reg[nu]
        else:
            return "Unknown action."
        rec["changed_by"], rec["changed_at"] = by, time.time()
        _write_json("users.json", reg)
    if action in ("disable", "delete", "make_viewer"):
        session_delete(user=nu)                        # takes effect at once on every device
    return None


def change_password(nu, current, new, keep_token, ip):
    """A signed-in user changes their own password. Returns an error message or None."""
    if nu in USERS:
        return "This is a built-in account; its password is set in the WSGI file."
    if login_locked(nu, ip):
        return "Too many wrong passwords. Try again in 15 minutes."
    rec = active_account(nu)
    if not rec or not check_password(current, rec["hash"]):
        login_failed(nu, ip)
        return "Your current password is wrong."
    if len(new) < PW_MIN or len(new) > 256:
        return f"The new password needs at least {PW_MIN} characters."
    if nu in new.casefold():
        return "The new password can't contain your username."
    h = hash_password(new)
    with lock:
        reg = accounts_file()
        if nu not in reg:
            return "No such account."
        reg[nu]["hash"] = h; reg[nu]["pw_changed"] = time.time()
        _write_json("users.json", reg)
    session_delete(user=nu, keep=keep_token)           # sign out every other device
    return None


def accounts_list():
    reg = accounts_file()
    out = [{"user": k, "name": v["name"], "role": v["role"], "status": "active", "builtin": True} for k, v in USERS.items()]
    for k, v in reg.items():
        if k in USERS:
            continue
        out.append({"user": v.get("user", k), "name": v.get("name", k), "role": v.get("role", "viewer"),
                    "status": v.get("status", "pending"), "builtin": False, "created": v.get("created"),
                    "note": v.get("note", ""), "approved_by": v.get("approved_by", "")})
    order = {"pending": 0, "active": 1, "disabled": 2}
    return sorted(out, key=lambda x: (order.get(x["status"], 3), not x["builtin"], -(x.get("created") or 0)))


def _sha(x):
    return hashlib.sha256(x.encode()).hexdigest()


def _auth_path(name):
    return os.path.join(AUTH_DIR, name)


def _read_json(name, default):
    try:
        with open(_auth_path(name)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write_json(name, obj):
    os.makedirs(AUTH_DIR, mode=0o700, exist_ok=True)
    tmp = _auth_path(name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, _auth_path(name))


# ================================================================== remote firmware updates
# An admin uploads a station .bin on the explorer's Admin page. Its version is read out of the file itself
# (the firmware carries the text "GRIDPRINT_FW=<version>;"), so a wrong label cannot make stations loop.
# Every station that runs a different version (and is a target) is offered it in the reply to its next
# upload, downloads it from /fw.bin with its token, checks the MD5 and installs it.
FW_MAX = 0x180000                                  # one program slot in the stations' partitions.csv (1.5 MB)
_fw_seen = None                                    # station -> {"v": version, "t": last report}


def fw_meta():
    m = _read_json("firmware.json", None)
    return m if isinstance(m, dict) and os.path.isfile(_auth_path("firmware.bin")) else None


def fw_seen():
    global _fw_seen
    if _fw_seen is None:
        _fw_seen = _read_json("firmware_seen.json", {})
    return _fw_seen


def fw_note(station, v):
    """Remember which version each station runs (saved when it changes, refreshed in memory)."""
    if not v or not re.match(r"^[0-9A-Za-z._-]{1,20}$", v):
        return
    with lock:
        seen = fw_seen(); old = seen.get(station, {}).get("v")
        seen[station] = {"v": v, "t": time.time()}
        if old != v:
            _write_json("firmware_seen.json", seen)


def fw_offer(station, v):
    m = fw_meta()
    if not m or not v or m["v"] == v:
        return None
    if m["targets"] != "all" and station not in m["targets"]:
        return None
    return {"v": m["v"], "size": m["size"], "md5": m["md5"]}


def fw_upload(blob, targets, who):
    if not (100_000 <= len(blob) <= FW_MAX):
        return None, f"The file is {len(blob):,} bytes; a station program is 0.1 to {FW_MAX:,} bytes."
    if blob[0] != 0xE9:
        return None, "That is not an ESP32 program (.bin from Sketch > Export Compiled Binary, not the merged one)."
    mt = re.search(rb"GRIDPRINT_FW=([0-9A-Za-z._-]{1,20});", blob)
    if not mt:
        return None, "No GRIDPRINT_FW version found in the file. Is it GridPrint station firmware 2.1 or newer?"
    v = mt.group(1).decode()
    meta = {"v": v, "size": len(blob), "md5": hashlib.md5(blob).hexdigest(), "sha256": hashlib.sha256(blob).hexdigest(),
            "uploaded": time.time(), "by": who, "targets": targets}
    with lock:
        os.makedirs(AUTH_DIR, mode=0o700, exist_ok=True)
        tmp = _auth_path("firmware.bin.tmp")
        with open(tmp, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, _auth_path("firmware.bin"))
        _write_json("firmware.json", meta)
    return meta, None


def sessions_load():
    s = _read_json("sessions.json", {})
    now = time.time()
    reg = accounts_file()
    return {k: v for k, v in s.items() if v.get("exp", 0) > now and active_account(norm_user(v.get("user")), reg)}


def session_get(token):
    if not token or len(token) > 100:
        return None
    key = _sha(token)
    with lock:
        s = sessions_load()
        sess = s.get(key)
        if not sess:
            return None
        u = active_account(norm_user(sess["user"]))
        if not u:
            return None
        now = time.time()
        if not sess.get("remember") and now - sess.get("seen", 0) > 300:   # slide the idle timeout
            sess["exp"] = now + VIEWER_TTL; sess["seen"] = now
            s[key] = sess; _write_json("sessions.json", s)
        out = dict(sess)
        out.update(role=u["role"], name=u["name"], id=key[:12])            # role changes apply at once
        return out


def session_create(user, remember, ip, ua):
    token = secrets.token_urlsafe(32)
    now = time.time()
    sess = {"user": user, "created": now, "seen": now, "remember": remember,
            "exp": now + (REMEMBER_TTL if remember else VIEWER_TTL),
            "csrf": secrets.token_urlsafe(24), "ip": ip[:45], "ua": ua[:120]}
    with lock:
        s = sessions_load(); s[_sha(token)] = sess; _write_json("sessions.json", s)
    return token


def session_delete(token=None, prefix=None, everyone=False, user=None, keep=None):
    """Remove sessions: one (token), by id prefix, all of one user (except the `keep` token), or everyone's."""
    with lock:
        s = sessions_load()
        keep_key = _sha(keep) if keep else None
        for k in list(s):
            mine = user and norm_user(s[k].get("user")) == user and k != keep_key
            if everyone or mine or (token and k == _sha(token)) or (prefix and k.startswith(prefix)):
                del s[k]
        _write_json("sessions.json", s)


# ---- login throttling
_fails = {}
FAIL_WINDOW = 900


def _recent(key):
    now = time.time()
    lst = [t for t in _fails.get(key, []) if now - t < FAIL_WINDOW]
    _fails[key] = lst
    return lst


def login_locked(user, ip):
    with lock:
        return len(_recent("u:" + user)) >= 5 or len(_recent("ip:" + ip)) >= 20


def login_failed(user, ip):
    with lock:
        now = time.time()
        _fails["u:" + user] = (_recent("u:" + user) + [now])[-20:]
        _fails["ip:" + ip] = (_recent("ip:" + ip) + [now])[-50:]


def login_ok(user):
    with lock:
        _fails.pop("u:" + user, None)


# ---- settings (Gemini key etc.), stored outside the web root with 0600 permissions
def settings_get():
    return _read_json("settings.json", {})


def settings_set(**kw):
    with lock:
        s = settings_get(); s.update({k: v for k, v in kw.items() if v is not None}); _write_json("settings.json", s)


# ================================================================== Gemini report
def sensor_diag(pct):
    """Explain an outage from how much of the time pin D2 was LOW (newer firmware reports it)."""
    if pct is None:
        return "unknown (older firmware)"
    if pct >= 90:
        return "D2 stuck LOW: fault on the sensor output side (PC817 or pull-up wiring), probably not a real power cut"
    if pct <= 10:
        return "D2 stuck HIGH: no mains signal reached the sensor (real power cut, or transformer side unplugged)"
    return "D2 flickering: loose connection or electrical noise"



ISB_LAT, ISB_LON = 33.6844, 73.0479


def sun_times_pkt(day):
    """Approximate sunrise/sunset in Islamabad (PKT, HH:MM) for a date, NOAA formula, good to ~2 min."""
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    dec = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
           + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    lat = math.radians(ISB_LAT)
    ha = math.degrees(math.acos(math.cos(math.radians(90.833)) / (math.cos(lat) * math.cos(dec)) - math.tan(lat) * math.tan(dec)))
    fmt = lambda m: f"{int(m // 60) % 24:02d}:{int(m % 60):02d}"
    return fmt(720 - 4 * (ISB_LON + ha) - eqt + 300), fmt(720 - 4 * (ISB_LON - ha) - eqt + 300)


def grid_features(station, t0, t1):
    """Shape analysis for the AI narrative: turning points, the moves between them, steepest minutes,
    time in each frequency band, repeating cycles and hourly averages. All numbers come from the data."""
    span = max(60, t1 - t0)
    r = range_query(station, t0, t1, int(min(2000, max(60, span / 10))))
    b = r["bucket"]
    bk = [(a - 5 - b, e + 5) for a, e, _, _ in r.get("backup", [])]      # inverter stretches are not the grid
    pts = [(t, m) for t, m in zip(r["t"], r["mean"]) if m is not None and not any(a <= t <= e for a, e in bk)]
    pk = lambda t: datetime.fromtimestamp(t, tz=timezone(timedelta(hours=5))).strftime("%m-%d %H:%M")
    out = {"analysis_bucket_seconds": b}
    if len(pts) < 5:
        return out
    w = max(1, round(60 / b))                                   # ~1-minute smoothing
    sm = []
    for i in range(len(pts)):
        seg = pts[max(0, i - w // 2): i + w // 2 + 1]
        sm.append((pts[i][0], sum(x[1] for x in seg) / len(seg)))
    vals = [v for _, v in sm]
    mean = sum(vals) / len(vals)
    std = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals))
    # zig-zag turning points: a peak/trough is confirmed once the line reverses by at least `th`
    th = max(0.05, 0.6 * std)
    turns, ext_i, direction = [], 0, 0
    for i in range(1, len(sm)):
        v, e = sm[i][1], sm[ext_i][1]
        if direction >= 0 and v > e or direction <= 0 and v < e:
            if direction == 0:
                direction = 1 if v > e else -1
            ext_i = i
        elif abs(v - e) >= th:
            turns.append((ext_i, "peak" if direction > 0 else "trough"))
            direction, ext_i = -direction, i
    turns = [(0, "start")] + turns + [(len(sm) - 1, "end")]
    moves = []
    for (i, k1), (j, k2) in zip(turns, turns[1:]):
        dt = (sm[j][0] - sm[i][0]) / 60
        if dt <= 0:
            continue
        dv = sm[j][1] - sm[i][1]
        st = datetime.fromtimestamp(sm[i][0], tz=timezone(timedelta(hours=5)))
        moves.append({"from": pk(sm[i][0]), "to": pk(sm[j][0]), "from_hz": round(sm[i][1], 3), "to_hz": round(sm[j][1], 3),
                      "change_hz": round(dv, 3), "minutes": round(dt, 1), "slope_mhz_per_min": round(dv * 1000 / dt, 1),
                      "starts_near_hour_or_half_hour": st.minute in (58, 59, 0, 1, 2, 28, 29, 30, 31, 32)})
    # steepest one-minute changes (rate of change of frequency), spaced at least 5 minutes apart
    lag = max(1, round(60 / b))
    steps = sorted(((sm[i][1] - sm[i - lag][1], i) for i in range(lag, len(sm))), key=lambda x: -abs(x[0]))
    steep, used = [], []
    for dv, i in steps:
        if all(abs(sm[i][0] - sm[u][0]) > 300 for u in used):
            used.append(i)
            steep.append({"at": pk(sm[i][0]), "change_hz_in_1min": round(dv, 3), "from_hz": round(sm[i - lag][1], 3), "to_hz": round(sm[i][1], 3)})
        if len(steep) >= 8:
            break
    # time spent in each band around 50 Hz
    dev = [abs(v - 50) for _, v in pts]
    bands = {"within_0.05": 0, "0.05_to_0.2": 0, "0.2_to_0.5": 0, "beyond_0.5": 0}
    for d in dev:
        bands["within_0.05" if d <= 0.05 else "0.05_to_0.2" if d <= 0.2 else "0.2_to_0.5" if d <= 0.5 else "beyond_0.5"] += 1
    bands = {k: round(100 * v / len(dev), 1) for k, v in bands.items()}
    # repeating cycles: autocorrelation of the detrended line between 3 and 90 minutes
    cycle = None
    trend_w = max(3, round(1800 / b))
    det = []
    for i in range(len(vals)):
        seg = vals[max(0, i - trend_w // 2): i + trend_w // 2 + 1]
        det.append(vals[i] - sum(seg) / len(seg))
    var = sum(x * x for x in det)
    if var > 0 and span >= 3600:
        best = None
        for L in range(max(1, round(180 / b)), min(len(det) // 2, round(5400 / b)) + 1):
            c = sum(det[i] * det[i - L] for i in range(L, len(det))) / var
            if best is None or c > best[0]:
                best = (c, L)
        if best and best[0] > 0.3:
            cycle = {"period_minutes": round(best[1] * b / 60, 1), "strength_0_to_1": round(best[0], 2)}
    hourly = {}
    for t, v in pts:
        h = datetime.fromtimestamp(t, tz=timezone(timedelta(hours=5))).strftime("%m-%d %H:00")
        hourly.setdefault(h, []).append(v)
    days = sorted({datetime.fromtimestamp(t, tz=timezone(timedelta(hours=5))).date() for t, _ in pts})
    if len(moves) > 60:                                         # long ranges: keep the 60 biggest moves, in time order
        keep = sorted(sorted(range(len(moves)), key=lambda i: -abs(moves[i]["change_hz"]))[:60])
        moves = [moves[i] for i in keep]
    tp = [{"at": pk(sm[i][0]), "hz": round(sm[i][1], 3), "kind": k} for i, k in turns]
    if len(tp) > 61:
        tp = [x for x in tp if x["at"] in {m["from"] for m in moves} | {m["to"] for m in moves}]
    out.update({
        "turning_points": tp,
        "moves_between_turning_points": moves,
        "steepest_one_minute_changes": steep,
        "percent_time_in_band": bands,
        "repeating_cycle": cycle,
        "hourly_mean_hz": {h: round(sum(a) / len(a), 3) for h, a in list(hourly.items())[-48:]},
        "islamabad_sun_pkt": {str(d): dict(zip(("sunrise", "sunset"), sun_times_pkt(d))) for d in days[-8:]},
    })
    return out


def build_digest(station, t0, t1):
    r = range_query(station, t0, t1, 96)
    s = r["stats"]
    pk = lambda t: datetime.fromtimestamp(t, tz=timezone(timedelta(hours=5))).strftime("%Y-%m-%d %H:%M:%S")
    series = [[pk(t)[5:16], m, lo, hi, o] for t, m, lo, hi, o in zip(r["t"], r["mean"], r["min"], r["max"], r["out"])]
    ramps, prev = [], None
    for row in series:
        if prev and row[1] is not None and prev[1] is not None and abs(row[1] - prev[1]) >= 0.05:
            ramps.append({"at": row[0], "from": prev[1], "to": row[1]})
        prev = row
    return {
        "station": station, "location": "Islamabad, Pakistan (NUST)", "nominal_hz": 50.0,
        "range_pkt": [pk(t0), pk(t1)], "bucket_seconds": r["bucket"],
        "stats": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in s.items() if k not in ("min_t", "max_t")},
        "lowest_at": pk(s["min_t"]) if s["min_t"] else None, "highest_at": pk(s["max_t"]) if s["max_t"] else None,
        "outages_pkt": [[pk(a), round(b - a + 1), sensor_diag(c)] for a, b, c in r["events"]][-40:],
        "on_backup_power_pkt": [{"from": pk(a), "to": pk(b) + (" (still on backup)" if live else ""), "seconds": round(b - a),
                                 "inverter_reading_hz": m} for a, b, m, live in r.get("backup", [])][-40:],
        "big_steps_between_buckets": ramps[:30],
        "series_columns": ["time_pkt(MM-DD HH:MM)", "mean_hz", "min_hz", "max_hz", "outage_fraction"],
        "series": series,
        "shape_analysis": grid_features(station, t0, t1),
    }


REPORT_PROMPT = """You are a power-systems analyst writing for the GridPrint project, which measures the
Pakistani national grid's frequency (nominal 50.00 Hz) once per second from a mains socket in Islamabad.
The reader is a curious student who wants to SEE the story behind the graph: why each rise, dip and
slope happened and how one event led to the next. Use ONLY the data below for numbers and times.

How to read grid frequency (use this physics in your explanations):
- Frequency is the live balance of supply and demand on the whole interconnected grid. Above 50 Hz =
  more generation than load (surplus); below 50 Hz = load exceeds generation (deficit). Every socket in
  the country sees the same frequency.
- Gentle drifts (under ~5 mHz/min) usually mean demand slowly changing. Steady ramps (~10-40 mHz/min)
  mean a sustained mismatch: large blocks of load switching, or plants ramping up/down too slowly to
  keep up. Sharp drops (over ~100 mHz in a minute) usually mean a sudden loss of generation (a unit or
  line tripping). Sharp rises mean a big load suddenly disappearing (for example feeders being cut for
  load-shedding) or generation being added too fast.
- After a disturbance, turbine governors react within seconds (primary control) and the control centre
  (NPCC) re-dispatches plants over minutes (secondary control). That often gives a V or W shape and an
  overshoot past 50 Hz. A regular repeating cycle suggests control "hunting" or scheduled switching.
- Moves that start near the top of the hour or half hour (flag starts_near_hour_or_half_hour) fit
  scheduled feeder switching and load-shedding blocks, which in Pakistan often change on the hour.
- Daily rhythm: demand ramps up in the morning, rooftop solar (very widespread in Pakistan) cuts the
  grid's daytime load, and after sunset (see islamabad_sun_pkt) lighting, heating and the loss of
  solar push the evening peak; late night demand falls.

Write Markdown with these sections:
## Summary
3-4 sentences: overall state, average frequency, how far it strayed, outages.
## The story of the grid
The heart of the report. A chronological narrative in short paragraphs (one per phase), built from
shape_analysis.moves_between_turning_points, turning_points and steepest_one_minute_changes. For each
phase say what the line did (times, Hz, slope in mHz/min), what most likely caused it, and how it led
into the next phase ("this deficit pulled frequency down until reserves came online, which caused the
overshoot at..."). Tie phases to time of day, sunrise/sunset and hour boundaries where they fit. Tag
every cause with (likely), (possible) or (speculative) and never present a cause as certain.
## Reading the shapes
3-6 bullets explaining the patterns a reader can spot on the graph in this range (steepest changes,
any repeating_cycle, V/W shapes, overshoots), what each pattern means physically, and the time to zoom
into to see it.
## Timeline of notable events
A Markdown table: Time (PKT) | What the line did | Likely cause | Confidence. 5-12 rows.
## Grid stability assessment
Use percent_time_in_band: +/-0.05 Hz tight, +/-0.2 Hz normal band, beyond +/-0.5 Hz stressed.
## Caveats
Single station. Outages carry a sensor diagnosis: "D2 stuck HIGH" is a likely real power cut; "stuck
LOW" or "flickering" are hardware faults, not grid events, so leave them out of the story.
on_backup_power_pkt lists stretches where the mains was off locally and the socket ran on an inverter/UPS:
the reading went flat because it was the inverter's own clock, NOT the grid. Never describe those flat
stretches as grid behaviour; mention them as local power cuts (likely load-shedding) instead. Mention data
gaps. Causes are inferences from one frequency signal.

Be specific with numbers and times, do not invent data, about 600-900 words. Use plain text symbols
such as \u00b1 and never LaTeX or $...$.

DATA (JSON):
"""


FALLBACK_MODELS = ["gemini-2.5-flash", "gemini-flash-lite-latest", "gemini-2.5-flash-lite"]


def gemini_report(station, t0, t1):
    st = settings_get()
    key = st.get("gemini_key")
    model = st.get("gemini_model") or "gemini-flash-latest"
    if not key:
        return None, "No Gemini API key set yet. An admin can add one under Admin > Gemini."
    if not re.match(r"^[A-Za-z0-9._-]{1,64}$", model):
        return None, "Invalid model name in settings."
    digest = build_digest(station, t0, t1)
    if not digest["stats"]["readings"]:
        return None, "There are no readings in this range."
    body = json.dumps({"contents": [{"role": "user", "parts": [{"text": REPORT_PROMPT + json.dumps(digest, separators=(",", ":"))}]}],
                       "generationConfig": {"temperature": 0.4, "maxOutputTokens": 8192}}).encode()
    text, used, err = gemini_call(key, body, [model] + [m for m in FALLBACK_MODELS if m != model])
    if text and used != model:
        text += f"\n\n_(Written by {used}; {model} was busy.)_"
    return text, err


def gemini_call(key, body, models, timeout=60):
    """POST to Gemini, retrying busy errors once and falling back through `models`. Returns (text, model, error)."""
    last_err = "Gemini did not answer."
    for m in models:
        for attempt in range(2):
            req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent",
                                         data=body, method="POST",
                                         headers={"Content-Type": "application/json", "x-goog-api-key": key})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    out = json.loads(resp.read())
                text = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"]).strip()
                if text:
                    return text, m, None
                last_err = "Gemini returned an empty answer."
                break
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = json.loads(e.read()).get("error", {}).get("message", "")[:200]
                except Exception:
                    pass
                last_err = f"Gemini returned an error ({e.code}). {detail}"
                if e.code in (400, 401, 403):
                    return None, m, last_err                  # bad key / request: retrying won't help
                if e.code == 404:
                    break                                     # model not available: try the next one
                if e.code in (429, 500, 502, 503, 504) and attempt == 0:
                    time.sleep(2)
                    continue
                break
            except Exception as e:
                last_err = f"Could not reach Gemini ({type(e).__name__})."
                break
    return None, None, last_err + " All fallback models were busy too; try again in a minute."


# ================================================================== live insight (the orb): one probable cause
INSIGHT_WINDOW = 1800          # look back 30 minutes
PKT = timezone(timedelta(hours=5))


def _hm12(t):
    d = datetime.fromtimestamp(t, tz=PKT)
    return f"{d.hour % 12 or 12}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}"


def _dur(s):
    s = int(s)
    return f"{s} s" if s < 90 else f"{round(s / 60)} min" if s < 5400 else f"{s / 3600:.1f} h"


# Each rule: (weight, test, sentence). The highest-weight rule that matches wins. Tests read the context `c`:
#   c.ev   the move being explained (None when the grid is quiet): dir (+1 rise / -1 fall), d (Hz), sl (mHz/min),
#          mins, h (PKT hour as a float), on_hour, on_half, f0, f1, step, ramp, rebound, after (an earlier opposite
#          move this one answers), stays (still away from 50 Hz at the end)
#   c.h, c.wd (0 = Monday), c.mo, c.winter, c.summer, c.monsoon, c.sr / c.ss (minutes from sunrise / sunset,
#   negative = before), c.f (now), c.s5 (mHz/min over the last 5 min), c.cyc (repeating cycle minutes), c.wide (%)
def _between(x, a, b):
    return x is not None and a <= x < b


E = lambda c: c.ev
DN = lambda c: c.ev and c.ev.dir < 0
UP = lambda c: c.ev and c.ev.dir > 0
STEP = lambda c: c.ev and c.ev.step
RAMP = lambda c: c.ev and c.ev.ramp

CAUSE_RULES = [
    # ---- sudden falls
    (99, lambda c: DN(c) and STEP(c) and c.ev.f1 < 49.5 and c.ev.d >= 0.25,
     "Frequency crashed to {f1} Hz, into the zone where automatic under-frequency relays start shedding load. Something large left the grid at once: most likely a big power plant or an HVDC pole tripping while reserves were thin."),
    (97, lambda c: DN(c) and STEP(c) and c.ev.d >= 0.4,
     "A {d} Hz collapse in about {mins} is far too fast for normal demand. Most likely a large unit (nuclear, coal or RLNG) or one pole of the Matiari-Lahore HVDC link tripped."),
    (86, lambda c: DN(c) and STEP(c) and c.winter and _between(c.ev.h, 0, 10) and c.ev.d >= 0.15,
     "A sudden {d} Hz drop on a winter morning. Fog and smog often cause insulator flashovers on 500/220 kV lines in Punjab at this time of year, and a tripped line can cut a power plant off from the grid."),
    (86, lambda c: DN(c) and STEP(c) and c.monsoon and c.ev.d >= 0.15,
     "A sudden {d} Hz drop in the monsoon season. Storms commonly trip transmission lines, cutting generation off from the load."),
    (93, lambda c: DN(c) and STEP(c) and c.ev.rebound and c.ev.d >= 0.15,
     "A V-shaped dip: a generator or line probably tripped at {t}, frequency fell {d} Hz, and spinning reserve plus turbine governors pulled it back within minutes."),
    (92, lambda c: DN(c) and STEP(c) and c.ev.on_hour and 0.08 <= c.ev.d < 0.4,
     "Load-shedding blocks ending on the hour: at {t} feeders were switched back on together, and the returning load pulled frequency down {d} Hz."),
    (91, lambda c: DN(c) and STEP(c) and c.ev.stays and c.ev.f1 < 49.9 and c.ev.d >= 0.15,
     "A generator likely tripped at {t} and has not been replaced yet: frequency fell {d} Hz and is still sitting low at {f1} Hz, so reserves look thin."),
    (90, lambda c: DN(c) and STEP(c) and c.ev.on_half and 0.08 <= c.ev.d < 0.3,
     "Feeders reconnected on the half hour: a fast {d} Hz fall at {t} fits a load-shedding block ending and its load coming back at once."),
    (90, lambda c: DN(c) and STEP(c) and _between(c.ev.h, 4.5, 6),
     "A pre-dawn drop at {t}: the night load-shedding block ending, or household water pumps starting for the day, brought load on quickly."),
    (89, lambda c: DN(c) and STEP(c) and _between(c.ss, -20, 50) and c.ev.d >= 0.1,
     "A sharp drop at {t}, right around sunset: lights coming on and rooftop solar vanishing at the same moment hit the grid faster than plants could respond."),
    (88, lambda c: DN(c) and STEP(c) and _between(c.ev.h, 6, 9),
     "Morning surge: water pumps, heaters and geysers switching on (often right after the morning load-shedding block) pulled frequency down {d} Hz."),
    (86, lambda c: DN(c) and STEP(c) and any(_between(c.ev.h, a, b) for a, b in ((7.75, 8.25), (15.75, 16.25), (23.75, 24), (0, 0.25))),
     "Industrial shift change around {t}: factories restarting heavy motors and furnaces add load in a block, pulling frequency down {d} Hz."),
    (84, lambda c: DN(c) and STEP(c) and c.ev.d >= 0.15,
     "A sudden {d} Hz drop at {t}: most likely a power plant or a major transmission line tripping offline."),
    (82, lambda c: DN(c) and STEP(c) and _between(c.ev.h, 22, 24),
     "A late-night drop at {t}: a power plant tripping, or plants ramping down for the night faster than planned."),
    (80, lambda c: DN(c) and STEP(c) and c.ev.d >= 0.08,
     "A quick {d} Hz dip at {t}: probably a mid-size generator tripping or a large industrial load (a steel mill or arc furnace) switching on."),
    (78, lambda c: DN(c) and STEP(c) and _between(c.ev.h, 11, 14.5),
     "A quick midday dip at {t}: possibly clouds passing over rooftop-solar areas, so homes suddenly pull more power from the grid."),
    (74, lambda c: DN(c) and STEP(c),
     "A small, quick dip at {t}: likely one big load starting or a small generator easing off. Nothing serious."),
    # ---- sudden rises
    (98, lambda c: UP(c) and STEP(c) and c.ev.f1 > 50.5 and c.ev.d >= 0.25,
     "Frequency shot up to {f1} Hz: a large block of demand vanished, most likely a 500/220 kV grid station or line tripping and disconnecting a whole area's customers."),
    (96, lambda c: UP(c) and STEP(c) and c.ev.d >= 0.4,
     "A {d} Hz surge in about {mins}: a big chunk of demand disappeared at once, probably a major line or grid-station trip taking customers offline."),
    (93, lambda c: UP(c) and STEP(c) and c.ev.on_hour and c.ev.d >= 0.08,
     "Load-shedding block starting: at {t} distribution companies cut feeders together, and the lost load pushed frequency up {d} Hz."),
    (92, lambda c: UP(c) and STEP(c) and c.ev.rebound,
     "A spike and return at {t}: a large load or a line dropped off briefly, then reconnected (or plants backed down) within minutes."),
    (90, lambda c: UP(c) and STEP(c) and c.ev.on_half and c.ev.d >= 0.08,
     "Feeders switched off on the half hour: a {d} Hz jump at {t} fits a load-shedding block starting."),
    (90, lambda c: UP(c) and STEP(c) and c.ev.stays and c.ev.f1 > 50.15,
     "Frequency jumped {d} Hz at {t} and is staying high at {f1} Hz: load was lost and plants have not yet been told to back down."),
    (89, lambda c: UP(c) and STEP(c) and _between(c.ss, 0, 150),
     "An evening jump at {t}: utilities often shed feeders during the evening peak, and the sudden loss of load pushes frequency up."),
    (88, lambda c: UP(c) and STEP(c) and c.wd == 4 and _between(c.ev.h, 12.75, 13.75),
     "Friday prayers: shops, offices and factories shut for Jumu'ah around {t}, and the sudden fall in demand pushed frequency up."),
    (83, lambda c: UP(c) and STEP(c) and c.winter and _between(c.ev.h, 0, 10) and c.ev.d >= 0.15,
     "A sudden jump on a winter morning: fog may have tripped a line feeding a load centre, cutting its customers off the grid."),
    (84, lambda c: UP(c) and STEP(c) and _between(c.ev.h, 0, 6),
     "A night-time jump at {t}: a group of feeders switched off (scheduled night load-shedding) or a large industrial load stopping at shift end."),
    (82, lambda c: UP(c) and STEP(c) and c.ev.d >= 0.15,
     "A sudden {d} Hz rise at {t}: a large block of load dropped off, from a line trip or feeders being shed."),
    (78, lambda c: UP(c) and STEP(c) and c.ev.d >= 0.08,
     "A quick {d} Hz rise at {t}: a large industrial load stopping, or a group of feeders being switched off."),
    (75, lambda c: UP(c) and STEP(c) and c.ev.d < 0.1 and c.ev.rebound,
     "A brief blip at {t}: a large motor or load stopping and restarting."),
    (72, lambda c: UP(c) and STEP(c),
     "A small, quick rise at {t}: one big load switching off or a plant briefly overshooting. Nothing serious."),
    # ---- answers to an earlier move (recovery, overshoot)
    (94, lambda c: UP(c) and c.ev.after and c.ev.f1 > 50.05,
     "Recovery with overshoot: after the fall at {pt}, plants raised output and reserves came in, pushing frequency past 50 Hz to {f1} Hz before it settles."),
    (92, lambda c: UP(c) and c.ev.after,
     "Recovery: generators and the control centre (NPCC) are making up the shortfall from {pt}, pulling frequency back toward 50 Hz."),
    (93, lambda c: DN(c) and c.ev.after and c.ev.f1 < 49.95,
     "Overcorrection: after the surplus at {pt}, plants backed down too hard and frequency undershot to {f1} Hz."),
    (91, lambda c: DN(c) and c.ev.after,
     "Settling back: plants are being backed down after the surplus at {pt}."),
    # ---- slow falls (demand outpacing generation)
    (93, lambda c: DN(c) and RAMP(c) and _between(c.ss, -10, 60),
     "Evening peak building: lights come on around sunset ({ss}) while rooftop solar disappears, and demand is rising faster ({sl} mHz/min) than plants can follow."),
    (92, lambda c: DN(c) and RAMP(c) and _between(c.ev.h, 5, 7.5),
     "Early-morning ramp: household water pumps, geysers and heaters switch on around dawn, and demand is rising faster ({sl} mHz/min) than plants ramp up."),
    (91, lambda c: DN(c) and RAMP(c) and _between(c.ev.h, 7.5, 9.5),
     "Morning ramp: offices, schools, shops and factories opening between 8 and 9 push demand up faster than generation follows ({sl} mHz/min)."),
    (90, lambda c: DN(c) and RAMP(c) and _between(c.ss, -100, -10),
     "Solar fade: rooftop solar output drops in the late afternoon, so homes pull more from the grid, and frequency sags while plants ramp up to cover it."),
    (88, lambda c: DN(c) and RAMP(c) and c.winter and _between(c.ev.h, 18, 21.5),
     "Winter evening peak: lighting, electric heaters and cooking keep demand climbing faster than plants follow."),
    (88, lambda c: DN(c) and RAMP(c) and c.summer and _between(c.ev.h, 18, 22.5),
     "Summer evening peak: air-conditioners plus lighting push demand up after sunset."),
    (87, lambda c: DN(c) and RAMP(c) and c.ev.d >= 0.25 and c.ev.mins >= 10,
     "A long, deep slide of {d} Hz over {mins}: demand climbed steadily while generation lagged behind, typical of a peak building up."),
    (86, lambda c: DN(c) and RAMP(c) and c.summer and _between(c.ev.h, 12, 15.5),
     "Afternoon air-conditioning load: demand is rising in the summer heat faster than plants ramp up."),
    (85, lambda c: DN(c) and RAMP(c) and c.wd == 4 and _between(c.ev.h, 14, 15.5),
     "After Friday prayers, shops and offices reopening raise demand again."),
    (85, lambda c: DN(c) and RAMP(c) and _between(c.ev.h, 9.5, 11),
     "Late-morning demand still climbing (commercial and industrial load) before rooftop solar reaches its peak."),
    (84, lambda c: DN(c) and RAMP(c) and c.ev.sl >= 40,
     "A steep slide ({sl} mHz/min): a big block of load is coming on, or a plant is losing output steadily (for example a drop in gas supply)."),
    (80, lambda c: DN(c) and RAMP(c) and _between(c.ev.h, 0, 4.5),
     "A slow night-time sag: a plant may be ramping down for the night faster than demand falls, or a unit went out for maintenance."),
    (78, lambda c: DN(c) and RAMP(c) and _between(c.ev.h, 22, 24),
     "Late evening: a power plant cutting output for the night ahead of demand."),
    (76, lambda c: DN(c) and RAMP(c),
     "Demand is gradually outpacing generation ({sl} mHz/min); the control centre will bring more plants up."),
    # ---- slow rises (generation outpacing demand)
    (92, lambda c: UP(c) and RAMP(c) and _between(c.sr, 0, 120),
     "Sunrise effect: rooftop solar waking up after sunrise ({sr}) cuts how much homes and businesses draw from the grid, so frequency drifts up."),
    (91, lambda c: UP(c) and RAMP(c) and _between(c.ev.h, 10.5, 14),
     "Midday solar surplus: rooftop solar is near its peak, demand on the grid falls, and plants have not backed down enough."),
    (90, lambda c: UP(c) and RAMP(c) and _between(c.ev.h, 22, 24),
     "Late-night demand falling as homes and shops switch off; plants are ramping down more slowly than load drops."),
    (90, lambda c: UP(c) and RAMP(c) and _between(c.ev.h, 0, 4.5),
     "Night-time valley: demand is at its lowest and generation has not been trimmed enough."),
    (87, lambda c: UP(c) and RAMP(c) and c.ev.d >= 0.25 and c.ev.mins >= 10,
     "A long climb of {d} Hz over {mins}: demand fell away for a sustained period (the end of a peak) and plants were slow to back down."),
    (86, lambda c: UP(c) and RAMP(c) and _between(c.ev.h, 9, 10.5),
     "The morning rush is over: demand is flattening while plants started up for it are still running."),
    (85, lambda c: UP(c) and RAMP(c) and _between(c.ev.h, 19.5, 22),
     "Evening demand easing past its peak as people switch off lights and appliances."),
    (84, lambda c: UP(c) and RAMP(c) and c.wd == 4 and _between(c.ev.h, 12.5, 14),
     "Friday prayers: demand eases as shops and offices close for Jumu'ah."),
    (84, lambda c: UP(c) and RAMP(c) and c.ev.sl >= 40,
     "A steep climb ({sl} mHz/min): load is falling away quickly, possibly a large group of feeders being shed, or plants were dispatched too hard."),
    (83, lambda c: UP(c) and RAMP(c) and c.wd == 6 and _between(c.ev.h, 9, 15),
     "Sunday lull: with offices and many factories shut, demand stays low and frequency drifts high."),
    (80, lambda c: UP(c) and RAMP(c) and _between(c.ev.h, 16, 17.5),
     "Offices and factories closing in the late afternoon take load off the grid before the evening peak starts."),
    (76, lambda c: UP(c) and RAMP(c),
     "Generation is gradually outpacing demand ({sl} mHz/min); the control centre will start backing plants down."),
    # ---- rhythms and swings
    (88, lambda c: c.cyc and 25 <= c.cyc <= 35,
     "A half-hourly rhythm: the swings match feeders being rotated on a half-hour load-shedding schedule."),
    (88, lambda c: c.cyc and 55 <= c.cyc <= 65,
     "An hourly rhythm: the swings match load-shedding blocks and dispatch changes that happen on the hour."),
    (87, lambda c: c.cyc and 2 <= c.cyc < 8,
     "The line is swinging in a regular ~{cyc}-minute cycle, typical of automatic generation control or a big plant's governor 'hunting' around its setpoint."),
    (86, lambda c: c.cyc and 8 <= c.cyc < 25,
     "A ~{cyc}-minute rhythm suggests scheduled switching, such as rotating agricultural tube-well feeders or dispatch instructions every quarter hour."),
    (80, lambda c: c.wide >= 30,
     "Frequency is swinging wide (outside ±0.2 Hz {wide}% of the time): the grid is short of fast reserve, so every load change shows up strongly."),
    # ---- quiet states (no big move)
    (85, lambda c: not E(c) and c.f > 50.3,
     "Holding high at {f} Hz: a large surplus. Usually low demand (night, a holiday or strong rooftop solar) with plants not yet backed down."),
    (85, lambda c: not E(c) and c.f < 49.7,
     "Holding low at {f} Hz: a sustained shortfall, likely fuel limits (gas or RLNG) or plants out of service. More load-shedding is likely."),
    (82, lambda c: not E(c) and 50.15 < c.f <= 50.3,
     "Running a little high at {f} Hz: generation slightly exceeds demand, which the grid often allows in quiet periods."),
    (82, lambda c: not E(c) and 49.7 <= c.f < 49.85,
     "Running a little low at {f} Hz: demand slightly exceeds generation."),
    (70, lambda c: not E(c) and c.s5 > 8,
     "Drifting up slowly ({s5} mHz/min): demand is easing a little faster than plants follow."),
    (70, lambda c: not E(c) and c.s5 < -8,
     "Drifting down slowly ({s5} mHz/min): demand is creeping up a little faster than plants follow."),
    (60, lambda c: True,
     "Calm: no big changes in the last 30 minutes. Generation is tracking demand closely."),
]


def _context(station, now, feat, f_now, slope5):
    c = SimpleNamespace()
    d = datetime.fromtimestamp(now, tz=PKT)
    c.h, c.wd, c.mo = d.hour + d.minute / 60, d.weekday(), d.month
    c.winter, c.summer, c.monsoon = c.mo in (11, 12, 1, 2), c.mo in (5, 6, 7, 8), c.mo in (7, 8, 9)
    sr, ss = sun_times_pkt(d.date())
    tomin = lambda s: int(s[:2]) * 60 + int(s[3:])
    c.sr_s, c.ss_s = sr, ss
    c.f, c.s5 = f_now, slope5
    cyc = feat.get("repeating_cycle")
    c.cyc = cyc["period_minutes"] if cyc else None
    b = feat.get("percent_time_in_band", {})
    c.wide = round(b.get("0.2_to_0.5", 0) + b.get("beyond_0.5", 0))
    moves = [m for m in feat.get("moves_between_turning_points", []) if abs(m["change_hz"]) >= 0.04]
    c.ev = None; c.sr = c.ss = None
    if moves:
        tsec = lambda s: datetime.strptime(f"{d.year}-{s}", "%Y-%m-%d %H:%M").replace(tzinfo=PKT).timestamp()
        recent = [m for m in moves if now - tsec(m["to"]) <= 720]
        m = recent[-1] if recent else max(moves, key=lambda x: abs(x["change_hz"]))
        i = moves.index(m)
        e = SimpleNamespace()
        e.dir = 1 if m["change_hz"] > 0 else -1
        e.d, e.sl, e.mins = abs(m["change_hz"]), abs(m["slope_mhz_per_min"]), m["minutes"]
        t0 = tsec(m["from"]); st = datetime.fromtimestamp(t0, tz=PKT)
        e.t, e.h = _hm12(t0), st.hour + st.minute / 60
        e.on_hour, e.on_half = st.minute in (58, 59, 0, 1, 2), st.minute in (28, 29, 30, 31, 32)
        e.f0, e.f1 = m["from_hz"], m["to_hz"]
        e.step = e.sl >= 60 and e.mins <= 3
        e.ramp = not e.step
        nxt = moves[i + 1] if i + 1 < len(moves) else None
        prv = moves[i - 1] if i > 0 else None
        e.rebound = bool(nxt and (nxt["change_hz"] > 0) != (e.dir > 0) and abs(nxt["change_hz"]) >= 0.5 * e.d
                         and tsec(nxt["from"]) - tsec(m["to"]) <= 120 and nxt["minutes"] <= 6)
        e.after = bool(prv and (prv["change_hz"] > 0) != (e.dir > 0) and abs(prv["change_hz"]) >= 0.08
                       and t0 - tsec(prv["to"]) <= 180 and abs(prv["change_hz"]) >= 0.6 * e.d)
        e.pt = _hm12(tsec(prv["from"])) if prv else ""
        e.stays = not nxt
        c.ev = e
        c.sr = (st.hour * 60 + st.minute) - tomin(sr)
        c.ss = (st.hour * 60 + st.minute) - tomin(ss)
    else:
        c.sr = d.hour * 60 + d.minute - tomin(sr)
        c.ss = d.hour * 60 + d.minute - tomin(ss)
    return c


def probable_cause(c):
    best = None
    for w, test, text in CAUSE_RULES:
        try:
            if test(c) and (best is None or w > best[0]):
                best = (w, text)
        except Exception:
            continue
    w, text = best
    e = c.ev
    sr12 = lambda s: f"{int(s[:2]) % 12 or 12}:{s[3:]} {'AM' if int(s[:2]) < 12 else 'PM'}"
    vals = {"f": f"{c.f:.3f}", "s5": f"{c.s5:+.0f}", "cyc": f"{c.cyc:.0f}" if c.cyc else "", "wide": c.wide,
            "sr": sr12(c.sr_s), "ss": sr12(c.ss_s)}
    if e:
        vals.update({"d": f"{e.d:.2f}", "sl": f"{e.sl:.0f}", "mins": _dur(e.mins * 60), "t": e.t,
                     "f0": f"{e.f0:.3f}", "f1": f"{e.f1:.3f}", "pt": e.pt or "earlier"})
    try:
        sentence = text.format(**vals)
    except (KeyError, IndexError):
        sentence = text
    conf = "fairly likely" if w >= 90 else "possible" if w >= 78 else "a rough guess"
    return sentence, conf, w


def live_insight(station):
    now = time.time()
    res = {"station": station, "updated": now, "mood": "unknown", "cause": None, "basis": "", "confidence": ""}
    ls = last_seen.get(station) or 0
    if ls < now - 120:
        res["cause"] = "The station is offline: no readings in the last 2 minutes, so there is nothing to explain yet."
        return res
    bks = backup_spans(station, now - INSIGHT_WINDOW, now)
    if bks and bks[-1][3] and bks[-1][1] >= ls - 40:
        a, b, m, _ = bks[-1]
        res.update(mood="backup", confidence="almost certain", at=_hm12(a),
                   cause=f"The mains went off at {_hm12(a)} and this socket switched to an inverter or UPS, most likely a "
                         f"local power cut or load-shedding block. The flat {m:.3f} Hz line is the inverter's own clock, not the grid.",
                   basis=f"Reading flat within ±2 mHz for {_dur(b - a)} · real grid never holds that still")
        return res
    cur = range_query(station, now - 300, now, 30)
    pts = [(t, v) for t, v in zip(cur["t"], cur["mean"]) if v is not None]
    if len(pts) < 3:
        res["cause"] = "Not enough recent readings to judge."
        return res
    f_now = sum(v for _, v in pts[-3:]) / len(pts[-3:])
    slope5 = (pts[-1][1] - pts[0][1]) * 1000 / max(1, (pts[-1][0] - pts[0][0]) / 60)
    feat = grid_features(station, now - INSIGHT_WINDOW, now)
    c = _context(station, now, feat, f_now, slope5)
    sentence, conf, w = probable_cause(c)
    back = [x for x in bks if not x[3] and now - x[1] <= 900]
    if back:
        a, b, _, _ = back[-1]
        sentence = f"Mains power came back at {_hm12(b)} after {_dur(b - a)} on backup. " + sentence
    e = c.ev
    big = e and (e.d >= 0.3 or e.f1 < 49.6 or e.f1 > 50.4)
    res["mood"] = ("stressed" if big or f_now < 49.7 or f_now > 50.3 or c.wide >= 40
                   else "active" if e and e.d >= 0.1 else "calm")
    res.update(cause=sentence, confidence=conf, at=e.t if e else None,
               basis=(f"{'Rise' if e.dir > 0 else 'Fall'} of {e.d:.2f} Hz from {e.t} over {_dur(e.mins * 60)} "
                      f"({e.sl:.0f} mHz/min)" if e else f"Now {f_now:.3f} Hz, {slope5:+.0f} mHz/min"))
    return res


# ================================================================== HTTP plumbing
SEC_HEADERS = [
    ("Content-Security-Policy", "default-src 'none'; script-src 'self' https://cdn.jsdelivr.net; "
     "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src https://cdn.jsdelivr.net; img-src 'self' data:; connect-src 'self'; worker-src 'self'; "
     "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
    ("X-Frame-Options", "DENY"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "same-origin"),
    ("Strict-Transport-Security", "max-age=31536000; includeSubDomains"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("X-Robots-Tag", "noindex, nofollow"),
    ("Cache-Control", "no-store"),
]


class Resp:
    def __init__(self, code=200, body=b"", ctype="text/plain; charset=utf-8", headers=None):
        self.code = code; self.body = body if isinstance(body, bytes) else body.encode()
        self.ctype = ctype; self.headers = list(headers or [])


def J(obj, code=200):
    return Resp(code, json.dumps(obj, separators=(",", ":")), "application/json")


def redirect(to, headers=None):
    return Resp(303, b"", "text/plain", [("Location", to)] + list(headers or []))


def cookie_header(token, max_age=None):
    parts = [f"{COOKIE}={token}", f"Path={PREFIX}", "HttpOnly", "SameSite=Strict"]
    if SECURE_COOKIES:
        parts.append("Secure")
    if max_age is not None:
        parts.append(f"Max-Age={int(max_age)}")
    return ("Set-Cookie", "; ".join(parts))


def num(q, key, default):
    try:
        v = float(q.get(key, [default])[0])
        return v if math.isfinite(v) else float(default)
    except (TypeError, ValueError):
        return float(default)


def same_origin(req):
    host = req["host"]
    allowed = {f"https://{host}"} | (set() if SECURE_COOKIES else {f"http://{host}"})
    origin = req["headers"].get("origin") or ""
    if origin:
        return origin in allowed
    ref = req["headers"].get("referer") or ""
    return any(ref.startswith(o + "/") for o in allowed)


# ================================================================== routing
def route(req):
    method, path, q = req["method"], req["path"], req["query"]
    if not path.startswith(PREFIX):
        return Resp(404, "Not found")

    # ---- stations (token-authenticated, no login)
    if path == PREFIX + "/ingest":
        if method != "POST":
            return Resp(405, "Method not allowed")
        if not TOKEN or not hmac.compare_digest(req["headers"].get("x-token", "").encode(), TOKEN.encode()):
            return J({"error": "bad token"}, 403)
        station = req["headers"].get("x-station", "")
        if not STATION_RE.match(station):
            return J({"error": "bad station id"}, 400)
        raw = req["body"]
        text = decode_gpb(raw) if raw[:4] == b"GPB1" else raw.decode("utf-8", "ignore")
        out = {"ok": True, "stored": store(station, text)}
        v = req["headers"].get("x-fw", "")
        fw_note(station, v)
        offer = fw_offer(station, v)
        if offer:
            out["fw"] = offer
        return J(out)
    if path == PREFIX + "/fw.bin":
        if method != "GET":
            return Resp(405, "Method not allowed")
        if not TOKEN or not hmac.compare_digest(req["headers"].get("x-token", "").encode(), TOKEN.encode()):
            return J({"error": "bad token"}, 403)
        station = req["headers"].get("x-station", "")
        m = fw_meta()
        if not STATION_RE.match(station) or not m:
            return J({"error": "no firmware"}, 404)
        with open(_auth_path("firmware.bin"), "rb") as fh:
            blob = fh.read()
        return Resp(200, blob, "application/octet-stream", [("Cache-Control", "no-store")])

    # ---- login / logout
    if path == PREFIX + "/login":
        if method == "GET":
            if session_get(req["cookies"].get(COOKIE)):
                return redirect(PREFIX + "/explorer")
            return Resp(200, login_page(q.get("e", [""])[0]), "text/html; charset=utf-8")
        if method != "POST" or not same_origin(req):
            return Resp(403, "Forbidden")
        form = parse_qs(req["body"].decode("utf-8", "ignore"), max_num_fields=5)
        user = norm_user(form.get("username", [""])[0])
        pw = form.get("password", [""])[0][:256]
        remember = form.get("remember", [""])[0] == "1"
        ip = req["ip"]
        if login_locked(user, ip):
            return redirect(PREFIX + "/login?e=locked")
        u = account(user)
        good = check_password(pw, u["hash"] if u else _DUMMY_HASH) and u is not None
        if not good:
            login_failed(user, ip)
            time.sleep(0.4)
            return redirect(PREFIX + "/login?e=bad")
        login_ok(user)
        if u["status"] != "active":                    # only told after the right password
            return redirect(PREFIX + "/login?e=" + ("pending" if u["status"] == "pending" else "disabled"))
        remember = remember and u["role"] == "admin"
        token = session_create(user, remember, ip, req["headers"].get("user-agent", ""))
        return redirect(PREFIX + "/explorer", [cookie_header(token, REMEMBER_TTL if remember else None)])

    # ---- sign-up (open; the account waits for an admin)
    if path == PREFIX + "/register":
        if method == "GET":
            if session_get(req["cookies"].get(COOKIE)):
                return redirect(PREFIX + "/explorer")
            return Resp(200, register_page(q.get("e", [""])[0]), "text/html; charset=utf-8")
        if method != "POST" or not same_origin(req):
            return Resp(403, "Forbidden")
        form = parse_qs(req["body"].decode("utf-8", "ignore"), max_num_fields=8)
        f = lambda k, n: form.get(k, [""])[0][:n]
        if f("website", 200):                          # honeypot: people never see this field
            time.sleep(0.4)
            return redirect(PREFIX + "/login?e=pending")
        err = register(f("username", 64), f("name", 100), f("password", 256), f("password2", 256), f("note", 600), req["ip"])
        return redirect(PREFIX + ("/register?e=" + err if err else "/login?e=pending"))

    sess = session_get(req["cookies"].get(COOKIE))
    if path == PREFIX + "/logout":
        if method != "POST" or not same_origin(req):
            return Resp(403, "Forbidden")
        if sess:
            session_delete(token=req["cookies"].get(COOKIE))
        return redirect(PREFIX + "/login", [cookie_header("", 0)])

    # ---- public pages: the home page, its script and a coarse live pulse
    if method == "GET" and path in (PREFIX, PREFIX + "/", PREFIX + "/home"):
        return Resp(200, HOME_HTML.replace("__PREFIX__", PREFIX), "text/html; charset=utf-8")
    if method == "GET" and path == PREFIX + "/static/home.js":
        return Resp(200, HOME_JS, "application/javascript; charset=utf-8")
    if method == "GET" and path in (PREFIX + "/team", PREFIX + "/contact"):
        return Resp(200, TEAM_HTML.replace("__PREFIX__", PREFIX), "text/html; charset=utf-8")
    if method == "GET" and path == PREFIX + "/static/team.js":
        return Resp(200, TEAM_JS, "application/javascript; charset=utf-8")
    if method == "GET" and path == PREFIX + "/static/wave.js":
        return Resp(200, WAVE_JS, "application/javascript; charset=utf-8")
    if method == "GET" and path == PREFIX + "/static/ibrahim.webp":
        return Resp(200, IBRAHIM_WEBP, "image/webp")
    if method == "GET" and path == PREFIX + "/static/abdullah.webp":
        return Resp(200, ABDULLAH_WEBP, "image/webp")
    if method == "GET" and path == PREFIX + "/api/pulse":
        return J(public_pulse())

    # ---- everything below needs a valid session
    if not sess:
        if method == "GET" and path in (PREFIX + "/explorer", PREFIX + "/explorer/", PREFIX + "/phone", PREFIX + "/check", PREFIX + "/check/"):
            return redirect(PREFIX + "/login")
        return J({"error": "login required"}, 401)
    admin = sess["role"] == "admin"

    if method == "POST":
        if not same_origin(req) or not hmac.compare_digest(req["headers"].get("x-csrf", "").encode(), sess["csrf"].encode()):
            return J({"error": "bad request origin"}, 403)
        if path == PREFIX + "/api/account/password":     # {"current": "...", "new": "..."}, any signed-in user
            try:
                data = json.loads(req["body"] or b"{}")
            except ValueError:
                data = None
            if not isinstance(data, dict):
                return J({"error": "bad json"}, 400)
            err = change_password(norm_user(sess["user"]), str(data.get("current", ""))[:256],
                                  str(data.get("new", ""))[:256], req["cookies"].get(COOKIE), req["ip"])
            return J({"error": err}, 400) if err else J({"ok": True})
        if not admin:
            return J({"error": "admins only"}, 403)
        if path == PREFIX + "/api/admin/firmware":           # raw .bin body; X-Targets: all | a,b,c
            tg = req["headers"].get("x-targets", "all").strip()
            targets = "all" if tg == "all" else [x for x in tg.split(",") if STATION_RE.match(x)]
            if targets != "all" and not targets:
                return J({"error": "Pick at least one station."}, 400)
            meta, err = fw_upload(req["body"], targets, sess["name"])
            return J({"ok": True, "firmware": meta}) if meta else J({"error": err}, 400)
        try:
            data = json.loads(req["body"] or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return J({"error": "bad json"}, 400)
        if path == PREFIX + "/api/report":
            station = str(data.get("station", ""))
            if not STATION_RE.match(station):
                return J({"error": "bad station"}, 400)
            try:
                t0, t1 = float(data.get("from", 0)), float(data.get("to", 0))
            except (TypeError, ValueError):
                return J({"error": "bad range"}, 400)
            if not (math.isfinite(t0) and math.isfinite(t1)) or t1 <= t0:
                return J({"error": "bad range"}, 400)
            text, err = gemini_report(station, max(t0, t1 - MAX_SPAN), t1)
            return J({"report": text}) if text else J({"error": err}, 502)
        if path == PREFIX + "/api/admin/settings":
            key = data.get("gemini_key"); model = data.get("gemini_model")
            if key is not None:
                key = str(key).strip()
            if key is not None and not re.match(r"^[A-Za-z0-9._\-]{20,200}$", key):
                return J({"error": "That does not look like a Gemini API key."}, 400)
            if model is not None and not re.match(r"^[A-Za-z0-9._-]{1,64}$", str(model)):
                return J({"error": "Invalid model name."}, 400)
            settings_set(gemini_key=key, gemini_model=model)
            return J({"ok": True})
        if path == PREFIX + "/api/relay":
            # readings a station handed to an admin's phone over Bluetooth (see /phone)
            station = str(data.get("station", ""))
            lines = data.get("lines")
            if not STATION_RE.match(station) or not isinstance(lines, list) or len(lines) > 3600:
                return J({"error": "bad relay"}, 400)
            body = "\n".join(x for x in lines if isinstance(x, str) and len(x) <= 80)
            return J({"ok": True, "stored": store(station, body)})
        if path == PREFIX + "/api/admin/calibrate":         # {"station": "isb-01", "volts": 228}
            station = str(data.get("station", ""))
            try:
                volts = float(data.get("volts", 0))
            except (TypeError, ValueError):
                volts = 0
            if not STATION_RE.match(station) or not 150 <= volts <= 280:
                return J({"error": "Enter the socket voltage in volts (150 to 280)."}, 400)
            res, err = volt_calibrate(station, volts)
            return J({"ok": True, **res}) if res else J({"error": err}, 400)
        if path == PREFIX + "/api/admin/firmware/cancel":   # stop offering the uploaded version
            with lock:
                for n in ("firmware.json", "firmware.bin"):
                    try:
                        os.remove(_auth_path(n))
                    except OSError:
                        pass
            return J({"ok": True})
        if path == PREFIX + "/api/admin/users":         # {"user": "...", "action": "approve|disable|enable|make_admin|make_viewer|delete"}
            err = account_admin(str(data.get("user", ""))[:64], str(data.get("action", "")), sess["user"])
            return J({"error": err}, 400) if err else J({"ok": True, "accounts": accounts_list()})
        if path == PREFIX + "/api/admin/revoke":
            if data.get("all") is True:
                session_delete(everyone=True)
            elif re.match(r"^[0-9a-f]{12}$", str(data.get("id", ""))):
                session_delete(prefix=data["id"])
            return J({"ok": True})
        return J({"error": "not found"}, 404)

    if method != "GET":
        return Resp(405, "Method not allowed")
    if path in (PREFIX + "/explorer", PREFIX + "/explorer/"):
        return Resp(200, APP_PAGE, "text/html; charset=utf-8")
    if path == PREFIX + "/static/app.js":
        return Resp(200, APP_JS, "application/javascript; charset=utf-8")
    if path == PREFIX + "/static/app-fx.js":
        return Resp(200, APP_FX, "application/javascript; charset=utf-8")
    if path == PREFIX + "/static/uplot.js" and UPLOT_JS:
        return Resp(200, UPLOT_JS, "application/javascript")
    if path == PREFIX + "/static/uplot.css" and UPLOT_CSS:
        return Resp(200, UPLOT_CSS, "text/css")
    if path == PREFIX + "/api/me":
        nu = norm_user(sess["user"]); a = account(nu) or {}
        out = {"user": a.get("user", nu), "name": sess["name"], "role": sess["role"], "csrf": sess["csrf"],
               "remember": sess.get("remember", False), "builtin": nu in USERS, "created": a.get("created")}
        if admin:
            out["pending"] = sum(1 for v in accounts_file().values() if v.get("status") == "pending")
        return J(out)
    if path == PREFIX + "/api/stations":
        with lock:
            return J([{"station": s, "last_seen": t} for s, t in sorted(last_seen.items())])
    station = q.get("station", [""])[0]
    if path == PREFIX + "/api/insight":
        if not STATION_RE.match(station):
            return J({"error": "bad station"}, 400)
        return J(live_insight(station))
    if path == PREFIX + "/api/range":
        if not STATION_RE.match(station):
            return J({"error": "bad station"}, 400)
        t1 = num(q, "to", time.time()); t0 = num(q, "from", t1 - 900)
        if t1 <= t0:
            return J({"error": "empty range"}, 400)
        return J(range_query(station, max(t0, t1 - MAX_SPAN), t1, int(num(q, "points", 1500))))

    if path in (PREFIX + "/check", PREFIX + "/check/"):
        return Resp(200, CHECK_PAGE, "text/html; charset=utf-8")
    if path == PREFIX + "/static/check.js":
        return Resp(200, CHECK_JS, "application/javascript; charset=utf-8")
    if path == PREFIX + "/static/check-worker.js":
        return Resp(200, CHECK_WORKER, "application/javascript; charset=utf-8")
    if path == PREFIX + "/api/log":                       # per-second log for the recording check, at most 12 h
        if not STATION_RE.match(station):
            return J({"error": "bad station"}, 400)
        t1 = num(q, "to", time.time()); t0 = num(q, "from", t1 - 3600)
        if t1 <= t0 or t1 - t0 > CHECK_MAX_SPAN:
            return J({"error": "window must be between 0 and 12 hours"}, 400)
        return Resp(200, export_csv(station, t0, t1), "text/csv; charset=utf-8")

    # ---- admin-only reads
    if not admin:
        return J({"error": "admins only"}, 403) if path.startswith((PREFIX + "/api/", PREFIX + "/data/")) else J({"error": "not found"}, 404)
    if path == PREFIX + "/phone":
        return Resp(200, PHONE_PAGE, "text/html; charset=utf-8")
    if path == PREFIX + "/static/phone.js":
        return Resp(200, PHONE_JS, "application/javascript; charset=utf-8")
    if path == PREFIX + "/api/days":
        if not STATION_RE.match(station):
            return J({"error": "bad station"}, 400)
        folder = os.path.join(DATA, station)
        days = sorted(x[:-4] for x in os.listdir(folder) if x.endswith(".csv")) if os.path.isdir(folder) else []
        return J({"station": station, "days": days})
    if path == PREFIX + "/api/export":
        if not STATION_RE.match(station):
            return J({"error": "bad station"}, 400)
        t1 = num(q, "to", time.time()); t0 = num(q, "from", t1 - 900)
        if t1 <= t0:
            return J({"error": "empty range"}, 400)
        return Resp(200, export_csv(station, max(t0, t1 - MAX_SPAN), t1), "text/csv",
                    [("Content-Disposition", f'attachment; filename="{station}_{int(t0)}_{int(t1)}.csv"')])
    m = re.fullmatch(PREFIX + r"/data/([A-Za-z0-9_-]{1,32})/(\d{4}-\d{2}-\d{2})\.csv", path)
    if m:
        p = day_path(m.group(1), m.group(2))
        if os.path.isfile(p):
            with open(p, "rb") as fh:
                return Resp(200, fh.read(), "text/csv", [("Content-Disposition", f'attachment; filename="{m.group(1)}_{m.group(2)}.csv"')])
        return J({"error": "not found"}, 404)
    if path == PREFIX + "/api/admin/firmware":
        m = fw_meta()
        with lock:
            seen = dict(fw_seen())
        return J({"firmware": m and {k: m[k] for k in ("v", "size", "md5", "uploaded", "by", "targets")},
                  "stations": seen, "max": FW_MAX})
    if path == PREFIX + "/api/admin/users":
        return J({"accounts": accounts_list()})
    if path == PREFIX + "/api/admin/sessions":
        with lock:
            s = sessions_load()
        me = _sha(req["cookies"].get(COOKIE, ""))
        reg = accounts_file()
        out = [{"id": k[:12], "user": (account(norm_user(v["user"]), reg) or {}).get("name", v["user"]), "created": v["created"],
                "exp": v["exp"], "remember": v.get("remember", False), "ip": v.get("ip", ""), "ua": v.get("ua", ""),
                "you": k == me} for k, v in s.items()]
        st = settings_get()
        return J({"sessions": sorted(out, key=lambda x: -x["created"]),
                  "gemini_key_set": bool(st.get("gemini_key")),
                  "gemini_key_hint": ("..." + st["gemini_key"][-4:]) if st.get("gemini_key") else "",
                  "gemini_model": st.get("gemini_model") or "gemini-flash-latest"})
    return J({"error": "not found"}, 404)


_started = False


def start():
    global _started, TOKEN, USERS
    if _started:
        return
    TOKEN = os.environ.get("GRIDPRINT_TOKEN", TOKEN)
    USERS = load_users()
    os.makedirs(DATA, exist_ok=True)
    os.makedirs(AUTH_DIR, mode=0o700, exist_ok=True)
    scan_last_seen()
    _started = True


def parse_cookies(raw):
    out = {}
    for part in (raw or "").split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            out.setdefault(k, v)
    return out


def finish(resp):
    return [("Content-Type", resp.ctype), ("Content-Length", str(len(resp.body)))] + SEC_HEADERS + resp.headers


REASONS = {200: "OK", 303: "See Other", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
           404: "Not Found", 405: "Method Not Allowed", 500: "Internal Server Error", 502: "Bad Gateway"}


def application(environ, start_response):
    """WSGI entry point (PythonAnywhere and similar hosts)."""
    start()
    method = environ["REQUEST_METHOD"]
    hdrs = {k[5:].replace("_", "-").lower(): v for k, v in environ.items() if k.startswith("HTTP_")}
    body = b""
    if method == "POST":
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = -1
        cap = FW_MAX + 4096 if environ.get("PATH_INFO", "") == PREFIX + "/api/admin/firmware" else 400_000
        if length < 0 or length > cap:
            r = J({"error": "bad length"}, 400)
            start_response("400 Bad Request", finish(r)); return [r.body]
        body = environ["wsgi.input"].read(length)
    req = {"method": method, "path": environ.get("PATH_INFO", "/"),
           "query": parse_qs(environ.get("QUERY_STRING", ""), max_num_fields=20),
           "headers": hdrs, "cookies": parse_cookies(hdrs.get("cookie")), "body": body,
           "host": hdrs.get("host", ""), "ip": hdrs.get("x-real-ip") or environ.get("REMOTE_ADDR", "")}
    try:
        r = route(req)
    except Exception:
        r = J({"error": "server error"}, 500)
    start_response(f"{r.code} {REASONS.get(r.code, 'OK')}", finish(r))
    return [r.body]


def _via_proxy(peer):
    """True when the request came through a reverse proxy on a private network or this machine
    (Caddy on old Nest, the dashboard proxy on new Nest). Only then are X-Forwarded-* headers used."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(peer.split("%")[0])
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def client_ip(peer, hdrs):
    """Real client address: behind a proxy, the first X-Forwarded-For entry; otherwise the peer."""
    if _via_proxy(peer):
        fwd = (hdrs.get("x-forwarded-for") or "").split(",")[0].strip()
        if fwd:
            return fwd
    return peer


def client_host(peer, hdrs):
    """Host the visitor typed. New Nest's proxy rewrites Host to the container address and puts the
    real one in X-Forwarded-Host; the same-origin check on POSTs needs the real one."""
    if _via_proxy(peer) and hdrs.get("x-forwarded-host"):
        return hdrs["x-forwarded-host"]
    return hdrs.get("host", "")


class Handler(BaseHTTPRequestHandler):
    server_version = "GridPrint"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def _go(self, method):
        url = urlparse(self.path)
        body = b""
        if method == "POST":
            n = int(self.headers.get("Content-Length", "0") or 0)
            cap = FW_MAX + 4096 if url.path == PREFIX + "/api/admin/firmware" else 400_000
            body = self.rfile.read(n) if 0 < n <= cap else b""
        hdrs = {k.lower(): v for k, v in self.headers.items()}
        req = {"method": method, "path": url.path, "query": parse_qs(url.query, max_num_fields=20), "headers": hdrs,
               "cookies": parse_cookies(hdrs.get("cookie")), "body": body, "host": client_host(self.client_address[0], hdrs),
               "ip": client_ip(self.client_address[0], hdrs)}
        try:
            r = route(req)
        except Exception:
            r = J({"error": "server error"}, 500)
        self.send_response(r.code)
        for k, v in finish(r):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(r.body)

    def do_GET(self):
        self._go("GET")

    def do_POST(self):
        self._go("POST")

    def do_PUT(self):
        self._go("PUT")

    def do_DELETE(self):
        self._go("DELETE")


def _asset(name):
    p = os.path.join(HERE, name)
    if os.path.exists(p):
        with open(p, "rb") as fh:
            return fh.read()
    return None


UPLOT_JS = _asset("uplot.min.js")
UPLOT_CSS = _asset("uplot.min.css")


# ================================================================== pages
BASE_CSS = """
:root{--bg:#0A1120;--panel:#121D33;--line:#24324F;--ink:#EAF0F8;--mut:#8494B2;--acc:#F2A23A;--ok:#3DD68C;--bad:#F2555A;--warn:#FF8F6B;--disp:'Bricolage Grotesque Variable',system-ui,sans-serif}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 'IBM Plex Sans',system-ui,"Segoe UI",sans-serif}
.k{color:var(--acc);font:700 18px/1 var(--disp);font-stretch:80%;text-decoration:none;view-transition-name:brand}
.sub{color:var(--mut);font-size:12px}
button,select,input{font:inherit;color:var(--ink);background:#17233D;border:1px solid #2A3A5C;border-radius:8px;padding:6px 11px;cursor:pointer}
input{cursor:text;color-scheme:dark}button:hover{border-color:#4A5F8A}:focus-visible{outline:2px solid var(--acc);outline-offset:2px}button:disabled{opacity:.5;cursor:wait}
button.on,button.pri{background:var(--acc);border-color:var(--acc);color:#1A1205;font-weight:600}
a{color:var(--acc)}
"""


HOME_HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GridPrint · the hum that dates a recording</title>
<script src="__PREFIX__/static/wave.js"></script>
<meta name="description" content="GridPrint logs Pakistan's grid frequency every second, so a recording's mains hum can show when it was really made.">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource-variable/bricolage-grotesque@5.3.0/wdth.css" integrity="sha384-WQqnp9hDfoH3W8tz8N27r/2KCPxaxoS9L8KDqmXZdjhQOsnqVEV0GNrH+R6M0y4M" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/400.css" integrity="sha384-by8hCwJDxTOUHMGBI4elNkybAoX7Gs45s1pbgL9fdUTDy+tXTA+tZmiU+0LkwckA" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/600.css" integrity="sha384-1dcQop1Fsaw4/4DmZbwqeTSgod1K+Zkz3QWtbAUGxmw7ECfIGKOHUIRKcGtpdNHx" crossorigin="anonymous">
<style>
:root{--night:#0E1729;--deep:#0A1120;--panel:#15213A;--line:#24324F;--ink:#EAF0F8;--mut:#8494B2;--sodium:#F2A23A;--cyan:#6FD6FF;--violet:#A493FF;
 --disp:'Bricolage Grotesque Variable','Bricolage Grotesque',system-ui,sans-serif;--body:'IBM Plex Sans',system-ui,'Segoe UI',sans-serif}
*{box-sizing:border-box}
html{background:var(--deep);color:var(--ink);scroll-behavior:smooth}
body{margin:0;font:17px/1.6 var(--body);font-variant-numeric:tabular-nums}
a{color:inherit}
:focus-visible{outline:2px solid var(--sodium);outline-offset:3px;border-radius:4px}
.nav{position:fixed;inset:0 0 auto;z-index:20;display:flex;justify-content:space-between;align-items:center;padding:18px clamp(18px,4vw,48px);
 background:linear-gradient(var(--deep) 10%,transparent);pointer-events:none}
.nav>*{pointer-events:auto}
.mark{font:700 22px/1 var(--disp);font-stretch:80%;letter-spacing:-.01em;text-decoration:none;display:flex;align-items:center;gap:10px;view-transition-name:brand}
.mark svg{width:30px;height:18px}
.nav nav{display:flex;gap:6px}
.btn{display:inline-flex;align-items:center;gap:8px;font:600 15px/1 var(--body);padding:12px 18px;border-radius:999px;border:1px solid var(--line);
 background:rgba(21,33,58,.7);color:var(--ink);text-decoration:none;cursor:pointer;backdrop-filter:blur(6px);transition:border-color .2s,background .2s}
.btn:hover{border-color:var(--sodium)}
.btn.hot{background:var(--sodium);border-color:var(--sodium);color:#1A1205}
.btn.hot:hover{background:#FFB650}

/* the scroll sequence: one sticky stage, four steps scrolling past it */
.seq{position:relative;height:520vh}
.stage{position:sticky;top:0;height:100vh;overflow:hidden}
#terrain,#fx{position:absolute;inset:0;width:100%;height:100%;display:block}#fx{z-index:1;pointer-events:none}
.stage{background:radial-gradient(ellipse at 62% 55%,#13213D 0,#0A1120 70%)}
.w{display:inline-block;perspective:600px}.ln{overflow:hidden;padding-bottom:.06em}
html.lenis,html.lenis body{height:auto}.lenis.lenis-smooth{scroll-behavior:auto!important}
#wipe{position:fixed;inset:0;z-index:100;display:none;background:#0A1120;clip-path:inset(0 100% 0 0)}#wipe i{position:absolute;left:0;right:0;top:50%;height:2px;background:#F2A23A;box-shadow:0 0 24px #F2A23A;transform-origin:left}
.stage::after{content:"";position:absolute;inset:auto 0 0;height:30vh;background:linear-gradient(transparent,var(--deep));pointer-events:none}
.hero{position:absolute;z-index:2;left:clamp(18px,6vw,88px);bottom:clamp(40px,12vh,130px);max-width:min(860px,88vw);z-index:2;transition:opacity .5s,transform .5s}
.hero h1{margin:0;font:760 clamp(44px,7.4vw,112px)/.92 var(--disp);font-stretch:78%;letter-spacing:-.025em;text-wrap:balance}
.hero p{margin:22px 0 28px;max-width:34em;color:#C4CEE0;font-size:clamp(16px,1.5vw,19px)}
.cta{display:flex;flex-wrap:wrap;gap:10px}
.live{position:absolute;right:clamp(18px,4vw,48px);top:92px;z-index:2;text-align:right;color:var(--mut);font-size:14px;line-height:1.35}
.live b{display:block;color:var(--ink);font:650 clamp(30px,3.2vw,46px)/1.05 var(--disp);font-stretch:90%;margin-top:4px}
.live .st{display:inline-flex;align-items:center;gap:7px;margin-top:6px}
.live .st i{width:8px;height:8px;border-radius:50%;background:var(--sodium);box-shadow:0 0 0 0 rgba(242,162,58,.6);animation:ping 2s infinite}
.live.backup .st i{background:var(--violet);box-shadow:0 0 0 0 rgba(164,147,255,.6)}
@keyframes ping{70%{box-shadow:0 0 0 9px rgba(242,162,58,0)}100%{box-shadow:0 0 0 0 rgba(242,162,58,0)}}
.axis{position:absolute;left:clamp(18px,6vw,88px);top:96px;z-index:2;color:var(--mut);font-size:13px;max-width:24em}

.steps{position:absolute;inset:0;pointer-events:none;z-index:3}
.step{position:absolute;left:clamp(18px,6vw,88px);bottom:clamp(40px,14vh,140px);max-width:min(500px,86vw);opacity:0;transform:translateY(24px);transition:opacity .45s,transform .45s}
.step.on{opacity:1;transform:none}
.step .n{font:700 15px/1 var(--disp);color:var(--sodium);display:block;margin-bottom:12px}
.step h2{margin:0 0 12px;font:720 clamp(32px,4.4vw,60px)/1 var(--disp);font-stretch:82%;letter-spacing:-.02em}
.step p{margin:0;color:#C4CEE0}
.step.r{left:auto;right:clamp(18px,6vw,88px)}
.legend{position:absolute;right:clamp(18px,4vw,48px);bottom:28px;z-index:3;display:flex;gap:16px;color:var(--mut);font-size:13px;opacity:0;transition:opacity .4s}
.legend.on{opacity:1}
.legend span::before{content:"";display:inline-block;width:18px;height:2px;vertical-align:middle;margin-right:7px;background:currentColor}
.legend .s{color:var(--sodium)}.legend .c{color:var(--cyan)}

section.block{padding:clamp(70px,12vh,140px) clamp(18px,6vw,88px);max-width:1280px;margin:0 auto}
.block h2{margin:0 0 18px;font:740 clamp(36px,5vw,72px)/.98 var(--disp);font-stretch:80%;letter-spacing:-.02em;max-width:15em;text-wrap:balance}
.block>p{max-width:38em;color:#C4CEE0;margin:0 0 34px}
.figs{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:28px 40px;margin:0 0 36px;padding:0;list-style:none}
.figs li{border-top:1px solid var(--line);padding-top:14px;color:var(--mut);font-size:15px}
.figs b{display:block;color:var(--ink);font:680 clamp(34px,3.6vw,52px)/1 var(--disp);font-stretch:85%;margin-bottom:8px}
.chartwrap{position:relative;border:1px solid var(--line);border-radius:18px;background:var(--night);padding:16px 10px 8px}
#proof{width:100%;height:clamp(280px,42vw,460px);display:block}
.chartkey{display:flex;flex-wrap:wrap;gap:18px;padding:4px 12px 10px;color:var(--mut);font-size:14px}
.chartkey span::before{content:"";display:inline-block;width:20px;height:3px;border-radius:2px;vertical-align:middle;margin-right:8px;background:currentColor}
.chartkey .s{color:var(--sodium)}.chartkey .c{color:var(--cyan)}.chartkey .v::before{height:12px;width:14px;background:rgba(164,147,255,.35)}
.chartkey .v{color:var(--mut)}
#ptip{position:absolute;pointer-events:none;display:none;background:#0A1120ee;border:1px solid var(--line);border-radius:10px;padding:8px 11px;font-size:13px;line-height:1.5;white-space:nowrap}
.note{color:var(--mut);font-size:14px;margin:14px 4px 0;max-width:60em}

.split{display:grid;grid-template-columns:1.1fr 1fr;gap:clamp(30px,6vw,90px);align-items:start}
.split p{color:#C4CEE0;margin:0 0 16px}
.fine{list-style:none;margin:0;padding:0}
.fine li{padding:16px 0;border-top:1px solid var(--line)}
.fine li b{display:block;font:650 20px/1.2 var(--disp);margin-bottom:4px}
.fine li span{color:var(--mut);font-size:15px}
footer{padding:50px clamp(18px,6vw,88px) 60px;color:var(--mut);font-size:14px;display:flex;flex-wrap:wrap;gap:12px 30px;justify-content:space-between;border-top:1px solid var(--line)}
footer a{color:var(--ink)}
@media (max-width:760px){.nav .wide{display:none}.nav .btn{padding:10px 14px;font-size:14px}.hero h1{font-size:clamp(40px,11vw,56px)}.split{grid-template-columns:1fr}.live{top:76px}.axis{display:none}.step.r{left:clamp(18px,6vw,88px);right:auto}.legend{left:18px;right:auto}}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}html{scroll-behavior:auto}}
</style></head>
<body>
<header class="nav">
 <a class="mark" href="#top" aria-label="GridPrint home"><svg viewBox="0 0 30 18" aria-hidden="true"><path d="M1 9 Q4.5 1 8 9 T15 9 T22 9 T29 9" fill="none" stroke="#F2A23A" stroke-width="2.4" stroke-linecap="round"/></svg>GridPrint</a>
 <nav><a class="btn wide" href="#proof-sec">Proof</a><a class="btn wide" href="__PREFIX__/team" data-go>Team</a><a class="btn hot" href="__PREFIX__/login" data-go>Open the explorer</a></nav>
</header>
<main id="top">
<div class="seq" id="seq">
 <div class="stage">
  <canvas id="fx" aria-hidden="true"></canvas>
  <canvas id="terrain" aria-label="The last six hours of Pakistan's grid frequency, drawn as a landscape: each ridge is ten minutes, newest in front." role="img"></canvas>
  <div class="axis" id="axis">The last 6 hours of the grid, one ridge per 10 minutes. Newest in front.</div>
  <div class="live" id="live" aria-live="polite">Islamabad right now<b id="lv">–</b><span class="st"><i></i><span id="ls">connecting</span></span></div>
  <div class="hero" id="hero">
   <h1>Every plug in Pakistan hums the same changing note.</h1>
   <p>GridPrint writes that note down every second. A video or voice note that caught the hum can be checked against it: when it was really recorded, and whether anything was cut out.</p>
   <div class="cta"><a class="btn hot" href="#proof-sec">See it match a real video</a><a class="btn" href="__PREFIX__/login" data-go>Open the explorer</a></div>
  </div>
  <div class="steps" aria-hidden="false">
   <div class="step" data-s="1"><span class="n">1 of 4</span><h2>The grid never sits still.</h2><p>Power stations and the whole country's demand never balance exactly, so the frequency drifts around 50 Hz, by a few thousandths every second. That wandering line never repeats.</p></div>
   <div class="step r" data-s="2"><span class="n">2 of 4</span><h2>A station writes it down.</h2><p>A GridPrint station on a wall socket in Islamabad times every cycle of the mains and logs the frequency once a second. When the mains goes off and an inverter takes over, it notices that too.</p></div>
   <div class="step" data-s="3"><span class="n">3 of 4</span><h2>Recordings overhear it.</h2><p>Lights, fans and chargers leak the same hum into any microphone in the room. It is faint, but the wiggles are all there, carried at 100, 200 and 300 Hz.</p></div>
   <div class="step r" data-s="4"><span class="n">4 of 4</span><h2>Slide until the wiggles fit.</h2><p>Move the recording's hum along the station's log. Where the two lines lock together is when it was recorded. A cut or a splice breaks the fit.</p></div>
  </div>
  <div class="legend" id="legend"><span class="s">Station log</span><span class="c">Hum heard in a recording</span></div>
 </div>
</div>

<section class="block" id="proof-sec">
 <h2>A 50-minute iPhone video, matched to the second.</h2>
 <p>Recorded in a hostel room in Islamabad on 28 November 2026, default camera settings, nobody talking. The phone's microphone heard the grid; the station logged it from the wall. Then the power went out.</p>
 <ul class="figs">
  <li><b>0.92</b>how well the two lines agree (1.0 is identical; the best wrong time scores 0.49)</li>
  <li><b>0.005 Hz</b>average gap between the video's hum and the station</li>
  <li><b>&lt;1 s</b>between the time the hum points to and the time stored in the file</li>
  <li><b>8:22 AM</b>power cut: the video heard the inverter's flat 50.045 Hz too</li>
 </ul>
 <div class="chartwrap">
  <div class="chartkey"><span class="s">GridPrint station, from the wall socket</span><span class="c">Hum heard by the iPhone video</span><span class="v">Mains off, room on an inverter</span></div>
  <canvas id="proof" role="img" aria-label="Line chart from 8:02 to 8:52 AM. The station's frequency and the hum in the video follow the same path between 49.9 and 50.33 Hz, and both go flat at 50.045 Hz during the power cut from 8:22 to 8:27."></canvas>
  <div id="ptip"></div>
 </div>
 <p class="note">Hover the chart to compare the two at any second. Points where the phone's tracker lost the hum (about 7%) are left out rather than smoothed over.</p>
</section>

<section class="block">
 <div class="split">
  <div><h2>Built by two roommates, one socket at a time.</h2>
   <p>GridPrint started in a NUST hostel room in Islamabad, where Ibrahim Sadat (maths) and Abdullah Habib (mechanical engineering) asked whether the electricity itself could act as a clock that nobody can fake. The station is an Arduino, an optocoupler and a small transformer. The explorer, the inverter detection and the matching are open source.</p>
   <p style="display:flex;flex-wrap:wrap;gap:10px"><a class="btn hot" href="__PREFIX__/team" data-go>Meet the team</a><a class="btn" href="https://github.com/ibrhaimsadat123/gridprint">Read the code on GitHub</a></p></div>
  <ul class="fine">
   <li><b>Live explorer</b><span>Every second since the station went live, with zoom, outage and backup-power detection, and a short probable cause for every big swing.</span></li>
   <li><b>Recording check</b><span>Pull the hum out of an audio or video file and find where it fits in the log. WhatsApp-compressed copies are being tested next.</span></li>
   <li><b>More stations</b><span>A second station in Lahore would show whether both cities see the same line, which is what makes the clock trustworthy.</span></li>
  </ul>
 </div>
</section>
</main>
<footer><span>GridPrint, by Ibrahim Sadat and Abdullah Habib (NUST, Islamabad), for Hack Club Crossroads.</span><span style="display:flex;gap:22px"><a href="__PREFIX__/team" data-go>Team and contact</a><a href="__PREFIX__/login" data-go>Sign in</a></span></footer>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.1/dist/gsap.min.js" integrity="sha384-3vCAhD+a3BOliP3QqjQINn6ZWiZxoqu0WFxX5ZQZgqekDZuSb1mJBrrLMmu94H8f" crossorigin="anonymous" defer></script>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.1/dist/ScrollTrigger.min.js" integrity="sha384-H2WL1iy/jKQQ7MTHU2hskZKNHTYWWD/KgKE1vCNnaWY8An2ESTh23KN/fTp8XS3j" crossorigin="anonymous" defer></script>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.1/dist/SplitText.min.js" integrity="sha384-e98MX/fxZrUXA/6T+aCptryLfHgR2FpEmWxDbbPloHT0Qg79dEXKdLJ/iwD2lzxs" crossorigin="anonymous" defer></script>
<script src="https://cdn.jsdelivr.net/npm/lenis@1.3.29/dist/lenis.min.js" integrity="sha384-OHGPFWKcc+jP8Q7LpOJtmcyBSz6L1L/nH2wKWNQ456cvisoFPacxtBsDQPmwEjLu" crossorigin="anonymous" defer></script>
<script src="__PREFIX__/static/home.js" defer></script>
</body></html>
'''
HOME_JS = r'''// GridPrint home. WebGL landscape of the live grid (hand-written, ~5 KB instead of a 3D library),
// GSAP ScrollTrigger drives the camera, Lenis smooths the scroll, SplitText animates the type.
(()=>{
'use strict';
const PREFIX=document.querySelector('script[src*="/static/home.js"]').getAttribute('src').replace(/\/static\/home\.js.*$/,'');
const PROOF={"t0":1795834925,"dt":4.0,"st":[462,799,1163,1478,1747,1947,2104,2240,2339,2325,2253,2139,2022,1930,1876,1802,1716,1624,1526,1452,1425,1404,1390,1382,1430,1438,1387,1325,1310,1284,1260,1215,1169,1131,1059,959,881,841,798,808,797,789,812,861,861,834,762,667,581,496,403,360,242,179,154,119,103,120,112,102,149,202,251,218,150,64,8,-65,-114,-167,-215,-195,-193,-226,-261,-283,-362,-377,-372,-364,-312,-214,-103,2,119,204,298,345,351,434,559,671,758,816,816,847,894,901,921,921,869,835,771,679,598,584,552,588,592,595,765,857,959,1035,1087,1131,1169,1208,1251,1257,1350,1430,1506,1569,1596,1623,1672,1750,1778,1804,1780,1709,1618,1518,1390,1229,1030,854,692,516,335,190,76,-6,-34,25,98,133,207,288,358,433,439,503,556,690,790,872,884,896,912,928,930,928,911,884,923,1002,1026,1071,1112,1151,1171,1147,1131,1115,1084,1031,982,899,812,750,705,706,712,705,711,692,680,666,626,622,643,691,748,782,840,895,955,995,977,937,912,966,1003,1017,1021,1016,974,959,956,983,1024,1124,1221,1304,1371,1453,1503,1483,1454,1408,1334,1268,1083,1004,892,781,686,660,637,632,695,767,828,899,952,974,998,972,976,950,943,972,972,997,1030,1043,979,954,896,826,797,762,801,886,985,1063,1150,1236,1311,1381,1384,1374,1347,1298,1260,1231,1248,1248,1257,1291,1306,1307,1322,1316,1363,1408,1447,1463,1479,1490,1512,1544,1568,1629,1698,1754,1823,1869,1950,2029,2096,2144,2298,2403,2460,2498,2502,2404,2261,2064,1848,1639,1466,455,452,451,453,451,451,451,453,451,453,451,451,451,451,451,451,449,451,453,453,452,451,452,453,453,451,451,450,451,451,451,453,453,449,451,451,449,451,453,449,451,451,449,454,449,453,451,453,457,453,451,451,449,451,451,452,451,449,449,452,449,451,451,449,453,453,451,451,451,457,451,451,449,451,449,451,451,453,451,451,451,-1173,2285,2299,2322,2335,2319,2275,2246,2230,2171,2138,2131,2088,2010,1924,1859,1788,1711,1696,1664,1625,1490,1316,1136,963,779,608,408,259,127,68,32,8,38,80,109,126,156,251,325,312,325,325,518,655,748,852,923,952,1036,1106,1155,1168,1201,1196,1146,1088,1056,1045,1042,1055,1102,1162,1248,1301,1351,1442,1523,1588,1619,1686,1767,1895,2045,2249,2378,2681,2865,3007,3115,3156,3203,3142,3033,2954,2877,2686,2558,2406,2314,2234,2183,2239,2350,2534,2697,2847,2884,2908,2893,2841,2820,2851,2892,2987,3092,3192,3280,3318,3283,3254,3176,3043,2903,2757,2610,2458,2316,2253,2195,2163,2156,2139,2098,2059,2064,2049,2044,2041,2078,2124,2172,2233,2319,2388,2439,2483,2526,2567,2604,2678,2764,2864,2943,3003,3020,3040,3033,3026,3020,3002,2986,2946,2912,2857,2749,2584,2372,2142,1911,1699,1475,1282,1159,1053,954,863,778,765,753,597,526,575,659,805,929,1069,1160,1212,1271,1300,1326,1340,1293,1249,1200,1155,1056,974,907,859,811,723,599,439,261,98,-42,-144,-184,-204,-217,-232,-244,-280,-331,-383,-453,-532,-578,-613,-648,-693,-713,-715,-703,-701,-754,-774,-826,-878,-859,-833,-854,-890,-937,-1000,-1033,-1046,-1037,-981,-892,-858,-832,-812,-815,-839,-840,-847,-902,-962,-1021,-1068,-1067,-1067,-1070,-1081,-1085,-1045,-1025,-998,-990,-974,-981,-976,-920,-890,-868,-830,-788,-711,-685,-709,-816,-972,-1028,-1022,-995,-904,-862,-836,-768,-671,-601,-524,-470,-456,-465,-437,-413,-373,-284,-219,-200,-205,-237,-271,-317,-279,-203,-196,-194,-208,-236,-224,-200,-154,-149,-168,-210,-182,-118,-66,-10,49,68,82,67,55,61,54,14,-1,20,45,124,246,363,428,468,442,403,392,344,222,104,18,-40,-32,-22,58,177,283,406,494,600,712,799,889,935,899,868,837,819,824,821,824,814,782,735,628,506,414,335,263,195,131,67,7,-67,-132,-143,-109,-39,55,167,249,325,386,391,429,441,469],"v":[null,-4526,null,null,null,1993,2143,2245,2249,null,2089,2111,2021,null,null,375,null,null,null,1510,null,null,null,null,1432,1432,1383,1296,1279,1268,1264,1210,1143,1123,1055,960,868,814,819,795,796,806,815,850,858,810,724,694,542,475,402,323,225,173,152,117,111,125,122,123,170,213,242,220,112,61,-11,-60,-113,-169,-206,-210,-206,-225,-248,-354,-355,-360,-378,-351,-308,-196,-67,1,122,220,287,332,379,467,580,718,764,803,822,850,890,913,923,899,863,829,746,661,586,569,572,610,618,689,821,878,968,1036,1107,1121,1143,1251,1299,1328,1351,1428,1514,1565,1607,1612,1679,1745,1783,1794,1735,1706,1592,1508,1378,1161,1019,791,697,460,313,175,104,-15,-15,43,66,137,199,304,323,437,496,592,647,710,816,866,905,900,913,923,940,937,894,885,934,989,1029,1075,1117,1152,1143,1126,1138,1123,1058,995,963,879,808,736,715,698,713,714,684,690,686,632,659,633,640,691,740,804,842,901,949,980,980,926,952,954,966,1019,1025,989,980,952,962,968,1069,1089,1219,1349,1380,1452,1491,1474,1440,1393,1300,1226,1120,960,862,728,675,null,610,639,726,756,842,894,928,938,null,null,883,919,949,965,987,997,1027,1023,973,960,878,824,781,776,819,901,898,null,1140,1211,1326,1376,1391,1356,1350,1308,1235,1235,1227,null,1267,1258,1301,1328,1330,1332,1352,1407,1435,1470,1487,1495,1512,1549,1607,1631,1680,1753,1828,1921,2021,2042,2116,2178,2314,2420,2465,null,2465,2367,2259,2036,1804,1619,1509,433,453,435,428,434,453,503,516,493,460,451,449,449,463,443,446,460,455,456,456,452,456,452,450,459,453,462,454,455,443,452,461,459,458,449,446,460,462,457,460,452,447,452,452,451,451,452,461,461,457,453,444,463,429,448,471,450,449,448,451,456,451,446,462,439,449,455,460,464,462,451,464,458,458,460,462,459,451,467,475,465,null,2226,2311,2308,2345,2382,null,2222,2229,2159,2129,2104,2093,2006,1904,1840,1799,1724,1680,1647,1595,1464,1290,1099,937,768,579,399,250,121,56,34,17,43,98,106,134,193,259,307,329,352,437,538,678,695,null,null,1006,1083,1165,1222,1180,1181,1179,1103,1071,1055,1035,1042,1058,1094,1189,1210,1281,null,1616,1604,1579,1639,1709,1780,1902,2110,2249,2457,2747,2880,3032,3128,3144,3157,3141,3018,2942,2789,2667,2576,2388,2334,null,null,null,2421,2567,2702,2868,2887,2903,2888,2842,2827,2845,2926,3030,3106,3183,3266,3289,3287,3236,3159,3019,2900,2796,null,2406,2311,2258,2201,2151,2156,2130,2078,2060,2067,2056,2072,2065,2070,2064,2170,2261,null,2478,2483,2465,2545,2581,2614,2670,2815,2898,2950,2998,3050,3029,3017,3025,3019,3003,2989,2945,2898,2843,2726,2592,2297,2095,1887,1678,1369,1234,1108,1048,944,838,766,707,663,603,562,584,661,776,928,1063,1170,1232,1271,1308,1346,1319,1227,1148,1175,1104,1001,972,898,866,787,685,632,377,228,70,-51,-138,-178,-201,-217,-227,-250,-298,-321,-413,-459,-514,-587,-616,-638,-693,-710,-722,-706,-706,-731,-791,-810,-832,-843,-845,-864,-892,-960,-970,null,null,-986,-952,-897,-846,-841,-817,-834,-836,-839,-870,-888,-954,-1025,-1037,-1063,-1060,-1069,-1069,-1040,-1189,null,null,-1016,-991,-992,-950,-923,-899,-856,-818,-773,-703,-706,-722,-851,-986,-1013,-994,-992,null,null,null,-675,-655,-563,-534,-469,-415,null,-441,-427,-358,-283,-208,-204,-218,null,null,-332,null,null,-229,-228,-244,-251,-238,-89,null,59,-133,null,null,-29,-34,4,59,56,67,74,70,65,59,19,6,28,61,102,234,369,420,452,413,421,357,299,180,106,-35,-46,-22,-6,84,199,296,395,524,634,735,811,891,923,890,881,831,814,804,815,801,803,801,674,622,478,418,311,270,215,98,53,2,-57,null,null,-97,15,-23,null,null,null,null,null,null,null,-7188],"cut":[1218.2000000476837,1543.0999999046326]};
const C={deep:'#0A1120',sodium:'#F2A23A',cyan:'#6FD6FF',violet:'#A493FF',mut:'#8494B2',ink:'#EAF0F8'};
const RM=matchMedia('(prefers-reduced-motion: reduce)').matches;
const G=window.gsap, ST=window.ScrollTrigger, SPLIT=window.SplitText;
const $=id=>document.getElementById(id);
const clamp=(x,a,b)=>Math.max(a,Math.min(b,x)), lerp=(a,b,t)=>a+(b-a)*t;
const ease=t=>t<.5?4*t*t*t:1-Math.pow(-2*t+2,3)/2;
const seg=(p,a,b)=>clamp((p-a)/(b-a),0,1);
const PKT=new Intl.DateTimeFormat('en-US',{timeZone:'Asia/Karachi',hour:'numeric',minute:'2-digit'});
const PKTs=new Intl.DateTimeFormat('en-US',{timeZone:'Asia/Karachi',hour:'numeric',minute:'2-digit',second:'2-digit'});
const hex=h=>[parseInt(h.slice(1,3),16)/255,parseInt(h.slice(3,5),16)/255,parseInt(h.slice(5,7),16)/255];

// ---------------------------------------------------------------- live data
let pulse=null, rows=null, ymid=50, yspan=0.3, meshDirty=true;
async function loadPulse(){
  try{const r=await fetch(PREFIX+'/api/pulse',{cache:'no-store'}); if(!r.ok) throw 0; pulse=await r.json(); buildRows(); showLive()}
  catch(e){ $('ls').textContent='live data unavailable'; if(!rows) fakeRows() }
}
function showLive(){
  const p=pulse, live=$('live'), now=Date.now()/1000;
  if(!p||p.f_now==null||!p.last_seen||now-p.last_seen>120){$('lv').textContent='offline';$('ls').textContent=p&&p.last_seen?'last reading '+PKT.format(p.last_seen*1000):'station offline';return}
  const bk=(p.backup||[]).find(b=>b[3]&&b[1]>=p.last_seen-40);
  live.classList.toggle('backup',!!bk);
  const txt=bk?'on backup':p.f_now.toFixed(3)+' Hz';
  if($('lv').textContent!==txt){$('lv').textContent=txt; if(G&&!RM) G.fromTo('#lv',{yPercent:40,opacity:0},{yPercent:0,opacity:1,duration:.5,ease:'power3.out'})}
  $('ls').textContent=bk?'mains off since '+PKT.format(bk[0]*1000):(p.trend>0.004?'rising':p.trend<-0.004?'falling':'holding')+', updated '+Math.max(1,Math.round(now-p.last_seen))+' s ago';
}
function buildRows(){
  const p=pulse; if(!p||!p.f||!p.f.length) return fakeRows();
  const out=[], bk=p.backup||[];
  for(let i=0;i<p.f.length;i+=60){const r=[];
    for(let k=0;k<60;k++){const j=i+k, v=j<p.f.length&&p.f[j]!=null?50+p.f[j]/1e4:null, t=p.t0+j*p.step; r.push({v,b:bk.some(s=>t>=s[0]&&t<=s[1])})}
    out.push(r)}
  const vals=p.f.filter(x=>x!=null).map(x=>50+x/1e4);
  if(vals.length){const lo=Math.min(...vals),hi=Math.max(...vals); ymid=(lo+hi)/2; yspan=Math.max(0.12,(hi-lo)/2)}
  rows=out.slice(-36); meshDirty=true;
}
function fakeRows(){
  rows=[]; for(let r=0;r<36;r++){const row=[];for(let k=0;k<60;k++)row.push({v:50+0.12*Math.sin((r*60+k)/37)+0.05*Math.sin((r*60+k)/9),b:false});rows.push(row)}
  ymid=50; yspan=0.2; meshDirty=true; $('axis').textContent='Live data is unavailable right now, so this landscape is a placeholder shape.';
}

// ---------------------------------------------------------------- camera (shared by WebGL and the 2D overlay)
const glc=$('terrain'), fx=$('fx'), cx=fx.getContext('2d');
let W=0,H=0,DPR=1;
function camAt(p){
  const down=ease(seg(p,0.12,0.6)), mob=W<760;
  const yaw=RM?0:Math.sin(performance.now()/9000)*0.22;
  return {p,down,mob,pitch:lerp(0.62,0,down),yw:lerp(yaw*0.6-0.32,0,down),dist:lerp(3.9,3.1,down),
    f:mob?W*0.95:Math.min(W*0.62,H*1.05),ox:W*(mob?0.5:lerp(0.68,0.5,down)),oy:H*(mob?lerp(0.3,0.36,down):lerp(0.5,0.47,down)),
    focus:ease(seg(p,0.36,0.56)),flat:ease(seg(p,0.58,0.68))};
}
const xOf=k=>lerp(-1.55,1.55,k/59);
const zOf=(r,R)=>lerp(1.7,-0.9,R>1?r/(R-1):1);
function projector(c){const cy=Math.cos(c.yw),sy=Math.sin(c.yw),cp=Math.cos(c.pitch),sp=Math.sin(c.pitch);
  return (x,y,z)=>{const X=x*cy-z*sy, Z0=x*sy+z*cy, Y=y*cp+Z0*sp, Z=Z0*cp-y*sp, d=Z+c.dist; return [c.ox+X*c.f/d, c.oy-Y*c.f/d, d]}}

// ---------------------------------------------------------------- WebGL terrain
let gl=null, prog=null, buf={}, nFill=0, parts=null;
const VS=`attribute vec3 aPos;attribute vec3 aInfo;uniform vec4 uCam;uniform vec4 uView;uniform vec2 uRes;
varying vec3 vInfo;varying float vDepth;
void main(){float cy=cos(uCam.x),sy=sin(uCam.x),cp=cos(uCam.y),sp=sin(uCam.y);
 float X=aPos.x*cy-aPos.z*sy, Z0=aPos.x*sy+aPos.z*cy, Y=aPos.y*cp+Z0*sp, Z=Z0*cp-aPos.y*sp, d=Z+uCam.z;
 vec2 s=vec2(uView.x+X*uCam.w/d, uView.y-Y*uCam.w/d);
 gl_Position=vec4(s.x/uRes.x*2.0-1.0, 1.0-s.y/uRes.y*2.0, clamp((d-0.5)/8.0,0.0,1.0)*2.0-1.0, 1.0);
 vInfo=aInfo; vDepth=d; gl_PointSize=1.0;}`;
const FS=`precision mediump float;varying vec3 vInfo;varying float vDepth;uniform vec4 uMode;uniform vec3 uA;uniform vec3 uB;uniform vec3 uV;
void main(){float age=vInfo.x, top=vInfo.y, bk=vInfo.z;
 float fade=mix(1.0,0.07,uMode.y)*(1.0-uMode.z);
 if(uMode.x<0.5){
   vec3 deep=vec3(0.039,0.067,0.125); vec3 c=mix(deep,vec3(0.10,0.15,0.26),pow(top,3.0)*(0.35+0.65*age));
   gl_FragColor=vec4(c,0.94*fade);
 } else {
   vec3 c=mix(uA,uB,pow(age,1.6)); c=mix(c,uV,bk);
   float fog=clamp(1.15-(vDepth-2.2)*0.28,0.25,1.0);
   gl_FragColor=vec4(c*fog,fade);
 }}`;
const PVS=`attribute vec3 aPos;uniform vec4 uCam;uniform vec4 uView;uniform vec2 uRes;uniform float uT;varying float vA;
void main(){vec3 p=aPos; p.y=mod(p.y+uT*0.018*(0.5+fract(p.x*7.13)),1.6)-0.6;
 float cy=cos(uCam.x),sy=sin(uCam.x),cp=cos(uCam.y),sp=sin(uCam.y);
 float X=p.x*cy-p.z*sy, Z0=p.x*sy+p.z*cy, Y=p.y*cp+Z0*sp, Z=Z0*cp-p.y*sp, d=Z+uCam.z;
 vec2 s=vec2(uView.x+X*uCam.w/d, uView.y-Y*uCam.w/d);
 gl_Position=vec4(s.x/uRes.x*2.0-1.0, 1.0-s.y/uRes.y*2.0, 0.0, 1.0);
 gl_PointSize=max(1.0,3.2/d*uRes.y/700.0); vA=smoothstep(0.98,-0.5,p.y)*smoothstep(-0.6,-0.3,p.y);}`;
const PFS=`precision mediump float;varying float vA;uniform float uAlpha;
void main(){vec2 q=gl_PointCoord-0.5; float r=1.0-smoothstep(0.1,0.5,length(q)); gl_FragColor=vec4(0.95,0.64,0.23,r*vA*uAlpha);}`;
function mk(type,src){const s=gl.createShader(type); gl.shaderSource(s,src); gl.compileShader(s); if(!gl.getShaderParameter(s,gl.COMPILE_STATUS)) throw gl.getShaderInfoLog(s); return s}
function program(vs,fs){const p=gl.createProgram(); gl.attachShader(p,mk(gl.VERTEX_SHADER,vs)); gl.attachShader(p,mk(gl.FRAGMENT_SHADER,fs)); gl.linkProgram(p);
  if(!gl.getProgramParameter(p,gl.LINK_STATUS)) throw gl.getProgramInfoLog(p); return p}
function initGL(){
  try{
    gl=glc.getContext('webgl',{antialias:true,premultipliedAlpha:false,powerPreference:'high-performance'});
    if(!gl) return false;
    prog=program(VS,FS); parts={prog:program(PVS,PFS)};
    buf.pos=gl.createBuffer(); buf.info=gl.createBuffer(); buf.idx=gl.createBuffer(); buf.lpos=gl.createBuffer(); buf.linfo=gl.createBuffer();
    const N=RM?0:(innerWidth<760?220:520), pp=new Float32Array(N*3);
    for(let i=0;i<N;i++){pp[i*3]=Math.random()*3.6-1.8; pp[i*3+1]=Math.random()*1.6-0.6; pp[i*3+2]=Math.random()*2.9-1.0}
    parts.buf=gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER,parts.buf); gl.bufferData(gl.ARRAY_BUFFER,pp,gl.STATIC_DRAW); parts.n=N;
    glc.addEventListener('webglcontextlost',e=>{e.preventDefault(); gl=null});
    return true;
  }catch(e){ console.warn('WebGL off:',e); gl=null; return false }
}
function buildMesh(){
  const R=rows.length, A=0.55/yspan, P=[],I=[],X=[], LP=[],LI=[];
  let base=0;
  for(let r=0;r<R;r++){
    const age=r/(R-1||1), z=zOf(r,R); let last=null;
    const hs=rows[r].map(c=>{if(c.v!=null) last=(c.v-ymid)*A; return last});
    const first=hs.find(h=>h!=null)??0;
    for(let k=0;k<60;k++){const h=hs[k]??first; P.push(xOf(k),h,z, xOf(k),-0.62,z); I.push(age,1,0, age,0,0)}
    for(let k=0;k<59;k++){const a=base+k*2; X.push(a,a+1,a+2, a+1,a+3,a+2)}
    base+=120;
    if(r<R-1){ for(let k=0;k<59;k++){const c0=rows[r][k],c1=rows[r][k+1]; if(c0.v==null||c1.v==null) continue;
        const bk=c0.b&&c1.b?1:0; LP.push(xOf(k),(c0.v-ymid)*A,z, xOf(k+1),(c1.v-ymid)*A,z); LI.push(age,1,bk, age,1,bk)} }
  }
  gl.bindBuffer(gl.ARRAY_BUFFER,buf.pos); gl.bufferData(gl.ARRAY_BUFFER,new Float32Array(P),gl.STATIC_DRAW);
  gl.bindBuffer(gl.ARRAY_BUFFER,buf.info); gl.bufferData(gl.ARRAY_BUFFER,new Float32Array(I),gl.STATIC_DRAW);
  gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,buf.idx); gl.bufferData(gl.ELEMENT_ARRAY_BUFFER,new Uint16Array(X),gl.STATIC_DRAW);
  gl.bindBuffer(gl.ARRAY_BUFFER,buf.lpos); gl.bufferData(gl.ARRAY_BUFFER,new Float32Array(LP),gl.STATIC_DRAW);
  gl.bindBuffer(gl.ARRAY_BUFFER,buf.linfo); gl.bufferData(gl.ARRAY_BUFFER,new Float32Array(LI),gl.STATIC_DRAW);
  nFill=X.length; buf.nLines=LP.length/3; meshDirty=false;
}
function attr(p,name,b,size){const l=gl.getAttribLocation(p,name); if(l<0) return; gl.bindBuffer(gl.ARRAY_BUFFER,b); gl.enableVertexAttribArray(l); gl.vertexAttribPointer(l,size,gl.FLOAT,false,0,0)}
function uniCam(p,c){gl.uniform4f(gl.getUniformLocation(p,'uCam'),c.yw,c.pitch,c.dist,c.f*DPR); gl.uniform4f(gl.getUniformLocation(p,'uView'),c.ox*DPR,c.oy*DPR,0,0); gl.uniform2f(gl.getUniformLocation(p,'uRes'),W*DPR,H*DPR)}
function drawGL(c){
  gl.viewport(0,0,glc.width,glc.height); gl.clearColor(0,0,0,0); gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
  if(!rows) return; if(meshDirty) buildMesh();
  gl.useProgram(prog); uniCam(prog,c);
  gl.uniform3fv(gl.getUniformLocation(prog,'uA'),hex('#2E4068')); gl.uniform3fv(gl.getUniformLocation(prog,'uB'),hex('#A3B6DC')); gl.uniform3fv(gl.getUniformLocation(prog,'uV'),hex(C.violet));
  gl.enable(gl.BLEND); gl.blendFunc(gl.SRC_ALPHA,gl.ONE_MINUS_SRC_ALPHA);
  if(c.flat<1){
    gl.enable(gl.DEPTH_TEST); gl.depthFunc(gl.LEQUAL); gl.enable(gl.POLYGON_OFFSET_FILL); gl.polygonOffset(1,1);
    gl.uniform4f(gl.getUniformLocation(prog,'uMode'),0,c.focus,c.flat,0);
    attr(prog,'aPos',buf.pos,3); attr(prog,'aInfo',buf.info,3); gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,buf.idx);
    gl.drawElements(gl.TRIANGLES,nFill,gl.UNSIGNED_SHORT,0);
    gl.disable(gl.POLYGON_OFFSET_FILL);
    gl.uniform4f(gl.getUniformLocation(prog,'uMode'),1,c.focus,c.flat,0);
    attr(prog,'aPos',buf.lpos,3); attr(prog,'aInfo',buf.linfo,3);
    gl.drawArrays(gl.LINES,0,buf.nLines);
    gl.disable(gl.DEPTH_TEST);
  }
  if(parts.n){
    gl.useProgram(parts.prog); uniCam(parts.prog,c);
    gl.uniform1f(gl.getUniformLocation(parts.prog,'uT'),performance.now()/1000);
    gl.uniform1f(gl.getUniformLocation(parts.prog,'uAlpha'),0.55*(1-c.down)+0.08);
    gl.blendFunc(gl.SRC_ALPHA,gl.ONE); attr(parts.prog,'aPos',parts.buf,3); gl.drawArrays(gl.POINTS,0,parts.n);
  }
}

// ---------------------------------------------------------------- 2D overlay: newest ridge, its morph into the proof, the recording's hum
const PN=PROOF.st.length, PST=PROOF.st.map(x=>50+x/1e4), PV=PROOF.v.map(x=>x==null?null:50+x/1e4);
function fitAt(shift){let n=0,sa=0,sb=0,saa=0,sbb=0,sab=0;
  for(let i=0;i<PN;i++){const j=i-shift; if(j<0||j>=PN||PV[j]==null) continue; const a=PST[i],b=PV[j]; n++;sa+=a;sb+=b;saa+=a*a;sbb+=b*b;sab+=a*b}
  if(n<20) return 0; const cov=sab/n-sa/n*sb/n; return cov/Math.sqrt((saa/n-(sa/n)**2)*(sbb/n-(sb/n)**2))}
const FITS={}; const fit=s=>FITS[s]??(FITS[s]=fitAt(s));
function draw2D(c,full){
  const ctx=cx; ctx.setTransform(DPR,0,0,DPR,0,0); ctx.clearRect(0,0,W,H); if(!rows) return;
  const proj=projector(c), R=rows.length, A=0.55/yspan, p=c.p;
  const L=c.mob?58:Math.max(90,W*0.08), Rr=W-(c.mob?16:60), Top=H*(c.mob?0.24:0.2), Bot=H*(c.mob?0.5:0.56);
  const plo=49.86,phi=50.36, py=v=>lerp(Bot,Top,(v-plo)/(phi-plo)), px=i=>lerp(L,Rr,i/(PN-1));
  ctx.lineJoin='round'; ctx.lineCap='round';
  for(let r=full?0:R-1;r<R;r++){
    const row=rows[r], newest=r===R-1, z=zOf(r,R), age=r/(R-1||1);
    const alpha=newest?1:lerp(1,0.07,c.focus)*(1-c.flat); if(alpha<=0.01) continue;
    const pts=row.map((q,k)=>q.v==null?null:proj(xOf(k),(q.v-ymid)*A,z));
    if(full&&!newest){ctx.globalAlpha=alpha; ctx.beginPath(); let s=false; pts.forEach(q=>{if(!q)return; s?ctx.lineTo(q[0],q[1]):ctx.moveTo(q[0],q[1]); s=true});
      const b1=proj(xOf(59),-0.62,z),b0=proj(xOf(0),-0.62,z); ctx.lineTo(b1[0],b1[1]); ctx.lineTo(b0[0],b0[1]); ctx.closePath(); ctx.fillStyle=C.deep; ctx.globalAlpha=alpha*0.9; ctx.fill();
      ctx.globalAlpha=alpha; ctx.beginPath(); let pen=false; pts.forEach(q=>{if(!q){pen=false;return} pen?ctx.lineTo(q[0],q[1]):ctx.moveTo(q[0],q[1]); pen=true});
      ctx.strokeStyle=`rgba(124,141,176,${0.25+0.75*Math.pow(age,1.6)})`; ctx.lineWidth=1.2; ctx.stroke(); continue}
    ctx.globalAlpha=1;
    if(c.flat>0){ctx.beginPath();
      for(let i=0;i<PN;i++){const k=Math.round(i/(PN-1)*59), q=pts[k]||proj(xOf(k),0,z); const X=lerp(q[0],px(i),c.flat), Y=lerp(q[1],py(PST[i]),c.flat); i?ctx.lineTo(X,Y):ctx.moveTo(X,Y)}
      ctx.strokeStyle=C.sodium; ctx.lineWidth=2.6; ctx.shadowColor='rgba(242,162,58,.55)'; ctx.shadowBlur=14; ctx.stroke(); ctx.shadowBlur=0; continue}
    ctx.beginPath(); let s=false; pts.forEach(q=>{if(!q)return; s?ctx.lineTo(q[0],q[1]):ctx.moveTo(q[0],q[1]); s=true});
    const b1=proj(xOf(59),-0.62,z),b0=proj(xOf(0),-0.62,z); ctx.lineTo(b1[0],b1[1]); ctx.lineTo(b0[0],b0[1]); ctx.closePath();
    let ytop=1e9,ybot=Math.max(b0[1],b1[1]); pts.forEach(q=>{if(q&&q[1]<ytop) ytop=q[1]});
    const g=ctx.createLinearGradient(0,ytop,0,ybot); g.addColorStop(0,'rgba(242,162,58,.14)'); g.addColorStop(0.22,'rgba(14,23,41,.94)'); g.addColorStop(1,'rgba(10,17,32,.97)'); ctx.fillStyle=g; ctx.fill();
    ctx.beginPath(); let pen=false; pts.forEach(q=>{if(!q){pen=false;return} pen?ctx.lineTo(q[0],q[1]):ctx.moveTo(q[0],q[1]); pen=true});
    ctx.strokeStyle=C.sodium; ctx.lineWidth=2.6; ctx.shadowColor='rgba(242,162,58,.6)'; ctx.shadowBlur=16; ctx.stroke(); ctx.shadowBlur=0;
    ctx.beginPath(); pen=false; row.forEach((q,k)=>{const P=pts[k]; if(!P||!q.b){pen=false;return} pen?ctx.lineTo(P[0],P[1]):ctx.moveTo(P[0],P[1]); pen=true});
    ctx.strokeStyle=C.violet; ctx.lineWidth=2.6; ctx.stroke();
    let k=59; while(k>0&&!pts[k]) k--; const q=pts[k];
    if(q){const t=performance.now()/1000, rr=RM?5:5+2*Math.sin(t*3.3); ctx.fillStyle=C.sodium; ctx.beginPath(); ctx.arc(q[0],q[1],rr,0,7); ctx.fill();
      if(!RM){ctx.strokeStyle=`rgba(242,162,58,${0.5-(t%1.6)/3.2})`; ctx.lineWidth=1.5; ctx.beginPath(); ctx.arc(q[0],q[1],6+(t%1.6)*14,0,7); ctx.stroke()}}
  }
  const hum=seg(p,0.62,0.7);
  if(hum>0){
    const slide=ease(seg(p,0.8,0.95)), shift=Math.round(lerp(55,0,slide));
    ctx.globalAlpha=hum; ctx.fillStyle=C.cyan;
    for(let i=0;i<PN;i++){const j=i-shift; if(j<0||j>=PN||PV[j]==null||PV[j]<plo||PV[j]>phi) continue; ctx.beginPath(); ctx.arc(px(i),py(PV[j]),1.7,0,7); ctx.fill()}
    ctx.globalAlpha=hum*0.9; ctx.font='13px "IBM Plex Sans",system-ui'; ctx.textAlign='right';
    [49.9,50.0,50.1,50.2,50.3].forEach(v=>{const y=py(v); ctx.fillStyle=C.mut; ctx.fillText(v.toFixed(1)+' Hz',L-8,y+4); ctx.fillStyle='rgba(132,148,178,.18)'; ctx.fillRect(L,y,Rr-L,1)});
    ctx.fillStyle=C.mut;
    for(let m=0;m<=50;m+=(c.mob?20:10)){const i=Math.round(m*60/PROOF.dt); if(i>=PN)break; ctx.textAlign=m===0?'left':'center'; ctx.fillText(PKT.format((PROOF.t0+i*PROOF.dt)*1000),px(i),Bot+22)}
    const ft=fit(shift); ctx.textAlign='right'; ctx.font='600 15px "IBM Plex Sans",system-ui'; ctx.fillStyle=ft>0.8?C.ink:C.mut;
    ctx.fillText(shift?`Recording ${shift*PROOF.dt} s out of place · fit ${ft.toFixed(2)}`:`Locked on · fit ${ft.toFixed(2)}`,Rr,Top-16);
    ctx.globalAlpha=1;
  }
}

// ---------------------------------------------------------------- scroll state and frame loop
const state={p:0};
let lastStep=-1;
function size(){DPR=Math.min(2,devicePixelRatio||1); W=glc.clientWidth; H=glc.clientHeight; for(const c of [glc,fx]){c.width=W*DPR; c.height=H*DPR}}
function frame(){
  const c=camAt(state.p), p=state.p;
  if(gl) drawGL(c); draw2D(c,!gl);
  if(!G) $('hero').style.opacity=1-seg(p,0.05,0.12);
  $('axis').style.opacity=1-seg(p,0.3,0.4); $('live').style.opacity=1-seg(p,0.5,0.58);
  const st=p<0.14?0:p<0.36?1:p<0.58?2:p<0.78?3:4;
  if(st!==lastStep){lastStep=st; showStep(st)}
  $('legend').classList.toggle('on',p>0.58&&p<0.99);
  requestAnimationFrame(frame);
}
function showStep(st){
  document.querySelectorAll('.step').forEach(e=>{const on=+e.dataset.s===st; e.classList.toggle('on',on);
    if(on&&G&&!RM){const ls=e._lines||e.querySelectorAll('h2,p,.n'); G.fromTo(ls,{yPercent:60,opacity:0,filter:'blur(6px)'},{yPercent:0,opacity:1,filter:'blur(0px)',duration:.7,stagger:.06,ease:'power3.out',overwrite:true})}});
}

// ---------------------------------------------------------------- proof chart
const pc=$('proof'), pctx=pc.getContext('2d'); let PW=0,PH=0;
function sizeProof(){PW=pc.clientWidth; PH=pc.clientHeight; pc.width=PW*DPR; pc.height=PH*DPR}
const PM={l:62,r:18,t:12,b:34}, plo=49.86, phi=50.36;
const gx=i=>PM.l+(PW-PM.l-PM.r)*i/(PN-1), gy=v=>PM.t+(PH-PM.t-PM.b)*(1-(v-plo)/(phi-plo));
let hoverI=null; const rev={v:RM?1:0};
function drawProof(){
  const c=pctx, rv=rev.v; c.setTransform(DPR,0,0,DPR,0,0); c.clearRect(0,0,PW,PH);
  c.font='12px "IBM Plex Sans",system-ui'; c.textAlign='right';
  [49.9,50.0,50.1,50.2,50.3].forEach(v=>{const y=gy(v); c.fillStyle=C.mut; c.fillText(v.toFixed(1)+' Hz',PM.l-10,y+4); c.fillStyle='rgba(132,148,178,.14)'; c.fillRect(PM.l,y,PW-PM.l-PM.r,1)});
  c.fillStyle=C.mut;
  for(let m=0;m<=50;m+=(PW<600?20:10)){const i=Math.round(m*60/PROOF.dt); if(i>=PN)break; c.textAlign=m===0?'left':'center'; c.fillText(PKT.format((PROOF.t0+i*PROOF.dt)*1000),gx(i),PH-10)}
  const a=PROOF.cut[0]/PROOF.dt, b=PROOF.cut[1]/PROOF.dt; c.fillStyle='rgba(164,147,255,.16)'; c.fillRect(gx(a),PM.t,(gx(b)-gx(a))*clamp(rv*1.4,0,1),PH-PM.t-PM.b);
  const n=Math.floor(PN*rv); c.save(); c.beginPath(); c.rect(0,0,gx(Math.max(0,n-1))+1,PH); c.clip();
  c.beginPath(); for(let i=0;i<PN;i++){i?c.lineTo(gx(i),gy(PST[i])):c.moveTo(gx(i),gy(PST[i]))}
  c.strokeStyle=C.sodium; c.lineWidth=2.4; c.lineJoin='round'; c.stroke();
  c.fillStyle=C.cyan; for(let i=0;i<PN;i++){if(PV[i]==null||PV[i]<plo||PV[i]>phi)continue; c.beginPath(); c.arc(gx(i),gy(PV[i]),1.6,0,7); c.fill()}
  c.restore();
  if(n>1&&rv<1){c.fillStyle=C.sodium; c.beginPath(); c.arc(gx(n-1),gy(PST[n-1]),4,0,7); c.fill()}
  if(hoverI!=null&&rv>=1){const x=gx(hoverI); c.fillStyle='rgba(234,240,248,.35)'; c.fillRect(x,PM.t,1,PH-PM.t-PM.b);
    c.fillStyle=C.sodium; c.beginPath(); c.arc(x,gy(PST[hoverI]),4.5,0,7); c.fill();
    if(PV[hoverI]!=null){c.strokeStyle=C.deep;c.lineWidth=2;c.fillStyle=C.cyan; c.beginPath(); c.arc(x,gy(PV[hoverI]),4.5,0,7); c.fill(); c.stroke()}}
}
pc.addEventListener('pointermove',e=>{const r=pc.getBoundingClientRect(), x=e.clientX-r.left, i=Math.round((x-PM.l)/(PW-PM.l-PM.r)*(PN-1)), tip=$('ptip');
  if(i<0||i>=PN){hoverI=null;tip.style.display='none';drawProof();return}
  hoverI=i; drawProof();
  const t=(PROOF.t0+i*PROOF.dt)*1000, inCut=i*PROOF.dt>=PROOF.cut[0]&&i*PROOF.dt<=PROOF.cut[1];
  tip.innerHTML=`<b>${PKTs.format(t)}</b><br><span style="color:${C.sodium}">Station ${PST[i].toFixed(3)} Hz</span><br><span style="color:${C.cyan}">Video ${PV[i]==null?'lost the hum here':PV[i].toFixed(3)+' Hz'}</span>${inCut?'<br><span style="color:#A493FF">mains off, inverter</span>':''}`;
  tip.style.display='block'; const w=tip.offsetWidth; let L=x+34; if(L+w>pc.clientWidth) L=x-w-4; tip.style.left=L+'px'; tip.style.top='20px'});
pc.addEventListener('pointerleave',()=>{hoverI=null;$('ptip').style.display='none';drawProof()});

// ---------------------------------------------------------------- motion: Lenis + ScrollTrigger + SplitText
function motion(){
  if(!G||!ST){
    addEventListener('scroll',()=>{const s=$('seq'),r=s.getBoundingClientRect(); state.p=clamp(-r.top/(s.offsetHeight-innerHeight),0,1)},{passive:true});
    new IntersectionObserver((es,ob)=>{if(es[0].isIntersecting){ob.disconnect(); rev.v=1; drawProof()}},{threshold:.35}).observe(pc);
    return;
  }
  G.registerPlugin(ST); if(SPLIT) G.registerPlugin(SPLIT);
  if(window.Lenis&&!RM){
    const lenis=new Lenis({lerp:0.09,smoothWheel:true});
    lenis.on('scroll',ST.update); G.ticker.add(t=>lenis.raf(t*1000)); G.ticker.lagSmoothing(0);
    document.querySelectorAll('a[href^="#"]').forEach(a=>a.addEventListener('click',e=>{const t=document.querySelector(a.getAttribute('href')); if(t){e.preventDefault(); lenis.scrollTo(t,{duration:1.6})}}));
  }
  G.to(state,{p:1,ease:'none',scrollTrigger:{trigger:'#seq',start:'top top',end:'bottom bottom',scrub:RM?true:0.9}});
  G.to('#hero',{yPercent:-18,opacity:0,ease:'none',scrollTrigger:{trigger:'#seq',start:'top top',end:'12% top',scrub:true}});
  ST.create({trigger:'#seq',start:'10% top',onToggle:s=>{$('hero').style.pointerEvents=s.isActive?'none':'auto'}});
  if(RM){rev.v=1; drawProof(); return}
  if(SPLIT){
    const sp=new SplitText('#hero h1',{type:'words,chars',wordsClass:'w'});
    G.timeline({defaults:{ease:'expo.out'}})
      .from(sp.chars,{yPercent:110,rotateX:-80,opacity:0,duration:1.1,stagger:{each:0.018,from:'start'}},0.15)
      .from('#hero p',{y:24,opacity:0,duration:.9},0.55)
      .from('#hero .btn',{y:18,opacity:0,duration:.7,stagger:.08},0.7)
      .from('#live',{x:30,opacity:0,duration:.9},0.4)
      .from('#axis',{opacity:0,duration:1},0.8)
      .from('.stage canvas',{opacity:0,duration:2.2,ease:'power2.out'},0)
      .from('.nav',{y:-30,opacity:0,duration:.8},0.2);
    document.querySelectorAll('.step').forEach(s=>{const parts=new SplitText(s.querySelector('h2'),{type:'lines',linesClass:'ln'}); s._lines=[s.querySelector('.n'),...parts.lines,s.querySelector('p')]});
  }
  G.utils.toArray('.block h2').forEach(h=>{const s=SPLIT?new SplitText(h,{type:'lines',linesClass:'ln'}).lines:[h];
    G.from(s,{yPercent:100,opacity:0,duration:1,stagger:.1,ease:'expo.out',scrollTrigger:{trigger:h,start:'top 82%'}})});
  G.utils.toArray('.figs li').forEach((li,i)=>{const b=li.querySelector('b'), m=b.textContent.match(/^([<]?)([\d.]+)(.*)$/);
    G.from(li,{y:40,opacity:0,duration:.9,delay:i*.08,ease:'power3.out',scrollTrigger:{trigger:'.figs',start:'top 85%'}});
    if(m&&!m[3].startsWith(':')){const v=parseFloat(m[2]), dp=(m[2].split('.')[1]||'').length, o={x:0}; b.textContent=m[1]+(0).toFixed(dp)+m[3];
      G.to(o,{x:v,duration:1.6,delay:.2+i*.08,ease:'power2.out',scrollTrigger:{trigger:'.figs',start:'top 85%'},onUpdate:()=>{b.textContent=m[1]+o.x.toFixed(dp)+m[3]}})}});
  G.to(rev,{v:1,duration:2.4,ease:'power2.inOut',onUpdate:drawProof,scrollTrigger:{trigger:pc,start:'top 75%'}});
  G.from('.chartwrap',{clipPath:'inset(0 0 100% 0 round 18px)',duration:1.2,ease:'expo.inOut',scrollTrigger:{trigger:'.chartwrap',start:'top 85%'}});
  G.utils.toArray('.fine li').forEach((li,i)=>G.from(li,{x:40,opacity:0,duration:.8,delay:i*.1,ease:'power3.out',scrollTrigger:{trigger:'.fine',start:'top 85%'}}));
}

addEventListener('resize',()=>{size();sizeProof();drawProof(); if(ST) ST.refresh()});
size(); sizeProof(); initGL(); motion(); drawProof();
loadPulse(); setInterval(loadPulse,20000); setInterval(showLive,5000);
requestAnimationFrame(frame);
})();
'''


_pulse = {"at": 0, "data": None}


def public_pulse(station="isb-01"):
    """Last 6 hours at 10-second steps for the public home page, cached for 20 s. Frequency only, no accounts."""
    now = time.time()
    with lock:
        if _pulse["data"] and now - _pulse["at"] < 20:
            return _pulse["data"]
    t1 = now; t0 = t1 - 6 * 3600; step = 10
    r = range_query(station, t0, t1, int((t1 - t0) / step))
    f = [None] * int((t1 - t0) // step)
    for t, m in zip(r["t"], r["mean"]):
        i = int((t - t0) // step)
        if m is not None and 0 <= i < len(f):
            f[i] = round((m - 50) * 1e4)
    recent = [m for t, m in zip(r["t"], r["mean"]) if m is not None and t > now - 90]
    trend = (recent[-1] - recent[0]) if len(recent) > 3 else 0
    data = {"station": station, "t0": t0, "step": step, "f": f, "f_now": recent[-1] if recent else None,
            "trend": round(trend, 4), "last_seen": last_seen.get(station), "backup": r.get("backup", [])}
    with lock:
        _pulse.update(at=now, data=data)
    return data


TEAM_HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GridPrint · team</title>
<meta name="description" content="GridPrint is built by two roommates in Islamabad: Ibrahim Sadat and Abdullah Habib.">
<script src="__PREFIX__/static/wave.js"></script>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource-variable/bricolage-grotesque@5.3.0/wdth.css" integrity="sha384-WQqnp9hDfoH3W8tz8N27r/2KCPxaxoS9L8KDqmXZdjhQOsnqVEV0GNrH+R6M0y4M" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/400.css" integrity="sha384-by8hCwJDxTOUHMGBI4elNkybAoX7Gs45s1pbgL9fdUTDy+tXTA+tZmiU+0LkwckA" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/600.css" integrity="sha384-1dcQop1Fsaw4/4DmZbwqeTSgod1K+Zkz3QWtbAUGxmw7ECfIGKOHUIRKcGtpdNHx" crossorigin="anonymous">
<style>
:root{--deep:#0A1120;--night:#0E1729;--panel:#15213A;--line:#24324F;--ink:#EAF0F8;--mut:#8494B2;--sodium:#F2A23A;--cyan:#6FD6FF;
 --disp:'Bricolage Grotesque Variable',system-ui,sans-serif;--body:'IBM Plex Sans',system-ui,'Segoe UI',sans-serif}
*{box-sizing:border-box}html{background:var(--deep);color:var(--ink)}body{margin:0;font:17px/1.6 var(--body);min-height:100vh;overflow-x:hidden}
a{color:inherit}:focus-visible{outline:2px solid var(--sodium);outline-offset:3px;border-radius:6px}
#bg{position:fixed;inset:0;width:100%;height:100%;z-index:0;display:block}
.nav{position:fixed;inset:0 0 auto;z-index:20;display:flex;justify-content:space-between;align-items:center;padding:18px clamp(18px,4vw,48px);background:linear-gradient(var(--deep) 10%,transparent)}
.mark{font:700 22px/1 var(--disp);font-stretch:80%;text-decoration:none;display:flex;align-items:center;gap:10px}.mark svg{width:30px;height:18px}
.nav nav{display:flex;gap:6px}
.btn{display:inline-flex;align-items:center;gap:8px;font:600 15px/1 var(--body);padding:12px 18px;border-radius:999px;border:1px solid var(--line);background:rgba(21,33,58,.7);color:var(--ink);text-decoration:none;cursor:pointer;backdrop-filter:blur(6px);transition:border-color .2s,background .2s}
.btn:hover{border-color:var(--sodium)}.btn{white-space:nowrap}@media (max-width:480px){.nav .btn:not(.hot){display:none}}
.btn.hot{background:var(--sodium);border-color:var(--sodium);color:#1A1205}.btn.hot:hover{background:#FFB650}
main{position:relative;z-index:1;max-width:1180px;margin:0 auto;padding:clamp(120px,18vh,180px) clamp(18px,5vw,56px) 80px}
h1{margin:0;font:760 clamp(44px,7vw,100px)/.93 var(--disp);font-stretch:78%;letter-spacing:-.025em;max-width:12em;text-wrap:balance}
.lede{max-width:36em;color:#C4CEE0;font-size:clamp(17px,1.5vw,19px);margin:22px 0 56px}
.people{display:grid;grid-template-columns:1fr 1fr;gap:clamp(20px,3vw,40px);perspective:1400px}
.card{position:relative;height:clamp(520px,60vh,600px);transform-style:preserve-3d;cursor:pointer;outline:none}
.flip{position:absolute;inset:0;transform-style:preserve-3d;transition:transform .9s cubic-bezier(.2,.8,.2,1)}
.card.open .flip{transform:rotateY(180deg)}
.face{position:absolute;inset:0;backface-visibility:hidden;-webkit-backface-visibility:hidden;border-radius:26px;border:1px solid var(--line);overflow:hidden;
 background:linear-gradient(160deg,rgba(28,43,74,.92),rgba(14,23,41,.95));box-shadow:0 40px 80px -40px rgba(0,0,0,.8),inset 0 1px 0 rgba(255,255,255,.05);padding:30px;display:flex;flex-direction:column}
.back{transform:rotateY(180deg);justify-content:center;align-items:flex-start}
.glare{position:absolute;inset:0;pointer-events:none;background:radial-gradient(500px circle at var(--gx,50%) var(--gy,0%),rgba(242,162,58,.16),transparent 45%);mix-blend-mode:screen}
.portrait{position:relative;width:clamp(150px,15vw,190px);aspect-ratio:1;margin:6px 0 24px;transform:translateZ(60px)}
.portrait img,.portrait svg.av{width:100%;height:100%;border-radius:50%;object-fit:cover;display:block;border:3px solid var(--deep);position:relative;z-index:1}
.portrait .ring{position:absolute;inset:-14px;z-index:0}
.portrait .ring circle{fill:none;stroke:var(--sodium);stroke-width:1.6;stroke-dasharray:4 9;transform-origin:50% 50%;animation:spin 22s linear infinite}
.portrait .ring path{fill:none;stroke:var(--sodium);stroke-width:2.2;stroke-linecap:round;filter:drop-shadow(0 0 6px rgba(242,162,58,.8))}
@keyframes spin{to{transform:rotate(360deg)}}
.name{font:740 clamp(32px,3.4vw,46px)/1 var(--disp);font-stretch:82%;letter-spacing:-.02em;margin:0;transform:translateZ(40px)}
.role{color:var(--sodium);font-weight:600;margin:8px 0 16px;transform:translateZ(30px)}
.bio{color:#C4CEE0;margin:0;font-size:16px;transform:translateZ(20px);max-width:34em}
.hint{margin-top:auto;padding-top:18px;color:var(--mut);font-size:14px;display:flex;align-items:center;gap:8px;transform:translateZ(30px)}
.hint i{width:22px;height:22px;border-radius:50%;border:1px solid var(--line);display:grid;place-items:center;font-style:normal;font-size:12px;color:var(--sodium)}
.back h3{font:720 34px/1.05 var(--disp);font-stretch:84%;margin:0 0 10px}
.back p{color:#C4CEE0;margin:0 0 26px}
.mail{display:inline-flex;align-items:center;gap:12px;padding:16px 22px;border-radius:16px;background:var(--sodium);color:#1A1205;font-weight:600;text-decoration:none;font-size:17px;box-shadow:0 14px 34px -12px rgba(242,162,58,.7)}
.mail:hover{background:#FFB650}
.addr{margin-top:14px;color:var(--mut);font-size:14px;user-select:all}
.backbtn{margin-top:28px;background:none;border:0;color:var(--mut);font:inherit;font-size:14px;cursor:pointer;padding:0}
.backbtn:hover{color:var(--ink)}
.together{margin:70px 0 0;padding-top:30px;border-top:1px solid var(--line);display:flex;flex-wrap:wrap;gap:16px 40px;align-items:center;justify-content:space-between}
.together p{margin:0;color:#C4CEE0;max-width:40em}
footer{position:relative;z-index:1;padding:40px clamp(18px,6vw,88px) 50px;color:var(--mut);font-size:14px;display:flex;flex-wrap:wrap;gap:12px 30px;justify-content:space-between;border-top:1px solid var(--line)}
@media (max-width:820px){.people{grid-template-columns:1fr}.card{height:auto;min-height:560px}}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style></head><body>
<canvas id="bg" aria-hidden="true"></canvas>
<header class="nav">
 <a class="mark" href="__PREFIX__/" data-go aria-label="GridPrint home"><svg viewBox="0 0 30 18" aria-hidden="true"><path d="M1 9 Q4.5 1 8 9 T15 9 T22 9 T29 9" fill="none" stroke="#F2A23A" stroke-width="2.4" stroke-linecap="round"/></svg>GridPrint</a>
 <nav><a class="btn" href="__PREFIX__/" data-go>Home</a><a class="btn hot" href="__PREFIX__/login" data-go>Open the explorer</a></nav>
</header>
<main>
 <h1>Two roommates and a wall socket.</h1>
 <p class="lede">GridPrint is built in a hostel room at NUST, Islamabad. One of us does the maths and the code, the other the engineering. Pick a card to get in touch.</p>
 <section class="people">
  <article class="card" tabindex="0" role="button" aria-expanded="false" aria-label="Ibrahim Sadat: show contact">
   <div class="flip">
    <div class="face front"><div class="glare"></div>
     <div class="portrait"><svg class="ring" viewBox="0 0 100 100" aria-hidden="true"><circle cx="50" cy="50" r="48"/><path d="M8 50 Q15 40 22 50 T36 50"/></svg>
      <img src="__PREFIX__/static/ibrahim.webp" alt="Ibrahim Sadat" width="520" height="520"></div>
     <h2 class="name">Ibrahim Sadat</h2>
     <div class="role">Maths major, NUST</div>
     <p class="bio">From Lahore, studying mathematics at NUST in Islamabad. Ibrahim started GridPrint with one question: can the electricity grid itself act as a clock that nobody can fake? He wrote the station firmware, the server, the hum matching and this site.</p>
     <div class="hint"><i>✉</i>Click the card to email Ibrahim</div>
    </div>
    <div class="face back"><div class="glare"></div>
     <h3>Write to Ibrahim</h3><p>Questions about GridPrint, the data, or working together.</p>
     <a class="mail" href="mailto:ibrahimsadat716@gmail.com?subject=GridPrint">✉ Email Ibrahim</a>
     <div class="addr">ibrahimsadat716@gmail.com</div>
     <button class="backbtn" type="button">← Back to the profile</button>
    </div>
   </div>
  </article>
  <article class="card" tabindex="0" role="button" aria-expanded="false" aria-label="Abdullah Habib: show contact">
   <div class="flip">
    <div class="face front"><div class="glare"></div>
     <div class="portrait"><svg class="ring" viewBox="0 0 100 100" aria-hidden="true"><circle cx="50" cy="50" r="48"/><path d="M64 50 Q71 40 78 50 T92 50"/></svg>
      <img src="__PREFIX__/static/abdullah.webp" alt="Abdullah Habib" width="520" height="520"></div>
     <h2 class="name">Abdullah Habib</h2>
     <div class="role">Mechanical engineering</div>
     <p class="bio">Ibrahim's roommate and the engineer on the team. Abdullah brings the mechanical engineering side to GridPrint.</p>
     <div class="hint"><i>✉</i>Click the card to email Abdullah</div>
    </div>
    <div class="face back"><div class="glare"></div>
     <h3>Write to Abdullah</h3><p>Questions about the engineering side of GridPrint.</p>
     <a class="mail" href="mailto:abdullahhabibsaleemi786@gmail.com?subject=GridPrint">✉ Email Abdullah</a>
     <div class="addr">abdullahhabibsaleemi786@gmail.com</div>
     <button class="backbtn" type="button">← Back to the profile</button>
    </div>
   </div>
  </article>
 </section>
 <div class="together"><p>Need an account for the explorer? Accounts are created by hand. Email either of us with your name and why you'd like access.</p><a class="btn" href="__PREFIX__/login" data-go>Back to sign in</a></div>
</main>
<footer><span>GridPrint, by Ibrahim Sadat and Abdullah Habib, for Hack Club Crossroads.</span><span><a href="__PREFIX__/" data-go>Home</a></span></footer>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.1/dist/gsap.min.js" integrity="sha384-3vCAhD+a3BOliP3QqjQINn6ZWiZxoqu0WFxX5ZQZgqekDZuSb1mJBrrLMmu94H8f" crossorigin="anonymous" defer></script>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.1/dist/SplitText.min.js" integrity="sha384-e98MX/fxZrUXA/6T+aCptryLfHgR2FpEmWxDbbPloHT0Qg79dEXKdLJ/iwD2lzxs" crossorigin="anonymous" defer></script>
<script src="__PREFIX__/static/team.js" defer></script>
</body></html>
'''
TEAM_JS = r'''// GridPrint team page: a field of grid waves in perspective behind two 3D profile cards that tilt toward the
// pointer and flip over to show how to get in touch.
(()=>{
'use strict';
const G=window.gsap, RM=matchMedia('(prefers-reduced-motion: reduce)').matches, anim=!!G&&!RM;
// ---------------------------------------------------------------- background: wave strings receding into the distance
const cv=document.getElementById('bg'), c=cv.getContext('2d'); let W=0,H=0,DPR=1, mx=0.5, my=0.5;
function size(){DPR=Math.min(2,devicePixelRatio||1); W=innerWidth; H=innerHeight; cv.width=W*DPR; cv.height=H*DPR}
addEventListener('resize',size); size();
addEventListener('pointermove',e=>{mx=e.clientX/W; my=e.clientY/H},{passive:true});
let sx=0.5, sy=0.5;
function frame(now){
  const t=now/1000; sx+=(mx-sx)*0.04; sy+=(my-sy)*0.04;
  c.setTransform(DPR,0,0,DPR,0,0); c.clearRect(0,0,W,H);
  const g=c.createRadialGradient(W*0.7,H*0.25,0,W*0.7,H*0.25,Math.max(W,H)); g.addColorStop(0,'#13213D'); g.addColorStop(1,'#0A1120'); c.fillStyle=g; c.fillRect(0,0,W,H);
  const N=26, hor=H*(0.42+(sy-0.5)*0.06), vx=W*(0.5+(sx-0.5)*0.12);
  for(let i=N;i>=1;i--){
    const z=i/N, p=1/(0.35+z*2.2);                  // perspective: far strings are small and close to the horizon
    const yb=hor+(H*0.9)*p*0.55, amp=H*0.05*p, k=0.9+z*2;
    c.beginPath();
    for(let x=-20;x<=W+20;x+=8){const u=(x-vx)/W*Math.PI*2*k; const yy=yb+amp*(Math.sin(u+(RM?0:t*0.8)+i*0.7)+0.3*Math.sin(2.3*u-(RM?0:t*1.1)+i)); x<0?c.moveTo(x,yy):c.lineTo(x,yy)}
    const front=i===1; c.strokeStyle=front?'rgba(242,162,58,.85)':`rgba(124,141,176,${0.06+0.28*(1-z)})`; c.lineWidth=front?2.2:1;
    c.stroke(); if(front){c.strokeStyle='rgba(242,162,58,.2)'; c.lineWidth=9; c.stroke()}
  }
  if(!RM) requestAnimationFrame(frame);
}
requestAnimationFrame(frame);

// ---------------------------------------------------------------- cards: tilt, glare, flip
document.querySelectorAll('.card').forEach(card=>{
  const flip=card.querySelector('.flip');
  const rx=anim?G.quickTo(card,'rotationX',{duration:.6,ease:'power3.out'}):null, ry=anim?G.quickTo(card,'rotationY',{duration:.6,ease:'power3.out'}):null;
  card.addEventListener('pointermove',e=>{ if(!anim) return; const r=card.getBoundingClientRect(), px=(e.clientX-r.left)/r.width, py=(e.clientY-r.top)/r.height;
    rx((0.5-py)*14); ry((px-0.5)*16);
    card.querySelectorAll('.glare').forEach(gl=>{gl.style.setProperty('--gx',px*100+'%'); gl.style.setProperty('--gy',py*100+'%')})});
  card.addEventListener('pointerleave',()=>{if(anim){rx(0); ry(0)}});
  const toggle=open=>{card.classList.toggle('open',open); card.setAttribute('aria-expanded',String(open));
    if(anim) G.fromTo(card,{z:0},{z:60,duration:.45,yoyo:true,repeat:1,ease:'power2.out'})};
  card.addEventListener('click',e=>{ if(e.target.closest('a.mail')) return; if(e.target.closest('.backbtn')){toggle(false); return} toggle(!card.classList.contains('open')) });
  card.addEventListener('keydown',e=>{ if(e.target!==card) return; if(e.key==='Enter'||e.key===' '){e.preventDefault(); toggle(!card.classList.contains('open'))} });
});

// ---------------------------------------------------------------- arrival
if(anim){
  const parts=window.SplitText?new SplitText('h1',{type:'words,chars'}).chars:['h1'];
  G.timeline({defaults:{ease:'expo.out'}})
   .from(parts,{yPercent:110,rotateX:-80,opacity:0,duration:1.1,stagger:.02},0.35)
   .from('.lede',{y:24,opacity:0,duration:.9},0.7)
   .from('.card',{y:120,rotationX:-35,rotationY:(i)=>i?18:-18,opacity:0,duration:1.6,stagger:.15,transformOrigin:'50% 100%'},0.75)
   .from('.portrait',{scale:.6,opacity:0,duration:1.2,stagger:.15,ease:'back.out(1.6)'},1.05)
   .from('.together',{y:30,opacity:0,duration:.9},1.3);
}
})();
'''
WAVE_JS = r'''// GridPrint page transitions: leaving a page, a sine wave rises and floods the screen while the camera pans
// along it; it keeps oscillating while the next page loads, then drains away to reveal it.
// Loaded synchronously in <head> so the arriving page is covered before its first paint.
(()=>{
'use strict';
if(window.__gpWave) return; window.__gpWave=true;
const RM=matchMedia('(prefers-reduced-motion: reduce)').matches;
const KEY='gp_wave', DEEP='#0A1120', AMBER='#F2A23A';
let cv=null, ctx=null, W=0, H=0, DPR=1, raf=0;
const st={level:1.2, amp:0, phase:0, speed:6, k:1, line:1, mode:'idle', t0:0};
function mount(){
  if(cv) return; cv=document.createElement('canvas');
  cv.setAttribute('aria-hidden','true');
  cv.style.cssText='position:fixed;inset:0;width:100vw;height:100vh;z-index:2147483000;pointer-events:none;display:block';
  (document.body||document.documentElement).appendChild(cv); ctx=cv.getContext('2d'); size();
  addEventListener('resize',size);
}
function size(){ if(!cv) return; DPR=Math.min(2,devicePixelRatio||1); W=innerWidth; H=innerHeight; cv.width=W*DPR; cv.height=H*DPR }
function y(x,base,amp,ph,k){ // a grid-frequency-like wave: fundamental plus two quieter harmonics
  const u=x/W*Math.PI*2*k;
  return base+amp*(Math.sin(u+ph)+0.32*Math.sin(2.1*u-ph*1.3)+0.16*Math.sin(3.7*u+ph*0.7));
}
function draw(){
  const c=ctx; c.setTransform(DPR,0,0,DPR,0,0); c.clearRect(0,0,W,H);
  const base=H*st.level, amp=H*st.amp;
  // trailing ghosts: the camera has just passed them
  for(let g=3;g>=1;g--){
    c.beginPath(); for(let x=-10;x<=W+10;x+=6){const yy=y(x,base-g*amp*0.45,amp*(1-g*0.18),st.phase-g*0.6,st.k); x<0?c.moveTo(x,yy):c.lineTo(x,yy)}
    c.strokeStyle=`rgba(242,162,58,${0.10/g})`; c.lineWidth=1.5; c.stroke();
  }
  // the flood below the crest
  c.beginPath(); c.moveTo(-10,H+10);
  for(let x=-10;x<=W+10;x+=5) c.lineTo(x,y(x,base,amp,st.phase,st.k));
  c.lineTo(W+10,H+10); c.closePath();
  const g=c.createLinearGradient(0,Math.max(0,base-amp),0,H); g.addColorStop(0,'#13213D'); g.addColorStop(0.25,DEEP); g.addColorStop(1,DEEP);
  c.fillStyle=g; c.fill();
  // the crest itself, glowing
  c.beginPath(); for(let x=-10;x<=W+10;x+=4){const yy=y(x,base,amp,st.phase,st.k); x<0?c.moveTo(x,yy):c.lineTo(x,yy)}
  c.strokeStyle='rgba(242,162,58,.18)'; c.lineWidth=14; c.stroke(); c.strokeStyle='rgba(242,162,58,.35)'; c.lineWidth=6; c.stroke(); c.strokeStyle=AMBER; c.lineWidth=2.4; c.stroke();
  // once the screen is covered, an oscilloscope trace keeps humming in the middle until the next page is ready
  if(st.mode==='hold'||st.mode==='in'){
    const a=Math.max(0,1-(st.level<0.05?0:st.level*3));
    if(a>0){c.globalAlpha=a; c.beginPath(); for(let x=0;x<=W;x+=4){const yy=y(x,H*0.5,H*0.045,st.phase*1.6,1.4); x?c.lineTo(x,yy):c.moveTo(x,yy)}
      c.strokeStyle='rgba(242,162,58,.25)'; c.lineWidth=10; c.stroke(); c.strokeStyle=AMBER; c.lineWidth=2; c.stroke();
      c.font='600 13px "IBM Plex Sans",system-ui'; c.fillStyle='rgba(234,240,248,.55)'; c.textAlign='center'; c.fillText('tuning in…',W/2,H*0.5+H*0.045+38); c.globalAlpha=1}
  }
}
function loop(now){
  const dt=Math.min(0.05,(now-(loop.last||now))/1000); loop.last=now;
  st.phase+=dt*st.speed; tick(now); draw();
  if(st.mode!=='idle') raf=requestAnimationFrame(loop); else {cv&&cv.remove(); cv=null}
}
const ease=t=>t<.5?4*t*t*t:1-Math.pow(-2*t+2,3)/2;
function tick(now){
  const t=(now-st.t0)/1000;
  if(st.mode==='out'){ // rise: the crest climbs from below the screen past the top, wavelength tightening as the camera pushes in
    const p=Math.min(1,t/0.85), e=ease(p);
    st.level=1.15-1.45*e; st.amp=0.02+0.10*Math.sin(Math.PI*Math.min(1,p*1.1)); st.k=0.8+1.4*e; st.speed=5+9*e;
    if(p>=1){st.mode='hold'; st.t0=now}
  } else if(st.mode==='hold'){ st.level=-0.3; st.amp=0.02; st.speed=7 }
  else if(st.mode==='in'){ // drain: the crest falls back through the page and out the bottom
    const p=Math.min(1,t/0.95), e=ease(p);
    st.level=-0.3+1.5*e; st.amp=0.02+0.09*Math.sin(Math.PI*p); st.k=2.2-1.4*e; st.speed=12-7*e;
    if(p>=1){st.mode='idle'}
  }
}
function start(mode){ mount(); st.mode=mode; st.t0=performance.now(); cancelAnimationFrame(raf); loop.last=0; raf=requestAnimationFrame(loop) }

// ---- arriving: cover first, drain once the page has painted
let arriving=false;
try{const v=+sessionStorage.getItem(KEY)||0; sessionStorage.removeItem(KEY); arriving=!RM&&Date.now()-v<8000}catch(e){}
if(arriving){
  st.mode='hold'; st.level=-0.3; mount(); draw();
  const go=()=>setTimeout(()=>{start('hold'); setTimeout(()=>start('in'),180)},40);
  if(document.readyState==='complete') go(); else addEventListener('load',go,{once:true});
  setTimeout(()=>{if(st.mode==='hold') start('in')},2500);   // never trap the page behind the wave
}

// ---- leaving: links and forms marked data-go
function leave(fn){
  if(RM){fn();return}
  try{sessionStorage.setItem(KEY,String(Date.now()))}catch(e){}
  start('out'); setTimeout(fn,620);   // start loading the next page while the wave is still rising
}
document.addEventListener('click',e=>{
  const a=e.target.closest&&e.target.closest('a[data-go]'); if(!a||e.defaultPrevented) return;
  if(e.button!==0||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||a.target==='_blank') return;
  const u=new URL(a.href,location.href); if(u.origin!==location.origin) return;
  if(u.pathname===location.pathname&&u.hash) return;
  e.preventDefault(); leave(()=>{location.href=a.href});
},true);
document.addEventListener('submit',e=>{
  const f=e.target; if(!f.matches||!f.matches('form[data-go]')||e.defaultPrevented) return;
  if(f.checkValidity&&!f.checkValidity()) return;
  e.preventDefault(); leave(()=>HTMLFormElement.prototype.submit.call(f));
},true);
addEventListener('pageshow',e=>{if(e.persisted){st.mode='idle'; if(cv){cv.remove(); cv=null}}});
})();
'''
IBRAHIM_WEBP = base64.b64decode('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')
ABDULLAH_WEBP = base64.b64decode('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')

def login_page(err):
    msgs = {"bad": "Wrong username or password.", "locked": "Too many attempts. Try again in 15 minutes.",
            "pending": "Account created. An admin has to approve it before you can sign in; try again later.",
            "disabled": "This account has been disabled. Contact the GridPrint team."}
    m = msgs.get(err, "")
    ok = err == "pending"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>GridPrint · sign in</title><script src="{PREFIX}/static/wave.js"></script><link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource-variable/bricolage-grotesque@5.3.0/wdth.css" integrity="sha384-WQqnp9hDfoH3W8tz8N27r/2KCPxaxoS9L8KDqmXZdjhQOsnqVEV0GNrH+R6M0y4M" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/400.css" integrity="sha384-by8hCwJDxTOUHMGBI4elNkybAoX7Gs45s1pbgL9fdUTDy+tXTA+tZmiU+0LkwckA" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/600.css" integrity="sha384-1dcQop1Fsaw4/4DmZbwqeTSgod1K+Zkz3QWtbAUGxmw7ECfIGKOHUIRKcGtpdNHx" crossorigin="anonymous"><style>{BASE_CSS}
body{{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}}
form{{width:100%;max-width:360px;background:var(--panel);border:1px solid var(--line);border-top:3px solid var(--acc);border-radius:12px;padding:26px}}
h1{{margin:10px 0 18px;font:720 34px/1 var(--disp);font-stretch:82%;letter-spacing:-.02em}}label{{display:block;margin:12px 0 5px;color:var(--mut);font-size:12px}}
input[type=text],input[type=password]{{width:100%;padding:10px 12px}}.row{{display:flex;align-items:center;gap:8px;margin:14px 0 18px;color:var(--mut);font-size:13px}}
.row label{{margin:0}}button{{width:100%;padding:10px}}
.err{{background:#2a1416;color:#ff9a9e;border:1px solid #5a2328;border-radius:8px;padding:8px 10px;margin-bottom:6px;font-size:13px}}
.okmsg{{background:#12261c;color:#9fe0b4;border:1px solid #23533a;border-radius:8px;padding:8px 10px;margin-bottom:6px;font-size:13px}}
.new{{margin:16px 0 0;padding-top:14px;border-top:1px solid var(--line);font-size:13px;color:var(--mut)}}.new a{{font-weight:600}}
</style></head><body><form method="post" action="{PREFIX}/login" autocomplete="on" data-go>
<a class="k" href="{PREFIX}/" data-go>GridPrint</a><h1>Sign in</h1>{f'<div class="{"okmsg" if ok else "err"}">{m}</div>' if m else ''}
<label for="u">Username</label><input id="u" type="text" name="username" autocomplete="username" required maxlength="64" autofocus>
<label for="p">Password</label><input id="p" type="password" name="password" autocomplete="current-password" required maxlength="256">
<div class="row"><input id="r" type="checkbox" name="remember" value="1"><label for="r">Remember me on this device (admins, 30 days)</label></div>
<button class="pri" type="submit">Sign in</button>
<p class="new">New here? <a href="{PREFIX}/register" data-go>Create an account</a>. An admin approves new accounts before they can sign in.</p>
<p class="sub" style="margin:10px 0 0"><a href="{PREFIX}/" data-go>What is GridPrint?</a></p>
</form></body></html>"""



def register_page(err):
    msgs = {"name": "Usernames are 3 to 32 letters, digits, dots, dashes or underscores.",
            "short": f"The password needs at least {PW_MIN} characters.",
            "same": "The two passwords don't match.",
            "weak": "The password can't contain your username.",
            "taken": "That username is taken. Pick another.",
            "slow": "Too many sign-ups from here. Try again in an hour.",
            "full": "Sign-ups are closed for now. Contact the GridPrint team."}
    m = msgs.get(err, "")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>GridPrint · create an account</title><script src="{PREFIX}/static/wave.js"></script><link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource-variable/bricolage-grotesque@5.3.0/wdth.css" integrity="sha384-WQqnp9hDfoH3W8tz8N27r/2KCPxaxoS9L8KDqmXZdjhQOsnqVEV0GNrH+R6M0y4M" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/400.css" integrity="sha384-by8hCwJDxTOUHMGBI4elNkybAoX7Gs45s1pbgL9fdUTDy+tXTA+tZmiU+0LkwckA" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/600.css" integrity="sha384-1dcQop1Fsaw4/4DmZbwqeTSgod1K+Zkz3QWtbAUGxmw7ECfIGKOHUIRKcGtpdNHx" crossorigin="anonymous"><style>{BASE_CSS}
body{{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}}
form{{width:100%;max-width:400px;background:var(--panel);border:1px solid var(--line);border-top:3px solid var(--acc);border-radius:12px;padding:26px}}
h1{{margin:10px 0 8px;font:720 34px/1 var(--disp);font-stretch:82%;letter-spacing:-.02em}}label{{display:block;margin:12px 0 5px;color:var(--mut);font-size:12px}}
input[type=text],input[type=password],textarea{{width:100%;padding:10px 12px}}textarea{{min-height:70px;resize:vertical;font:inherit;color:var(--ink);background:#17233D;border:1px solid #2A3A5C;border-radius:8px;color-scheme:dark}}
button{{width:100%;padding:10px;margin-top:18px}}.hint{{color:var(--mut);font-size:12px;margin:4px 0 0}}
.hp{{position:absolute;left:-10000px;width:1px;height:1px;overflow:hidden}}
.err{{background:#2a1416;color:#ff9a9e;border:1px solid #5a2328;border-radius:8px;padding:8px 10px;margin:8px 0;font-size:13px}}
.new{{margin:16px 0 0;padding-top:14px;border-top:1px solid var(--line);font-size:13px;color:var(--mut)}}.new a{{font-weight:600}}
</style></head><body><form method="post" action="{PREFIX}/register" autocomplete="on" data-go>
<a class="k" href="{PREFIX}/" data-go>GridPrint</a><h1>Create an account</h1>
<p class="sub" style="margin:0 0 6px">You can sign in once an admin has approved it.</p>{f'<div class="err">{m}</div>' if m else ''}
<label for="u">Username</label><input id="u" type="text" name="username" autocomplete="username" required minlength="3" maxlength="32" pattern="[A-Za-z0-9._-]{{3,32}}" autofocus>
<p class="hint">3 to 32 letters, digits, dots, dashes or underscores.</p>
<label for="n">Your name</label><input id="n" type="text" name="name" autocomplete="name" maxlength="48">
<label for="p">Password</label><input id="p" type="password" name="password" autocomplete="new-password" required minlength="{PW_MIN}" maxlength="256">
<p class="hint">At least {PW_MIN} characters.</p>
<label for="p2">Password again</label><input id="p2" type="password" name="password2" autocomplete="new-password" required minlength="{PW_MIN}" maxlength="256">
<label for="w">Why do you want access? (helps us approve you)</label><textarea id="w" name="note" maxlength="300"></textarea>
<div class="hp" aria-hidden="true"><label for="hp">Leave this empty</label><input id="hp" type="text" name="website" tabindex="-1" autocomplete="off"></div>
<button class="pri" type="submit">Create account</button>
<p class="new">Already have an account? <a href="{PREFIX}/login" data-go>Sign in</a></p>
</form></body></html>"""

EXPLORER_HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>GridPrint · explorer</title>
<script src="__PREFIX__/static/wave.js"></script>
<link rel="stylesheet" href="__UPLOT_CDN__uPlot.min.css" integrity="__UPLOT_CSS_SRI__" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource-variable/bricolage-grotesque@5.3.0/wdth.css" integrity="sha384-WQqnp9hDfoH3W8tz8N27r/2KCPxaxoS9L8KDqmXZdjhQOsnqVEV0GNrH+R6M0y4M" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/400.css" integrity="sha384-by8hCwJDxTOUHMGBI4elNkybAoX7Gs45s1pbgL9fdUTDy+tXTA+tZmiU+0LkwckA" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/600.css" integrity="sha384-1dcQop1Fsaw4/4DmZbwqeTSgod1K+Zkz3QWtbAUGxmw7ECfIGKOHUIRKcGtpdNHx" crossorigin="anonymous">
<style>__BASE_CSS__
/* ---------- page */
html{scroll-behavior:auto}
body{min-height:100vh;background:
  radial-gradient(1200px 600px at 70% -10%,rgba(242,162,58,.07),transparent 60%),
  linear-gradient(rgba(132,148,178,.035) 1px,transparent 1px) 0 0/100% 32px,
  linear-gradient(90deg,rgba(132,148,178,.035) 1px,transparent 1px) 0 0/32px 100%,var(--bg)}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.panel{background:linear-gradient(180deg,rgba(23,35,61,.92),rgba(18,29,51,.92));border:1px solid var(--line);border-radius:18px;padding:18px 20px;position:relative;min-width:0;
  box-shadow:0 1px 0 rgba(255,255,255,.03) inset,0 20px 40px -24px rgba(0,0,0,.6)}
.lbl{color:var(--mut);font-size:13px;letter-spacing:0;text-transform:none;font-weight:600}
.big{font:680 34px/1.05 var(--disp);font-stretch:86%;font-variant-numeric:tabular-nums}
.mid{font:620 20px/1.25 var(--disp);font-stretch:92%;font-variant-numeric:tabular-nums}
button{transition:transform .12s,border-color .2s,background .2s}button:active{transform:scale(.96)}
.ghost{background:transparent}

/* ---------- app bar */
.appbar{position:sticky;top:0;z-index:40;display:flex;align-items:center;gap:14px;flex-wrap:wrap;padding:12px clamp(14px,3vw,32px);
  background:rgba(10,17,32,.72);backdrop-filter:blur(14px) saturate(1.2);border-bottom:1px solid rgba(36,50,79,.7)}
.brand{display:flex;align-items:center;gap:9px;font:700 21px/1 var(--disp);font-stretch:80%;color:var(--ink);text-decoration:none;view-transition-name:brand}
.brand svg{width:28px;height:16px}
.crumb{color:var(--mut);font-size:14px;padding-left:12px;border-left:1px solid var(--line)}
.stn{display:flex;align-items:center;gap:8px;color:var(--mut);font-size:13px}
.grow{flex:1}
.pill{display:inline-flex;align-items:center;gap:8px;padding:6px 12px 6px 10px;border-radius:999px;border:1px solid var(--line);font-size:13px;font-weight:600;color:var(--ink);background:rgba(18,29,51,.8)}
.pill i{width:8px;height:8px;border-radius:50%;background:var(--mut);box-shadow:0 0 0 0 currentColor}
.who{display:flex;gap:10px;align-items:center}.badge{font-size:12px;padding:2px 9px;border-radius:20px;border:1px solid var(--line);color:var(--mut)}
.badge.admin{color:var(--acc);border-color:var(--acc)}

main{padding:18px clamp(14px,3vw,32px) 60px;max-width:1400px;margin:0 auto}

/* ---------- instrument deck */
.deck{display:grid;grid-template-columns:1.35fr 1fr 1fr;gap:14px;margin-bottom:14px}
.meter{display:grid;grid-template-columns:minmax(0,1fr) minmax(220px,300px);grid-template-rows:auto 1fr auto;gap:2px 18px;min-height:220px;overflow:visible}
.meter .lbl{grid-column:1/3}
.odo{grid-column:1;grid-row:2;min-width:0;display:flex;align-items:flex-end;font:720 clamp(48px,5.4vw,78px)/1 var(--disp);font-stretch:84%;letter-spacing:-.02em;height:1em;overflow:hidden;align-self:center;white-space:nowrap;font-variant-numeric:tabular-nums}
.odo>*{flex:0 0 auto}
.odo .col{display:inline-block;height:1em;overflow:hidden;position:relative;letter-spacing:0}
.odo .strip{display:flex;flex-direction:column;will-change:transform}
.odo .strip span{height:1em;display:block;text-align:center}
.odo .u{font-size:.36em;color:var(--mut);margin-left:.25em;align-self:flex-end;padding-bottom:.18em;font-stretch:100%;letter-spacing:0}
.gauge{grid-column:2;grid-row:1/4;width:100%;justify-self:end;align-self:center;overflow:visible;margin-top:26px}
.gauge .tick{stroke:#3A4C74;stroke-width:1.4}.gauge .tick.major{stroke:#7B8DB3;stroke-width:2}
.gauge text{fill:var(--mut);font:12px 'IBM Plex Sans',system-ui;text-anchor:middle}
.dev{grid-column:1;grid-row:3;color:var(--mut);font-size:14px}
.dev b{color:var(--ink);font-weight:600}
.kv{display:flex;justify-content:space-between;gap:12px;padding:9px 0 0;margin-top:9px;border-top:1px solid var(--line);font-size:14px}
.kv span{color:var(--mut)}.kv b{font-weight:600;text-align:right}
.status .big{margin:6px 0 4px}.why{margin:12px 0 0;color:#C4CEE0;font-size:14px;line-height:1.55}.why b{display:block;color:var(--mut);font-size:12px;font-weight:600;margin-bottom:2px}#cCause{min-height:1.2em}
.range .mid{margin:6px 0 2px}

/* ---------- controls */
.controls{position:sticky;top:62px;z-index:30;display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 -6px 12px;padding:8px 6px;
  background:linear-gradient(rgba(10,17,32,.86),rgba(10,17,32,.7));backdrop-filter:blur(10px);border-radius:14px}
.seg,.grp{display:flex;gap:2px;align-items:center;background:rgba(18,29,51,.9);border:1px solid var(--line);border-radius:12px;padding:4px;position:relative}
.seg button,.grp button{white-space:nowrap}.seg button,.grp button,.grp input{border:0;background:transparent;padding:7px 11px;border-radius:9px;position:relative;z-index:1}
.grp input{background:#0F1A30;border:1px solid #22314F}
.seg button.on{background:transparent;color:#1A1205;font-weight:600}
.seg.fx button.on{background:transparent}
.seg:not(.fx) button.on{background:var(--acc)}
.thumb{position:absolute;top:4px;left:4px;height:calc(100% - 8px);border-radius:9px;background:var(--acc);z-index:0;box-shadow:0 6px 20px -6px rgba(242,162,58,.6);display:none}
.seg.fx .thumb{display:block}
.grp button:hover,.seg button:not(.on):hover{background:rgba(132,148,178,.12)}
#ai{background:var(--acc);color:#1A1205;font-weight:600}

/* ---------- chart stage */
.stagewrap{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:14px;align-items:start;margin-bottom:14px}
.chartcol{min-width:0}
#chart{background:linear-gradient(180deg,#14203A,#101A2F);border:1px solid var(--line);border-radius:18px;padding:12px 8px 4px;position:relative;min-height:420px;overflow:hidden}
#chart::after{content:"";position:absolute;inset:0;pointer-events:none;border-radius:18px;box-shadow:inset 0 0 80px rgba(10,17,32,.55)}
#msg{position:absolute;inset:0;display:none;align-items:center;justify-content:center;color:var(--mut);font-size:15px;pointer-events:none;z-index:2}
#tip{position:absolute;display:none;pointer-events:none;z-index:10;background:rgba(10,17,32,.92);backdrop-filter:blur(6px);border:1px solid #33456D;border-radius:10px;padding:7px 11px;font-size:12px;line-height:1.5;font-variant-numeric:tabular-nums;white-space:nowrap;box-shadow:0 10px 24px rgba(0,0,0,.5)}
#tip b{color:var(--acc);font-size:16px}#tip .tt{color:var(--mut);font-size:12px}
.u-select{background:rgba(242,162,58,.16)!important;border-left:1px solid var(--acc);border-right:1px solid var(--acc)}
#slider{position:relative;height:34px;margin:10px 6px 2px;user-select:none;touch-action:none}
#slTrack{position:absolute;left:0;right:0;top:13px;height:8px;border-radius:6px;background:#131F38;border:1px solid var(--line)}
#slWin{position:absolute;top:5px;height:24px;border-radius:8px;background:rgba(242,162,58,.2);border:1px solid var(--acc);cursor:grab;min-width:14px;box-shadow:0 0 18px -4px rgba(242,162,58,.5)}
#slWin:active{cursor:grabbing}
.slH{position:absolute;top:-1px;width:12px;height:24px;border-radius:6px;background:var(--acc);cursor:ew-resize}
.slH::after{content:"";position:absolute;left:5px;top:6px;width:2px;height:10px;background:#1A1205;border-radius:1px}
#slL{left:-7px}#slR{right:-7px}
.slLbl{display:flex;justify-content:space-between;color:var(--mut);font-size:12px;margin:0 6px;font-variant-numeric:tabular-nums}

/* ---------- side panel: point details */
#details{width:320px;padding:16px 18px}
#details .row{display:flex;justify-content:space-between;gap:12px;padding:7px 0;border-bottom:1px solid var(--line);font-size:14px;font-variant-numeric:tabular-nums}
#details .row span:first-child{color:var(--mut)}#details .row span:last-child{text-align:right}
#details ul{margin:12px 0 0;padding-left:18px;color:var(--mut);font-size:13px;line-height:1.6}
.phead{display:flex;justify-content:space-between;align-items:center;margin-bottom:6px}
.x{padding:3px 10px;font-size:18px;line-height:1;background:transparent}

/* ---------- lower */
.lower{display:grid;grid-template-columns:1.4fr 1fr;gap:14px}
.pqwrap{margin-bottom:14px}
.pqhead{display:grid;grid-template-columns:minmax(0,1fr) minmax(260px,380px);gap:18px;align-items:start;margin-bottom:8px}
.pqhead h2{margin:0 0 6px}.pqwhy{margin:0;max-width:62ch;line-height:1.5}
.pqstats .kv:first-child{border-top:0;margin-top:0;padding-top:0}
#hchart,#vchart{min-height:120px}#hchart .pqempty,#vchart .pqempty{padding:34px 4px}
#vchart .u-legend{font-size:12.5px;color:var(--mut);text-align:left;margin-top:6px}#vchart .u-legend td{font-variant-numeric:tabular-nums;color:#e8e6e0}
#hchart .u-legend{font-size:12.5px;color:var(--mut);text-align:left;margin-top:6px}
#hchart .u-legend th{font-weight:500}#hchart .u-legend td{font-variant-numeric:tabular-nums;color:#e8e6e0}
@media (max-width:860px){.pqhead{grid-template-columns:1fr}}
.lower h2{margin:0 0 10px}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:14px}td,th{padding:8px 8px;border-bottom:1px solid var(--line);text-align:left}
th{color:var(--mut);font-weight:600;font-size:13px}
tr.ev{cursor:pointer;transition:background .2s}tr.ev:hover td{background:rgba(242,162,58,.06)}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:8px;vertical-align:middle;background:var(--bad)}

/* ---------- orb (probable cause) */
.orb{position:absolute;top:14px;right:14px;width:40px;height:40px;padding:0;border-radius:50%;border:1px solid var(--line);background:#121D33;cursor:pointer;display:grid;place-items:center;transition:transform .25s;z-index:3}
.orb svg{width:28px;height:28px}.orb .ring{fill:none;stroke:currentColor;stroke-width:1.6;opacity:.35}
.orb .wave{fill:none;stroke:currentColor;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round;stroke-dasharray:80;stroke-dashoffset:0}
.orb.calm{color:#3fbf7f}.orb.active{color:#e6a23c}.orb.stressed{color:#e5484d}.orb.unknown{color:#8d8b84}.orb.backup{color:#a493ff}
.orb{animation:breathe 3.2s ease-in-out infinite}.orb.backup{animation-duration:5s}.orb.stressed{animation-duration:1.4s}.orb.active{animation-duration:2.2s}
@keyframes breathe{0%,100%{box-shadow:0 0 0 0 currentColor}50%{box-shadow:0 0 16px -2px currentColor}}
.orb:hover,.orb.open{transform:scale(1.12)}.orb:hover .wave,.orb.open .wave{animation:trace 1.1s ease-in-out infinite}
@keyframes trace{0%{stroke-dashoffset:80}60%{stroke-dashoffset:0}100%{stroke-dashoffset:-80}}
.orbpop{display:none;position:absolute;top:62px;right:8px;z-index:50;width:min(380px,86vw);background:rgba(18,29,51,.96);backdrop-filter:blur(10px);border:1px solid #33456D;border-radius:14px;padding:14px 16px;box-shadow:0 20px 40px rgba(0,0,0,.5);font-size:13px;line-height:1.5}
.orbpop.show{display:block;animation:pop .22s cubic-bezier(.2,.9,.3,1.2)}@keyframes pop{from{opacity:0;transform:translateY(-6px) scale(.97)}to{opacity:1;transform:none}}
.orbpop h4{margin:0 0 6px;font-size:12px;color:var(--mut);font-weight:600}.orbpop .cause{color:var(--ink);font-size:15px;line-height:1.5}.orbpop .mood{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:6px;vertical-align:1px;background:currentColor}
.orbpop .tag{font-size:12px;color:var(--mut);display:block;margin-top:2px}
.tjump{color:var(--acc);text-decoration:none;border-bottom:1px dotted var(--acc);cursor:pointer}.tjump:hover{background:rgba(242,162,58,.15)}

/* ---------- drawer: AI report */
#scrim{position:fixed;inset:0;z-index:60;background:rgba(5,9,18,.55);backdrop-filter:blur(3px);display:none}
#reportCard{position:fixed;top:0;right:0;bottom:0;z-index:61;width:min(720px,94vw);display:none;border-radius:22px 0 0 22px;padding:22px 26px;overflow:auto;
  background:linear-gradient(180deg,#16233F,#111C33);border:1px solid var(--line);box-shadow:-30px 0 60px rgba(0,0,0,.45)}
#report{line-height:1.65;color:var(--ink);font-size:15px}
#report h2{font:700 22px/1.2 var(--disp);font-stretch:88%;margin:22px 0 8px;color:var(--acc)}#report h3{font-size:15px;margin:16px 0 4px}
#report ul{margin:4px 0;padding-left:20px}#report p{margin:8px 0}
.tw{overflow-x:auto;margin:8px 0}table.rt{border-collapse:collapse;width:100%;font-size:13px}table.rt th,table.rt td{border:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}

dialog{background:linear-gradient(180deg,#16233F,#111C33);color:var(--ink);border:1px solid var(--line);border-radius:18px;max-width:820px;width:94%;padding:22px}
dialog::backdrop{background:rgba(5,9,18,.6);backdrop-filter:blur(3px)}
.adminonly{display:none!important}body.admin .adminonly{display:revert!important}
#wipe{position:fixed;inset:0;z-index:100;display:none;background:#0A1120}#wipe i{position:absolute;left:0;right:0;top:50%;height:2px;background:#F2A23A;box-shadow:0 0 24px #F2A23A;transform-origin:left}

@media (max-width:1100px){.deck{grid-template-columns:1fr 1fr}.meter{grid-column:1/3}.lower{grid-template-columns:1fr}}
@media (max-width:860px){.stagewrap{grid-template-columns:1fr}#details{width:auto}.controls{position:static}.crumb{display:none}}
@media (max-width:600px){.seg{overflow-x:auto;max-width:100%;scrollbar-width:none}.controls>*{max-width:100%}.grp{flex-wrap:wrap}.grp input[type=datetime-local]{flex:1 1 100%;min-width:0}.deck{grid-template-columns:1fr}.meter{grid-column:auto;grid-template-columns:1fr}.gauge{grid-column:1;grid-row:auto;justify-self:center;max-width:260px}.who #me{display:none}}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style></head><body>
<header class="appbar">
 <a class="brand" href="__PREFIX__/" data-go aria-label="GridPrint home"><svg viewBox="0 0 30 18" aria-hidden="true"><path d="M1 9 Q4.5 1 8 9 T15 9 T22 9 T29 9" fill="none" stroke="#F2A23A" stroke-width="2.4" stroke-linecap="round"/></svg>GridPrint</a>
 <span class="crumb">Explorer</span>
 <label class="stn">Station <select id="station"></select></label>
 <span class="grow"></span>
 <span class="pill" id="pill" aria-hidden="true"><i></i><span id="pillTxt">connecting</span></span>
 <div class="who"><span id="me" class="sub"></span><span id="role" class="badge"></span>
  <a class="sub" href="__PREFIX__/check" style="align-self:center;margin-right:4px">Check a recording</a>
  <a class="adminonly sub" href="__PREFIX__/phone" style="align-self:center;margin-right:4px">Phone link</a>
  <button id="adminBtn" class="adminonly ghost">Admin</button>
  <button id="acctBtn" class="ghost">Account</button>
  <form method="post" action="__PREFIX__/logout" style="margin:0" data-go><button class="ghost" type="submit">Sign out</button></form></div>
</header>
<main>
<section class="deck">
 <article class="panel meter" aria-label="Frequency now">
  <div class="lbl">Frequency now</div>
  <div class="odo" id="odo" aria-hidden="true"></div><div id="cNow" class="sr">–</div>
  <svg class="gauge" id="gauge" viewBox="0 0 300 175" aria-hidden="true">
   <g id="gBands"></g><g id="gTicks"></g>
   <text x="34" y="172">49.5</text><text x="150" y="18">50.0</text><text x="266" y="172">50.5</text>
   <g id="needle"><line x1="150" y1="150" x2="150" y2="38" stroke="#F2A23A" stroke-width="3" stroke-linecap="round"/><circle cx="150" cy="150" r="8" fill="#F2A23A"/><circle cx="150" cy="150" r="3" fill="#0A1120"/></g>
  </svg>
  <div class="dev" id="dev">&nbsp;</div>
  <button id="orb" class="orb unknown" aria-label="Probable cause of recent changes" title="Probable cause of recent changes">
   <svg viewBox="0 0 40 40" aria-hidden="true"><circle class="ring" cx="20" cy="20" r="17"/><path class="wave" d="M5 20 H11 L14 12 L18 28 L22 9 L26 25 L29 20 H35"/></svg>
  </button>
  <div id="orbPop" class="orbpop" role="tooltip"><div class="sub">Reading the grid…</div></div>
 </article>
 <article class="panel status"><div class="lbl">Status</div><div class="big" id="cStatus">–</div><div class="sub" id="cCause"></div>
  <div class="kv"><span>Last reading</span><b id="cAgo">–</b></div>
  <p class="why" id="why"></p></article>
 <article class="panel range"><div class="lbl">Showing</div><div class="mid" id="cRange">–</div>
  <div class="kv"><span>Mean ± std dev</span><b id="cMean">–</b></div>
  <div class="kv"><span>Outage time · glitches</span><b id="cOut">–</b></div></article>
</section>
<nav class="controls" aria-label="Time range">
 <div class="seg" id="presets"><span class="thumb" id="thumb"></span>
  <button data-p="live" class="on">Live 15 min</button><button data-p="3600">1 h</button><button data-p="21600">6 h</button>
  <button data-p="86400">24 h</button><button data-p="today">Today</button><button data-p="yesterday">Yesterday</button><button data-p="604800">7 days</button>
 </div>
 <div class="grp"><button id="back" title="Step back" aria-label="Step back">◀</button><input type="date" id="day" title="Pick a day"><button id="fwd" title="Step forward" aria-label="Step forward">▶</button></div>
 <div class="grp"><input type="datetime-local" id="from" aria-label="From"><span class="sub">→</span><input type="datetime-local" id="to" aria-label="To"><button id="go">Show</button></div>
 <div class="grp"><button id="zIn" title="Zoom in" aria-label="Zoom in">＋</button><button id="zOut" title="Zoom out" aria-label="Zoom out">－</button><button id="reset">Reset zoom</button><button id="detBtn" title="Show point details">Details</button><button id="dl" class="adminonly">Download CSV</button><button id="ai" class="adminonly">✦ AI report</button></div>
</nav>
<section class="stagewrap">
 <div class="chartcol">
  <div id="chart" data-lenis-prevent><div id="msg"></div><div id="tip"></div></div>
  <div id="slider" title="Drag the window to move along the timeline; drag its edges to zoom"><div id="slTrack"></div><div id="slWin"><div class="slH" id="slL"></div><div class="slH" id="slR"></div></div></div>
  <div class="slLbl"><span id="slA"></span><span id="slB"></span></div>
 </div>
 <aside class="panel" id="details"><div class="phead"><div class="lbl">Point details</div><button class="x" id="detClose" title="Close" aria-label="Close point details">×</button></div>
  <div id="detBody"><div class="sub">Hover over the graph to see the full reading here.</div></div>
  <ul><li>Drag across the graph to zoom in, or use ＋ / － and the slider. Scroll zooms gently; Shift+scroll moves along the timeline. Double-click resets.</li>
  <li>Red shading: outage. Purple: mains off, socket on an inverter (not grid data). Yellow ticks: glitch seconds.</li>
  <li>Click a row in the table below to jump to it.</li></ul></aside>
</section>
<section class="pqwrap">
 <article class="panel" id="pq" aria-label="Power quality">
  <div class="pqhead"><div><h2 class="lbl">Power quality: harmonics</h2>
   <p class="sub pqwhy">How bent the mains wave is. THD under 5 % is healthy and 8 % is the usual limit for low-voltage supply.
   The 3rd harmonic comes mostly from single-phase electronics (chargers, LED lights, computers); the 5th and 7th mostly from three-phase loads such as motor drives, inverters and large rectifiers.</p></div>
   <div class="pqstats" id="pqStats"></div></div>
  <div id="hchart"></div>
 </article>
</section>
<section class="pqwrap">
 <article class="panel" id="mv" aria-label="Mains voltage">
  <div class="pqhead"><div><h2 class="lbl">Mains voltage</h2>
   <p class="sub pqwhy">The socket voltage, read from the same mains wave as the harmonics (every 10 seconds). Pakistan's supply is 230 V; within 10 % (207 to 253 V) is acceptable. Long stretches below 207 V are sags (overloaded lines, evening peak); above 253 V are swells. <span id="vCal"></span></p>
   <div class="adminonly" id="calBox" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px">
    <input id="calV" type="number" min="150" max="280" step="1" placeholder="Socket voltage now, e.g. 228" style="width:230px" aria-label="Socket voltage now in volts">
    <button id="calGo">Calibrate this station</button><span id="calMsg" class="sub"></span></div></div>
   <div class="pqstats" id="vStats"></div></div>
  <div id="vchart"></div>
 </article>
</section>
<section class="lower">
 <article class="panel"><h2 class="lbl">Outages, backup power and blackouts in this range</h2>
  <table><thead><tr><th>Start</th><th>End</th><th>Duration</th><th>Likely cause</th></tr></thead><tbody id="events"><tr><td colspan="4" class="sub">–</td></tr></tbody></table></article>
 <article class="panel"><h2 class="lbl">Range statistics</h2><table><tbody id="stats"></tbody></table>
  <div class="sub adminonly" style="margin-top:10px">Raw daily files (UTC days): <span id="days"></span></div></article>
</section>
</main>
<div id="scrim"></div>
<aside id="reportCard" data-lenis-prevent aria-label="AI report"><div class="phead"><div class="lbl">AI report · Gemini</div><div style="display:flex;gap:8px"><button id="copyRep">Copy</button><button class="x" id="repClose" aria-label="Close report">×</button></div></div><div id="report"></div></aside>
<dialog id="adminDlg" data-lenis-prevent><div class="phead"><div class="lbl">Admin</div><button id="closeAdmin">Close</button></div>
 <div class="lbl" style="margin:10px 0 6px">Accounts</div>
 <div class="sub" style="margin-bottom:6px">People sign up at /register and wait here until you approve them. Built-in accounts come from the WSGI file.</div>
 <table><thead><tr><th>User</th><th>Status</th><th>Role</th><th>Signed up</th><th>Why</th><th></th></tr></thead><tbody id="acctRows"></tbody></table>
 <div id="acctMsg" class="sub" style="margin-top:6px"></div>
 <div class="lbl" style="margin:10px 0 6px">Gemini (AI reports)</div>
 <div class="bar" style="display:flex;gap:8px;flex-wrap:wrap"><input id="gKey" type="password" placeholder="Paste Gemini API key" style="flex:1;min-width:220px" autocomplete="off">
  <input id="gModel" type="text" placeholder="model" style="width:200px"><button id="saveKey" class="pri">Save</button></div>
 <div id="keyState" class="sub"></div>
 <div class="lbl" style="margin:18px 0 6px">Station firmware (remote update)</div>
 <div id="fwState" class="sub" style="margin-bottom:8px"></div>
 <div class="bar" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center"><input id="fwFile" type="file" accept=".bin" style="flex:1;min-width:220px">
  <select id="fwTarget" aria-label="Which stations"><option value="all">All stations</option></select>
  <button id="fwUp" class="pri">Upload and roll out</button><button id="fwCancel">Stop rollout</button></div>
 <div id="fwMsg" class="sub" style="margin-top:6px">Arduino IDE: Sketch &gt; Export Compiled Binary, then pick gridprint_station_esp32.ino.bin (not the merged file). Raise FW_VERSION in the code for every new build.</div>
 <table style="margin-top:8px"><thead><tr><th>Station</th><th>Running</th><th>Last upload</th><th>Status</th></tr></thead><tbody id="fwRows"></tbody></table>
 <div class="lbl" style="margin:18px 0 6px">Signed-in devices</div>
 <table><thead><tr><th>User</th><th>Since</th><th>Until</th><th>Device</th><th></th></tr></thead><tbody id="sessRows"></tbody></table>
 <div style="margin-top:12px"><button id="revokeAll">Sign out every device</button></div>
</dialog>
<dialog id="acctDlg" data-lenis-prevent style="max-width:460px"><div class="phead"><div class="lbl">Your account</div><button id="closeAcct">Close</button></div>
 <p id="acctInfo" class="sub"></p>
 <p id="pwBuiltin" class="sub" hidden>This is a built-in account. Its password is set in the server's WSGI file.</p>
 <form id="pwForm" style="display:grid;gap:8px;margin-top:8px">
  <div class="lbl">Change password</div>
  <input id="pwCur" type="password" placeholder="Current password" autocomplete="current-password" required maxlength="256">
  <input id="pwNew" type="password" placeholder="New password (10+ characters)" autocomplete="new-password" required minlength="10" maxlength="256">
  <input id="pwNew2" type="password" placeholder="New password again" autocomplete="new-password" required minlength="10" maxlength="256">
  <button class="pri" type="submit">Change password</button>
  <div id="pwMsg" class="sub"></div>
 </form>
</dialog>
<script src="__UPLOT_CDN__uPlot.iife.min.js" integrity="__UPLOT_JS_SRI__" crossorigin="anonymous"></script>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.1/dist/gsap.min.js" integrity="sha384-3vCAhD+a3BOliP3QqjQINn6ZWiZxoqu0WFxX5ZQZgqekDZuSb1mJBrrLMmu94H8f" crossorigin="anonymous"></script>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.15.1/dist/Flip.min.js" integrity="sha384-xR88kf2b8M3o5d6ggk7esxOrWIOpcbo46xvxry4lyanM4R2V7ZMwCgrEwNOfsQt0" crossorigin="anonymous"></script>
<script src="https://cdn.jsdelivr.net/npm/lenis@1.3.29/dist/lenis.min.js" integrity="sha384-OHGPFWKcc+jP8Q7LpOJtmcyBSz6L1L/nH2wKWNQ456cvisoFPacxtBsDQPmwEjLu" crossorigin="anonymous"></script>
<script src="__PREFIX__/static/app.js"></script>
<script src="__PREFIX__/static/app-fx.js"></script>
</body></html>
'''
APP_FX = r'''// GridPrint explorer: motion and instruments layered on top of app.js. app.js keeps doing the data work and
// writes plain text into the page; this file watches those elements and turns each change into motion.
(()=>{
'use strict';
const G=window.gsap, $=id=>document.getElementById(id);
const RM=matchMedia('(prefers-reduced-motion: reduce)').matches;
const anim=!!G&&!RM;
const C={sodium:'#F2A23A',violet:'#A493FF',ok:'#3DD68C',bad:'#F2555A',warn:'#FF8F6B',mut:'#8494B2'};
const watch=(el,fn,opts)=>{if(!el) return; new MutationObserver(fn).observe(el,opts||{childList:true,characterData:true,subtree:true}); fn()};

// ---------------------------------------------------------------- odometer
const odo=$('odo'); let odoText='';
function buildOdo(txt){
  odo.innerHTML='';
  const m=txt.match(/^([\d.]+)\s*(Hz)?$/);
  if(!m){const s=document.createElement('span'); s.textContent=txt==='–'?'—':txt; s.style.fontSize=txt.length>4?'.6em':''; odo.appendChild(s); return}
  for(const ch of m[1]){
    if(/\d/.test(ch)){const col=document.createElement('span'); col.className='col'; const strip=document.createElement('span'); strip.className='strip';
      for(let d=0;d<10;d++){const s=document.createElement('span'); s.textContent=d; strip.appendChild(s)} col.appendChild(strip); col.dataset.d='0'; odo.appendChild(col)}
    else{const s=document.createElement('span'); s.textContent=ch; odo.appendChild(s)}
  }
  if(m[2]){const u=document.createElement('span'); u.className='u'; u.textContent='Hz'; odo.appendChild(u)}
}
function fitOdo(){                       // shrink the readout until the whole number fits its box
  odo.style.fontSize=''; const avail=odo.clientWidth, need=odo.scrollWidth;
  if(avail>0&&need>avail){const px=parseFloat(getComputedStyle(odo).fontSize); odo.style.fontSize=Math.floor(px*avail/need*0.97)+'px'}
}
if(window.ResizeObserver) new ResizeObserver(()=>fitOdo()).observe(odo.parentElement);
if(document.fonts&&document.fonts.ready) document.fonts.ready.then(fitOdo);
function setOdo(txt){
  const shape=t=>t.replace(/\d/g,'0');
  if(shape(txt)!==shape(odoText)||!odo.firstChild){buildOdo(txt); fitOdo()}
  odoText=txt;
  const digits=(txt.match(/[\d.]+/)||[''])[0].replace('.','');
  odo.querySelectorAll('.col').forEach((col,i)=>{const d=+digits[i]; if(col.dataset.d===String(d)&&col._set) return;
    const strip=col.firstChild, y=-d*10+'%';
    if(G){ if(anim&&col._set) G.to(strip,{yPercent:-d*10,duration:.55+i*.05,ease:'power3.out',overwrite:true}); else G.set(strip,{yPercent:-d*10}) }
    else strip.style.transform=`translateY(${y})`;
    col.dataset.d=d; col._set=true});
}

// ---------------------------------------------------------------- gauge (49.5 to 50.5 Hz over 220 degrees)
const NS='http://www.w3.org/2000/svg', CX=150, CY=150, RAD=112, SWEEP=110;
const ang=f=>Math.max(-1,Math.min(1,(f-50)/0.5))*SWEEP;
function polar(a,r){const t=(a-90)*Math.PI/180; return [CX+r*Math.cos(t),CY+r*Math.sin(t)]}
function arc(a0,a1,r){const [x0,y0]=polar(a0,r),[x1,y1]=polar(a1,r); return `M${x0} ${y0} A${r} ${r} 0 ${a1-a0>180?1:0} 1 ${x1} ${y1}`}
function el(tag,attrs,parent){const e=document.createElementNS(NS,tag); for(const k in attrs) e.setAttribute(k,attrs[k]); parent.appendChild(e); return e}
(function buildGauge(){
  const b=$('gBands'), t=$('gTicks');
  el('path',{d:arc(-SWEEP,SWEEP,RAD),stroke:'#1B2945','stroke-width':16,fill:'none','stroke-linecap':'round'},b);
  el('path',{d:arc(ang(49.8),ang(50.2),RAD),stroke:'rgba(242,162,58,.22)','stroke-width':16,fill:'none'},b);
  el('path',{d:arc(ang(49.95),ang(50.05),RAD),stroke:'rgba(242,162,58,.5)','stroke-width':16,fill:'none'},b);
  window.__trail=el('path',{d:arc(0,0.01,RAD-22),stroke:C.sodium,'stroke-width':3,fill:'none','stroke-linecap':'round',opacity:.55},b);
  for(let f=49.5;f<=50.5001;f+=0.05){const a=ang(f), major=Math.abs((f*10)-Math.round(f*10))<1e-6, [x0,y0]=polar(a,RAD+11), [x1,y1]=polar(a,RAD+(major?22:17));
    el('line',{x1:x0,y1:y0,x2:x1,y2:y1,class:'tick'+(major?' major':'')},t)}
})();
const needle={a:-SWEEP}; let needleColor=C.sodium;
function setGauge(f,color){
  const a=f==null?-SWEEP:ang(f);
  const apply=()=>{$('needle').setAttribute('transform',`rotate(${needle.a} ${CX} ${CY})`);
    window.__trail.setAttribute('d',needle.a>=0?arc(0,Math.max(needle.a,0.01),RAD-22):arc(needle.a,0,RAD-22))};
  if(anim) G.to(needle,{a,duration:1.4,ease:'elastic.out(1,0.55)',onUpdate:apply}); else {needle.a=a; apply()}
  if(color!==needleColor){needleColor=color; $('needle').querySelectorAll('line,circle:first-of-type').forEach(n=>{n.setAttribute(n.tagName==='line'?'stroke':'fill',color)}); window.__trail.setAttribute('stroke',color)}
  const dev=$('dev');
  if(f==null){dev.innerHTML='&nbsp;';return}
  const mhz=Math.round((f-50)*1000);
  dev.innerHTML=mhz===0?'<b>exactly on 50 Hz</b>':`<b>${Math.abs(mhz)} mHz</b> ${mhz>0?'above':'below'} 50 Hz · ${mhz>0?'more power than demand':'more demand than power'}`;
}

// ---------------------------------------------------------------- live readout -> odometer, gauge, status pill
function syncNow(){
  const txt=$('cNow').textContent.trim(), st=$('cStatus').textContent.trim();
  setOdo(txt);
  const f=parseFloat(txt), live=!isNaN(f)&&/Hz/.test(txt);
  const color=st==='ON BACKUP'?C.violet:st==='OUTAGE'?C.bad:st==='GLITCH'?C.warn:live?C.sodium:C.mut;
  setGauge(live&&st!=='OUTAGE'?f:null,color);
  const pill=$('pill'), dot=pill.querySelector('i'), label=st&&st!=='–'?st.charAt(0)+st.slice(1).toLowerCase():'connecting';
  if($('pillTxt').textContent!==label){$('pillTxt').textContent=label; if(anim) G.fromTo(pill,{scale:.92},{scale:1,duration:.5,ease:'back.out(3)'})}
  dot.style.background=color; dot.style.color=color;
  if(anim&&!dot._pulse){dot._pulse=G.to(dot,{boxShadow:'0 0 0 7px rgba(0,0,0,0)',repeat:-1,duration:1.6,ease:'power2.out',startAt:{boxShadow:'0 0 0 0 currentColor'}})}
}
watch($('cNow'),syncNow); watch($('cStatus'),syncNow);

// ---------------------------------------------------------------- the probable cause, shown in the status panel too
watch($('orbPop'),()=>{const c=$('orbPop').querySelector('.cause'), w=$('why'); if(!c||!w) return; const t=c.textContent.trim(); if(w.dataset.t===t) return; w.dataset.t=t;
  w.innerHTML='<b>Probable cause</b>'; w.appendChild(document.createTextNode(t)); if(anim) G.fromTo(w,{opacity:0,y:8},{opacity:1,y:0,duration:.6,ease:'power3.out'})});

// ---------------------------------------------------------------- preset thumb that slides between buttons (GSAP Flip)
const seg=$('presets'), thumb=$('thumb');
function moveThumb(first){
  const on=seg.querySelector('button.on'); if(!on){thumb.style.opacity=0;return}
  thumb.style.opacity=1; const box={x:on.offsetLeft-4,w:on.offsetWidth};
  if(anim&&!first) G.to(thumb,{x:box.x,width:box.w,duration:.55,ease:'expo.out'}); else {thumb.style.width=box.w+'px'; thumb.style.transform=`translateX(${box.x}px)`; if(G) G.set(thumb,{x:box.x,width:box.w})}
}
if(seg){seg.classList.add('fx'); moveThumb(true); new MutationObserver(()=>moveThumb(false)).observe(seg,{attributes:true,subtree:true,attributeFilter:['class']}); addEventListener('resize',()=>moveThumb(true))}

// ---------------------------------------------------------------- chart: every new range eases in
let lastRange='';
watch($('cRange'),()=>{const r=$('cRange').textContent; if(r===lastRange) return; lastRange=r;
  if(!anim) return; const c=$('chart').querySelectorAll('canvas');
  G.fromTo(c,{opacity:.25,filter:'blur(4px) saturate(.4)'},{opacity:1,filter:'blur(0px) saturate(1)',duration:.7,ease:'power2.out',overwrite:true});
  G.fromTo('#cRange',{yPercent:30,opacity:0},{yPercent:0,opacity:1,duration:.5,ease:'power3.out'})});
watch($('chart'),m=>{if(!anim) return; const u=$('chart').querySelector('.uplot'); if(u&&!u._in){u._in=true; G.from(u,{clipPath:'inset(0 100% 0 0)',duration:1.1,ease:'expo.inOut',clearProps:'clipPath'})}},{childList:true});

// ---------------------------------------------------------------- tables: rows arrive in a quick cascade
function cascade(tb){let n=0; watch(tb,()=>{const rows=[...tb.children]; if(!anim||rows.length===n||rows.length>60){n=rows.length;return} n=rows.length;
  G.fromTo(rows,{opacity:0,y:10},{opacity:1,y:0,duration:.45,stagger:.025,ease:'power2.out',overwrite:true})},{childList:true})}
cascade($('events')); cascade($('stats'));
watch($('cMean'),()=>{if(anim) G.fromTo(['#cMean','#cOut'],{opacity:0,x:-8},{opacity:1,x:0,duration:.5,stagger:.06})},{childList:true,characterData:true,subtree:true});

// ---------------------------------------------------------------- side panel and report drawer
const det=$('details');
let detWas=det.style.display!=='none';
new MutationObserver(()=>{const open=det.style.display!=='none'; if(open===detWas) return; detWas=open;
  dispatchEvent(new Event('resize'));
  if(open&&anim) G.fromTo(det,{opacity:0,x:30},{opacity:1,x:0,duration:.6,ease:'expo.out'});
}).observe(det,{attributes:true,attributeFilter:['style']});
const card=$('reportCard'), scrim=$('scrim');
let closing=false, repOpen=false;
new MutationObserver(()=>{if(closing) return; const open=card.style.display==='block'; if(open===repOpen) return; repOpen=open; scrim.style.display=open?'block':'none';
  if(open&&anim){G.fromTo(card,{xPercent:100},{xPercent:0,duration:.75,ease:'expo.out'}); G.fromTo(scrim,{opacity:0},{opacity:1,duration:.4})}
}).observe(card,{attributes:true,attributeFilter:['style']});
watch($('report'),()=>{if(!anim) return; const kids=[...$('report').children]; if(kids.length>1) G.fromTo(kids,{opacity:0,y:14},{opacity:1,y:0,duration:.6,stagger:.04,ease:'power3.out',overwrite:true})},{childList:true});
function closeReport(){if(card.style.display!=='block') return;
  const done=()=>{closing=true; card.style.display='none'; scrim.style.display='none'; repOpen=false; closing=false};
  if(anim){G.to(card,{xPercent:100,duration:.5,ease:'expo.in',onComplete:done}); G.to(scrim,{opacity:0,duration:.4})} else done()}
$('repClose').addEventListener('click',closeReport); scrim.addEventListener('click',closeReport);
addEventListener('keydown',e=>{if(e.key==='Escape') closeReport()});

// ---------------------------------------------------------------- admin dialog
const dlg=$('adminDlg');
new MutationObserver(()=>{if(dlg.open&&anim) G.fromTo(dlg,{opacity:0,y:20,scale:.97},{opacity:1,y:0,scale:1,duration:.5,ease:'expo.out'})}).observe(dlg,{attributes:true,attributeFilter:['open']});

// ---------------------------------------------------------------- smooth scroll (the chart, report and dialog keep their own wheel)
if(window.Lenis&&anim){const lenis=new Lenis({lerp:0.1}); G.ticker.add(t=>lenis.raf(t*1000)); G.ticker.lagSmoothing(0)}

// ---------------------------------------------------------------- arrival and departure
if(anim){
  G.timeline({defaults:{ease:'expo.out'}})
    .from('.appbar',{y:-40,opacity:0,duration:.8})
    .from('.deck .panel',{y:40,opacity:0,duration:1,stagger:.09},.1)
    .from('.gauge',{rotate:-25,opacity:0,transformOrigin:'50% 86%',duration:1.4},.3)
    .from('.controls > *',{y:16,opacity:0,duration:.7,stagger:.05},.35)
    .from('#chart',{y:30,opacity:0,duration:1},.45)
    .from(['#slider','.slLbl'],{opacity:0,duration:.6},.8)
    .from('.lower .panel',{y:40,opacity:0,duration:.9,stagger:.1},.6);
}
})();
'''
# Recording check (Abdullah, Dec 2026): "when was this recorded" page. The browser decodes the file itself,
# downloads the station log for the chosen window from /api/log and runs check-worker.js, a JS port of analysis/match.py.
CHECK_HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow">
<title>GridPrint · when was this recorded?</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource-variable/bricolage-grotesque@5.3.0/wdth.css" integrity="sha384-WQqnp9hDfoH3W8tz8N27r/2KCPxaxoS9L8KDqmXZdjhQOsnqVEV0GNrH+R6M0y4M" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/400.css" integrity="sha384-by8hCwJDxTOUHMGBI4elNkybAoX7Gs45s1pbgL9fdUTDy+tXTA+tZmiU+0LkwckA" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/600.css" integrity="sha384-1dcQop1Fsaw4/4DmZbwqeTSgod1K+Zkz3QWtbAUGxmw7ECfIGKOHUIRKcGtpdNHx" crossorigin="anonymous">
<style>__BASE_CSS__
/* Recording check. Same look as the explorer: night navy, amber signal, Bricolage + Plex. */
[hidden]{display:none!important}
.ghost{background:transparent}
.appbar{position:sticky;top:0;z-index:40;display:flex;align-items:center;gap:14px;flex-wrap:wrap;padding:12px clamp(14px,3vw,32px);
  background:rgba(10,17,32,.72);backdrop-filter:blur(14px) saturate(1.2);border-bottom:1px solid rgba(36,50,79,.7)}
.brand{display:flex;align-items:center;gap:9px;font:700 21px/1 var(--disp);font-stretch:80%;color:var(--ink);text-decoration:none}
.brand svg{width:28px;height:16px}
.crumb{color:var(--mut);font-size:14px;padding-left:12px;border-left:1px solid var(--line)}
.grow{flex:1}.who{display:flex;gap:10px;align-items:center}
.who a.ghost{color:var(--ink);border:1px solid #2A3A5C;border-radius:8px;text-decoration:none;padding:8px 12px}
body{min-height:100vh;background:radial-gradient(900px 500px at 85% -10%,rgba(242,162,58,.10),transparent 60%),
  linear-gradient(rgba(132,148,178,.035) 1px,transparent 1px) 0 0/100% 32px,linear-gradient(90deg,rgba(132,148,178,.035) 1px,transparent 1px) 0 0/32px 100%,var(--bg)}
.ck{max-width:1040px;margin:0 auto;padding:clamp(20px,4vw,40px) clamp(14px,3vw,24px) 96px;display:grid;gap:16px}
.hero{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:28px;align-items:end;margin-bottom:8px}
.hero h1{font:700 clamp(34px,5.6vw,58px)/1 var(--disp);font-stretch:82%;margin:0;letter-spacing:-.01em}
.hero h1 em{font-style:normal;color:var(--acc)}
.hero p{color:var(--mut);font-size:16px;line-height:1.6;margin:12px 0 0;max-width:56ch}
.how{display:grid;gap:10px;margin:0;padding:0;list-style:none;counter-reset:s}
.how li{display:grid;grid-template-columns:28px 1fr;gap:10px;align-items:start;font-size:14px;color:var(--mut);line-height:1.45}
.how li::before{counter-increment:s;content:counter(s);display:grid;place-items:center;width:24px;height:24px;border-radius:50%;border:1px solid var(--line);color:var(--acc);font:700 12px/1 var(--disp)}
.how b{color:var(--ink);font-weight:600}
.card{background:linear-gradient(180deg,rgba(23,35,61,.94),rgba(17,27,48,.94));border:1px solid var(--line);border-radius:20px;padding:clamp(16px,2.6vw,24px);min-width:0}
.card h2{display:flex;align-items:center;gap:10px;font:650 18px/1.2 var(--disp);font-stretch:90%;margin:0 0 14px}
.card h2 .n{display:grid;place-items:center;width:26px;height:26px;border-radius:50%;background:var(--acc);color:#1a1205;font:700 13px/1 var(--disp)}
.card.dim{opacity:.55}
@media(max-width:820px){.hero{grid-template-columns:1fr}}
@media(max-width:600px){.crumb{display:none}}
</style></head><body>
<header class="appbar">
 <a class="brand" href="__PREFIX__/" aria-label="GridPrint home"><svg viewBox="0 0 30 18" aria-hidden="true"><path d="M1 9 Q4.5 1 8 9 T15 9 T22 9 T29 9" fill="none" stroke="#F2A23A" stroke-width="2.4" stroke-linecap="round"/></svg>GridPrint</a>
 <span class="crumb">Recording check</span>
 <span class="grow"></span>
 <div class="who"><a class="ghost" href="__PREFIX__/explorer">Explorer</a>
  <form method="post" action="__PREFIX__/logout" style="margin:0"><button class="ghost" type="submit">Sign out</button></form></div>
</header>
<main class="ck">
 <section class="hero">
  <div>
   <h1>When was this <em>recorded?</em></h1>
   <p>Every socket in Pakistan hums the same drifting note, and our station writes it down every second. Give us a video or voice note and we'll find the moment its hum fits the log.</p>
  </div>
  <ol class="how">
   <li><span><b>Pick a file.</b> It's read on this device and never uploaded.</span></li>
   <li><span><b>Say when it was made</b>, give or take a few minutes. Or, if you don't know, a window of 2.5 to 12 hours to search.</span></li>
   <li><span><b>Get the answer</b>, with the odds that it is a coincidence.</span></li>
  </ol>
 </section>

<style>
.drop{position:relative;display:grid;place-items:center;gap:10px;text-align:center;min-height:190px;padding:28px 18px;border:1.5px dashed #33476e;border-radius:16px;cursor:pointer;
  background:repeating-linear-gradient(90deg,rgba(242,162,58,.035) 0 2px,transparent 2px 14px);transition:border-color .2s,background-color .2s}
.drop:hover,.drop.over,.drop:focus-within{border-color:var(--acc);background-color:rgba(242,162,58,.05)}
.drop input{position:absolute;inset:0;opacity:0;cursor:pointer}
.drop svg{width:120px;height:36px}
.drop strong{font:650 19px/1.25 var(--disp)}
.drop span{color:var(--mut);font-size:13px}
.file{display:none;grid-template-columns:auto minmax(0,1fr) auto;gap:14px;align-items:center}
.file.on{display:grid}
.ficon{display:grid;place-items:center;width:46px;height:46px;border-radius:12px;background:rgba(242,162,58,.14);color:var(--acc);font:700 12px/1 var(--disp)}
.fname{font-weight:600;overflow-wrap:anywhere}
.fmeta{color:var(--mut);font-size:13px;margin-top:2px}
.wave{grid-column:1/-1;position:relative;height:64px;border-radius:10px;background:#0c1527;overflow:hidden}
.wave canvas{position:absolute;inset:0;width:100%;height:100%}
.wave .msg{position:absolute;inset:0;display:grid;place-items:center;color:var(--mut);font-size:13px}
.linkbtn{background:none;border:1px solid var(--line);color:var(--ink);border-radius:10px;padding:9px 13px;min-height:40px;font:600 13px/1 'IBM Plex Sans',sans-serif;cursor:pointer}
.linkbtn:hover{border-color:var(--acc);color:var(--acc)}
.tip{margin:14px 0 0;font-size:13px;line-height:1.55;color:var(--mut)}.tip b{color:var(--ink);font-weight:600}
</style>
 <section class="card" id="c1" aria-labelledby="h1t">
  <h2 id="h1t"><span class="n">1</span>Your recording</h2>
  <label class="drop" id="drop">
   <input type="file" id="file" accept="video/*,audio/*,.mp4,.mov,.m4a,.mp3,.wav,.ogg,.opus,.webm,.aac">
   <svg viewBox="0 0 120 36" aria-hidden="true"><path d="M2 18 Q8 4 14 18 T26 18 T38 18 T50 18 T62 18 T74 18 T86 18 T98 18 T110 18 T118 18" fill="none" stroke="#F2A23A" stroke-width="2" stroke-linecap="round" opacity=".9"/></svg>
   <strong>Drop a video or audio file, or click to choose</strong>
   <span>MP4, MOV, M4A, MP3, WAV, WhatsApp voice notes. At least 8 seconds; a few minutes is best.</span>
  </label>
  <div class="file" id="finfo">
   <div class="ficon" id="fext">MP4</div>
   <div><div class="fname" id="fname"></div><div class="fmeta" id="fmeta"></div></div>
   <button class="linkbtn" id="change" type="button">Change file</button>
   <div class="wave"><canvas id="wv" aria-hidden="true"></canvas><div class="msg" id="wmsg">Reading the sound on this device</div></div>
  </div>
  <p class="tip"><b>How long?</b> A phone recording needs about 1 minute of sound. A laptop (Windows) needs about 2 minutes if you know when it was made, and about 4 minutes if you don't. Record near a charger or a wall socket so the hum is there to find.</p>
 </section>

<style>
.grid3{display:grid;grid-template-columns:minmax(0,180px) minmax(0,1fr) minmax(0,1fr);gap:12px}
label.f{display:grid;gap:6px;font-size:13px;color:var(--mut);font-weight:600}
label.f input,label.f select{font:16px/1.2 'IBM Plex Sans',system-ui,sans-serif;color:var(--ink);background:#0c1527;border:1px solid var(--line);border-radius:10px;padding:10px 12px;min-height:46px;width:100%;color-scheme:dark}
.presets{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0 0}
.chipb{background:#0c1527;border:1px solid var(--line);color:var(--ink);border-radius:99px;padding:9px 14px;min-height:40px;font:600 13px/1 'IBM Plex Sans',sans-serif;cursor:pointer}
.chipb:hover{border-color:var(--acc)}.chipb[aria-pressed=true]{background:var(--acc);border-color:var(--acc);color:#1a1205}
.modes{margin:0 0 16px}
.wins{display:flex;gap:6px;flex-wrap:wrap}.wins .chipb{min-height:46px;padding:9px 12px}
.summary{margin:14px 0 0;font-size:14px;color:var(--mut);line-height:1.5}.summary b{color:var(--ink);font-weight:600}
.go{display:flex;gap:14px;align-items:center;flex-wrap:wrap;margin-top:18px}
#run{font:650 17px/1 var(--disp);background:var(--acc);color:#1a1205;border:0;border-radius:14px;padding:16px 26px;min-height:52px;cursor:pointer;box-shadow:0 10px 30px -12px rgba(242,162,58,.6)}
#run:disabled{opacity:.4;cursor:not-allowed;box-shadow:none}
.priv{display:flex;gap:8px;align-items:center;font-size:13px;color:var(--ok)}
.priv svg{width:14px;height:14px;flex:none}
@media(max-width:700px){.grid3{grid-template-columns:1fr}}
</style>
 <section class="card dim" id="c2" aria-labelledby="h2t">
  <h2 id="h2t"><span class="n">2</span>When was it recorded?</h2>
  <div class="presets modes" role="group" aria-label="How to check">
   <button class="chipb" type="button" data-mode="claim" aria-pressed="true">Check a time I know</button>
   <button class="chipb" type="button" data-mode="search" aria-pressed="false">I don't know: search a window</button>
  </div>
  <div class="grid3">
   <label class="f">Station<select id="station"></select></label>
   <label class="f" id="claimBox">When it started (PKT)<input type="datetime-local" id="claimT" step="1"></label>
   <div class="f" id="winBox"><span>Give or take</span>
    <div class="wins" role="group" aria-label="Give or take">
     <button class="chipb" type="button" data-win="60" aria-pressed="false">1 min</button>
     <button class="chipb" type="button" data-win="300" aria-pressed="true">5 min</button>
     <button class="chipb" type="button" data-win="1800" aria-pressed="false">30 min</button>
    </div></div>
   <label class="f" id="fromBox" hidden>From (PKT)<input type="datetime-local" id="from" step="60"></label>
   <label class="f" id="toBox" hidden>To (PKT)<input type="datetime-local" id="to" step="60"></label>
  </div>
  <div class="presets" id="spresets" role="group" aria-label="Quick windows" hidden>
   <button class="chipb" type="button" data-w="1.5">1.5 h around file date</button>
   <button class="chipb" type="button" data-w="3" aria-pressed="true">3 h around file date</button>
   <button class="chipb" type="button" data-w="6">6 h around file date</button>
   <button class="chipb" type="button" data-w="last12">Last 12 hours</button>
  </div>
  <p class="summary" id="summary">Pick a file first.</p>
  <div class="go">
   <button id="run" type="button" disabled>Find the time</button>
   <span class="priv"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 1 2 3.5v4C2 11 4.6 14 8 15c3.4-1 6-4 6-7.5v-4Z" fill="none" stroke="currentColor" stroke-width="1.6"/></svg>Your file stays on this device. Only the station log is downloaded.</span>
  </div>
 </section>

<style>
.prog{display:none}.prog.on{display:block}
.steps{display:grid;gap:12px;margin:0;padding:0;list-style:none}
.steps li{display:grid;grid-template-columns:26px minmax(0,1fr);gap:12px;align-items:center;color:var(--mut);font-size:15px}
.steps li i{width:22px;height:22px;border-radius:50%;border:2px solid #33476e;display:grid;place-items:center}
.steps li.now{color:var(--ink)}.steps li.now i{border-color:var(--acc);border-top-color:transparent;animation:spin .8s linear infinite}
.steps li.done{color:var(--ink)}.steps li.done i{background:var(--ok);border-color:var(--ok)}
.steps li.done i::after{content:'';width:6px;height:10px;border:solid #0b1a12;border-width:0 2px 2px 0;transform:translateY(-1px) rotate(45deg)}
@keyframes spin{to{transform:rotate(360deg)}}
.lines{display:flex;gap:6px;flex-wrap:wrap;margin:4px 0 0 38px}
.lines span{font:600 12px/1 'IBM Plex Sans',sans-serif;padding:6px 9px;border-radius:99px;background:#0c1527;color:var(--mut);border:1px solid var(--line)}
.lines span.done{color:var(--ink);border-color:rgba(242,162,58,.5)}
.bar{height:6px;border-radius:99px;background:#0c1527;overflow:hidden;margin-top:16px}.bar i{display:block;height:100%;width:0;background:var(--acc);transition:width .25s}
.err{display:none;border-color:rgba(242,85,90,.45)}.err.on{display:block}.err p{margin:0;color:var(--bad);line-height:1.5}
</style>
 <section class="card prog" id="prog" aria-live="polite">
  <h2><span class="n">3</span>Finding the time</h2>
  <ol class="steps">
   <li id="s-read"><i></i><span>Reading the sound in your file</span></li>
   <li id="s-log"><i></i><span id="s-log-t">Downloading the station log</span></li>
   <li id="s-search"><i></i><span>Sliding the hum along the log, one hum line at a time</span></li>
  </ol>
  <div class="lines" id="lines"></div>
  <div class="bar"><i id="pbar"></i></div>
 </section>
 <section class="card err" id="err" role="alert"><p id="errmsg"></p></section>

<style>
.res{display:none;overflow:hidden;position:relative}.res.on{display:block}
.res::before{content:'';position:absolute;inset:0 0 auto 0;height:4px;background:var(--rc,#8494B2)}
.res.m{--rc:var(--ok)}.res.p{--rc:var(--acc)}.res.n{--rc:#8494B2}.res.x{--rc:var(--bad)}
.verdict{display:inline-flex;align-items:center;gap:8px;font:700 13px/1 var(--disp);letter-spacing:.05em;padding:8px 12px;border-radius:99px;background:color-mix(in srgb,var(--rc) 16%,transparent);color:var(--rc)}
.verdict::before{content:'';width:8px;height:8px;border-radius:50%;background:currentColor}
.rtop{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:16px;align-items:start}
.when{font:700 clamp(40px,8vw,76px)/.95 var(--disp);font-stretch:80%;font-variant-numeric:tabular-nums;margin:14px 0 0;letter-spacing:-.01em}
.when small{display:block;font:400 15px/1.4 'IBM Plex Sans',sans-serif;color:var(--mut);margin-top:10px;letter-spacing:0}
.ractions{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}
.say{font-size:16px;line-height:1.6;max-width:68ch;margin:16px 0 0}
.agree{display:flex;gap:6px;flex-wrap:wrap;margin-top:12px}
.agree span{font:600 12px/1 'IBM Plex Sans',sans-serif;padding:7px 10px;border-radius:99px;border:1px solid var(--line);color:var(--mut)}
.agree span.on{background:color-mix(in srgb,var(--rc) 18%,transparent);border-color:transparent;color:var(--ink)}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--line);border:1px solid var(--line);border-radius:14px;overflow:hidden;margin-top:20px}
.stats div{background:#0f1a2f;padding:14px}.stats b{display:block;font:700 24px/1.1 var(--disp);font-variant-numeric:tabular-nums}.stats span{font-size:12px;color:var(--mut);line-height:1.4;display:block;margin-top:4px}
.panel{margin-top:22px}
.panel h3{font:650 15px/1.2 var(--disp);margin:0 0 4px}
.fig{position:relative;height:200px;margin-top:10px}.fig canvas{position:absolute;inset:0;width:100%;height:100%}
.cap{font-size:13px;color:var(--mut);margin:6px 0 0;line-height:1.5}
.lock{display:flex;gap:3px;align-items:flex-end;height:64px;margin-top:10px}
.lock i{flex:1;min-width:3px;background:var(--rc);border-radius:3px 3px 0 0;opacity:.85}
.notes{color:var(--mut);font-size:13px;line-height:1.6;margin:22px 0 0;padding:14px 16px 14px 32px;border-radius:12px;background:#0c1527}
@media(max-width:700px){.rtop{grid-template-columns:1fr}.ractions{justify-content:flex-start}.stats{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style>
 <section class="card res" id="res" aria-live="polite">
  <div class="rtop">
   <div><span class="verdict" id="chip"></span><div class="when" id="when"></div></div>
   <div class="ractions"><button class="linkbtn" id="copy" type="button">Copy result</button><button class="linkbtn" id="again" type="button">Check another file</button></div>
  </div>
  <p class="say" id="say"></p>
  <div class="agree" id="agree" aria-label="Hum lines"></div>
  <div class="stats">
   <div><b id="st1"></b><span id="st1l">chance a wrong time fits this well (match: better than 1 in 1,000)</span></div>
   <div><b id="st2"></b><span>strength at that time (all hum lines together)</span></div>
   <div><b id="st3"></b><span>hum lines carrying it</span></div>
   <div><b id="st4"></b><span>of the hum follows the grid at that time</span></div>
  </div>
  <div class="panel"><h3>Every possible start time</h3>
   <div class="fig" id="fig"><canvas id="cv" aria-label="Match strength for every possible start time in the window"></canvas></div>
   <p class="cap" id="figcap">A real match is one tall, lonely spike. The odds above say how often wrong times reach that height by chance.</p></div>
  <div class="panel"><h3>Along the recording</h3>
   <div class="lock" id="lock" aria-label="How well the hum follows the grid through the recording"></div>
   <p class="cap" id="lockcap"></p></div>
  <ul class="notes">
   <li>No match or no evidence means "can't tell", never "fake". Phones often filter the hum out, and battery devices away from mains hear little of it.</li>
   <li>While our station runs on backup power it can't hear the grid, so those minutes are left out of the search.</li>
   <li>Same method as GridPrint's analysis/match.py (version 5), run inside your browser. To check a time you gave, it compares the fit there with at least 12 hours of the station's log on other days, where the recording can't be.</li>
  </ul>
 </section>
</main>
<script src="__PREFIX__/static/check.js" defer></script>
</body></html>
'''
CHECK_JS = r'''// movaudio.js (served copy of docs/handoff/movaudio.js, tested on real iPhone files by Ibrahim's Claude).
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
'''
CHECK_WORKER = r'''// GridPrint recording check: the matcher, run in a Web Worker so the page stays responsive.
// A JavaScript port of analysis/match.py version 5 (same steps, same numbers, same verdicts).
// tools/parity_test.py runs both on the same input and fails if they disagree. The recording never leaves the browser.
//
//   in : {audio: Float32Array (mono, 8000 samples/s), csv: station log text of the day to search,
//         from, to (unix s, optional: trim that log),
//         claim (unix s of the claimed start, or null for a blind search), window (s either side of the claim, default 300),
//         otherCsvs: [log text of OTHER days] (claimed mode: wrong times for sure, so the bar is set by 12 h or more)}
//   out: progress messages, then {type:'done', result} or {type:'error', message}
'use strict';

const FS = 8000, FB = 20;                 // input rate; samples per second after shifting each hum line to 0 Hz
const HS = [1, 2, 3, 4, 5, 6, 7, 8];      // hum lines used: h x 50 Hz
const CHUNK_S = 60;                       // seconds added up in step; longer recordings are cut into pieces this long
const VERDICTS = [[3.0, 'MATCH'], [2.0, 'LIKELY'], [1.3, 'POSSIBLE']];   // -log10 of the chance of a coincidence
const MIN_LOG_S = 2 * 3600 + 600;         // blind search needs about 2 h of usable log
const PEAK_GAP = 30, N_PEAKS = 41;        // seconds between two "different" candidate times; candidates for the blind verdict
const MIN_NULL_S = 12 * 3600;             // claimed-time mode: wrong-time log needed (seconds), across days
const WINDOWS_NOTCH = 99.80;              // Hz: Windows audio adds a steady comb at k x 99.80 Hz
const READING_LAG = 0.5;                  // each reading is the average over the second BEFORE its timestamp (match.py)
const COMBS = ['mix', 'h2', 'hw'];        // three ways of weighing the hum lines, as in match.py
const LN2 = Math.log(2);

// ---------- FFT: iterative radix-2 for powers of 2, Bluestein for any other length (match.py uses exact lengths) ----------
// per length: bit-reversal table and one contiguous twiddle table per stage (entries half..2*half-1 for a stage of size 2*half)
const plans = new Map();
function plan(n) {
  let p = plans.get(n);
  if (!p) {
    const rev = new Uint32Array(n);
    for (let i = 1, j = 0; i < n; i++) { let bit = n >> 1; for (; j & bit; bit >>= 1) j ^= bit; j ^= bit; rev[i] = j; }
    const c = new Float64Array(n), s = new Float64Array(n);
    for (let half = 1; half < n; half <<= 1) for (let k = 0; k < half; k++) { const a = Math.PI * k / half; c[half + k] = Math.cos(a); s[half + k] = -Math.sin(a); }
    if (plans.size > 4) plans.clear();
    p = { rev, c, s };
    plans.set(n, p);
  }
  return p;
}
function fft(re, im, inverse) {
  const n = re.length, { rev, c, s } = plan(n);
  for (let i = 1; i < n; i++) { const j = rev[i]; if (i < j) { let t = re[i]; re[i] = re[j]; re[j] = t; t = im[i]; im[i] = im[j]; im[j] = t; } }
  const sg = inverse ? -1 : 1;
  for (let half = 1; half < n; half <<= 1) {
    const len = half << 1;
    for (let i = 0; i < n; i += len) {
      for (let k = 0; k < half; k++) {
        const wr = c[half + k], wi = sg * s[half + k], a = i + k, b = a + half;
        const xr = re[b] * wr - im[b] * wi, xi = re[b] * wi + im[b] * wr;
        re[b] = re[a] - xr; im[b] = im[a] - xi; re[a] += xr; im[a] += xi;
      }
    }
  }
  if (inverse) { const q = 1 / n; for (let i = 0; i < n; i++) { re[i] *= q; im[i] *= q; } }
}
const pow2 = n => { let p = 1; while (p < n) p <<= 1; return p; };
const bsCache = new Map();
function chirp(n, inverse) {
  const key = n + (inverse ? 'i' : 'f');
  let c = bsCache.get(key);
  if (!c) {
    const M = pow2(2 * n - 1), wr = new Float64Array(n), wi = new Float64Array(n), br = new Float64Array(M), bi = new Float64Array(M);
    const sg = inverse ? 1 : -1;
    for (let k = 0; k < n; k++) {
      const a = Math.PI * ((k * k) % (2 * n)) / n;          // k^2 mod 2n keeps the angle exact for long inputs
      wr[k] = Math.cos(a); wi[k] = sg * Math.sin(a);
    }
    for (let k = 0; k < n; k++) { br[k] = wr[k]; bi[k] = -wi[k]; if (k) { br[M - k] = wr[k]; bi[M - k] = -wi[k]; } }
    fft(br, bi, false);
    if (bsCache.size > 6) bsCache.clear();
    c = { M, wr, wi, br, bi };
    bsCache.set(key, c);
  }
  return c;
}
// DFT of any length, like numpy/scipy fft/ifft (inverse divides by n). Returns new arrays.
function dft(re, im, inverse) {
  const n = re.length;
  if ((n & (n - 1)) === 0) { const r = Float64Array.from(re), i = Float64Array.from(im); fft(r, i, inverse); return { re: r, im: i }; }
  const { M, wr, wi, br, bi } = chirp(n, inverse);
  const ar = new Float64Array(M), ai = new Float64Array(M);
  for (let k = 0; k < n; k++) { ar[k] = re[k] * wr[k] - im[k] * wi[k]; ai[k] = re[k] * wi[k] + im[k] * wr[k]; }
  fft(ar, ai, false);
  for (let k = 0; k < M; k++) { const r = ar[k] * br[k] - ai[k] * bi[k]; ai[k] = ar[k] * bi[k] + ai[k] * br[k]; ar[k] = r; }
  fft(ar, ai, true);
  const or = new Float64Array(n), oi = new Float64Array(n), s = inverse ? 1 / n : 1;
  for (let k = 0; k < n; k++) { or[k] = (ar[k] * wr[k] - ai[k] * wi[k]) * s; oi[k] = (ar[k] * wi[k] + ai[k] * wr[k]) * s; }
  return { re: or, im: oi };
}
// numpy.fft.fftfreq(n, d), computed the same way so band edges fall on the same bins
function fftfreq(n, d) {
  const val = 1.0 / (n * d), N = Math.floor((n - 1) / 2) + 1, f = new Float64Array(n);
  for (let k = 0; k < n; k++) f[k] = (k < N ? k : k - n) * val;
  return f;
}

// ---------- small numpy helpers ----------
function median(a) { const s = Float64Array.from(a).sort(); const m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; }
const roundHalfEven = x => { const r = Math.round(x); return Math.abs(x - Math.trunc(x)) === 0.5 ? 2 * Math.round(x / 2) : r; };
function boxSame(a, M, scale) {           // numpy.convolve(a, ones(M) * scale, "same"), summed directly like numpy
  const n = a.length, out = new Float64Array(n), lo = Math.floor((M - 1) / 2);
  for (let i = 0; i < n; i++) {
    const j0 = Math.max(0, i + lo - M + 1), j1 = Math.min(n - 1, i + lo);
    let s = 0; for (let j = j0; j <= j1; j++) s += a[j] * scale;
    out[i] = s;
  }
  return out;
}
const logaddexp = (x, y) => { const t = x - y; return t > 0 ? x + Math.log1p(Math.exp(-t)) : y + Math.log1p(Math.exp(t)); };

// ---------- station log -> a clean 1-per-second frequency line (match.py load_log) ----------
function loadLog(csv, from, to) {
  const rows = [];
  for (const line of csv.split('\n')) {
    const p = line.trim().split(',');
    const t = parseFloat(p[0]), f = parseFloat(p[1]);
    if (!isFinite(t) || !isFinite(f)) continue;            // header or broken line
    const status = p.length > 4 ? p[4] : 'OK';
    rows.push([t - READING_LAG, f, status === 'OK' && f > 49 && f < 51]);
  }
  rows.sort((a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]);   // like Python's tuple sort (ties: frequency, then usable)
  if (rows.length < 2) throw new Error('The station log for that window is empty.');
  const t = rows.map(r => r[0]);
  // readings held back during a Wi-Fi drop arrive in a burst; spread each burst back over the gap before it
  for (let i = 0; i < t.length;) {
    let j = i;
    while (j + 1 < t.length && t[j + 1] - t[j] < 0.1) j++;
    if (j > i && i > 0) { const k = j - i + 1, a = t[i - 1], b = t[j]; for (let m = 0; m < k; m++) t[i + m] = a + (b - a) * (m + 1) / k; }
    i = j + 1;
  }
  const gt = [], gf = [];
  rows.forEach((r, i) => { if (r[2]) { gt.push(t[i]); gf.push(r[1]); } });
  if (gt.length < 60) throw new Error('Less than a minute of usable station readings in that window.');
  let s0 = Math.ceil(gt[0]), s1 = Math.floor(gt[gt.length - 1]);
  if (from != null) s0 = Math.max(s0, Math.ceil(from));
  if (to != null) s1 = Math.min(s1, Math.floor(to));
  const n = s1 - s0 + 1;
  if (n < 60) throw new Error('The station log does not cover that window.');
  const freq = new Float64Array(n), valid = new Uint8Array(n);
  let j = 0;
  for (let i = 0; i < n; i++) {
    const s = s0 + i;
    while (j + 1 < gt.length && gt[j + 1] <= s) j++;
    const k = Math.min(j + 1, gt.length - 1);
    if (s <= gt[0]) freq[i] = gf[0];
    else if (s >= gt[gt.length - 1]) freq[i] = gf[gt.length - 1];
    else freq[i] = gf[j] + (gf[k] - gf[j]) * (s - gt[j]) / ((gt[k] - gt[j]) || 1);
    valid[i] = Math.min(Math.abs(s - gt[j]), Math.abs(gt[k] - s)) < 5 ? 1 : 0;   // no reading within 5 s: unknown
  }
  // dead flat for 30 s: the station is hearing a UPS inverter, not the grid
  if (n > 30) {
    let sum = 0, sq = 0;
    const flat = new Uint8Array(n);
    for (let i = 0; i < n; i++) {
      sum += freq[i]; sq += freq[i] * freq[i];
      if (i >= 30) { sum -= freq[i - 30]; sq -= freq[i - 30] * freq[i - 30]; }
      if (i >= 29) { const m = sum / 30, sd = Math.sqrt(Math.max(0, sq / 30 - m * m)); if (sd < 0.0006) for (let q = i - 29; q <= i; q++) flat[q] = 1; }
    }
    for (let i = 0; i < n; i++) if (flat[i]) valid[i] = 0;
  }
  return { s0, n, freq, valid };
}

// ---------- the hum line h*50 Hz as the log predicts it, shifted to 0 Hz (match.py predicted_hum) ----------
// Writes samples [from, from + re.length) (or up to the log's end) into re/im; zero where the log can't be trusted.
function predictedHumInto(log, h, re, im, from) {
  const L = log.n * FB, end = Math.min(L, from + re.length);
  let ph = 0;
  for (let i = 0; i < end; i++) {
    const x = i / FB, a = Math.min(Math.floor(x), log.n - 1), b = Math.min(a + 1, log.n - 1);
    const f = log.freq[a] + (log.freq[b] - log.freq[a]) * (x - a);
    ph += 2 * Math.PI * h * (f - 50) / FB;
    if (i >= from && log.valid[Math.floor(i / FB)]) { re[i - from] = Math.cos(ph); im[i - from] = Math.sin(ph); }
  }
  return end - from;
}
function predictedHum(log, h) {
  const L = log.n * FB, re = new Float64Array(L), im = new Float64Array(L);
  predictedHumInto(log, h, re, im, 0);
  return { re, im };
}

// ---------- recording -> each hum line shifted to 0 Hz (match.py clip_line) ----------
const FIR = (() => {                                   // low-pass at 400 samples/s, cut-off 15 Hz, 201 taps (Hamming)
  const N = 201, fc = 15.0, fs = 400.0, h = new Float64Array(N); let s = 0;
  for (let i = 0; i < N; i++) {
    const m = i - (N - 1) / 2;
    h[i] = (m === 0 ? 2 * fc / fs : Math.sin(2 * Math.PI * fc / fs * m) / (Math.PI * m)) * (0.54 - 0.46 * Math.cos(2 * Math.PI * i / (N - 1)));
  }
  for (let i = 0; i < N; i++) s += h[i];
  for (let i = 0; i < N; i++) h[i] /= s;
  return h;
})();
// Line h (|f| <= 0.7h Hz around h x 50 Hz) at FB samples/s, and the noise power just outside it (smoothed over 1 s).
function clipLine(audio, h, notch) {
  const n1 = Math.floor(audio.length / 20);
  const cr = new Float64Array(160), ci = new Float64Array(160);   // 50h Hz at 8000/s repeats every 160 samples
  for (let m = 0; m < 160; m++) { const a = -2 * Math.PI * 50 * h * (m / FS); cr[m] = Math.cos(a); ci[m] = Math.sin(a); }
  const xr = new Float64Array(n1), xi = new Float64Array(n1);
  for (let k = 0, idx = 0; k < n1; k++) {                // mix down, then average 20 samples -> 400 /s
    let sr = 0, si = 0;
    for (let q = 0; q < 20; q++, idx++) { const a = audio[idx], m = idx % 160; sr += a * cr[m]; si += a * ci[m]; }
    xr[k] = sr / 20; xi[k] = si / 20;
  }
  const n2 = Math.floor(n1 / 10), half = (FIR.length - 1) / 2;
  const zr = new Float64Array(n2), zi = new Float64Array(n2);
  for (let k = 0; k < n2; k++) {                          // FIR low-pass ("same"), keep samples 5, 15, 25 ... -> 40 /s
    const c = 5 + 10 * k; let sr = 0, si = 0;
    for (let q = 0; q < FIR.length; q++) { const p = c + half - q; if (p >= 0 && p < n1) { sr += FIR[q] * xr[p]; si += FIR[q] * xi[p]; } }
    zr[k] = sr; zi[k] = si;
  }
  const L = n2, Z = dft(zr, zi, false), fz = fftfreq(L, 1 / 40);
  if (notch) {                                            // Windows comb at k x 99.80 Hz
    for (let k = 1; k < 9; k++) {
      const off = WINDOWS_NOTCH * k - 50 * h;
      if (Math.abs(off) < 0.7 * h) for (let q = 0; q < L; q++) if (Math.abs(fz[q] - off) < 0.03) { Z.re[q] = 0; Z.im[q] = 0; }
    }
  }
  const ir = new Float64Array(L), ii = new Float64Array(L), nr = new Float64Array(L), ni = new Float64Array(L);
  const lo = 0.7 * h + 0.5;
  for (let q = 0; q < L; q++) {
    const a = Math.abs(fz[q]);
    if (a <= 0.7 * h) { ir[q] = Z.re[q]; ii[q] = Z.im[q]; }
    if (a > lo && a <= lo + 4.0) { nr[q] = Z.re[q]; ni[q] = Z.im[q]; }
  }
  const zin = dft(ir, ii, true), nref = dft(nr, ni, true);
  const pw = new Float64Array(L);
  for (let q = 0; q < L; q++) pw[q] = nref.re[q] ** 2 + nref.im[q] ** 2;
  const ps = boxSame(pw, 40, 1 / 40);
  const n = Math.ceil(L / 2), re = new Float64Array(n), im = new Float64Array(n), p = new Float64Array(n);
  for (let q = 0; q < n; q++) { re[q] = zin.re[2 * q]; im[q] = zin.im[2 * q]; p[q] = ps[2 * q]; }   // 20 /s
  return { re, im, p, n };
}

// 1 / (how loud this moment is), as in match.py weights
function weights(zr, zi, p, floor = 0.3) {
  const n = zr.length, a2 = new Float64Array(n);
  for (let i = 0; i < n; i++) a2[i] = zr[i] * zr[i] + zi[i] * zi[i];
  const pin = boxSame(a2, FB, 1 / FB);
  const mpin = median(pin), mp = Math.max(median(p), 1e-30), q = new Float64Array(n);
  for (let i = 0; i < n; i++) q[i] = Math.max(pin[i], p[i] * mpin / mp);
  const fl = floor * median(q), w = new Float64Array(n);
  let s = 0;
  for (let i = 0; i < n; i++) { w[i] = 1.0 / Math.max(q[i], fl); s += w[i]; }
  const mean = s / n;
  for (let i = 0; i < n; i++) w[i] /= mean;
  return w;
}

// how clearly a steady line shows in band h, without the log (match.py line_snr)
function lineSnr(zr, zi, w, h) {
  const N = zr.length, ar = new Float64Array(N), ai = new Float64Array(N);
  for (let i = 0; i < N; i++) {
    const hn = 0.5 - 0.5 * Math.cos(2.0 * Math.PI * i / (N - 1)), sw = Math.sqrt(w[i]);
    ar[i] = zr[i] * sw * hn; ai[i] = zi[i] * sw * hn;
  }
  const F = dft(ar, ai, false), f = fftfreq(N, 1 / FB), S = [];
  for (let k = 0; k < N; k++) if (Math.abs(f[k]) <= 0.7 * h) S.push(F.re[k] ** 2 + F.im[k] ** 2);
  let mx = -Infinity;
  for (let i = 0; i < S.length; i++) { const v = (i > 0 ? S[i - 1] : 0) + S[i] + (i + 1 < S.length ? S[i + 1] : 0); if (v > mx) mx = v; }
  return mx / (median(S) / LN2 + 1e-30);
}

// log(I0(x) * exp(-x)), x >= 0 (Abramowitz & Stegun 9.8.1/9.8.2; same as match.py)
function logI0e(x) {
  if (x <= 3.75) {
    const t = (x / 3.75) ** 2;
    return Math.log(1 + t * (3.5156229 + t * (3.0899424 + t * (1.2067492 + t * (0.2659732 + t * (0.0360768 + t * 0.0045813)))))) - x;
  }
  const u = 3.75 / x;
  return Math.log(0.39894228 + u * (0.01328592 + u * (0.00225319 + u * (-0.00157565 + u * (0.00916281 + u * (-0.02057706 + u * (0.02635537 + u * (-0.01647633 + u * 0.00392377)))))))) - 0.5 * Math.log(x);
}
function rice(T, d) { const x = 2 * Math.sqrt(d * T); return logI0e(x) + x - d; }

// ---------- every start time: three scores (match.py LogModel, chunk_scores, score_curves) ----------
// The recording's lines are cut into ~60 s pieces once (prepare); each log is then scored against them.
function prepare(audio, notch) {
  const lines = {};
  for (const h of HS) lines[h] = clipLine(audio, h, notch);
  const N = Math.min(...HS.map(h => lines[h].n)), dur = N / FB;
  const nChunks = Math.max(1, roundHalfEven(dur / CHUNK_S));
  const edges = [];
  for (let i = 0; i < nChunks; i++) edges.push(Math.trunc(i * (N / nChunks)));
  edges.push(N);
  const chunks = [];
  for (let c = 0; c < nChunks; c++) {
    const a = edges[c], b = edges[c + 1], ch = { a, n: b - a, z: {}, w: {}, dl: {} };
    for (const h of HS) {
      const zr = lines[h].re.slice(a, b), zi = lines[h].im.slice(a, b), w = weights(zr, zi, lines[h].p.slice(a, b));
      ch.z[h] = { re: zr, im: zi }; ch.w[h] = w;
      ch.dl[h] = Math.min(Math.max(lineSnr(zr, zi, w, h) - 10.0, 1.0), 60.0);
    }
    chunks.push(ch);
  }
  return { lines, N, dur, chunks };
}

function scoreCurves(rec, log, onProgress) {
  const N = rec.N, nE = log.n * FB, nfft = pow2(nE + N), nLag = nE - N + 1;
  const total = { mix: new Float64Array(nLag), h2: new Float64Array(nLag), hw: new Float64Array(nLag) };
  // |E|^2 is the same for every line: 1 where the log is usable, else 0
  const E2r = new Float64Array(nfft), E2i = new Float64Array(nfft);
  for (let i = 0; i < nE; i++) E2r[i] = log.valid[Math.floor(i / FB)];
  fft(E2r, E2i, false);
  const ER = new Float64Array(nfft), EI = new Float64Array(nfft), Ar = new Float64Array(nfft), Ai = new Float64Array(nfft);
  const den = new Float64Array(nLag), t = new Float64Array(nLag), g = new Float64Array(nLag);
  const skip = rec.chunks.map(() => false), goodcov = rec.chunks.map(() => null);
  const m = HS.reduce((a, b) => a + b, 0) / HS.length;
  HS.forEach((h, hi) => {
    if (onProgress) onProgress(hi / HS.length, h);
    ER.fill(0); EI.fill(0);
    predictedHumInto(log, h, ER, EI, 0);
    fft(ER, EI, false);
    rec.chunks.forEach((ch, ci) => {
      if (skip[ci]) return;
      const n = ch.n, off = ch.a, w = ch.w[h], zr = ch.z[h].re, zi = ch.z[h].im, o = n - 1 + off;
      // den = sum of the weights over usable log at each start time
      Ar.fill(0); Ai.fill(0);
      for (let q = 0; q < n; q++) Ar[n - 1 - q] = w[q];
      fft(Ar, Ai, false);
      for (let q = 0; q < nfft; q++) { const r = E2r[q] * Ar[q] - E2i[q] * Ai[q]; Ai[q] = E2r[q] * Ai[q] + E2i[q] * Ar[q]; Ar[q] = r; }
      fft(Ar, Ai, true);
      for (let L = 0; L < nLag; L++) den[L] = Math.max(Ar[o + L], 1e-3 * n);
      if (h === HS[0]) {
        const gc = new Uint8Array(Math.ceil(nLag / 7)); let cnt = 0;
        for (let i = 0; i < gc.length; i++) { gc[i] = den[i * 7] > 0.7 * n ? 1 : 0; cnt += gc[i]; }
        if (cnt < 50) { skip[ci] = true; return; }
        goodcov[ci] = gc;
      }
      const gc = goodcov[ci];
      // cross-correlation of the weighted line with the prediction
      Ar.fill(0); Ai.fill(0);
      let ez = 0, sw = 0, sw2 = 0;
      for (let q = 0; q < n; q++) {
        Ar[n - 1 - q] = zr[q] * w[q]; Ai[n - 1 - q] = -zi[q] * w[q];          // conj(tmpl[::-1])
        ez += w[q] * (zr[q] * zr[q] + zi[q] * zi[q]); sw += w[q]; sw2 += w[q] * w[q];
      }
      fft(Ar, Ai, false);
      for (let q = 0; q < nfft; q++) { const r = ER[q] * Ar[q] - EI[q] * Ai[q]; Ai[q] = ER[q] * Ai[q] + EI[q] * Ar[q]; Ar[q] = r; }
      fft(Ar, Ai, true);
      const neff = (1.4 * h / FB) * sw * sw / sw2;
      for (let L = 0; L < nLag; L++) {
        const tt = (Ar[o + L] ** 2 + Ai[o + L] ** 2) / den[L];
        t[L] = tt;
        const rho2 = Math.min(tt / ez, 1 - 1e-6);
        g[L] = -neff * Math.log1p(-rho2);
      }
      const ts = [], gs = [];
      for (let i = 0; i < gc.length; i++) if (gc[i]) { ts.push(t[i * 7]); gs.push(g[i * 7]); }
      const tn = median(ts) / LN2, gn = Math.max(median(gs) / LN2, 1.0), dl = ch.dl[h], wh = h / m;
      const mix = total.mix, hw = total.hw, h2 = total.h2, l5 = Math.log(0.5);
      for (let L = 0; L < nLag; L++) {
        const T = t[L] / tn;
        mix[L] += logaddexp(l5, l5 + rice(T, dl));
        hw[L] += wh * (g[L] / gn);
        if (h === 2) h2[L] += T;
      }
    });
  });
  if (onProgress) onProgress(1, null);
  const k = Math.floor(nLag / FB), nDur = Math.ceil(rec.dur);
  const kk = Math.min(k, log.n - nDur + 1);
  const ok = new Uint8Array(kk);
  let run = 0;
  for (let i = 0; i < nDur && i < log.n; i++) run += log.valid[i];
  for (let i = 0; i < kk; i++) { ok[i] = run / nDur >= 0.7 ? 1 : 0; if (i + nDur < log.n) run += log.valid[i + nDur] - log.valid[i]; }
  const out = { ok, k: kk, t0: log.s0 };
  for (const c of COMBS) {
    const A = total[c], S = new Float64Array(kk), sub = new Uint8Array(kk);
    for (let i = 0; i < kk; i++) {
      let b = 0; for (let q = 1; q < FB; q++) if (A[i * FB + q] > A[i * FB + b]) b = q;
      S[i] = ok[i] ? A[i * FB + b] : -Infinity; sub[i] = b;
    }
    out[c] = S; out[c + '_sub'] = sub;
  }
  return out;
}

// ---------- how sure: blind search (match.py top_peaks, isolation_logp, blind) ----------
function topPeaks(S, m, gap = PEAK_GAP) {
  const n = S.length, Sf = new Float64Array(n);
  for (let i = 0; i < n; i++) Sf[i] = isFinite(S[i]) ? S[i] : -1e300;
  const cand = [];
  for (let i = 0; i < n; i++) {
    if (!isFinite(S[i])) continue;
    let mx = -1e300;
    for (let j = Math.max(0, i - gap); j <= Math.min(n - 1, i + gap); j++) if (Sf[j] > mx) mx = Sf[j];
    if (Sf[i] === mx) cand.push(i);
  }
  cand.sort((a, b) => Sf[b] - Sf[a]);                    // stable, like argsort(kind="stable")
  const taken = [];
  for (const c of cand) {
    if (taken.every(t => Math.abs(c - t) > gap)) { taken.push(c); if (taken.length >= m) break; }
  }
  return { vals: taken.map(i => Sf[i]), pos: taken };
}

function isolationLogp(vals, m = N_PEAKS - 1) {
  m = Math.min(m, vals.length - 1);
  if (m < 8) return 0.0;
  let s = 0;
  for (let i = 2; i <= m; i++) s += i * (vals[i - 1] - vals[i]);
  const beta = s / (m - 1) + 1e-12, n = m - 1;
  return n * Math.log10(1 + (vals[0] - vals[1]) / (n * beta));
}

function blind(C) {
  let best = null;
  for (const c of COMBS) {
    const { vals, pos } = topPeaks(C[c], N_PEAKS);
    if (!pos.length) continue;
    const lp = isolationLogp(vals) - Math.log10(COMBS.length), b = pos[0];
    const t = C.t0 + b + C[c + '_sub'][b] / FB;
    if (best === null || lp > best.logp) {
      best = { logp: lp, start: t, comb: c, score: vals[0],
        second: pos.length > 1 ? C.t0 + pos[1] : null, secondScore: vals.length > 1 ? vals[1] : NaN };
    }
  }
  return best;
}

// ---------- how sure: claimed time (match.py _gpd_fit, tail_logp, claimed) ----------
function gpdFit(ex) {
  ex = Float64Array.from(ex).sort();
  const n = ex.length;
  let b0 = 0, b1 = 0;
  for (let i = 0; i < n; i++) { b0 += ex[i]; b1 += ex[i] * i / (n - 1); }
  b0 /= n; b1 /= n;
  const den = b0 - 2 * b1;
  if (den <= 1e-12) return [0.0, Math.max(b0, 1e-9)];
  const k = b0 / den - 2;
  return [Math.min(Math.max(-k, -0.5), 0.5), Math.max(2 * b0 * b1 / den, 1e-9)];
}

function tailLogp(nullPeaks, nullSeconds, x, nSearch, nExc = 100) {
  const pk = Float64Array.from(nullPeaks).sort().reverse();
  nExc = Math.min(nExc, pk.length - 1);
  if (nExc < 10) return 0.0;
  const u = pk[nExc];
  let lam;
  if (x <= u) {
    let c = 0; for (const v of pk) if (v >= x) c++;
    lam = c / nullSeconds;
  } else {
    const ex = []; for (let i = 0; i < nExc; i++) ex.push(pk[i] - u);
    const [xi, sig] = gpdFit(ex), y = x - u;
    let ls;
    if (Math.abs(xi) < 1e-6) ls = -y / sig;
    else { const zz = 1 + xi * y / sig; ls = zz <= 0 ? -Infinity : -Math.log(zz) / xi; }
    lam = nExc / nullSeconds * Math.exp(ls);
  }
  const mu = lam * nSearch;
  if (mu > 1e-6) return -Math.log10(Math.max(-Math.expm1(-mu), 1e-300));
  return -Math.log10(Math.max(mu, 1e-300));
}

const countFinite = (S, a = 0, b = S.length) => { let c = 0; for (let i = Math.max(0, a); i < Math.min(S.length, b); i++) if (isFinite(S[i])) c++; return c; };

function claimed(C, tClaim, W, others) {
  let best = null, nullMax = 0, covered = false;
  for (const c of COMBS) {
    const S = C[c], ctr = roundHalfEven(tClaim - C.t0);
    const lo = Math.max(0, ctr - W), hi = Math.min(S.length, ctr + W + 1);
    if (hi <= lo) continue;
    let b = -1;
    for (let i = lo; i < hi; i++) if (isFinite(S[i]) && (b < 0 || S[i] > S[b])) b = i;
    if (b < 0) continue;
    covered = true;
    const { vals, pos } = topPeaks(S, 1500), nul = [];
    pos.forEach((p, i) => { if (p < lo - 60 || p > hi + 60) nul.push(vals[i]); });
    let nNull = countFinite(S) - countFinite(S, lo - 60, hi + 60);
    for (const O of others) { for (const v of topPeaks(O[c], 1500).vals) nul.push(v); nNull += countFinite(O[c]); }
    nullMax = Math.max(nullMax, nNull);
    if (nNull < MIN_NULL_S) continue;
    const lp = tailLogp(nul, nNull, S[b], countFinite(S, lo, hi)) - Math.log10(COMBS.length);
    if (best === null || lp > best.logp) best = { logp: lp, start: C.t0 + b + C[c + '_sub'][b] / FB, comb: c, score: S[b] };
  }
  return { best, nullSeconds: nullMax, covered };
}

const tier = logp => { for (const [lim, name] of VERDICTS) if (logp >= lim) return name; return 'NO MATCH'; };

// ---------- which hum lines carry it, and how much of each follows the grid, per 30 s (match.py hum_lock, display only) ----------
function humLock(rec, log, start) {
  const lag = roundHalfEven((start - log.s0) * FB), N = rec.N, B = 30 * FB, tr = [], used = [];
  const er = new Float64Array(N), ei = new Float64Array(N);
  for (const h of HS) {
    const z = rec.lines[h];
    er.fill(0); ei.fill(0);
    if (lag < 0 || predictedHumInto(log, h, er, ei, lag) < N) continue;
    const v = [];
    for (let i = 0; i < N - FB; i += B) {
      let dr = 0, di = 0, en = 0;
      const e = Math.min(N, i + B);
      for (let q = i; q < e; q++) {
        const r = z.re[q], m = z.im[q];
        dr += r * er[q] + m * ei[q]; di += r * ei[q] - m * er[q]; en += r * r + m * m;   // vdot(z, E) = sum conj(z) * E
      }
      v.push((dr * dr + di * di) / ((e - i) * (en + 1e-20)));
    }
    tr.push(v);
    if (v.reduce((a, b) => a + b, 0) / v.length > 0.05) used.push(50 * h);
  }
  if (!tr.length) return { used, trace: [] };
  const n = Math.min(...tr.map(v => v.length)), trace = [];
  for (let i = 0; i < n; i++) trace.push(Math.max(...tr.map(v => v[i])));
  return { used, trace };
}

// ---------- the whole check (match.py main) ----------
function run(msg, post) {
  post = post || (() => {});
  const claim = msg.claim == null ? null : +msg.claim, W = Math.round(msg.window || 300);
  const others = claim == null ? [] : (msg.otherCsvs || []);
  const nLogs = 1 + others.length;
  post({ type: 'progress', stage: 'log', p: 0 });
  const log = loadLog(msg.csv, msg.from, msg.to);
  let usableS = 0; for (let i = 0; i < log.n; i++) usableS += log.valid[i];
  const audio = msg.audio, dur0 = audio.length / FS;
  if (dur0 < 8) throw new Error('Too short: GridPrint needs at least 8 seconds of sound.');
  if (dur0 > log.n - 10) throw new Error('The recording is longer than the station log we have for it. Widen the window.');
  post({ type: 'progress', stage: 'prepare', p: 0.02 });
  const rec = prepare(audio, msg.notch !== false);
  const prog = i => (p, h) => post({ type: 'progress', stage: 'search', p: 0.04 + 0.94 * (i + p) / nLogs, h, log: i, logs: nLogs });
  const C = scoreCurves(rec, log, prog(0));
  let okSum = 0; for (let i = 0; i < C.k; i++) okSum += C.ok[i];
  if (okSum < 60) throw new Error('Less than a minute of usable station log covers a recording this long. Pick a time when the station was on the real grid.');
  const B = blind(C), enough = okSum >= MIN_LOG_S;
  const res = {
    mode: claim == null ? 'blind' : 'claim', duration: rec.dur, logStart: log.s0, logSeconds: log.n, usable: usableS / log.n,
    blind: { start: B.start, logp: B.logp, tier: enough ? tier(B.logp) : 'NO VERDICT', enough, comb: B.comb },
    strength: B.score, secondStart: B.second, secondStrength: B.secondScore,
  };
  let start = B.start, comb = B.comb;
  if (claim != null) {
    const O = [];
    others.forEach((csv, i) => {
      let l2 = null;
      try { l2 = loadLog(csv, null, null); } catch (e) { l2 = null; }
      if (l2 && l2.n * FB > rec.lines[HS[0]].n + FB) O.push(scoreCurves(rec, l2, prog(i + 1)));
    });
    const R = claimed(C, claim, W, O);
    res.claim = claim; res.window = W; res.otherDays = O.length; res.nullSeconds = R.nullSeconds; res.claimCovered = R.covered;
    if (!R.best) {
      res.verdict = "CAN'T CHECK"; res.logp = null;
    } else {
      let v = tier(R.best.logp);
      const elsewhere = Math.abs(B.start - claim) > W + 30;
      if ((v === 'MATCH' || v === 'LIKELY') && elsewhere && enough && B.logp >= 3) v = 'CONFLICT';
      else if (v === 'NO MATCH' && elsewhere && enough && B.logp >= 3) v = 'CLAIM CONTRADICTED';
      else if (v === 'NO MATCH') v = 'NO EVIDENCE';
      res.verdict = v; res.logp = R.best.logp; res.start = R.best.start; res.score = R.best.score;
      start = R.best.start; comb = R.best.comb;
    }
  } else {
    res.verdict = enough ? tier(B.logp) : 'NO VERDICT';
    res.logp = enough ? B.logp : null;
    res.start = B.start; res.score = B.score;
  }
  res.comb = comb;
  const hl = humLock(rec, log, start);
  res.used = hl.used; res.trace = hl.trace; res.traceStep = 30;
  res.lock = hl.trace.length ? hl.trace.reduce((a, b) => a + b, 0) / hl.trace.length : 0;
  res.chance = res.logp == null ? NaN : Math.pow(10, -Math.max(res.logp, 0));
  // the score curve of the weighting that decided, shrunk to at most 1200 points for the chart
  const S = C[comb], k = S.length;
  let lo = Infinity; for (let i = 0; i < k; i++) if (isFinite(S[i]) && S[i] < lo) lo = S[i];
  if (!isFinite(lo)) lo = 0;
  const pts = Math.min(1200, k), curve = [];
  for (let i = 0; i < pts; i++) {
    const a = Math.floor(i * k / pts), b = Math.max(a + 1, Math.floor((i + 1) * k / pts));
    let m = -Infinity; for (let q = a; q < b; q++) m = Math.max(m, S[q]);
    curve.push(+(isFinite(m) ? m : lo).toFixed(2));
  }
  res.curve = curve; res.curveSeconds = k; res.curveLo = lo;
  res.curveAt = isFinite(S[Math.round(start - log.s0)]) ? S[Math.round(start - log.s0)] : lo;
  return res;
}

if (typeof self !== 'undefined' && typeof importScripts === 'function') {
  self.onmessage = e => {
    try { const result = run(e.data, m => self.postMessage(m)); self.postMessage({ type: 'done', result }); }
    catch (err) { self.postMessage({ type: 'error', message: err && err.message ? err.message : String(err) }); }
  };
}
if (typeof module !== 'undefined') module.exports = { run, loadLog, clipLine, predictedHum, fft, dft, prepare, scoreCurves, blind, claimed, topPeaks, tailLogp, isolationLogp };
'''
APP_PAGE = (EXPLORER_HTML.replace("__BASE_CSS__", BASE_CSS).replace("__PREFIX__", PREFIX).replace("__UPLOT_CDN__", UPLOT_CDN)
            .replace("__UPLOT_CSS_SRI__", UPLOT_CSS_SRI).replace("__UPLOT_JS_SRI__", UPLOT_JS_SRI))


CHECK_PAGE = CHECK_HTML.replace("__BASE_CSS__", BASE_CSS).replace("__PREFIX__", PREFIX)


APP_JS = r"""
'use strict';
(async function(){
if(!window.uPlot){ await new Promise(res=>{const s=document.createElement('script');s.src='static/uplot.js';s.onload=res;s.onerror=res;document.head.appendChild(s);});
  const l=document.createElement('link');l.rel='stylesheet';l.href='static/uplot.css';document.head.appendChild(l); }
const PKT=5*3600, $=id=>document.getElementById(id), base=location.pathname.replace(/\/explorer\/?$/,'').replace(/\/$/,'');
let full=null, detOpen=true, sliding=false;
let me={}, station='', win={mode:'live',from:0,to:0}, view=null, plot=null, data=null, liveTimer=null, refetchT=null, seq=0;
const pad=n=>String(n).padStart(2,'0'), now=()=>Date.now()/1000, pk=t=>new Date((t+PKT)*1000);
const fmtT=(t,sec=true)=>{const d=pk(t);return pad(d.getUTCHours())+':'+pad(d.getUTCMinutes())+(sec?':'+pad(d.getUTCSeconds()):'')};
const fmtD=t=>{const d=pk(t);return d.getUTCFullYear()+'-'+pad(d.getUTCMonth()+1)+'-'+pad(d.getUTCDate())};
const fmtDT=t=>fmtD(t)+' '+fmtT(t,false), toInput=t=>fmtD(t)+'T'+fmtT(t,false);
const fromInput=v=>{if(!v)return null;const[d,h='00:00']=v.split('T');const[Y,M,D]=d.split('-').map(Number);const[hh,mm]=h.split(':').map(Number);return Date.UTC(Y,M-1,D,hh,mm)/1000-PKT};
const dayStart=t=>{const d=pk(t);return Date.UTC(d.getUTCFullYear(),d.getUTCMonth(),d.getUTCDate())/1000-PKT};
const GAPTXT={backup:['Blackout: backup ran out','The station was on the inverter, then everything went dark: no power at all, so the station could not measure or send anything.'],
  outage:['Power cut, station unpowered','The mains went off and the station lost power too, so there are no readings.'],
  ok:['No data received','The station sent nothing: it was switched off, unplugged, or lost power and internet together.']};
const gapAt=(d,t)=>(d.gaps||[]).find(g=>t>=g[0]&&t<=g[1]);
const dur=s=>{s=Math.round(s);if(s<60)return s+' s';if(s<3600)return Math.floor(s/60)+' min '+(s%60)+' s';return Math.floor(s/3600)+' h '+Math.round(s%3600/60)+' min'};
const fmt12=t=>{const d=pk(t);let h=d.getUTCHours();const ap=h<12?'AM':'PM';h=h%12||12;return h+':'+pad(d.getUTCMinutes())+':'+pad(d.getUTCSeconds())+' '+ap};
const fmt12s=t=>{const d=pk(t);let h=d.getUTCHours();const ap=h<12?'AM':'PM';h=h%12||12;return h+':'+pad(d.getUTCMinutes())+' '+ap};
const diag=p=>p==null?['–','No sensor check (older firmware)']:p>=90?['Sensor fault','Pin D2 stuck LOW: problem on the sensor output side (PC817 or pull-up wiring). Probably not a real power cut.']
  :p<=10?['Power cut','Pin D2 stuck HIGH: no mains signal reached the sensor (real power cut, or transformer side unplugged).']:['Loose wire / noise','Pin D2 flickering: loose connection or electrical noise.'];
const rangeLabel=(a,b)=>fmtDT(a)+' → '+(fmtD(a)===fmtD(b)?fmtT(b,false):fmtDT(b));
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const msg=t=>{const m=$('msg');m.textContent=t;m.style.display=t?'flex':'none'};
async function api(url,opt={}){const r=await fetch(url,Object.assign({cache:'no-store',credentials:'same-origin'},opt));
  if(r.status===401){location.href=base+'/login';throw new Error('login')} return r}
const getJSON=u=>api(u).then(r=>r.json());
const postJSON=(u,b)=>api(u,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF':me.csrf},body:JSON.stringify(b)}).then(async r=>({ok:r.ok,body:await r.json()}));

function setWindow(mode,from,to){
  win={mode,from,to}; view=null;
  document.querySelectorAll('#presets button').forEach(b=>b.classList.toggle('on',b.dataset.p===mode));
  $('day').value=fmtD(from); $('from').value=toInput(from); $('to').value=toInput(to);
  clearInterval(liveTimer); liveTimer=null;
  if(mode==='live') liveTimer=setInterval(()=>{ if(view) return; const t=now(); win.from=t-900; win.to=t; load(win.from,win.to,true); },5000);
  load(from,to);
}
function preset(p){const t=now();
  if(p==='live') return setWindow('live',t-900,t);
  if(p==='today') return setWindow('today',dayStart(t),t);
  if(p==='yesterday'){const s=dayStart(t)-86400;return setWindow('yesterday',s,s+86400)}
  setWindow(p,t-(+p),t)}
const apiRange=(a,b)=>`${base}/api/range?station=${encodeURIComponent(station)}&from=${a}&to=${b}&points=${Math.round(($('chart').clientWidth||900)*1.5)}`;

async function load(from,to,quiet){
  if(!station) return;
  const id=++seq; if(!quiet) msg('Loading…');
  let r; try{ r=await getJSON(apiRange(from,to)) }catch(e){ return msg('Could not reach the server') }
  if(id!==seq) return;
  data=r; full=r; msg(r.t.length?'':'No readings in this range');
  if(plot&&quiet){plot.setData([r.t,r.mean,r.min,r.max],false);plot.setScale('x',{min:from,max:to})} else draw(from,to);
  fillPanels(from,to);
}
async function refine(a,b){const id=++seq;const r=await getJSON(apiRange(a,b)).catch(()=>null);
  if(!r||id!==seq||sliding) return; data=r; plot.setData([r.t,r.mean,r.min,r.max],false); plot.redraw(); fillPanels(a,b)}

// keep every zoom inside the loaded window and never narrower than one minute, so the graph can't get lost
function clampRange(a,b){
  const W0=win.from, W1=win.to, full=Math.max(1,W1-W0), minS=Math.min(60,full);
  const s=Math.max(minS,Math.min(full,b-a)), m=(a+b)/2; let x=m-s/2, y=m+s/2;
  if(x<W0){x=W0;y=W0+s} if(y>W1){y=W1;x=W1-s} return [x,y];
}
function zoomBy(f){ if(!plot) return; const a=plot.scales.x.min,b=plot.scales.x.max,m=(a+b)/2,h=(b-a)*f/2;
  const c=clampRange(m-h,m+h); plot.setScale('x',{min:c[0],max:c[1]}) }

function details(i){
  const d=data; if(!detOpen) return;
  if(i==null||!d||d.t[i]==null){return}
  const t=d.t[i], m=d.mean[i], lo=d.min[i], hi=d.max[i], o=d.out[i], g=d.gl[i];
  const rows=[['Date',fmtD(t)],['Time (PKT)',fmt12(t)],
    ['Frequency',m==null?'no grid signal':m.toFixed(4)+' Hz'],
    ['Offset from 50 Hz',m==null?'–':(m>=50?'+':'')+((m-50)*1000).toFixed(1)+' mHz']];
  if(d.bucket>1&&m!=null) rows.push(['Range in this point',lo.toFixed(4)+' – '+hi.toFixed(4)+' Hz'],['Point covers',dur(d.bucket)]);
  rows.push(['Outage',o>0?(o*100).toFixed(0)+' % of this point':'none'],['Glitch seconds',g||0]);
  if((o>0||g>0)&&d.d2&&d.d2[i]!=null) rows.push(['Sensor check',diag(d.d2[i])[1]+' (D2 low '+d.d2[i]+' % of the time)']);
  $('detBody').innerHTML=rows.map(r=>`<div class="row"><span>${esc(r[0])}</span><span>${esc(r[1])}</span></div>`).join('');
}
function tipPlugin(){
  const tip=$('tip');
  return {hooks:{setCursor:[u=>{
    const i=u.cursor.idx, d=data;
    if(!d||u.cursor.left<0){tip.style.display='none';return}
    const gp=gapAt(d,u.posToVal(u.cursor.left,'x'));
    if(!gp&&(i==null||d.t[i]==null)){tip.style.display='none';return}
    const t=gp?gp[0]:d.t[i], m=gp?null:d.mean[i];
    const onBk=(d.backup||[]).some(b=>t>=b[0]-d.bucket&&t<=b[1]);
    if(gp){tip.innerHTML=`<div class="tt">${fmt12(gp[0])} to ${gp[3]?'now':fmt12(gp[1])}</div><b style="color:#9aa7c2">${GAPTXT[gp[2]][0]}</b><div class="tt">${dur(gp[1]-gp[0])} with no readings</div>`;
      tip.style.display='block'; const L=u.over.offsetLeft+u.cursor.left, T=u.over.offsetTop+u.cursor.top, W=tip.offsetWidth, H=tip.offsetHeight, cw=$('chart').clientWidth;
      let x=L+14; if(x+W>cw-4) x=L-W-14; tip.style.left=Math.max(4,x)+'px'; tip.style.top=Math.max(4,T-H-12)+'px'; return}
    tip.innerHTML=`<div class="tt">${fmt12(t)}</div>`+(m!=null?`<b${onBk?' style="color:#a493ff"':''}>${m.toFixed(3)} Hz</b>`:`<b style="color:var(--bad)">no signal</b>`)+(onBk?'<div class="tt">inverter, not the grid</div>':'');
    tip.style.display='block'; details(i);
    const L=u.over.offsetLeft+u.valToPos(t,'x'), T=u.over.offsetTop+(m!=null?u.valToPos(m,'y'):u.cursor.top);
    const W=tip.offsetWidth, H=tip.offsetHeight, cw=$('chart').clientWidth;
    let x=L+14; if(x+W>cw-4) x=L-W-14; tip.style.left=Math.max(4,x)+'px';
    tip.style.top=Math.max(4,T-H-12)+'px';
  }]}};
}

// ---- horizontal range slider: the track is the whole loaded window, the orange box is what the graph shows
function syncSlider(){
  const span=win.to-win.from; if(!plot||span<=0) return;
  const a=Math.max(win.from,plot.scales.x.min), b=Math.min(win.to,plot.scales.x.max);
  const W=$('slider').clientWidth;
  $('slWin').style.left=((a-win.from)/span*W)+'px'; $('slWin').style.width=Math.max(14,(b-a)/span*W)+'px';
  $('slA').textContent=fmt12s(win.from); $('slB').textContent=fmt12s(win.to);
}
function initSlider(){
  const box=$('slWin'), sl=$('slider'); let mode=null, x0=0, a0=0, b0=0;
  const down=(e,m)=>{e.preventDefault();e.stopPropagation();if(!plot)return;mode=m;x0=e.clientX;a0=plot.scales.x.min;b0=plot.scales.x.max;
    sliding=true; if(full&&data!==full){data=full;plot.setData([full.t,full.mean,full.min,full.max],false)}
    window.addEventListener('pointermove',move);window.addEventListener('pointerup',up,{once:true})};
  const move=e=>{const span=win.to-win.from, dv=(e.clientX-x0)/sl.clientWidth*span, minW=Math.max(15,span*0.005);
    let a=a0,b=b0;
    if(mode==='pan'){const w=b0-a0;a=Math.min(Math.max(win.from,a0+dv),win.to-w);b=a+w}
    else if(mode==='L'){a=Math.min(Math.max(win.from,a0+dv),b0-minW)}
    else if(mode==='R'){b=Math.max(Math.min(win.to,b0+dv),a0+minW)}
    plot.setScale('x',{min:a,max:b})};
  const up=()=>{window.removeEventListener('pointermove',move);mode=null;sliding=false;
    if(view) {clearTimeout(refetchT);refetchT=setTimeout(()=>refine(view.from,view.to),50)}};
  box.addEventListener('pointerdown',e=>down(e,'pan'));
  $('slL').addEventListener('pointerdown',e=>down(e,'L'));
  $('slR').addEventListener('pointerdown',e=>down(e,'R'));
  sl.addEventListener('pointerdown',e=>{if(e.target!==sl&&e.target!==$('slTrack'))return;if(!plot)return;   // click the track: jump there
    const span=win.to-win.from, w=plot.scales.x.max-plot.scales.x.min, r=sl.getBoundingClientRect();
    const c=win.from+(e.clientX-r.left)/r.width*span; let a=Math.min(Math.max(win.from,c-w/2),win.to-w);
    if(full&&data!==full){data=full;plot.setData([full.t,full.mean,full.min,full.max],false)}
    plot.setScale('x',{min:a,max:a+w})});
  window.addEventListener('resize',syncSlider);
}
function setDetails(open){detOpen=open;$('details').style.display=open?'':'none';$('detBtn').style.display=open?'none':'';
  try{localStorage.setItem('gp_details',open?'1':'0')}catch(e){}}

function draw(from,to){
  const el=$('chart'); if(plot){plot.destroy();plot=null}
  const fmtHz=(u,v)=>v==null?'–':v.toFixed(4)+' Hz';
  plot=new uPlot({
    width:el.clientWidth-12, height:Math.max(360,Math.min(540,innerHeight*0.52)), plugins:[tipPlugin()],
    tzDate:ts=>uPlot.tzDate(new Date(ts*1e3),'Asia/Karachi'),
    legend:{show:false},
    cursor:{sync:{key:'gp'},drag:{x:true,y:false,setScale:true},points:{size:9,fill:'#F2A23A',stroke:'#fff',width:1.5}},
    scales:{x:{time:true,min:from,max:to},y:{range:(u,mn,mx)=>{if(mn==null)return[49.5,50.5];const p=Math.max(0.01,(mx-mn)*0.12);return[mn-p,mx+p]}}},
    axes:[{stroke:'#8d8b84',grid:{stroke:'#1E2A44'},ticks:{stroke:'#2A3A5C'}},
          {stroke:'#8d8b84',grid:{stroke:'#1E2A44'},ticks:{stroke:'#2A3A5C'},size:64,values:(u,v)=>v.map(x=>x.toFixed(3))}],
    series:[{label:'Time (PKT)',value:(u,v)=>v==null?'–':fmtD(v)+' '+fmtT(v)},
            {label:'Frequency',stroke:'#F2A23A',width:1.6,value:fmtHz},
            {label:'Min',stroke:'rgba(242,162,58,.3)',width:0,value:fmtHz,points:{show:false}},
            {label:'Max',stroke:'rgba(242,162,58,.3)',width:0,value:fmtHz,points:{show:false}}],
    bands:[{series:[3,2],fill:'rgba(242,162,58,.16)'}],
    hooks:{
      drawClear:[u=>{const d=data;if(!d||!d.t.length)return;
        const ctx=u.ctx,{top,height}=u.bbox,x0=u.valToPos(d.t[0],'x',true),bw=Math.max(1.5,u.valToPos(d.t[0]+d.bucket,'x',true)-x0),tick=8*devicePixelRatio;
        ctx.save();
        for(const b of (d.backup||[])){const xa=u.valToPos(b[0],'x',true),xb=u.valToPos(b[1],'x',true);
          ctx.fillStyle='rgba(164,147,255,.13)';ctx.fillRect(xa,top,Math.max(2,xb-xa),height);
          ctx.fillStyle='rgba(164,147,255,.8)';ctx.fillRect(xa,top,Math.max(1,devicePixelRatio),height);
          ctx.font=`${11*devicePixelRatio}px system-ui`;const lb=b[3]?'on backup power':'backup power';
          if(xb-xa>ctx.measureText(lb).width+12*devicePixelRatio) ctx.fillText(lb,xa+6*devicePixelRatio,top+14*devicePixelRatio)}
        for(const g of (d.gaps||[])){const xa=u.valToPos(g[0],'x',true),xb=u.valToPos(g[1],'x',true),w=Math.max(2,xb-xa),dpr=devicePixelRatio;
          ctx.save();ctx.beginPath();ctx.rect(xa,top,w,height);ctx.clip();
          ctx.fillStyle='rgba(4,8,16,.55)';ctx.fillRect(xa,top,w,height);
          ctx.strokeStyle='rgba(132,148,178,.22)';ctx.lineWidth=dpr;ctx.beginPath();
          for(let x=xa-height;x<xb;x+=9*dpr){ctx.moveTo(x,top+height);ctx.lineTo(x+height,top)} ctx.stroke();ctx.restore();
          ctx.fillStyle='rgba(132,148,178,.7)';ctx.fillRect(xa,top,Math.max(1,dpr),height);ctx.fillRect(xb-Math.max(1,dpr),top,Math.max(1,dpr),height);
          ctx.font=`600 ${11*dpr}px system-ui`;ctx.fillStyle='#b6c1d8';const lb=g[2]==='backup'?'blackout · no data':g[3]?'offline now · no data':'no data';
          if(w>ctx.measureText(lb).width+12*dpr) ctx.fillText(lb,xa+6*dpr,top+30*dpr)}
        for(let i=0;i<d.t.length;i++){
          if(d.out[i]>0){ctx.fillStyle=`rgba(229,72,77,${0.18+0.4*d.out[i]})`;ctx.fillRect(u.valToPos(d.t[i],'x',true),top,bw,height)}
          if(d.gl[i]>0){ctx.fillStyle='#f0b429';ctx.fillRect(u.valToPos(d.t[i],'x',true),top+height-tick,Math.max(1.5,bw*0.7),tick)}}
        ctx.restore()}],
      setScale:[(u,key)=>{if(key!=='x')return;const a=u.scales.x.min,b=u.scales.x.max;
        const c=clampRange(a,b); if(Math.abs(c[0]-a)>0.5||Math.abs(c[1]-b)>0.5){setTimeout(()=>u.setScale('x',{min:c[0],max:c[1]}),0);return}
        syncSlider(); if(hplot) hplot.setScale('x',{min:a,max:b}); if(vplot) vplot.setScale('x',{min:a,max:b});
        if(Math.abs(a-win.from)<1&&Math.abs(b-win.to)<1){view=null;return}
        view={from:a,to:b};$('cRange').textContent=rangeLabel(a,b);
        if(sliding) return; clearTimeout(refetchT);refetchT=setTimeout(()=>refine(a,b),350)}]
    }
  },[data.t,data.mean,data.min,data.max],el);
  el.appendChild($('msg')); el.appendChild($('tip')); syncSlider();
  plot.over.addEventListener('mouseleave',()=>{$('tip').style.display='none'});
  plot.over.addEventListener('dblclick',()=>{view=null;load(win.from,win.to)});
  // gentle wheel: deltas are gathered and applied once per frame, zoom is proportional and capped,
  // sideways scroll (or Shift+scroll) moves along the timeline instead of zooming
  let wz=0, wp=0, wx=null, wRaf=0;
  plot.over.addEventListener('wheel',e=>{e.preventDefault();
    const k=e.deltaMode===1?33:e.deltaMode===2?400:1;
    if(e.shiftKey||Math.abs(e.deltaX)>Math.abs(e.deltaY)) wp+=(e.shiftKey?e.deltaY:e.deltaX)*k; else wz+=e.deltaY*k;
    wx=plot.posToVal(e.offsetX,'x');
    if(!wRaf) wRaf=requestAnimationFrame(()=>{wRaf=0; const u=plot,a=u.scales.x.min,b=u.scales.x.max,span=b-a;
      if(wp&&Math.abs(wp)>=Math.abs(wz)){const c=clampRange(a+wp*span*0.0008,b+wp*span*0.0008); u.setScale('x',{min:c[0],max:c[1]})}
      else if(wz){const f=Math.exp(Math.max(-120,Math.min(120,wz))*0.0011);   // at most ~14 % per frame
        const c=clampRange(wx-(wx-a)*f, wx+(b-wx)*f); u.setScale('x',{min:c[0],max:c[1]})}
      wz=0; wp=0});
  },{passive:false});
}

// ---- power quality: THD and the 3rd/5th/7th harmonics, on the same time window as the frequency graph
let hplot=null;
const HSER=[['thd','THD','#ECE8DF',2.2],['h3','3rd (150 Hz)','#5EC8E5',1.4],['h5','5th (250 Hz)','#7BD389',1.4],['h7','7th (350 Hz)','#F07AA0',1.4]];
function harmUpdate(){
  const h=data&&data.harm, el=$('hchart'), st=$('pqStats'); if(!el) return;
  if(!h||!h.t.length){ if(hplot){hplot.destroy();hplot=null}
    el.innerHTML='<div class="sub pqempty">No harmonics in this range. Stations running firmware v2.0 with the voltage divider on D34 send them every 10 seconds.</div>'; st.innerHTML=''; return }
  const s=h.stats, f2=v=>v.toFixed(2)+' %';
  st.innerHTML=[['THD average',f2(s.thd_mean)],['THD worst',f2(s.thd_max)+' at '+fmtT(s.thd_max_t)],['Below this 95 % of the time',f2(s.thd_p95)],
    ['3rd · 5th · 7th average',s.h3.toFixed(2)+' · '+s.h5.toFixed(2)+' · '+s.h7.toFixed(2)+' %'],['Measurements',s.n.toLocaleString()+' (every 10 s)'+(s.ups_n?', not counting '+s.ups_n+' during load-shedding (UPS output)':'')]]
    .map(r=>`<div class="kv"><span>${esc(r[0])}</span><b>${esc(r[1])}</b></div>`).join('');
  const D=[h.t].concat(HSER.map(x=>h[x[0]]));
  const xs=plot?{min:plot.scales.x.min,max:plot.scales.x.max}:{min:win.from,max:win.to};
  if(hplot){hplot.setData(D,false);hplot.setScale('x',xs);return}
  el.innerHTML='';
  const pct=(u,v)=>v==null?'–':v.toFixed(2)+' %';
  hplot=new uPlot({width:el.clientWidth||900,height:230,
    tzDate:ts=>uPlot.tzDate(new Date(ts*1e3),'Asia/Karachi'),
    cursor:{sync:{key:'gp'},drag:{x:false,y:false},points:{size:7,stroke:'#0A1120',width:1.5}},
    legend:{show:true,live:true},
    scales:{x:{time:true,min:xs.min,max:xs.max},y:{range:(u,mn,mx)=>[0,Math.max(6,(mx||0)*1.15)]}},
    axes:[{stroke:'#8d8b84',grid:{stroke:'#1E2A44'},ticks:{stroke:'#2A3A5C'}},
          {stroke:'#8d8b84',grid:{stroke:'#1E2A44'},ticks:{stroke:'#2A3A5C'},size:52,values:(u,v)=>v.map(x=>x+' %')}],
    series:[{label:'Time (PKT)',value:(u,v)=>v==null?'–':fmtD(v)+' '+fmtT(v)}].concat(HSER.map(x=>({label:x[1],stroke:x[2],width:x[3],value:pct}))),
    hooks:{drawClear:[u=>{const ctx=u.ctx,{left,width}=u.bbox,dpr=devicePixelRatio;ctx.save();ctx.setLineDash([4*dpr,4*dpr]);ctx.lineWidth=dpr;
      ctx.font=`${11*dpr}px system-ui`;
      for(const [v,c,lb] of [[5,'rgba(240,180,41,.55)','5 % healthy'],[8,'rgba(229,72,77,.6)','8 % limit']]){
        const y=u.valToPos(v,'y',true); if(y<u.bbox.top) continue;
        ctx.strokeStyle=c;ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(left+width,y);ctx.stroke();
        ctx.fillStyle=c;ctx.fillText(lb,left+width-ctx.measureText(lb).width-6*dpr,y-5*dpr)}
      ctx.restore()}]}
  },D,el);
}
// ---- mains voltage, from the 50 Hz wave level the harmonics measurement already sends
let vplot=null;
function voltUpdate(){
  const h=data&&data.harm, el=$('vchart'), st=$('vStats'); if(!el) return;
  if(!h||!h.t.length||!h.volt){ if(vplot){vplot.destroy();vplot=null}
    el.innerHTML='<div class="sub pqempty">No voltage readings in this range. They come with the harmonics from stations on firmware v2.0 or newer.</div>'; st.innerHTML=''; $('vCal').textContent=''; return }
  const v=h.volt, V=h.mv.map(x=>x==null?null:Math.round(x*v.k*10)/10);
  $('vCal').textContent=v.calibrated?'Calibrated for this station.':'Not calibrated yet: these are estimates (within about 10 %) until an admin enters one known reading below.';
  st.innerHTML=[['Average',v.mean.toFixed(1)+' V'],['Lowest',v.min.toFixed(1)+' V at '+fmtT(v.min_t)],['Highest',v.max.toFixed(1)+' V at '+fmtT(v.max_t)],
    ['Below 207 V (sag)',dur(v.sag_s)],['Above 253 V (swell)',dur(v.swell_s)]].map(r=>`<div class="kv"><span>${esc(r[0])}</span><b>${esc(r[1])}</b></div>`).join('');
  const D=[h.t,V];
  const xs=plot?{min:plot.scales.x.min,max:plot.scales.x.max}:{min:win.from,max:win.to};
  if(vplot){vplot.setData(D,false);vplot.setScale('x',xs);return}
  el.innerHTML='';
  vplot=new uPlot({width:el.clientWidth||900,height:220,
    tzDate:ts=>uPlot.tzDate(new Date(ts*1e3),'Asia/Karachi'),
    cursor:{sync:{key:'gp'},drag:{x:false,y:false},points:{size:7,stroke:'#0A1120',width:1.5}},
    legend:{show:true,live:true},
    scales:{x:{time:true,min:xs.min,max:xs.max},y:{range:(u,mn,mx)=>{const lo=Math.min(200,(mn||230)-5),hi=Math.max(260,(mx||230)+5);return[lo,hi]}}},
    axes:[{stroke:'#8d8b84',grid:{stroke:'#1E2A44'},ticks:{stroke:'#2A3A5C'}},
          {stroke:'#8d8b84',grid:{stroke:'#1E2A44'},ticks:{stroke:'#2A3A5C'},size:52,values:(u,vv)=>vv.map(x=>x+' V')}],
    series:[{label:'Time (PKT)',value:(u,x)=>x==null?'–':fmtD(x)+' '+fmtT(x)},
            {label:v.calibrated?'Mains voltage':'Mains voltage (estimate)',stroke:'#8FD3FF',width:1.8,value:(u,x)=>x==null?'–':x.toFixed(1)+' V'}],
    hooks:{drawClear:[u=>{const ctx=u.ctx,{left,width}=u.bbox,dpr=devicePixelRatio;ctx.save();ctx.setLineDash([4*dpr,4*dpr]);ctx.lineWidth=dpr;
      ctx.font=`${11*dpr}px system-ui`;
      for(const [y0,c,lb] of [[230,'rgba(141,139,132,.6)','230 V'],[207,'rgba(229,72,77,.6)','207 V (-10 %)'],[253,'rgba(229,72,77,.6)','253 V (+10 %)']]){
        const y=u.valToPos(y0,'y',true); if(y<u.bbox.top||y>u.bbox.top+u.bbox.height) continue;
        ctx.strokeStyle=c;ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(left+width,y);ctx.stroke();
        ctx.fillStyle=c;ctx.fillText(lb,left+width-ctx.measureText(lb).width-6*dpr,y-5*dpr)}
      ctx.restore()}]}
  },D,el);
}
function exactDur(x){return x<60?x.toFixed(3)+' s':dur(Math.round(x))}
function fillPanels(a,b){
  const d=data,s=d.stats;
  $('cRange').textContent=rangeLabel(a,b);
  $('cMean').textContent=s.mean==null?'–':s.mean.toFixed(3)+' ± '+s.std.toFixed(3)+' Hz';
  $('cOut').textContent=dur(s.outage_s)+' · '+s.glitches;
  const rows=[['Readings',s.readings.toLocaleString()],['Coverage',Math.min(100,s.coverage*100).toFixed(1)+' %'],
    ['Lowest',s.min==null?'–':s.min.toFixed(4)+' Hz at '+fmtT(s.min_t)],['Highest',s.max==null?'–':s.max.toFixed(4)+' Hz at '+fmtT(s.max_t)],
    ['Mean',s.mean==null?'–':s.mean.toFixed(4)+' Hz'],['Std dev',s.std==null?'–':(s.std*1000).toFixed(1)+' mHz'],
    ['Fastest change (RoCoF)',s.rocof_max==null?'–':(s.rocof_max>0?'+':'')+s.rocof_max.toFixed(3)+' Hz/s at '+fmtT(s.rocof_t)],
    ['Fast changes (over 0.05 Hz/s)',(s.rocof_fast||0)+' s'],
    ['Outage time',dur(s.outage_s)],['Load-shedding (on backup)',dur(s.backup_s||0)+((d.backup||[]).length?' in '+(d.backup||[]).length+' stretch'+((d.backup||[]).length>1?'es':''):'')],['No data (station dark)',dur(s.gap_s||0)],['Glitch seconds',s.glitches],['Detail',d.bucket===1?'every second':'1 point per '+dur(d.bucket)]];
  $('stats').innerHTML=rows.map(r=>`<tr><td class="sub">${esc(r[0])}</td><td>${esc(r[1])}</td></tr>`).join('');
  const cuts=(d.cuts||[]).map(c=>({a:+c[0],b:+c[1],used:false}));
  const exactTip=c=>`Timed by the station to the millisecond: last grid cycle at ${fmtT(c.a)}.${String(Math.round(c.a%1*1000)).padStart(3,'0')}, first one back at ${fmtT(c.b)}.${String(Math.round(c.b%1*1000)).padStart(3,'0')}.`;
  const ev=d.events.map(e=>{const a=+e[0],b=+e[1],c=cuts.find(c=>!c.used&&c.a<=b+2&&c.b>=a-2);
      if(c){c.used=true;return {a:c.a,b:c.b,dot:'',exact:true,cause:diag(e[2])[0],tip:exactTip(c)}}
      return {a,b,dot:'',cause:diag(e[2])[0],tip:diag(e[2])[1]}})
    .concat(cuts.filter(c=>!c.used).map(c=>({a:c.a,b:c.b,dot:' style="background:#ff8f6b"',exact:true,cause:'Short power interruption',tip:exactTip(c)})))
    .concat((d.backup||[]).map(e=>({a:+e[0],b:+e[1],dot:' style="background:#a493ff"',cause:'Load-shedding: mains off, building on backup'+(e[3]?' (now)':''),
      tip:`The reading went flat at ${(+e[2]).toFixed(3)} Hz: that is the inverter's own clock, not the grid. Likely a local power cut or load-shedding.`})))
    .concat((d.gaps||[]).map(g=>({a:+g[0],b:+g[1],dot:' style="background:#4a5878;box-shadow:0 0 0 2px #8494b2 inset"',cause:GAPTXT[g[2]][0]+(g[3]?' (now)':''),tip:GAPTXT[g[2]][1]})))
    .sort((x,y)=>y.a-x.a);
  $('events').innerHTML=ev.length?ev.slice(0,80).map(e=>`<tr class="ev" data-a="${e.a}" data-b="${e.b}"><td><span class="dot"${e.dot}></span>${fmtDT(e.a)}</td><td>${fmtT(e.b)}</td><td>${e.exact?exactDur(e.b-e.a):dur(e.b-e.a+1)}</td><td title="${esc(e.tip)}">${esc(e.cause)}</td></tr>`).join('')
    :'<tr><td colspan="4" class="sub">No outages, backup power or blackouts in this range</td></tr>';
  document.querySelectorAll('tr.ev').forEach(tr=>tr.onclick=()=>{const a=+tr.dataset.a,b=+tr.dataset.b,p=Math.max(60,(b-a)*0.6);plot.setScale('x',{min:a-p,max:b+p})});
  harmUpdate(); voltUpdate();
}

// ---- the live insight orb
let insight=null, insightAt=0, orbHide=0, bkWas=false;
async function loadInsight(){ if(!station) return;
  const r=await getJSON(`${base}/api/insight?station=${encodeURIComponent(station)}`).catch(()=>null); if(!r) return;
  insight=r; insightAt=Date.now(); $('orb').className='orb '+(r.mood||'unknown')+($('orbPop').classList.contains('show')?' open':''); renderInsight() }
function ago(s){return s<90?'just now':s<3600?Math.round(s/60)+' min ago':Math.round(s/3600)+' h ago'}
function renderInsight(){ const r=insight, el=$('orbPop'); if(!r){el.innerHTML='<div class="sub">Reading the grid…</div>';return}
  const mood={calm:'Calm',active:'Active',stressed:'Under stress',backup:'On backup power',unknown:'No data'}[r.mood]||'';
  const col={calm:'#3fbf7f',active:'#e6a23c',stressed:'#e5484d',backup:'#a493ff'}[r.mood]||'#8d8b84';
  const linkT=x=>esc(x||'').replace(/\b([01]?\d):([0-5]\d) (AM|PM)\b/g,(m,h,mi,ap)=>{const H=(+h%12)+(ap==='PM'?12:0);
    return `<a href="#" class="tjump" data-md="" data-hm="${String(H).padStart(2,'0')}:${mi}">${m}</a>`});
  el.innerHTML=`<h4><span class="mood" style="color:${col}"></span>${esc(mood)} · probable cause</h4><div class="cause">${linkT(r.cause)}</div>`
    +(r.basis||r.confidence?`<span class="tag" style="margin-top:8px">${esc([r.basis,r.confidence].filter(Boolean).join(' · '))}</span>`:'') }
function showOrb(on){ clearTimeout(orbHide); const p=$('orbPop');
  if(on){ p.classList.add('show'); $('orb').classList.add('open'); if(Date.now()-insightAt>60000) loadInsight(); else renderInsight() }
  else orbHide=setTimeout(()=>{p.classList.remove('show');$('orb').classList.remove('open')},250) }
function initOrb(){
  const o=$('orb'), p=$('orbPop');
  o.addEventListener('mouseenter',()=>showOrb(true)); o.addEventListener('mouseleave',()=>showOrb(false));
  p.addEventListener('mouseenter',()=>showOrb(true)); p.addEventListener('mouseleave',()=>showOrb(false));
  o.addEventListener('click',e=>{e.stopPropagation(); showOrb(!p.classList.contains('show'))});
  o.addEventListener('focus',()=>showOrb(true)); o.addEventListener('blur',()=>showOrb(false));
  document.addEventListener('click',e=>{ if(!p.contains(e.target)&&e.target!==o) { p.classList.remove('show'); o.classList.remove('open') } });
  p.addEventListener('click',e=>{ const a=e.target.closest('a.tjump'); if(!a) return; e.preventDefault();
    const t=now(); if(win.from>t-1800||win.to<t-120){ document.querySelector('button[data-p="3600"]').click(); setTimeout(()=>{repRange={from:t-1800,to:t};jumpTo(a.dataset.md,a.dataset.hm)},1800) }
    else { repRange={from:t-1800,to:t}; jumpTo(a.dataset.md,a.dataset.hm) } });
  loadInsight(); setInterval(loadInsight,60000);
}

async function liveCards(){
  if(!station) return; const t=now();
  const r=await getJSON(`${base}/api/range?station=${encodeURIComponent(station)}&from=${t-300}&to=${t+5}&points=400`).catch(()=>null); if(!r) return;
  const ls=r.last_seen, st=$('cStatus');
  $('cAgo').textContent=ls?(t-ls<120?Math.round(t-ls)+' s ago':t-ls<7200?Math.round((t-ls)/60)+' min ago':fmtDT(ls)):'–';
  const i=r.t.length-1;
  if(i<0||!ls||t-ls>60){$('cNow').textContent='–';st.textContent=ls?'OFFLINE':'–';st.style.color='var(--mut)';return}
  const out=r.out[i]>0.5,gl=r.gl[i]>0;
  $('cNow').textContent=r.mean[i]==null?'–':r.mean[i].toFixed(3)+' Hz';
  const bk=(r.backup||[]).filter(b=>b[3]&&b[1]>=ls-40).pop();
  if(bk&&!out){st.textContent='ON BACKUP';st.style.color='#a493ff';st.title='Mains is off: the socket is running on an inverter/UPS, so this reading is the inverter\'s clock, not the grid.';
    $('cCause').textContent='Mains off since '+fmt12s(bk[0])+' · inverter, not grid';$('cCause').title=st.title;
    if(!bkWas){bkWas=true;loadInsight()} return}
  if(bkWas){bkWas=false;loadInsight()}
  st.textContent=out?'OUTAGE':gl?'GLITCH':'OK'; st.style.color=out?'var(--bad)':gl?'var(--warn)':'var(--ok)';
  const dg=(out||gl)&&r.d2&&r.d2[i]!=null?diag(r.d2[i]):null; st.title=dg?dg[1]:'';
  $('cCause').textContent=dg?dg[0]:''; $('cCause').title=dg?dg[1]:'';
}

async function loadStations(){
  const a=await getJSON(base+'/api/stations').catch(()=>[]);
  const sel=$('station'),cur=station;
  sel.innerHTML=a.map(x=>`<option>${esc(x.station)}</option>`).join('');
  station=cur&&a.some(x=>x.station===cur)?cur:((a.find(x=>x.station==='isb-01')||a[0]||{}).station||'');
  sel.value=station;
  if(station&&me.role==='admin'){const d=await getJSON(`${base}/api/days?station=${encodeURIComponent(station)}`).catch(()=>({days:[]}));
    $('days').innerHTML=d.days.slice(-14).reverse().map(x=>`<a href="${base}/data/${encodeURIComponent(station)}/${esc(x)}.csv">${esc(x)}</a>`).join(' · ')+(d.days.length>14?' …':'')}
}

function md(src){
  const lines=esc(src).split('\n'); let html='', list=false, tbl=null;
  const timeLink=t=>t.replace(/\b(?:(\d{2})-(\d{2})\s+)?([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?\b/g,
    (m,mo,d,h,mi)=>`<a href="#" class="tjump" data-md="${mo?mo+'-'+d:''}" data-hm="${h.padStart(2,'0')}:${mi}">${m}</a>`);
  const inline=x=>timeLink(x.replace(/\*\*(.+?)\*\*/g,'<b>$1</b>').replace(/\*(.+?)\*/g,'<i>$1</i>').replace(/`(.+?)`/g,'<code>$1</code>'));
  const cells=ln=>ln.trim().replace(/^\||\|$/g,'').split('|').map(c=>c.trim());
  const flush=()=>{ if(list){html+='</ul>';list=false}
    if(tbl){ html+='<div class="tw"><table class="rt"><thead><tr>'+tbl[0].map(c=>'<th>'+inline(c)+'</th>').join('')+'</tr></thead><tbody>'
      +tbl.slice(1).map(r=>'<tr>'+r.map(c=>'<td>'+inline(c)+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>'; tbl=null } };
  for(const ln of lines){
    if(/^\s*\|.*\|\s*$/.test(ln)){ if(list){html+='</ul>';list=false}
      if(/^\s*\|?[\s:|-]+\|?\s*$/.test(ln)&&ln.includes('-')) continue;      // separator row
      (tbl=tbl||[]).push(cells(ln)); continue }
    if(tbl) flush();
    if(/^\s*[-*] /.test(ln)){ if(!list){html+='<ul>';list=true} html+='<li>'+inline(ln.replace(/^\s*[-*] /,''))+'</li>'; continue }
    if(list){html+='</ul>';list=false}
    if(/^#{1,2} /.test(ln)) html+='<h2>'+inline(ln.replace(/^#{1,2} /,''))+'</h2>';
    else if(/^#{3,4} /.test(ln)) html+='<h3>'+inline(ln.replace(/^#{3,4} /,''))+'</h3>';
    else if(ln.trim()) html+='<p>'+inline(ln)+'</p>';
  }
  flush(); return html;
}
// clicking a time in the report zooms the graph to it and points at that moment
let repRange=null;
function jumpTo(mdStr,hm){
  if(!repRange||!plot) return;
  const [h,mi]=hm.split(':').map(Number); let best=null;
  for(let d=Math.floor((repRange.from+5*3600)/86400)*86400; d<=repRange.to+5*3600; d+=86400){
    const day=new Date(d*1000), t=Date.UTC(day.getUTCFullYear(),day.getUTCMonth(),day.getUTCDate(),h,mi)/1000-5*3600;
    if(mdStr&&pad(day.getUTCMonth()+1)+'-'+pad(day.getUTCDate())!==mdStr) continue;
    if(t>=repRange.from-120&&t<=repRange.to+120){best=t;break}
  }
  if(best==null) return;
  if(best<win.from||best>win.to){ msg('That time is outside the range on screen. Pick the report range again.'); setTimeout(()=>msg(''),3000); return }
  const c=clampRange(best-900,best+900); plot.setScale('x',{min:c[0],max:c[1]});
  $('chart').scrollIntoView({behavior:'smooth',block:'center'});
  setTimeout(()=>{ if(!plot) return; const i=data.t.findIndex(x=>x>=best); if(i<0) return;
    plot.setCursor({left:plot.valToPos(data.t[i],'x'),top:data.mean[i]!=null?plot.valToPos(data.mean[i],'y'):10}) },900);
}
let lastReport='';
async function aiReport(){
  const w=view||win, card=$('reportCard'); card.style.display='block';
  $('report').innerHTML='<p class="sub">Asking Gemini to analyse '+esc(rangeLabel(w.from,w.to))+' … (up to a minute)</p>'; $('ai').disabled=true;
  try{ const r=await postJSON(base+'/api/report',{station,from:w.from,to:w.to});
    if(r.ok){lastReport=r.body.report;repRange={from:w.from,to:w.to};$('report').innerHTML='<p class="sub">'+esc(station)+' · '+esc(rangeLabel(w.from,w.to))+'</p>'+md(r.body.report)}
    else $('report').innerHTML='<p style="color:var(--bad)">'+esc(r.body.error||'Report failed')+'</p>';
  }catch(e){} finally{$('ai').disabled=false; card.scrollIntoView({behavior:'smooth',block:'nearest'})}
}

async function loadAccounts(list){
  const r=list?{accounts:list}:await getJSON(base+'/api/admin/users').catch(()=>null); if(!r) return;
  const n=r.accounts.filter(a=>a.status==='pending').length;
  $('adminBtn').textContent=n?`Admin (${n} waiting)`:'Admin';
  const btn=(a,act,label)=>`<button data-u="${esc(a.user)}" data-a="${act}">${label}</button>`;
  $('acctRows').innerHTML=r.accounts.map(a=>{
    const st=a.status==='pending'?'<span class="badge admin">waiting</span>':a.status==='disabled'?'<span class="badge">disabled</span>':'active';
    let acts='';
    if(a.builtin) acts='<span class="sub">built-in (WSGI file)</span>';
    else if(a.user.toLowerCase()===String(me.user).toLowerCase()) acts='<span class="sub">you</span>';
    else if(a.status==='pending') acts=btn(a,'approve','Approve')+' '+btn(a,'delete','Reject');
    else acts=(a.status==='active'?btn(a,'disable','Disable'):btn(a,'enable','Enable'))+' '+
      (a.role==='admin'?btn(a,'make_viewer','Make viewer'):btn(a,'make_admin','Make admin'))+' '+btn(a,'delete','Delete');
    return `<tr><td>${esc(a.user)}<div class="sub">${esc(a.name)}</div></td><td>${st}</td><td>${esc(a.role)}</td>
      <td class="sub">${a.created?fmtDT(a.created):''}</td><td class="sub" style="max-width:220px">${esc(a.note||'')}</td><td>${acts}</td></tr>`}).join('');
  $('acctRows').querySelectorAll('button').forEach(b=>b.onclick=async()=>{const act=b.dataset.a,u=b.dataset.u;
    if((act==='delete'||act==='make_admin'||act==='disable')&&!window.confirm({delete:`Delete the account ${u}? This can't be undone.`,
      make_admin:`Make ${u} an admin? Admins can change settings, roll out firmware and manage accounts.`,disable:`Disable ${u}? They are signed out at once.`}[act]))return;
    const res=await postJSON(base+'/api/admin/users',{user:u,action:act});
    $('acctMsg').textContent=res.ok?'':(res.body.error||'Could not change the account');
    if(res.ok) loadAccounts(res.body.accounts)});
}
async function openAdmin(){
  loadAccounts();
  const r=await getJSON(base+'/api/admin/sessions');
  $('keyState').textContent=r.gemini_key_set?('Key saved ('+r.gemini_key_hint+'). Paste a new one to replace it.'):'No key saved yet. Get one free at aistudio.google.com, then paste it here.';
  $('gModel').value=r.gemini_model;
  $('sessRows').innerHTML=r.sessions.map(s=>`<tr><td>${esc(s.user)}${s.you?' <span class="badge">this device</span>':''}</td><td>${fmtDT(s.created)}</td><td>${s.remember?fmtD(s.exp):'12 h idle'}</td><td class="sub" title="${esc(s.ua)}">${esc(s.ip)} · ${esc(s.ua.slice(0,38))}</td><td><button data-id="${esc(s.id)}">Sign out</button></td></tr>`).join('');
  $('sessRows').querySelectorAll('button').forEach(b=>b.onclick=async()=>{await postJSON(base+'/api/admin/revoke',{id:b.dataset.id});openAdmin()});
  if(!$('adminDlg').open) $('adminDlg').showModal();
  loadFw();
}
// ---- remote firmware updates
async function loadFw(){
  const r=await getJSON(base+'/api/admin/firmware').catch(()=>null); if(!r) return;
  const f=r.firmware, kb=n=>(n/1024).toFixed(0)+' KB';
  $('fwState').textContent=f?`Rolling out ${f.v} (${kb(f.size)}, uploaded ${fmtDT(f.uploaded)} by ${f.by}) to ${f.targets==='all'?'all stations':f.targets.join(', ')}. Each station installs it after its next upload, restarts, and keeps it once it uploads again; if it fails, it goes back to its old version by itself.`
    :'No update waiting. Stations keep the firmware they have.';
  const sel=$('fwTarget'), keep=sel.value, names=[...new Set([...document.querySelectorAll('#station option')].map(o=>o.value).concat(Object.keys(r.stations)))].sort();
  sel.innerHTML='<option value="all">All stations</option>'+names.map(n=>`<option>${esc(n)}</option>`).join(''); sel.value=names.includes(keep)?keep:'all';
  $('fwRows').innerHTML=names.map(n=>{const s=r.stations[n], tgt=f&&(f.targets==='all'||f.targets.includes(n));
    const st=!s?'no version reported yet (firmware before 2.1)':!f||!tgt?'up to date':s.v===f.v?'updated':'update offered';
    return `<tr><td>${esc(n)}</td><td>${s?esc(s.v):'–'}</td><td>${s?fmtDT(s.t):'–'}</td><td class="sub">${st}</td></tr>`}).join('');
}
$('fwUp').onclick=async()=>{
  const file=$('fwFile').files[0], tg=$('fwTarget').value;
  if(!file){$('fwMsg').textContent='Pick the .bin file first.';return}
  if(!window.confirm(`Upload ${file.name} and install it on ${tg==='all'?'every station':tg}?`)) return;
  $('fwMsg').textContent='Uploading…';
  const r=await api(base+'/api/admin/firmware',{method:'POST',headers:{'Content-Type':'application/octet-stream','X-CSRF':me.csrf,'X-Targets':tg},body:file});
  const b=await r.json().catch(()=>({error:'Upload failed'}));
  $('fwMsg').textContent=r.ok?`Version ${b.firmware.v} is rolling out. Stations pick it up within a few seconds of their next upload.`:(b.error||'Upload failed');
  $('fwFile').value=''; loadFw();
};
$('fwCancel').onclick=async()=>{if(!window.confirm('Stop offering the uploaded firmware? Stations that already installed it keep it.'))return;
  await postJSON(base+'/api/admin/firmware/cancel',{}); $('fwMsg').textContent='Rollout stopped.'; loadFw()};

me=await getJSON(base+'/api/me');
document.body.classList.toggle('admin',me.role==='admin');
if(me.pending) $('adminBtn').textContent=`Admin (${me.pending} waiting)`;
$('me').textContent=me.name; $('role').textContent=me.role==='admin'?'admin':'viewer'; $('role').classList.toggle('admin',me.role==='admin');
document.querySelectorAll('#presets button').forEach(b=>b.onclick=()=>preset(b.dataset.p));
$('station').onchange=async()=>{station=$('station').value;await loadStations();preset('live');liveCards()};
$('day').onchange=()=>{const v=$('day').value;if(!v)return;const s=fromInput(v);setWindow('day',s,s+86400)};
$('go').onclick=()=>{const a=fromInput($('from').value),b=fromInput($('to').value);if(a&&b&&b>a)setWindow('custom',a,b)};
$('back').onclick=()=>{const w=view||win,s=w.to-w.from;setWindow('custom',w.from-s,w.to-s)};
$('fwd').onclick=()=>{const w=view||win,s=w.to-w.from;const b=Math.min(now(),w.to+s);setWindow('custom',b-s,b)};
$('reset').onclick=()=>{view=null;load(win.from,win.to)};
window.__gp={get plot(){return plot},get win(){return win},get data(){return data},md,setRep:r=>{repRange=r}};   // read-only handle for debugging/tests
$('zIn').onclick=()=>zoomBy(0.6); $('zOut').onclick=()=>zoomBy(1.6);
initSlider(); initOrb();
$('report').addEventListener('click',e=>{const a=e.target.closest('a.tjump'); if(!a) return; e.preventDefault(); jumpTo(a.dataset.md,a.dataset.hm)});
$('detClose').onclick=()=>setDetails(false); $('detBtn').onclick=()=>setDetails(true);
{let saved='1';try{saved=localStorage.getItem('gp_details')||'1'}catch(e){} setDetails(saved==='1');}
$('dl').onclick=()=>{const w=view||win;location.href=`${base}/api/export?station=${encodeURIComponent(station)}&from=${w.from}&to=${w.to}`};
$('ai').onclick=aiReport;
$('copyRep').onclick=()=>navigator.clipboard&&navigator.clipboard.writeText(lastReport);
$('adminBtn').onclick=openAdmin; $('closeAdmin').onclick=()=>$('adminDlg').close();
$('acctBtn').onclick=()=>{$('acctInfo').textContent=`Signed in as ${me.user} (${me.role}).`;
  $('pwForm').style.display=me.builtin?'none':'grid'; $('pwBuiltin').hidden=!me.builtin; $('pwMsg').textContent=''; $('acctDlg').showModal()};
$('closeAcct').onclick=()=>$('acctDlg').close();
$('pwForm').onsubmit=async e=>{e.preventDefault(); const c=$('pwCur').value,n=$('pwNew').value,n2=$('pwNew2').value;
  if(n!==n2){$('pwMsg').textContent="The new passwords don't match.";return}
  const r=await postJSON(base+'/api/account/password',{current:c,new:n});
  $('pwMsg').textContent=r.ok?'Password changed. Your other devices were signed out.':(r.body.error||'Could not change the password');
  if(r.ok) $('pwForm').reset()};
$('saveKey').onclick=async()=>{const k=$('gKey').value.trim(),m=$('gModel').value.trim();const body={};if(k)body.gemini_key=k;if(m)body.gemini_model=m;
  const r=await postJSON(base+'/api/admin/settings',body);$('gKey').value='';$('keyState').textContent=r.ok?'Saved.':(r.body.error||'Could not save');if(r.ok)openAdmin()};
$('revokeAll').onclick=async()=>{if(!window.confirm('Sign out every device, including this one?'))return;await postJSON(base+'/api/admin/revoke',{all:true});location.href=base+'/login'};
addEventListener('resize',()=>{clearTimeout(window._rz);window._rz=setTimeout(()=>{if(plot)plot.setSize({width:$('chart').clientWidth-12,height:plot.height});
  if(hplot)hplot.setSize({width:$('hchart').clientWidth,height:hplot.height});
  if(vplot)vplot.setSize({width:$('vchart').clientWidth,height:vplot.height})},150)});
$('calGo').onclick=async()=>{const v=parseFloat($('calV').value);
  if(!(v>=150&&v<=280)){$('calMsg').textContent='Enter the socket voltage in volts, 150 to 280.';return}
  if(!window.confirm(`Set ${station} to read ${v} V right now?`))return;
  const r=await postJSON(base+'/api/admin/calibrate',{station,volts:v});
  $('calMsg').textContent=r.ok?`Calibrated (${r.body.mv} mV = ${v} V). Refreshing...`:(r.body.error||'Could not calibrate');
  if(r.ok){$('calV').value='';refine(plot.scales.x.min,plot.scales.x.max)}};
await loadStations(); preset('live'); liveCards(); loadInsight(); setInterval(liveCards,5000); setInterval(loadStations,60000);
})();
"""


# ================================================================== phone page (Bluetooth link to a station)
# Opened on a phone next to a station. Talks to the station over Web Bluetooth (Chrome on Android,
# the Bluefy browser on iPhone): shows its live line, changes its Wi-Fi, renames it, and relays its
# readings to /api/relay over the phone's own internet while the station's Bluetooth is on.
PHONE_HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0A1120">
<title>GridPrint · Phone link</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource-variable/bricolage-grotesque@5.3.0/wdth.css" integrity="sha384-WQqnp9hDfoH3W8tz8N27r/2KCPxaxoS9L8KDqmXZdjhQOsnqVEV0GNrH+R6M0y4M" crossorigin="anonymous">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@fontsource/ibm-plex-sans@5.3.0/400.css" integrity="sha384-by8hCwJDxTOUHMGBI4elNkybAoX7Gs45s1pbgL9fdUTDy+tXTA+tZmiU+0LkwckA" crossorigin="anonymous">
<style>__BASE_CSS__
body{padding:max(14px,env(safe-area-inset-top)) 14px 40px;max-width:560px;margin:0 auto;font-size:15px}
header{display:flex;align-items:baseline;gap:10px;margin-bottom:14px}header .grow{flex:1}
section{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px;margin:0 0 12px}
h2{font:600 13px/1 var(--disp);color:var(--mut);margin:0 0 10px;letter-spacing:.02em}
.big{font:700 44px/1 var(--disp);font-stretch:85%;font-variant-numeric:tabular-nums;margin:6px 0}
.big small{font-size:18px;color:var(--mut);font-weight:500;margin-left:4px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.chip{border:1px solid var(--line);border-radius:999px;padding:3px 10px;font-size:13px;color:var(--mut)}
.chip.ok{color:var(--ok);border-color:#1F5A43}.chip.bad{color:var(--bad);border-color:#5A2A33}.chip.warn{color:var(--acc);border-color:#5A4423}
label{display:block;font-size:13px;color:var(--mut);margin:10px 0 4px}
input{width:100%;padding:10px 12px;font-size:16px}
button{padding:10px 14px;font-size:15px}
.wide{width:100%;margin-top:12px}
.msg{font-size:13px;margin-top:8px;min-height:1em;color:var(--mut)}.msg.ok{color:var(--ok)}.msg.bad{color:var(--bad)}
.stat{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin-top:6px}
.stat div{background:#0E1830;border-radius:10px;padding:8px 10px}.stat b{display:block;font:600 20px/1.1 var(--disp);font-variant-numeric:tabular-nums}
.stat span{font-size:12px;color:var(--mut)}
.hide{display:none!important}
.raw{font:12px/1.4 ui-monospace,Menlo,monospace;color:var(--mut);word-break:break-word;margin-top:8px}
</style></head><body>
<header><a class="k" href="__PREFIX__/explorer">GridPrint</a><span class="sub">Phone link</span><span class="grow"></span><a class="sub" href="__PREFIX__/explorer">Explorer</a></header>

<section id="noBt" class="hide"><h2>This browser cannot use Bluetooth</h2>
<p>On Android, open this page in Chrome. On iPhone, Safari has no Web Bluetooth: install the free <b>Bluefy</b> browser from the App Store, sign in to GridPrint there and open this page again.</p></section>

<section><h2>Station</h2>
<div id="idle"><p class="sub">Press BOOT on the station (or wait until it has had no Wi-Fi for 45 s), then connect within 30 seconds.</p>
<button id="connect" class="pri wide">Connect to a station</button></div>
<div id="live" class="hide">
 <div class="row"><b id="stName">station</b><span class="grow"></span><span class="sub" id="stTime"></span></div>
 <div class="big" id="freq">--<small>Hz</small></div>
 <div class="row" id="chips"></div>
 <div class="raw" id="raw"></div>
 <button id="disconnect" class="wide">Disconnect (Bluetooth turns off, Wi-Fi uploads resume)</button>
</div>
<div class="msg" id="connMsg"></div></section>

<section id="relayBox" class="hide"><h2>Upload through this phone</h2>
<p class="sub" id="relayNote">While connected, this phone uploads the station's readings over its own internet. Keep this page open and the screen on.</p>
<div class="stat"><div><b id="nUp">0</b><span>uploaded</span></div><div><b id="nWait">0</b><span>waiting</span></div><div><b id="lastUp">-</b><span>last upload</span></div></div>
<div class="msg" id="relayMsg"></div></section>

<section id="pinBox"><h2>Station PIN</h2>
<input id="pin" inputmode="numeric" autocomplete="off" placeholder="BLE_PIN from secrets.h">
<p class="sub">Remembered on this phone only. Needed to change the Wi-Fi or the name.</p></section>

<section><h2>Wi-Fi</h2>
<label for="ssid">Network name</label><input id="ssid" autocomplete="off" autocapitalize="off" spellcheck="false">
<label for="pass">Password</label><input id="pass" type="password" autocomplete="off">
<div class="row" style="margin-top:8px"><label style="margin:0;display:flex;gap:6px;align-items:center"><input id="showPass" type="checkbox" style="width:auto">Show password</label></div>
<button id="saveWifi" class="pri wide" disabled>Send to station</button>
<div class="msg" id="wifiMsg"></div></section>

<section><h2>Station name</h2>
<label for="newName">New name, for example lhr-01</label><input id="newName" autocomplete="off" autocapitalize="off" spellcheck="false">
<button id="saveName" class="wide" disabled>Rename (the station restarts)</button>
<div class="msg" id="nameMsg"></div></section>
<script src="__PREFIX__/static/phone.js"></script>
</body></html>'''

PHONE_JS = r"""(()=>{
const base='__PREFIX__', SVC='8d2f1000-6c1e-4b52-9a4e-1f3c5b7d9e01';
const U=n=>'8d2f100'+n+'-6c1e-4b52-9a4e-1f3c5b7d9e01';
const $=id=>document.getElementById(id), enc=new TextEncoder(), dec=new TextDecoder();
let dev=null, ch={}, station='', csrf='', relayOk=false, pending=[], uploaded=0, busy=false, wake=null;
const store={get(k,d){try{return localStorage.getItem(k)??d}catch(e){return d}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
const msg=(id,t,cls)=>{const e=$(id);e.textContent=t;e.className='msg'+(cls?' '+cls:'')};
const show=(id,on)=>$(id).classList.toggle('hide',!on);

$('pin').value=store.get('gp_pin','');
$('pin').oninput=()=>store.set('gp_pin',$('pin').value.trim());
$('showPass').onchange=()=>{$('pass').type=$('showPass').checked?'text':'password'};
if(!navigator.bluetooth){show('noBt',true);$('connect').disabled=true}

// login check: relaying needs an admin session (the explorer login)
fetch(base+'/api/me',{credentials:'same-origin'}).then(r=>r.ok?r.json():null).then(me=>{
  if(me&&me.role==='admin'){csrf=me.csrf;relayOk=true}
  else $('relayNote').innerHTML='Log in as an admin to upload through this phone: <a href="'+base+'/login">log in</a>. Bluetooth setup still works.';
}).catch(()=>{});

function parseLive(line){                 // "isb-01 17:34:19 PKT | 49.6156 Hz OK | GPS ... | WiFi ok | server down | queue 0 | note"
  const p=line.split(' | '), head=(p[0]||'').split(' ');
  $('stTime').textContent=head.slice(1).join(' ');
  const m=(p[1]||'').match(/([\d.]+) Hz (\w+)/);
  $('freq').innerHTML=(m?m[1]:'--')+'<small>Hz '+(m?m[2]:'')+'</small>';
  const chip=(t,c)=>`<span class="chip ${c}">${t.replace(/[<&]/g,'')}</span>`;
  const out=[];
  for(const x of p.slice(2)){
    if(x.startsWith('GPS')) out.push(chip(x, /locked/.test(x)?'ok':/no data/.test(x)?'bad':'warn'));
    else if(x.startsWith('WiFi')) out.push(chip(x, /ok/.test(x)?'ok':'bad'));
    else if(x.startsWith('server')) out.push(chip(x, /ok/.test(x)?'ok':'warn'));
    else if(!x.startsWith('queue')) out.push(chip(x,'warn'));   // notes from the station ("saved, connecting", "wrong PIN")
  }
  $('chips').innerHTML=out.join('');
  $('raw').textContent=line;
}

function keyFor(){return 'gp_pending_'+station}
function savePending(){store.set(keyFor(),JSON.stringify(pending.slice(-20000)))}
function counts(){$('nUp').textContent=uploaded;$('nWait').textContent=pending.length}

async function flush(){
  if(busy||!relayOk||!pending.length) return;
  busy=true;
  const batch=pending.slice(0,600);
  try{
    const r=await fetch(base+'/api/relay',{method:'POST',credentials:'same-origin',
      headers:{'Content-Type':'application/json','X-CSRF':csrf},body:JSON.stringify({station,lines:batch})});
    if(r.ok){pending.splice(0,batch.length);uploaded+=batch.length;savePending();
      $('lastUp').textContent=new Date().toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit'});msg('relayMsg','')}
    else if(r.status===401||r.status===403){relayOk=false;msg('relayMsg','Session expired: log in again, then reconnect.','bad')}
    else msg('relayMsg','Server said '+r.status+'. Keeping the readings and retrying.','bad');
  }catch(e){msg('relayMsg','No internet on this phone. Keeping the readings and retrying.','bad')}
  busy=false; counts();
}
setInterval(flush,5000);

async function keepAwake(){try{if('wakeLock' in navigator&&dev&&dev.gatt.connected) wake=await navigator.wakeLock.request('screen')}catch(e){}}
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible') keepAwake()});

async function connect(){
  msg('connMsg','Looking for stations...');
  try{
    dev=await navigator.bluetooth.requestDevice({filters:[{namePrefix:'GridPrint-'}],optionalServices:[SVC]});
    dev.addEventListener('gattserverdisconnected',onGone);
    msg('connMsg','Connecting to '+dev.name+'...');
    const srv=await dev.gatt.connect();
    const svc=await srv.getPrimaryService(SVC);
    for(const n of [1,2,3]) ch[n]=await svc.getCharacteristic(U(n));
    try{ch[4]=await svc.getCharacteristic(U(4))}catch(e){ch[4]=null}      // older firmware has no DATA
    station=dev.name.replace(/^GridPrint-/,'');
    $('stName').textContent=station;
    try{pending=JSON.parse(store.get(keyFor(),'[]'))}catch(e){pending=[]}
    ch[1].addEventListener('characteristicvaluechanged',e=>parseLive(dec.decode(e.target.value)));
    await ch[1].startNotifications();
    try{parseLive(dec.decode(await ch[1].readValue()))}catch(e){}
    if(ch[4]&&relayOk){
      ch[4].addEventListener('characteristicvaluechanged',e=>{
        const line=dec.decode(e.target.value).trim();
        if(/^\d{10}\.\d+,/.test(line)){pending.push(line);if(pending.length%20===0)savePending();counts()}
      });
      await ch[4].startNotifications();                 // subscribing tells the station: the phone uploads now
      show('relayBox',true);
    }else show('relayBox',!!ch[4]);
    show('idle',false);show('live',true);
    $('saveWifi').disabled=false;$('saveName').disabled=false;
    msg('connMsg',ch[4]?(relayOk?'Connected. Uploading through this phone.':'Connected. Readings are saved on the station until it is back on Wi-Fi.'):'Connected (old firmware: no phone upload).','ok');
    counts(); keepAwake();
  }catch(e){
    msg('connMsg',e.name==='NotFoundError'?'No station picked. Press BOOT on the station, then try within 30 s.':'Could not connect: '+e.message,'bad');
    if(dev&&dev.gatt.connected) dev.gatt.disconnect();
  }
}
function onGone(){
  savePending();
  show('live',false);show('idle',true);
  $('saveWifi').disabled=true;$('saveName').disabled=true;
  msg('connMsg','Disconnected from '+station+'. Waiting readings stay on this phone and upload here.','');
  if(wake){wake.release().catch(()=>{});wake=null}
}
async function write(n,text,id,okText){
  const pin=$('pin').value.trim();
  if(!pin){msg(id,'Enter the station PIN first.','bad');return false}
  try{
    const c=ch[n], data=enc.encode(pin+':'+text);
    await (c.writeValueWithResponse?c.writeValueWithResponse(data):c.writeValue(data));
    msg(id,okText,'ok');return true;
  }catch(e){msg(id,'Could not send: '+e.message,'bad');return false}
}
$('connect').onclick=connect;
$('disconnect').onclick=()=>{if(dev&&dev.gatt.connected) dev.gatt.disconnect()};
$('saveWifi').onclick=async()=>{
  const s=$('ssid').value, p=$('pass').value;
  if(!s){msg('wifiMsg','Enter the network name.','bad');return}
  if(s.includes(':')){msg('wifiMsg','The network name cannot contain ":".','bad');return}
  if(s.length>32||p.length>64){msg('wifiMsg','Name or password too long.','bad');return}
  if(await write(2,s+':'+p,'wifiMsg','Sent. Watch the station line: "saved, connecting", then WiFi ok.')) $('pass').value='';
};
$('saveName').onclick=async()=>{
  const n=$('newName').value.trim();
  if(!/^[A-Za-z0-9_-]{1,32}$/.test(n)){msg('nameMsg','Letters, digits, - or _ only (up to 32).','bad');return}
  if(!window.confirm('Rename '+station+' to '+n+'? Its readings will be filed under the new name from now on.')) return;
  await write(3,n,'nameMsg','Sent. If the PIN was right the station restarts as GridPrint-'+n+'.');
};
})();
"""

PHONE_PAGE = PHONE_HTML.replace("__BASE_CSS__", BASE_CSS).replace("__PREFIX__", PREFIX)
PHONE_JS = PHONE_JS.replace("__PREFIX__", PREFIX)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "hash":
        import getpass
        print(hash_password(getpass.getpass("Password to hash: ")))
        raise SystemExit
    if not TOKEN:
        raise SystemExit("Set GRIDPRINT_TOKEN first")
    start()
    print(f"GridPrint server on port {PORT}, data in {DATA}, {len(USERS)} users")
    ThreadingHTTPServer((os.environ.get("GRIDPRINT_BIND", "127.0.0.1"), PORT), Handler).serve_forever()
