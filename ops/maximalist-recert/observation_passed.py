#!/usr/bin/env python3
"""Print True when a Maximalist observation's generator verdict passed, else False (never raises)."""
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        print(json.load(handle)["verdict"]["passed"] is True)
except Exception:  # noqa: BLE001
    print(False)
