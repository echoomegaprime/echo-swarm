#!/usr/bin/env bash
# Bind a PRODUCTION_READY Maximalist re-certification to the live Echo Swarm app (drop-in 95).
#
# v2 of /home/forge/stage/bind_maximalist_certificate_forge.sh, which stays as the record of the
# 2026-09-02 binding (it hardcodes release 53fe74b4 and verify_kqh0Zuep...). This version takes the
# new public verification id and run id, reads the exact target from recert-config.json, verifies the
# public receipt independently (Ed25519 signature, verdict, target, run, expiry) BEFORE touching
# production, and rolls back drop-in 95 if the app does not come back serving a valid certificate.
#
# Usage: bind_maximalist_recert.sh <verify_id> <cert_run_id> [config]
# Run ONLY after certify_maximalist_recert.py reported PRODUCTION_READY and the run was published.
set -euo pipefail

verification_id="${1:?verification id required}"
run_id="${2:?certification run id required}"
here="$(cd "$(dirname "$0")" && pwd)"
config="${3:-$here/recert-config.json}"
[[ "${verification_id}" =~ ^verify_[A-Za-z0-9_-]{16,64}$ ]] || { echo "CERT_BIND_FAIL bad_verification_id" >&2; exit 2; }
[[ "${run_id}" =~ ^cert_[0-9a-f]{40}$ ]] || { echo "CERT_BIND_FAIL bad_run_id" >&2; exit 2; }

read_config() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$config" "$1"; }
release_sha="$(read_config source_commit)"
target_digest="$(read_config target_identity_digest)"
base_url="https://cert.echo-op.com/v1/public/verifications/"
receipt_url="${base_url}${verification_id}"
dropin="/etc/systemd/system/echo-swarm.service.d/95-maximalist-certificate.conf"
evidence_dir="/var/lib/echo/deployments/maximalist-recert/${release_sha}-${run_id}"
backup="${evidence_dir}/95-maximalist-certificate.conf.before"
absent_marker="${evidence_dir}/95-maximalist-certificate.conf.before.absent"
receipt_file="${evidence_dir}/certforge-public-verification.json"
had_previous=0

if [[ "$(systemctl is-active echo-swarm.service)" != "active" ]]; then
  echo "CERT_BIND_FAIL service_not_active_before" >&2; exit 3
fi
if ! sudo -n grep -qx "Environment=ECHO_RELEASE_SHA=${release_sha}" /etc/systemd/system/echo-swarm.service.d/90-echo-swarm-exact-sha.conf; then
  echo "CERT_BIND_FAIL release_precondition_mismatch" >&2; exit 4
fi

work="$(mktemp -d /tmp/maximalist-recert-bind.XXXXXX)"
cleanup() { rm -rf -- "${work}"; }
trap cleanup EXIT
curl --fail --silent --show-error --max-time 30 "${receipt_url}" > "${work}/receipt.json"
issued_at="$(/home/forge/echo-certification-forge-current/.venv/bin/python - "${work}/receipt.json" "${target_digest}" "${run_id}" "${verification_id}" <<'PY'
import base64, json, sys
from datetime import UTC, datetime
from pathlib import Path
from cryptography.hazmat.primitives.serialization import load_pem_public_key

document = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
target, run_id, verification_id = sys.argv[2:5]
payload = document["payload"]
assert document["valid"] is True, "receipt not valid"
assert document["reasons"] == ["exact_certification_valid"], "receipt reasons"
assert document["verification_id"] == verification_id, "verification id"
assert payload["release_verdict"] == "PRODUCTION_READY", "verdict"
assert payload["run_outcome"] == "COMPLETE", "outcome"
assert payload["target_identity_digest"] == target, "target"
assert payload["run_id"] == run_id, "run id"
assert document["key_id"] == payload["signing_key_id"], "key id"
expires = datetime.fromisoformat(str(payload["expires_at"]).replace("Z", "+00:00"))
assert expires > datetime.now(UTC), "expired"
message = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
load_pem_public_key(document["public_key_pem"].encode("ascii")).verify(base64.b64decode(document["signature_b64"]), message)
print(payload["issued_at"])
PY
)"
echo "CERTFORGE_PUBLIC_RECEIPT_PRECONDITION_OK issued_at=${issued_at}"

cat > "${work}/95-maximalist-certificate.conf" <<EOF
[Service]
Environment=ECHO_CERTFORGE_VERIFICATION_URL=${receipt_url}
Environment=ECHO_CERTFORGE_TARGET_IDENTITY_DIGEST=${target_digest}
Environment=ECHO_BUILDER_AT=${issued_at}
EOF

sudo -n install -d -m 0755 -o root -g root "${evidence_dir}"
if sudo -n test -f "${dropin}"; then
  had_previous=1
  sudo -n cp -a -- "${dropin}" "${backup}"
else
  printf 'absent\n' | sudo -n tee "${absent_marker}" >/dev/null
fi

rollback() {
  status=$?
  if [[ "${had_previous}" == "1" ]]; then
    sudo -n install -m 0644 -o root -g root "${backup}" "${dropin}"
  else
    sudo -n rm -f -- "${dropin}"
  fi
  sudo -n systemctl daemon-reload
  sudo -n systemctl restart echo-swarm.service
  echo "CERT_BIND_ROLLED_BACK status=${status}" >&2
  exit "${status}"
}
trap rollback ERR

sudo -n install -m 0644 -o root -g root "${work}/95-maximalist-certificate.conf" "${dropin}"
sudo -n install -m 0644 -o root -g root "${work}/receipt.json" "${receipt_file}"
sudo -n systemctl daemon-reload
sudo -n systemctl restart echo-swarm.service
for _ in $(seq 1 45); do
  if [[ "$(systemctl is-active echo-swarm.service)" == "active" ]] && curl --fail --silent --max-time 5 http://127.0.0.1:8365/ | grep -q '<title>Swarm</title>'; then
    break
  fi
  sleep 1
done
[[ "$(systemctl is-active echo-swarm.service)" == "active" ]]
[[ "$(systemctl show echo-swarm.service -p NRestarts --value)" == "0" ]]
curl --fail --silent --max-time 10 http://127.0.0.1:8365/ | grep -q '<title>Swarm</title>'
sudo -n grep -qx "Environment=ECHO_CERTFORGE_TARGET_IDENTITY_DIGEST=${target_digest}" "${dropin}"
curl --fail --silent --max-time 60 http://127.0.0.1:8365/api/certificate > "${work}/certificate.json"
python3 - "${work}/certificate.json" "${release_sha}" "${run_id}" <<'PY'
import json, sys
certificate = json.load(open(sys.argv[1], encoding="utf-8"))
assert certificate["releaseSha"] == sys.argv[2], "release readback"
assert certificate["status"] in {"awaiting_builder", "awaiting_commander", "complete"}, certificate["status"]
assert certificate["signatures"]["certifier"]["verified"] is True, "certifier signature"
assert certificate["officialReceipt"]["payload"]["run_id"] == sys.argv[3], "receipt run"
print("APP_CERTIFICATE_STATUS", certificate["status"], certificate["certificateDigest"])
PY
trap - ERR

printf 'CERT_BIND_READY dropin_sha256=%s receipt_sha256=%s evidence_dir=%s\n' \
  "$(sudo -n sha256sum "${dropin}" | awk '{print $1}')" \
  "$(sudo -n sha256sum "${receipt_file}" | awk '{print $1}')" "${evidence_dir}"
