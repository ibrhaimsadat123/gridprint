"""GridPrint Station enclosure, written in CadQuery (Python CAD).

Builds a printed case (base + lid) around the KiCad board and writes one STEP
of the whole assembly: PCB with its components, placeholder ESP32 DevKit and
GPS module, the base and the lid.

    pip install cadquery
    python case/gridprint_case.py pcb_only.step hardware/gridprint-station/gridprint-station.step

The first argument is the board-only STEP exported from KiCad 10
(File > Export > STEP, board body and components, drill/place origin).

Coordinates: X = KiCad x, Y = -KiCad y, Z up, board underside at Z = 0.
All sizes are in millimetres.
"""
import sys
import cadquery as cq

PCB_STEP = sys.argv[1] if len(sys.argv) > 1 else "pcb_only.step"
OUT_STEP = sys.argv[2] if len(sys.argv) > 2 else "gridprint-station.step"

# ---- board (from the KiCad file) ---------------------------------------
X0, X1 = 100.0, 190.0           # board outline
Y0, Y1 = -125.0, -60.0          # (KiCad y 60..125, flipped)
PCB_T = 1.51
HOLES = [(104, -64), (186, -64), (104, -121), (186, -121)]   # M3 holes
TERMINAL_X = (166.7, 177.7)     # J1 screw terminal, on the bottom edge
DEVKIT_X = (110.0 + 135.4) / 2  # ESP32 DevKit centre line (J2/J3)
LED_X = (166.0, 173.0)          # D2, D3 on the top edge
LED_Z = PCB_T + 7.0

# ---- case parameters ----------------------------------------------------
WALL = 2.4
FLOOR = 2.0
GAP = 0.5                        # clearance board to wall
STANDOFF_H = 5.0                 # room for the solder tails under the PCB
POST_OD = 7.0
PILOT_D = 2.8                    # M3 self-tapping screw into the post
INNER_ABOVE_PCB = 48.0           # a standing GPS module is about 46 mm tall
LIP_H = 3.0
LIP_T = 1.2
FIT = 0.2                        # lid lip clearance

ix0, ix1 = X0 - GAP, X1 + GAP    # inner cavity
iy0, iy1 = Y0 - GAP, Y1 + GAP
ox0, ox1 = ix0 - WALL, ix1 + WALL
oy0, oy1 = iy0 - WALL, iy1 + WALL
z_floor_top = -STANDOFF_H
z_floor_bot = z_floor_top - FLOOR
z_wall_top = PCB_T + INNER_ABOVE_PCB


def box(x0, x1, y0, y1, z0, z1):
    return (cq.Workplane("XY")
            .box(x1 - x0, y1 - y0, z1 - z0, centered=False)
            .translate((x0, y0, z0)))


# ---- base ---------------------------------------------------------------
base = box(ox0, ox1, oy0, oy1, z_floor_bot, z_wall_top)
base = base.cut(box(ix0, ix1, iy0, iy1, z_floor_top, z_wall_top + 1))

for (hx, hy) in HOLES:
    post = (cq.Workplane("XY").circle(POST_OD / 2).extrude(STANDOFF_H)
            .translate((hx, hy, z_floor_top)))
    pilot = (cq.Workplane("XY").circle(PILOT_D / 2).extrude(STANDOFF_H + 0.2)
             .translate((hx, hy, z_floor_top)))
    base = base.union(post).cut(pilot)

# openings
# J1 screw terminal, bottom edge (Y low side)
base = base.cut(box(TERMINAL_X[0] - 0.5, TERMINAL_X[1] + 0.5,
                    oy0 - 1, iy0 + 1, PCB_T, PCB_T + 14.5))
# ESP32 micro-USB, bottom edge, above the socket height
base = base.cut(box(DEVKIT_X - 8.0, DEVKIT_X + 8.0,
                    oy0 - 1, iy0 + 1, 8.0, 17.0))
# battery and charger wires leave through the left wall
base = base.cut(box(ox0 - 1, ix0 + 1, -117.0, -80.0, PCB_T, PCB_T + 9.0))
# status LED windows, top edge (bend the LEDs 90 degrees to face the wall)
for lx in LED_X:
    hole = (cq.Workplane("XZ").circle(2.75).extrude(WALL + 2)
            .translate((lx, iy1 - 1, LED_Z)))
    base = base.cut(hole)

# ---- lid ----------------------------------------------------------------
lid = box(ox0, ox1, oy0, oy1, z_wall_top, z_wall_top + WALL)
lip_out = box(ix0 + FIT, ix1 - FIT, iy0 + FIT, iy1 - FIT,
              z_wall_top - LIP_H, z_wall_top)
lip_in = box(ix0 + FIT + LIP_T, ix1 - FIT - LIP_T,
             iy0 + FIT + LIP_T, iy1 - FIT - LIP_T,
             z_wall_top - LIP_H - 1, z_wall_top + 1)
lid = lid.union(lip_out.cut(lip_in))
# ventilation slots over the ESP32 and the regulator
for i in range(6):
    lid = lid.cut(box(112 + i * 4.5, 114.5 + i * 4.5, -110.0, -75.0,
                      z_wall_top - 0.5, z_wall_top + WALL + 0.5))

# ---- placeholder modules (not in the KiCad 3D models) --------------------
sock_h = 8.5
dk_z0 = PCB_T + sock_h
devkit = box(DEVKIT_X - 14.15, DEVKIT_X + 14.15, -113.5, -62.0,
             dk_z0, dk_z0 + 1.6)
devkit = devkit.union(box(DEVKIT_X - 9.0, DEVKIT_X + 9.0, -83.0, -62.5,
                          dk_z0 + 1.6, dk_z0 + 5.0))           # RF shield
devkit = devkit.union(box(DEVKIT_X - 4.0, DEVKIT_X + 4.0, -115.0, -113.5,
                          dk_z0 + 1.6, dk_z0 + 4.6))           # micro-USB

gps_x = 142.0 + 5.08            # centre of the 1x5 socket J4
gps = box(gps_x - 12.5, gps_x + 12.5, -66.8, -65.2,
          PCB_T + sock_h, PCB_T + sock_h + 36.0)

# ---- assemble and export --------------------------------------------------
pcb = cq.importers.importStep(PCB_STEP)

asm = cq.Assembly(name="gridprint-station")
asm.add(pcb, name="pcb", color=cq.Color(0.05, 0.35, 0.15))
asm.add(devkit, name="esp32_devkit_placeholder", color=cq.Color(0.1, 0.1, 0.1))
asm.add(gps, name="neo6m_gps_placeholder", color=cq.Color(0.1, 0.2, 0.6))
asm.add(base, name="case_base", color=cq.Color(0.8, 0.8, 0.85))
asm.add(lid, name="case_lid", color=cq.Color(0.9, 0.9, 0.95))
asm.save(OUT_STEP)

o = base.val().BoundingBox()
print("case outer size: %.1f x %.1f x %.1f mm (lid adds %.1f)"
      % (o.xlen, o.ylen, o.zlen, WALL))
print("wrote", OUT_STEP)
