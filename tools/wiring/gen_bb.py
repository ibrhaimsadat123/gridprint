"""isb-01 v2 on a full-size (830-point, 63-row) breadboard. Writes project/Isb01v2Board.dc.html."""
W, H = 1780, 1270
INK = "#1B1F27"
C = dict(mains="#C0392B", ac="#D97706", gnd="#1B1F27", v5="#BE185D", bat="#92400E", v33="#1F6FD1",
         pulse="#0F6E56", analog="#7C3AED", gps="#0891B2", plug="#8A93A3", ledw="#16A34A", ledb="#2563EB")

# board geometry: rows run left to right, columns top to bottom
X0, P = 170, 22                       # x of row 1, pitch
rx = lambda r: X0 + (r - 1) * P
COLS = {"T+": 300, "T-": 322, "a": 366, "b": 388, "c": 410, "d": 432, "e": 454,
        "f": 498, "g": 520, "h": 542, "i": 564, "j": 586, "B-": 630, "B+": 652}
def hole(name):  # "a5", "T+12"
    for k in sorted(COLS, key=len, reverse=True):
        if name.startswith(k) and name[len(k):].isdigit():
            return rx(int(name[len(k):])), COLS[k]
    raise ValueError(name)

svg = []
def add(s): svg.append(s)

# ---- board body
BX1, BX2 = rx(1) - 34, rx(63) + 34
add(f'<rect x="{BX1}" y="278" width="{BX2-BX1}" height="396" rx="12" fill="#F1F2F4" stroke="#9AA3B2" stroke-width="1.5"/>')
add(f'<rect x="{BX1+6}" y="469" width="{BX2-BX1-12}" height="14" fill="#E2E4E8"/>')
for y, col, sign in [(COLS["T+"], C["v5"], "+"), (COLS["T-"], INK, "−"), (COLS["B-"], INK, "−"), (COLS["B+"], C["v33"], "+")]:
    off = -11 if sign == "+" and y < 400 else (11 if sign == "+" else (11 if y < 400 else -11))
    add(f'<line x1="{BX1+14}" y1="{y+off}" x2="{BX2-14}" y2="{y+off}" stroke="{col}" stroke-width="2"/>')
    add(f'<text x="{BX1+4}" y="{y+4}" font-size="13" font-weight="700" fill="{col}">{sign}</text>')
# holes
for r in range(1, 64):
    x = rx(r)
    for k in "abcdefghij":
        add(f'<rect x="{x-2.5}" y="{COLS[k]-2.5}" width="5" height="5" fill="#8A93A3"/>')
    if r % 5 != 0 or True:
        pass
for r in range(2, 63):
    if (r - 2) % 6 == 5:
        continue
    x = rx(r)
    for k in ("T+", "T-", "B-", "B+"):
        add(f'<rect x="{x-2.5}" y="{COLS[k]-2.5}" width="5" height="5" fill="#8A93A3"/>')
for r in (1, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60, 63):
    add(f'<text x="{rx(r)}" y="{COLS["T+"]-18 + 0}" font-size="10" fill="#6B7280" text-anchor="middle">{r}</text>')
    add(f'<text x="{rx(r)}" y="{COLS["B+"]+26}" font-size="10" fill="#6B7280" text-anchor="middle">{r}</text>')
for k in "abcdefghij":
    add(f'<text x="{BX1+16}" y="{COLS[k]+4}" font-size="11" fill="#6B7280" text-anchor="middle">{k}</text>')
    add(f'<text x="{BX2-16}" y="{COLS[k]+4}" font-size="11" fill="#6B7280" text-anchor="middle">{k}</text>')

