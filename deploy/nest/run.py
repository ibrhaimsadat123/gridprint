"""Start the GridPrint server on Nest.

Loads secrets from ~/.config/gridprint/env.json (0600, never in GitHub), then runs
server/gridprint_server.py stand-alone on 127.0.0.1:$PORT. Caddy forwards the site to it.
"""
import json
import os
import runpy
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ENV = os.path.expanduser("~/.config/gridprint/env.json")

with open(ENV) as fh:
    for k, v in json.load(fh).items():
        os.environ.setdefault(k, str(v))
sys.argv = [os.path.join(HERE, "..", "..", "server", "gridprint_server.py")]
runpy.run_path(sys.argv[0], run_name="__main__")
