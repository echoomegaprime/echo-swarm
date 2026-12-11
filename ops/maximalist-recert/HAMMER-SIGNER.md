# HAMMER recert signer — Linux (2026-12-11)

The signer used to live only at Windows paths (`/c/ECHO_OMEGA_PRIME/...`,
`C:/ECHO_OMEGA_PRIME/...`) that died in the HAMMER Linux conversion; the
`sign_recert.sh` wrapper existed nowhere else. This is the Linux port:

- `sign_recert.sh` — new POSIX wrapper. Configurable by env
  (`RECERT_SIGNER_DIR/RUNS_DIR/LEDGER/KEY/PYTHON/EXPECTED_KEY_ID`), defaults:
  signer dir = its own directory (installed at
  `/home/hammer/echo/certforge/maximalist-recert`), key =
  `$HOME/.echo/certforge/maximalist-recert/collector-key.pem` (0600, provisioned
  out of band, never in git). Strict tag/commit/digest shapes, fail-closed.
  `--check [expected_key_id]` proves readiness with NO signing.
- `hammer_sign_maximalist_e2e_v2.py` — `socket.gethostname()` instead of
  `COMPUTERNAME`; collector key must be 0600-or-stricter on POSIX;
  `--expected-key-id` refuses a wrong key before any signature. Verification
  invariants unchanged.
- `recert_weekly.sh` — one POSIX `RECERT_HAMMER_DIR` (default above) for ssh+scp,
  `RECERT_HAMMER_HOST` (default `hammer`), strict config shapes, and a signer
  readiness gate BEFORE the metered journey: a missing signer/key can no longer
  spend the journey first and fail after.

Tests (`tests/test_hammer_signer_linux.py`, 9): inert only — a throwaway temp
Ed25519 key signs `echo.test.inert.v1`, never the production attestation schema;
wrong key id, open perms, missing key/observation, bad shapes all refused;
no Windows paths; readiness gate precedes the journey.

## Remaining credential step (not code)

No collector private key is installed by this change. The configured key
(`hammer.collector_key_id` in the FORGE recert config; its public key is already
trusted by CertForge) lived on the old Windows HAMMER. Either that original key
is recovered/provisioned to the path above (0600, value never in chat/git/logs),
or — with the Commander's explicit approval for a trust-root change — a new
collector key is minted on HAMMER, its public key added to CertForge's trusted
keys, and `hammer.collector_key_id` updated. Until one of those happens,
`sign_recert.sh --check` fails closed and `recert_weekly.sh` stops before spend.
No live signing, timer enable, or restart is part of this change.
