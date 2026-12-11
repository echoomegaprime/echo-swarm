#!/bin/bash
# echo-swarm-recert: keep the Echo Swarm (MAXIMALIST_RECONSTRUCTED) production certification current.
# (ops-20260924) The R&D director only re-certifies promoted R&D proposals and cannot produce the fresh
# HAMMER-signed production E2E attestation this certification needs, so this runs the same flow as the
# 2026-09-24 re-certification:
#   live 40-seat journey (maximalist_e2e_observe.py) -> HAMMER signs (key never leaves HAMMER)
#   -> attestation installed -> CertForge certification with a NEW request key
#   -> ONLY if PRODUCTION_READY: publish + bind_maximalist_recert.sh (which re-verifies and rolls back).
# It acts only when the bound certificate is invalid or expires within RECERT_WINDOW_HOURS (default 48),
# so the daily timer yields one run per 7-day certificate, with a next-day retry after a failure.
# Exit 0 = current or re-certified; exit 1 = attempted and failed (see runs/<tag>.pipeline.log).
set -u
D=/home/forge/stage/maximalist-recert
CONFIG="$D/recert-config.json"
PROJECT=prj_42105303a0d3180da26d369e
# Linux HAMMER (the Windows C:/ECHO_OMEGA_PRIME paths died in the 2026-12 conversion).
# One POSIX path serves both ssh and scp. Override by env for another approved signer host.
HAMMER_HOST="${RECERT_HAMMER_HOST:-hammer}"
HAMMER_DIR="${RECERT_HAMMER_DIR:-/home/hammer/echo/certforge/maximalist-recert}"
WINDOW_HOURS="${RECERT_WINDOW_HOURS:-48}"
cd "$D" || exit 1
tag="weekly-$(date -u +%Y%m%dT%H%M%SZ)"
log="runs/$tag.pipeline.log"
say() { echo "$(date -u +%FT%TZ) $*" | tee -a "$log"; }
cfg() { python3 -c 'import functools,json,sys; print(functools.reduce(lambda a, k: a[k], sys.argv[2:], json.load(open(sys.argv[1]))))' "$CONFIG" "$@"; }
commit="$(cfg source_commit)"; target="$(cfg target_identity_digest)"; env_digest="$(cfg environment_identity_digest)"
collector_key_id="$(cfg hammer collector_key_id)"
# Config values cross an ssh command line: strict shapes or stop, before anything spends.
printf '%s' "$commit" | grep -Eq '^[0-9a-f]{40}$' || { echo "STOP invalid source_commit in config"; exit 1; }
printf '%s' "$target" | grep -Eq '^[0-9a-f]{64}$' || { echo "STOP invalid target digest in config"; exit 1; }
printf '%s' "$env_digest" | grep -Eq '^[0-9a-f]{64}$' || { echo "STOP invalid environment digest in config"; exit 1; }
printf '%s' "$collector_key_id" | grep -Eq '^ed25519:[0-9a-f]{32}$' || { echo "STOP invalid collector_key_id in config"; exit 1; }
printf '%s' "$HAMMER_DIR" | grep -Eq '^/[A-Za-z0-9._/-]+$' || { echo "STOP invalid RECERT_HAMMER_DIR"; exit 1; }

# 0. Is the bound certificate still current?
remaining="$(python3 - "$target" <<'PY'
import json, shlex, subprocess, sys, urllib.request
from datetime import UTC, datetime
raw = subprocess.run(["systemctl", "show", "echo-swarm.service", "-p", "Environment", "--value"],
                     capture_output=True, text=True).stdout