# ---- parts on the board
def resistor(h1, h2, label, col="#E8D6B0", txt=INK, lx=0, ly=-10):
    (x1, y1), (x2, y2) = hole(h1), hole(h2)
    add(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="#7B8794" stroke-width="2.5"/>')
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    import math
    ang = math.degrees(math.atan2(y2 - y1, x2 - x1))
    add(f'<g transform="translate({mx},{my}) rotate({ang})"><rect x="-17" y="-6" width="34" height="12" rx="5" fill="{col}" stroke="#8A6D3B" stroke-width="1"/>'
        f'<rect x="-10" y="-6" width="3" height="12" fill="#8B5A2B"/><rect x="-3" y="-6" width="3" height="12" fill="#1B1F27"/><rect x="4" y="-6" width="3" height="12" fill="#C0392B"/></g>')
    add(f'<text x="{mx+lx}" y="{my+ly}" font-size="11.5" font-weight="700" fill="{txt}" text-anchor="middle">{label}</text>')
    for x, y in ((x1, y1), (x2, y2)):
        add(f'<circle cx="{x}" cy="{y}" r="3.2" fill="#4B5563"/>')

def wire(h1, h2, col, label=None, lx=0, ly=0, bend=0, pts=None):
    a = hole(h1) if isinstance(h1, str) else h1
    b = hole(h2) if isinstance(h2, str) else h2
    if pts:
        d = f"M {a[0]} {a[1]} " + " ".join(f"L {x} {y}" for x, y in pts) + f" L {b[0]} {b[1]}"
    else:
        mx, my = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2 + bend
        d = f"M {a[0]} {a[1]} Q {mx} {my} {b[0]} {b[1]}"
    add(f'<path d="{d}" fill="none" stroke="#FFFFFF" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"/>')
    add(f'<path d="{d}" fill="none" stroke="{col}" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>')
    for p in (a, b):
        if isinstance(p, tuple) and 278 < p[1] < 674 and X0 - 30 < p[0] < BX2:
            add(f'<rect x="{p[0]-4}" y="{p[1]-4}" width="8" height="8" rx="1.5" fill="{col}" stroke="#FFFFFF" stroke-width="1"/>')
    if label:
        add(f'<text x="{lx}" y="{ly}" font-size="11.5" font-weight="700" fill="{col}">{label}</text>')

def tag(h, text, col=INK, dx=0, dy=-9, anchor="middle"):
    x, y = hole(h)
    add(f'<text x="{x+dx}" y="{y+dy}" font-size="10.5" font-weight="700" fill="{col}" text-anchor="{anchor}">{text}</text>')

# ESP32 rows 46-60, left pins in b, right pins in i
R0 = 46
LEFT = ["EN", "VP", "VN", "D34", "D35", "D32", "D33", "D25", "D26", "D27", "D14", "D12", "D13", "GND", "VIN"]
RIGHT = ["D23", "D22", "TX0", "RX0", "D21", "D19", "D18", "D5", "TX2", "RX2", "D4", "D2", "D15", "GND", "3V3"]
ex1, ex2 = rx(R0) - 13, rx(R0 + 14) + 13
add(f'<rect x="{ex1-30}" y="{COLS["b"]-14}" width="{ex2-ex1+48}" height="{COLS["i"]-COLS["b"]+28}" rx="6" fill="#1F2A44" stroke="#0B1220" stroke-width="1.5"/>')
add(f'<rect x="{ex1-26}" y="{COLS["c"]+6}" width="40" height="{COLS["h"]-COLS["c"]-12}" rx="3" fill="#C8CDD6"/>')  # antenna end
add(f'<rect x="{ex1+24}" y="{COLS["c"]+4}" width="110" height="{COLS["h"]-COLS["c"]-8}" rx="4" fill="#AEB6C4"/>')  # shield can
add(f'<text x="{ex1+79}" y="{(COLS["c"]+COLS["h"])/2-4}" font-size="15" font-weight="700" fill="#1F2A44" text-anchor="middle">ESP32</text>')
add(f'<text x="{ex1+79}" y="{(COLS["c"]+COLS["h"])/2+14}" font-size="10" fill="#1F2A44" text-anchor="middle">WROOM-32</text>')
add(f'<rect x="{ex2+2}" y="{(COLS["e"]+COLS["f"])/2-14}" width="22" height="28" rx="3" fill="#9AA3B2"/>')
add(f'<text x="{ex2+13}" y="{(COLS["e"]+COLS["f"])/2+28}" font-size="9.5" fill="#E5E7EB" text-anchor="middle">USB</text>')
used = {"D25": "#86EFAC", "D33": "#93C5FD", "D34": C["analog"], "D26": C["gps"], "D27": C["pulse"], "GND": "#FFFFFF", "VIN": "#F9A8D4", "TX2": "#67E8F9", "RX2": "#67E8F9", "3V3": "#93C5FD"}
for i in range(15):
    x = rx(R0 + i)
    for colk, names, dy in (("b", LEFT, 18), ("i", RIGHT, -10)):
        y = COLS[colk]
        n = names[i]
        add(f'<circle cx="{x}" cy="{y}" r="4" fill="#D4AF37" stroke="#7A5C00" stroke-width="1"/>')
        add(f'<text x="{x}" y="{y+dy}" font-size="8.5" font-weight="{700 if n in used else 400}" fill="{used.get(n, "#9AA3B2")}" text-anchor="middle">{n}</text>')

# pulse circuit (as isb-02, 12 V version)
resistor("b5", "b10", "R1 3.3k", ly=-11)
pcx1, pcx2 = rx(10) - 9, rx(11) + 9
add(f'<rect x="{pcx1}" y="{COLS["e"]-8}" width="{pcx2-pcx1}" height="{COLS["f"]-COLS["e"]+16}" rx="3" fill="#2D3748"/>')
add(f'<circle cx="{pcx1+6}" cy="{COLS["e"]-1}" r="2.5" fill="#CBD5E0"/>')
add(f'<text x="{(pcx1+pcx2)/2}" y="{(COLS["e"]+COLS["f"])/2+4}" font-size="9" fill="#FFFFFF" text-anchor="middle">PC817</text>')
for h in ("e10", "e11", "f10", "f11"):
    x, y = hole(h); add(f'<circle cx="{x}" cy="{y}" r="3.2" fill="#CBD5E0"/>')
dx1, dy1 = hole("d10"); dx2, _ = hole("d11")
add(f'<rect x="{dx1-2}" y="{dy1-5}" width="{dx2-dx1+4}" height="10" rx="3" fill="#1B1F27"/><rect x="{dx1-2}" y="{dy1-5}" width="5" height="10" fill="#E5E7EB"/>')
add(f'<text x="{(dx1+dx2)/2}" y="{dy1-9}" font-size="10" font-weight="700" fill="{INK}" text-anchor="middle">D1</text>')

# harmonics divider
wire("e5", "a20", C["ac"], bend=-60)
resistor("b20", "b24", "R2a 10k", ly=-10)
resistor("c24", "c28", "R2b 10k", ly=-10)
resistor("d28", "d32", "R2c 10k", ly=-10)
resistor("a32", "T-30", "R3 1k", lx=-26, ly=4)
cx1, cy1 = hole("e32"); cx2, cy2 = hole("f32")
add(f'<line x1="{cx1}" y1="{cy1}" x2="{cx2}" y2="{cy2}" stroke="#7B8794" stroke-width="2.5"/>')
add(f'<rect x="{cx1-9}" y="{cy1+10}" width="18" height="24" rx="5" fill="#2B4C9B"/><rect x="{cx1-9}" y="{cy1+10}" width="5" height="24" fill="#D1D5DB"/>')
add(f'<text x="{cx1+16}" y="{cy1+26}" font-size="11.5" font-weight="700" fill="{C["analog"]}">C1 1µF (− on e32)</text>')
for p in ((cx1, cy1), (cx2, cy2)):
    add(f'<circle cx="{p[0]}" cy="{p[1]}" r="3.2" fill="#4B5563"/>')
resistor("g32", "B+30", "R4 10k", lx=-30, ly=4)
resistor("h32", "B-34", "R5 10k", lx=28, ly=4)

# status LEDs (top half, rows 33-44)
def led(hp, hm, col, label):
    (x1, y1), (x2, y2) = hole(hp), hole(hm)
    add(f'<line x1="{x1}" y1="{y1}" x2="{x1+6}" y2="{y1+22}" stroke="#7B8794" stroke-width="2.5"/><line x1="{x2}" y1="{y2}" x2="{x2-6}" y2="{y2+22}" stroke="#7B8794" stroke-width="2"/>')
    cx, cy = (x1 + x2) / 2, y1 + 30
    add(f'<circle cx="{cx}" cy="{cy}" r="13" fill="{col}" fill-opacity=".9" stroke="#0B1220" stroke-width="1.2"/>')
    add(f'<circle cx="{cx-4}" cy="{cy-4}" r="3.5" fill="#FFFFFF" fill-opacity=".7"/>')
    add(f'<text x="{x1-2}" y="{y1+26}" font-size="11" font-weight="700" fill="{INK}" text-anchor="end">+</text>')
    add(f'<text x="{cx}" y="{cy+28}" font-size="11.5" font-weight="700" fill="{col}" text-anchor="middle">{label}</text>')
    for x, y in ((x1, y1), (x2, y2)):
        add(f'<circle cx="{x}" cy="{y}" r="3.2" fill="#4B5563"/>')
resistor("b33", "b36", "330Ω", ly=-10)
led("c36", "c37", C["ledw"], "LED A Wi-Fi")
resistor("b39", "b42", "330Ω", ly=-10)
led("c42", "c43", C["ledb"], "LED B setup")

# ---- jumpers on the board
wire("c11", "T-11", INK)                              # transformer B to GND rail
wire("g10", "a55", C["pulse"], pts=[(rx(10), 700), (118, 700), (118, 250), (rx(55), 250)])
wire("g11", "B-11", INK)
wire("i32", "a49", C["analog"], pts=[(rx(32), 712), (104, 712), (104, 262), (rx(49), 262)])
wire("a59", "T-59", INK); wire("a60", "T+60", C["v5"])
wire("j59", "B-59", INK); wire("j60", "B+60", C["v33"])
wire("a53", "a33", C["ledw"], bend=-46)                # D25 -> LED A
wire("a52", "a39", C["ledb"], bend=-28)                # D33 -> LED B
wire("a37", "T-38", INK)                               # LED A minus strip to GND rail
wire("a43", "T-44", INK)                               # LED B minus strip to GND rail
wire("T-2", "B-2", INK, pts=[(rx(2) - 44, COLS["T-"]), (rx(2) - 44, COLS["B-"])])
# C2 across the top rails at row 62
c2x, _ = hole("T+62")
add(f'<line x1="{c2x}" y1="{COLS["T+"]}" x2="{c2x+10}" y2="{COLS["T+"]-30}" stroke="#7B8794" stroke-width="2.5"/><line x1="{c2x}" y1="{COLS["T-"]}" x2="{c2x+18}" y2="{COLS["T+"]-30}" stroke="#7B8794" stroke-width="2.5"/>')
add(f'<rect x="{c2x+2}" y="{COLS["T+"]-66}" width="24" height="36" rx="6" fill="#2B4C9B"/><rect x="{c2x+19}" y="{COLS["T+"]-66}" width="7" height="36" fill="#D1D5DB"/>')
add(f'<text x="{c2x-6}" y="{COLS["T+"]-52}" font-size="11.5" font-weight="700" fill="{C["v5"]}" text-anchor="end">C2 470µF</text>')
add(f'<text x="{c2x-6}" y="{COLS["T+"]-38}" font-size="10.5" fill="{INK}" text-anchor="end">+ leg in + rail</text>')

# ---- off-board parts
def box(x, y, w, h, title, sub, col, fill):
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="{fill}" stroke="{col}" stroke-width="2"/>')
    add(f'<text x="{x+w/2}" y="{y+h/2-4}" font-size="14" font-weight="700" fill="{INK}" text-anchor="middle">{title}</text>')
    add(f'<text x="{x+w/2}" y="{y+h/2+14}" font-size="11.5" fill="#374151" text-anchor="middle">{sub}</text>')

box(64, 70, 150, 90, "Wall socket", "230 V AC", C["mains"], "#FDECEA")
box(250, 82, 120, 66, "Fuse", "T250 mA slow-blow", C["mains"], "#FDECEA")
box(410, 64, 190, 104, "isb-01 transformer", "230 V → 12 V AC (keep)", C["ac"], "#FFF4E0")
add(f'<path d="M 214 102 L 250 102 M 370 102 L 410 102" stroke="{C["mains"]}" stroke-width="4" stroke-linecap="round"/>')
add(f'<path d="M 214 136 L 232 136 Q 240 136 240 150 L 240 176 L 392 176 L 392 136 L 410 136" fill="none" stroke="{C["mains"]}" stroke-width="4" stroke-linecap="round" stroke-linejoin="round"/>')
add(f'<text x="226" y="96" font-size="11" font-weight="700" fill="{C["mains"]}">L</text><text x="222" y="130" font-size="11" font-weight="700" fill="{C["mains"]}">N</text>')
wire((440, 168), "a5", C["ac"], pts=[(440, 200), (rx(5), 200)])
wire((480, 168), "a11", INK, pts=[(480, 222), (rx(11), 222)])
add(f'<text x="446" y="190" font-size="11.5" font-weight="700" fill="{C["ac"]}">A</text>')
add(f'<text x="486" y="190" font-size="11.5" font-weight="700" fill="{INK}">B</text>')

# power cluster, top right
box(880, 40, 160, 70, "Phone charger", "5 V 2 A, same socket", C["v5"], "#FCE7F3")
box(1100, 30, 190, 92, "J5019", "set OUT to 5.0 V first", C["v5"], "#FCE7F3")
box(1340, 40, 150, 70, "1S BMS", "protection board", C["bat"], "#FBEFE6")
box(1540, 40, 170, 70, "18650 cell", "2600 mAh in holder", C["bat"], "#FBEFE6")
add(f'<path d="M 1040 75 L 1100 75" stroke="{C["v5"]}" stroke-width="4" stroke-linecap="round"/>')
add(f'<path d="M 1290 62 L 1340 62" stroke="{C["bat"]}" stroke-width="4"/><path d="M 1290 90 L 1340 90" stroke="{INK}" stroke-width="4"/>')
add(f'<path d="M 1490 62 L 1540 62" stroke="{C["bat"]}" stroke-width="4"/><path d="M 1490 90 L 1540 90" stroke="{INK}" stroke-width="4"/>')
add(f'<text x="1296" y="56" font-size="10" fill="{C["bat"]}">BAT+ P+</text><text x="1496" y="56" font-size="10" fill="{C["bat"]}">B+ +</text>')
wire((1180, 122), "T+56", C["v5"], pts=[(1180, 200), (rx(56), 200)])
wire((1220, 122), "T-58", INK, pts=[(1220, 180), (rx(58), 180)])
add(f'<text x="1190" y="218" font-size="11.5" font-weight="700" fill="{C["v5"]}">OUT+ → top + rail</text>')
add(f'<text x="1228" y="172" font-size="11.5" font-weight="700" fill="{INK}">OUT− → top − rail</text>')

# GPS, right end
box(1600, 360, 140, 230, "GPS NEO-M8", "antenna by a window", C["gps"], "#E6F7FA")
pins = [("PPS", 390), ("RX", 420), ("TX", 450), ("GND", 520), ("VCC", 556)]
for n, y in pins:
    add(f'<text x="1608" y="{y+4}" font-size="11" font-weight="700" fill="{C["gps"] if n not in ("GND","VCC") else (INK if n=="GND" else C["v33"])}">{n}</text>')
wire((1600, 390), "a54", C["gps"], pts=[(1580, 390), (1580, 226), (rx(54), 226)])
wire((1600, 420), "j54", C["gps"], pts=[(1570, 420), (1570, 610), (rx(54), 610)])
wire((1600, 450), "j55", C["gps"], pts=[(1560, 450), (1560, 600), (rx(55), 600)])
wire((1600, 520), "B-62", INK, pts=[(1590, 520), (1590, COLS["B-"]), ])
wire((1600, 556), "B+62", C["v33"], pts=[(1596, 556), (1596, COLS["B+"])])

# hole tags
tag("a5", "a5", C["ac"], dy=-9); tag("a11", "a11", INK, dy=-9)
tag("g10", "g10", C["pulse"], dy=20); tag("g11", "g11", INK, dx=14, dy=20)
tag("a20", "a20", C["ac"], dy=-9); tag("i32", "i32", C["analog"], dx=-10, dy=-8, anchor="end")

body = "\n".join(svg)
legend = [("mains", "230 V: dangerous"), ("ac", "12 V AC"), ("gnd", "GND"), ("v5", "5 V"), ("bat", "battery"),
          ("v33", "3.3 V"), ("pulse", "pulse to D27"), ("analog", "voltage sense to D34"), ("gps", "GPS"), ("ledw", "LED A (D25)"), ("ledb", "LED B (D33)")]
leg = "".join(f'<div style="display: flex; align-items: center; gap: 8px"><span style="display: inline-block; width: 26px; height: 5px; border-radius: 3px; background: {C[k]}"></span><span>{t}</span></div>' for k, t in legend)

rows = [
 ("Transformer A", "a5"), ("Transformer B", "a11"), ("B to GND", "c11 → top − rail"), ("R1 3.3k", "b5 → b10"),
 ("PC817 (dot at e10)", "e10, e11, f10, f11"), ("D1, stripe on d10", "d10 → d11"), ("Pulse to ESP32", "g10 → a55 (D27)"), ("PC817 pin 3", "g11 → bottom − rail"),
 ("A to divider", "e5 → a20"), ("R2a, R2b, R2c", "b20→b24, c24→c28, d28→d32"), ("R3 1k", "a32 → top − rail"), ("C1 1µF", "e32 (−) → f32 (+)"),
 ("R4 10k", "g32 → bottom + rail"), ("R5 10k", "h32 → bottom − rail"), ("Sense to ESP32", "i32 → a49 (D34)"), ("ESP32", "pins in b46–b60 and i46–i60"),
 ("ESP32 GND / VIN", "a59 → top −, a60 → top +"), ("ESP32 GND / 3V3", "j59 → bottom −, j60 → bottom +"), ("GND rails joined", "top − to bottom − at row 2"), ("C2 470µF", "top + / top − at row 62"),
 ("J5019 OUT+ / OUT−", "top + rail / top − rail"), ("GPS PPS", "a54 (D26)"), ("GPS RX / TX", "j54 (TX2) / j55 (RX2)"), ("GPS VCC / GND", "bottom + / bottom − rail"),
 ("LED A wire (Wi-Fi)", "a53 (D25) → a33"), ("LED A 330Ω", "b33 → b36"), ("LED A legs", "+ c36, − c37"), ("LED A to GND", "a37 → top − rail"),
 ("LED B wire (setup hotspot)", "a52 (D33) → a39"), ("LED B 330Ω", "b39 → b42"), ("LED B legs", "+ c42, − c43"), ("LED B to GND", "a43 → top − rail"),
 ("LED colours", "blue or white LED: use 100Ω"),
]
table = "".join(f'<div style="display: flex; justify-content: space-between; gap: 10px; padding: 4px 0; border-bottom: 1px solid #E5E7EB"><span style="color: #4B5563">{a}</span><b style="text-align: right">{b}</b></div>' for a, b in rows)

html = f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>isb-01 v2 on a full-size breadboard</title>
<script src="./support.js"></script>
</head>
<body>
<x-dc>
<helmet>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;700&amp;family=Inter:wght@400;500;600;700&amp;display=swap">
<style>
body{{margin:0}}
a{{color:#0F6E56}}a:hover{{color:#085041}}
</style>
</helmet>
<div style="width: {W}px; height: {H}px; box-sizing: border-box; padding: 40px 48px 36px; background: #FBFAF7; color: {INK}; font-family: Inter, system-ui, sans-serif; display: flex; flex-direction: column; gap: 14px">
<header style="display: flex; justify-content: space-between; align-items: flex-end; border-bottom: 3px solid {INK}; padding-bottom: 10px">
<div>
<div style="font: 600 13px/1 Inter, sans-serif; color: #B45309; margin-bottom: 8px">GridPrint · isb-01 upgrade</div>
<h1 style="margin: 0; font: 700 32px/1.05 'Space Grotesk', sans-serif">isb-01 v2 on a full-size breadboard</h1>
</div>
<div style="font-size: 13px; line-height: 1.4; color: #4B5563; text-align: right">830-point board, rows 1 to 63<br>Same circuit as the wiring diagram, plus status LEDs</div>
</header>
<figure style="margin: 0; background: #FFFFFF; border: 1px solid #D6D9DF; border-radius: 10px; padding: 6px">
<svg viewBox="0 0 1780 760" width="1672" height="714" role="img" aria-label="isb-01 v2 laid out on a full-size breadboard: pulse circuit at rows 5 to 11, voltage divider at rows 20 to 32, status LEDs at rows 33 to 43, ESP32 across the gap at rows 46 to 60, GPS, power and transformer off the board" style="display: block; font-family: Inter, sans-serif">
{body}
</svg>
</figure>
<div style="display: grid; grid-template-columns: 2.6fr 1fr; gap: 24px; font-size: 12.5px; line-height: 1.35">
<section>
<h2 style="margin: 0 0 6px; font: 700 17px/1.2 'Space Grotesk', sans-serif">Every hole</h2>
<div style="display: grid; grid-template-columns: 1fr 1fr 1fr; column-gap: 26px">{table}</div>
</section>
<section style="display: flex; flex-direction: column; gap: 10px">
<h2 style="margin: 0; font: 700 17px/1.2 'Space Grotesk', sans-serif">Wire colours</h2>
<div style="display: grid; grid-template-columns: 1fr 1fr; gap: 6px 12px">{leg}</div>
<div style="background: #FFF4E0; border: 1px solid #F2C27B; border-radius: 8px; padding: 10px 12px; color: #374151">On many full-size boards the rails are <b>split in the middle</b> (a gap in the red and blue lines near row 32). Check with the meter's beep mode. If yours is split, bridge each rail across the gap with a short wire.</div>
<div style="background: #FDECEA; border: 1px solid #E9B4AE; border-radius: 8px; padding: 10px 12px; color: #374151"><b style="color: #C0392B">Nothing at 230 V touches the breadboard.</b> Mains stops at the transformer. Only its 12 V output wires come onto the board.</div>
</section>
</div>
</div>
</x-dc>
<script type="text/x-dc" data-dc-script data-props='{{"$preview":{{"width":{W},"height":{H}}}}}'>
class Component extends DCLogic {{
renderVals() {{ return {{}}; }}
}}
</script>
</body>
</html>
'''
open("project/Isb01v2Board.dc.html", "w").write(html)
print(len(html))
