"""Turn the secret header of the PythonAnywhere WSGI file into ~/.config/gridprint/env.json.

Runs the header (everything before the server code) and keeps only the environment variables it sets.
Prints variable NAMES only, never values.
Usage: python3 import_env.py path/to/wsgi.py
"""
import json
import os
import sys

MARKER = '"""GridPrint server v4'
src = open(sys.argv[1], encoding="utf-8").read().replace("\r\n", "\n")
i = src.find(MARKER)
if i < 0:
    raise SystemExit("server marker not found; is this the GridPrint WSGI file?")
before = dict(os.environ)
exec(compile(src[:i], "wsgi-header", "exec"), {"__name__": "wsgi_header"})
env = {k: v for k, v in os.environ.items() if k.startswith("GRIDPRINT_") and before.get(k) != v}
env.pop("GRIDPRINT_DATA", None)            # Nest uses the defaults, ~/gridprint-data and ~/gridprint-auth
env.pop("GRIDPRINT_AUTH", None)
env.pop("GRIDPRINT_INSECURE_COOKIES", None)
if "GRIDPRINT_TOKEN" not in env:
    raise SystemExit("no GRIDPRINT_TOKEN in the header; stopping")
out = os.path.expanduser("~/.config/gridprint/env.json")
os.makedirs(os.path.dirname(out), mode=0o700, exist_ok=True)
fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as fh:
    json.dump(env, fh)
print("saved", out, "with:", ", ".join(sorted(env)))