env = dict(item.split("=", 1) for item in shlex.split(raw) if "=" in item)
url = env.get("ECHO_CERTFORGE_VERIFICATION_URL", "")
try:
    receipt = json.load(urllib.request.urlopen(url, timeout=30)) if url.startswith("https://") else {}
    payload = receipt.get("payload", {})
    ok = (receipt.get("valid") is True and payload.get("release_verdict") == "PRODUCTION_READY"
          and payload.get("target_identity_digest") == sys.argv[1])
    expires = datetime.fromisoformat(str(payload["expires_at"]).replace("Z", "+00:00"))
    print(int((expires - datetime.now(UTC)).total_seconds() // 3600) if ok else -1)
except Exception:
    print(-1)
PY
)"
if [ "${remaining:--1}" -gt "$WINDOW_HOURS" ]; then
  echo "$(date -u +%FT%TZ) certificate current (${remaining}h left, window ${WINDOW_HOURS}h); nothing to do"
  exit 0
fi
say "re-certification needed (remaining=${remaining}h) commit=$commit target=$target env=$env_digest"

# 1. Preconditions: CertForge queue idle, swarm worker ready and idle.
python3 certify_maximalist_recert.py --config "$CONFIG" queue >>"$log" 2>&1 || { say "STOP CertForge queue busy"; exit 1; }
health="$(curl -s -m 10 http://127.0.0.1:8358/health | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("ready"), d.get("active_runs"))' 2>/dev/null)"
[ "$health" = "True 0" ] || { say "STOP worker not ready/idle ($health)"; exit 1; }

# 1b. Signer readiness BEFORE the metered journey: Linux HAMMER wrapper, python/git,
#     collector key present (0600) and matching the configured public key id. No signing.
signer_check="$(ssh -o BatchMode=yes "$HAMMER_HOST" "bash $HAMMER_DIR/sign_recert.sh --check $collector_key_id" 2>&1)"
echo "$signer_check" >>"$log"
printf '%s' "$signer_check" | grep -q HAMMER_SIGNER_READY || { say "STOP HAMMER signer not ready (no journey spent)"; exit 1; }

# 2. Live 40-seat journey + observation (about 65 model calls).
python3 maximalist_e2e_observe.py --config "$CONFIG" --output "runs/$tag.observation.json" --max-wait 5400 >>"$log" 2>&1
[ "$(python3 observation_passed.py "runs/$tag.observation.json")" = True ] || { say "STOP observation did not pass"; exit 1; }

# 3. HAMMER signs (the collector key never leaves HAMMER; only non-secret JSON moves).
scp -q "runs/$tag.observation.json" "$HAMMER_HOST:$HAMMER_DIR/runs/$tag.observation.json" || { say "STOP relay to HAMMER failed"; exit 1; }
ssh -o BatchMode=yes "$HAMMER_HOST" "bash $HAMMER_DIR/sign_recert.sh $tag $commit $target $env_digest $collector_key_id" >"runs/$tag.sign.log" 2>&1
cat "runs/$tag.sign.log" >>"$log"
grep -q HAMMER_ATTESTATION_OK "runs/$tag.sign.log" || { say "STOP HAMMER signing failed"; exit 1; }
scp -q "$HAMMER_HOST:$HAMMER_DIR/runs/$tag.attestation.json" "$HAMMER_HOST:$HAMMER_DIR/runs/$tag.hammer-report.json" runs/ \
  || { say "STOP relay from HAMMER failed"; exit 1; }

# 4. Install the attestation and certify with a new request key.
bash install_maximalist_recert_attestation.sh "runs/$tag.attestation.json" >>"$log" 2>&1 || { say "STOP attestation install failed"; exit 1; }
python3 certify_maximalist_recert.py --config "$CONFIG" submit --project-id "$PROJECT" \
  --output "runs/$tag.certforge-snapshot.json" >"runs/$tag.certify.log" 2>&1
rc=$?
cat "runs/$tag.certify.log" >>"$log"
run_id="$(python3 -c 'import json,sys
for line in open(sys.argv[1]):
    try: d = json.loads(line)
    except ValueError: continue
    if d.get("run_id"): print(d["run_id"]); break' "runs/$tag.certify.log")"
if [ "$rc" -ne 0 ]; then
  say "certification NOT production-ready (run=$run_id rc=$rc); binding unchanged"
  exit 1
fi

# 5. PRODUCTION_READY only: publish, then bind (the bind script re-verifies and rolls back on failure).
python3 certify_maximalist_recert.py --config "$CONFIG" publish --run-id "$run_id" >"runs/$tag.publish.json" 2>>"$log"
verification_id="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["verification_id"])' "runs/$tag.publish.json" 2>/dev/null)"
[ -n "$verification_id" ] || { say "STOP publish failed for $run_id"; exit 1; }
bash bind_maximalist_recert.sh "$verification_id" "$run_id" "$CONFIG" >>"$log" 2>&1 || { say "STOP bind failed (rolled back)"; exit 1; }
say "RECERTIFIED run=$run_id verification=$verification_id"
exit 0
