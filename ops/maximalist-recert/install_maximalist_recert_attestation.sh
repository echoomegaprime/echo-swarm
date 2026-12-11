#!/usr/bin/env bash
# Verify a HAMMER-signed Maximalist production E2E attestation and install it for CertForge.
# v2 of /home/forge/stage/install_maximalist_attestation.sh (2026-09-02 record, hardcoded to 53fe74b4).
# Usage: install_maximalist_recert_attestation.sh <signed-attestation.json> [config]
set -euo pipefail

source_path="${1:?signed attestation path required}"
here="$(cd "$(dirname "$0")" && pwd)"
config="${2:-$here/recert-config.json}"
read_config() { python3 -c 'import functools,json,sys; print(functools.reduce(lambda a, k: a[k], sys.argv[2:], json.load(open(sys.argv[1]))))' "$config" "$@"; }
target_digest="$(read_config target_identity_digest)"
environment_digest="$(read_config environment_identity_digest)"
source_commit="$(read_config source_commit)"
collector_key_id="$(read_config hammer collector_key_id)"
trust_dir="$(read_config certforge trusted_keys)"
attestation_dir="$(read_config certforge attestation_dir)"
destination="${attestation_dir}/${target_digest}.${environment_digest}.json"
source_sha="$(sha256sum "${source_path}" | awk '{print $1}')"

/home/forge/echo-certification-forge-current/.venv/bin/python - \
  "${source_path}" "${trust_dir}" "${target_digest}" "${environment_digest}" "${source_commit}" "${collector_key_id}" <<'PY'
from datetime import UTC, datetime
from pathlib import Path
import sys
from echo_certification_forge.production_e2e import load_signed_attestation

source, trust, target, environment, commit, key_id = sys.argv[1:]
verified = load_signed_attestation(Path(source), Path(trust))
payload = verified.payload
assert verified.collector_key_id == key_id, "collector key"
assert payload["schema_version"] == "certforge.production-e2e.v1", "schema"
assert payload["profile"] == "generic-production-v1", "profile"
assert payload["target_identity_digest"] == target, "target"
assert payload["environment_identity_digest"] == environment, "environment"
assert payload["source_commit"] == commit and payload["deployment_sha"] == commit, "commit"
assert payload["stability_probe_count"] >= 3, "stability"
assert payload["checks"] and all(payload["checks"].values()), "checks"
expires = datetime.fromisoformat(str(payload["expires_at"]).replace("Z", "+00:00"))
assert expires > datetime.now(UTC), "attestation expired"
print("ATTESTATION_SIGNATURE_AND_IDENTITY_OK", payload["attestation_id"], "expires_at", payload["expires_at"])
PY

if sudo -n test -f "${destination}"; then
  sudo -n install -d -m 0755 "${attestation_dir}/archive"
  sudo -n cp -a -- "${destination}" "${attestation_dir}/archive/$(basename "${destination}").$(date -u +%Y%m%dT%H%M%SZ)"
fi
temporary="${destination}.tmp.$$"
sudo -n install -m 0644 -o root -g root "${source_path}" "${temporary}"
sudo -n mv -f "${temporary}" "${destination}"
installed="$(sudo -n sha256sum "${destination}" | awk '{print $1}')"
[[ "${installed}" == "${source_sha}" ]] || { echo "ATTESTATION_INSTALL_READBACK_MISMATCH" >&2; exit 3; }
printf 'ATTESTATION_INSTALLED path=%s sha256=%s\n' "${destination}" "${installed}"
