#!/usr/bin/env bash
# HAMMER (Linux) recert signer wrapper. Replaces the old Windows-only wrapper that
# lived under C:/ECHO_OMEGA_PRIME/... and vanished in the Linux conversion.
#
# Usage:
#   sign_recert.sh --check [expected_key_id]
#       Fail-closed readiness proof, NO signing: signer + python3/cryptography present,
#       collector key file present with 0600-or-stricter perms, and (when an expected
#       public key id is given) the key on this host is that key. Prints
#       HAMMER_SIGNER_READY. recert_weekly.sh runs this BEFORE the metered journey,
#       so a missing signer/key can never spend first and fail after.
#   sign_recert.sh <tag> <source_commit> <target_digest> <env_digest> [expected_key_id]
#       Verify runs/<tag>.observation.json independently and sign it with
#       hammer_sign_maximalist_e2e_v2.py. Prints HAMMER_ATTESTATION_OK on success.
#
# Configurable paths (env), Linux defaults, no Windows paths anywhere:
#   RECERT_SIGNER_DIR  default: directory containing this script
#   RECERT_RUNS_DIR    default: $RECERT_SIGNER_DIR/runs
#   RECERT_LEDGER      default: $RECERT_SIGNER_DIR/signed-runs.json
#   RECERT_KEY         default: $HOME/.echo/certforge/maximalist-recert/collector-key.pem
#                      (provisioned out of band, 0600, never in git/chat/logs;
#                       the private key never leaves this host)
#   RECERT_PYTHON      default: python3
#   RECERT_EXPECTED_KEY_ID  default expected public key id if not passed as an argument
set -u

fail() { echo "HAMMER_ATTESTATION_FAIL $*"; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || fail "signer_dir_unresolvable"
DIR="${RECERT_SIGNER_DIR:-$SCRIPT_DIR}"
RUNS="${RECERT_RUNS_DIR:-$DIR/runs}"
LEDGER="${RECERT_LEDGER:-$DIR/signed-runs.json}"
KEY="${RECERT_KEY:-$HOME/.echo/certforge/maximalist-recert/collector-key.pem}"
PY="${RECERT_PYTHON:-python3}"
SIGNER="$DIR/hammer_sign_maximalist_e2e_v2.py"

check_ready() {
  expected="${1:-${RECERT_EXPECTED_KEY_ID:-}}"
  [ -f "$SIGNER" ] || fail "signer_missing"
  command -v "$PY" >/dev/null 2>&1 || fail "python_missing"
  command -v git >/dev/null 2>&1 || fail "git_missing"
  [ -f "$KEY" ] || fail "collector_key_missing"
  # Load-and-identify only, in-process: no signature is produced, no key value printed.
  "$PY" - "$SIGNER" "$KEY" "$expected" <<'PYEOF' || exit 1
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("hammer_sign", sys.argv[1])
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
try:
    key_id = mod.collector_key_id(mod.load_collector_key(Path(sys.argv[2])))
except mod.AttestationError as exc:
    print(f"HAMMER_ATTESTATION_FAIL {exc}"); sys.exit(1)
if sys.argv[3] and key_id != sys.argv[3]:
    print("HAMMER_ATTESTATION_FAIL collector key id mismatch"); sys.exit(1)
print(f"HAMMER_SIGNER_READY key_id={key_id}")
PYEOF
}

if [ "${1:-}" = "--check" ]; then
  check_ready "${2:-}"
  exit 0
fi

[ $# -ge 4 ] || fail "usage"
tag="$1"; commit="$2"; target="$3"; env_digest="$4"; expected="${5:-${RECERT_EXPECTED_KEY_ID:-}}"
# Strict shapes: these arrive over ssh, never let them become paths or shell syntax.
case "$tag" in *[!A-Za-z0-9._-]*|*..*|"") fail "invalid_tag";; esac
printf '%s' "$commit" | grep -Eq '^[0-9a-f]{40}$' || fail "invalid_source_commit"
printf '%s' "$target" | grep -Eq '^[0-9a-f]{64}$' || fail "invalid_target_digest"
printf '%s' "$env_digest" | grep -Eq '^[0-9a-f]{64}$' || fail "invalid_environment_digest"
if [ -n "$expected" ]; then
  printf '%s' "$expected" | grep -Eq '^ed25519:[0-9a-f]{32}$' || fail "invalid_expected_key_id"
fi

check_ready "$expected" >/dev/null || exit 1
[ -f "$RUNS/$tag.observation.json" ] || fail "observation_missing"
mkdir -p "$RUNS" || fail "runs_dir_unwritable"

args=(--observation "$RUNS/$tag.observation.json" --key "$KEY"
      --output "$RUNS/$tag.attestation.json" --report "$RUNS/$tag.hammer-report.json"
      --source-commit "$commit" --target-identity-digest "$target"
      --environment-identity-digest "$env_digest" --ledger "$LEDGER")
[ -n "$expected" ] && args+=(--expected-key-id "$expected")
exec "$PY" "$SIGNER" "${args[@]}"
