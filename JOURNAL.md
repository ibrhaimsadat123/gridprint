---
title: "GridPrint Station: a grid-fingerprint sensor board"
github: "https://github.com/ibrhaimsadat123/gridprint"
description: "GridPrint verifies when (and where) an audio or video recording was made, using the hum of the power grid. The grid's frequency drifts a little every second (49.4 to 50.6 Hz in Pakistan), the same everywhere on the grid, and recordings quietly capture it. Match a recording's hum against a log of the real grid and you get its true timestamp, and edits show up as breaks in the pattern. I've already matched a WhatsApp-compressed phone video to the exact second (fit 0.995).\n\nThe log comes from reference stations I built. Station isb-01 has been running in my hostel room in Islamabad on an ESP32 on a breadboard: it times every grid cycle to the microsecond, catches power cuts to the millisecond, measures harmonics (THD) and mains voltage, and uploads live to the GridPrint site. It has its own Wi-Fi setup hotspot and over-the-air firmware updates with automatic rollback.\n\nWhat I'm building here: a proper PCB for the station, so I can build more of them and put them in other cities (Lahore first) without the breadboard faults that cost me hours (split rails, a missing ground). Isolated 12 V AC input (no mains on the board), optocoupler pulse circuit, voltage-sense divider, plug-in ESP32 and GPS, 18650 battery backup for load-shedding, status LEDs, test points and a printed enclosure. Firmware and server are open source."
created_at: "2026-12-05"
total_time: "33h"
---

# December 5, 2026: Breadboard prototype running, PCB requirements set
<!-- fabricate:entry 4815 -->

## Where the project starts

Before designing the board I wanted a working prototype, so the PCB copies a circuit I know works instead of a guess. Station **isb-01** is that prototype: an ESP32 DevKit on a breadboard, packed into a cardboard box next to the socket in my hostel room in Islamabad. It has been logging the grid live to the GridPrint server with 100% coverage.

What the prototype does right now:
- Times every mains cycle to the microsecond (pulse from a small transformer into an optocoupler, read with a GPIO interrupt)
- Catches power cuts to the millisecond
- Measures harmonics (THD, using a Hann-window DFT at exact multiples of the measured frequency) and mains voltage
- Has a Wi-Fi setup hotspot (it replaced Bluetooth, which crashed the board from lack of memory) and over-the-air firmware updates with automatic rollback
- Lets the server spot load-shedding: the whole hostel runs on a UPS, and the UPS output sits flat at about 50.046 Hz, so flat stretches mean the mains is off

## Why it needs a PCB

The breadboard cost me hours of debugging. The harmonics read 0 mV because the second transformer's ground wasn't connected, and loose jumpers split the rails. The box also has mains wiring in it, which shouldn't be there long term. A PCB fixes all of this and lets me build identical stations for other cities, Lahore first.

## Requirements I set for the board

- Isolated 12 V AC input from a wall adapter, so no mains on the board
- Optocoupler zero-crossing pulse circuit (same as the prototype)
- Voltage-sense divider into the ESP32 ADC
- Plug-in sockets for the ESP32 DevKit and the GPS module (for time and position)
- 18650 battery backup with a charger, so the station keeps timing through load-shedding
- Two status LEDs, test points on every rail, and a 3D-printed enclosure

## Next

Install KiCad 9, photograph the J5019 charger board, the GPS module and the transformer output to get exact footprints and pinouts, then draw the schematic and price a BOM for 3 stations.

![](https://fabricate.hackclub-assets.com/a988cfbacc12308c1ebdcde20a935f16f385328c0d1bc6f0859d79b4c1d40e32/image-jpeg/WhatsApp%20Image%202026-12-06%20at%203.23.12%20AM%20%281%29.jpeg)
![](https://fabricate.hackclub-assets.com/e1d1d4aa5e435a15e1ff6f085958a547f9eeacfcbf16fdc56d047bff52bcd00d/image-jpeg/WhatsApp%20Image%202026-12-06%20at%203.23.13%20AM%20%281%29.jpeg)
![](https://fabricate.hackclub-assets.com/53917dc2b3b57e8ecafeb3f01c8a86d7942e57fb6632a3585818d41812ad4f4c/image-jpeg/WhatsApp%20Image%202026-12-06%20at%203.23.14%20AM%20%282%29.jpeg)
![](https://fabricate.hackclub-assets.com/0c68b2fca6decb3c06d3b95160c84c60a0d1edd6aeef21b701b9c048ce7ae013/image-jpeg/WhatsApp%20Image%202026-12-06%20at%203.23.14%20AM.jpeg)

**Total time spent: 24h**

# December 7, 2026: Schematic, layout, routing and Gerbers for the station PCB
<!-- fabricate:entry 5123 -->

I took the board from an empty KiCad project to files I can send to a fab, all drawn and routed by hand in KiCad 10.

**Schematic.** I copied the circuit that already works on my breadboard station: 12 V AC in through a screw terminal, a 1N4007 and divider into the PC817 optocoupler for the zero-crossing pulse (PULSE net), a divider into the ESP32 ADC for mains voltage (WAVE net), sockets for the ESP32 DevKit and the NEO-6M GPS (TX, RX and PPS), headers for the J5019 charger and the 18650 backup, two status LEDs and five test points. I ran ERC until it was clean.

**Layout.** The board is 90 x 65 mm with four M3 holes. The ESP32 sockets sit at the edge so the module's antenna hangs over free space, and I put a copper keepout over the antenna strip so no tracks or pour run under it. The optocoupler and the AC input are on one side, away from the ESP32.

**Routing.** I routed every net myself, no autorouter. Signal nets are 0.25 mm and the power nets (CHG_IN+, BAT+, VBOOST) are wider. I used B.Cu for most hops because through-hole pads already reach both layers, and a few vias where I had to cross. GND is a two-layer pour with thermal reliefs. This took the longest, because the last 3 or 4 nets would not fit until I moved a few tracks.

**Checks and fab prep.** DRC is at 0 errors, 0 warnings, 0 unconnected and 0 schematic parity issues. I fixed the silkscreen clearance warnings by moving labels, added the board name, version and "12 V AC" next to the input, then plotted Gerbers and the drill files and zipped them. I checked the board in the 3D viewer from the top, bottom and an angle.

**Budget.** I priced everything from Electrobes in Pakistan with a 10% cushion. The parts for 3 stations come to about Rs 31,000 including the modules, and the PCB and shipping are the rest. It stays well inside the grant.

Next: the 3D-printed enclosure, then submit the design review.

![](https://fabricate.hackclub-assets.com/63c5ab1776a454e8775efbde5ab070ded787ee3fc633c713cf050ea77b8eb076/image-png/Screenshot%202026-12-08%20031605.png)
![](https://fabricate.hackclub-assets.com/e024b2f50d1e0f3f00c64e9cf308cb53fb8388ddd0b1a61e4d8956a996929c6d/image-png/Screenshot%202026-12-08%20031641.png)
![](https://fabricate.hackclub-assets.com/bdf8af17f2085c82f8cf48e1a43ba7df5da871250983fa0eeaae2968997c74aa/image-png/Screenshot%202026-12-08%20031700.png)

**Total time spent: 9h**
