#!/bin/bash
# ops-20260924 (swarm production E2E): the fusion worker reads the fleet roster only at startup and treats
# it as stale after MAXIMALIST_FLEET_MAX_AGE_SECONDS (36h). The daily roster refresh therefore never reached
# the running worker, and the swarm went unready (0 ready seats) on 2026-09-24 at about 15:17 CDT.
# This runs after a successful roster build. It restarts the worker once it has no active runs, waiting up
# to 45 minutes; if the worker stays busy it skips the reload and leaves it running.
set -u
health() { curl -s -m 10 http://127.0.0.1:8358/health; }
field() { python3 -c 'import json,sys
try: print(json.load(sys.stdin).get(sys.argv[1]))
except Exception: print("unavailable")' "$1"; }
for _ in $(seq 1 45); do
  active="$(health | field active_runs)"
  if [ "$active" = "0" ]; then
    systemctl restart echo-fusion-worker-v05.service
    for _ in $(seq 1 30); do
      sleep 2
      ready="$(health | field ready)"
      [ "$ready" = "True" ] && { echo "worker reloaded with fresh roster (ready=True)"; exit 0; }
    done
    echo "worker restarted but not ready after 60s (ready=$ready)" >&2
    # Nonzero so systemd marks the roster unit failed instead of hiding an unready worker.
    exit 1
  fi
  sleep 60
done
echo "worker busy for 45 min (active_runs=$active); roster reload skipped" >&2
# Deliberate skip (never restart mid-run), but visible: 75 (EX_TEMPFAIL), distinct from unready=1.
# NOTE: 50-reload-worker.conf ExecStartPost has no "-" prefix, so any nonzero marks the roster
# service failed; that visibility is intended, and the next daily timer run retries.
exit 75
