# One-minute benchmark

`run.py` grades a matching method on 57 one-minute clips (33 iPhone, 23 Windows laptop, 1 laptop without hum),
each searched against its own day's log and 3 wrong days (228 searches). A method file defines
`locate(rec_path, log_path) -> {best_unix, conf}`. The clips and `cases.json` live outside the repo
(they come from private recordings); ask Ibrahim. Results on 18 Dec 2026 (match.py v5, blind search):
phone right time 30/33, confident and correct 24/33 at <=1% false alarms; laptop never confident at 1 minute;
highest wrong-day confidence 1.9 (below POSSIBLE).
