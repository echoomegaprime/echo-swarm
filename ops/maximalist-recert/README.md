# Maximalist recert ops (staged 2026-12-11, Lane D)

Sanitized copy of FORGE /home/forge/stage/maximalist-recert/ ops scripts (no config,
runs/, credentials, certs, or keys), with two defect fixes:
- maximalist_e2e_observe.py: journey_gate() fail-closed - metered journey only if
  worker ready AND zero pre-journey failures AND not preflight.
- roster_reload.sh: restarted-but-unready exits 1; busy-skip exits 75 (visible to systemd).
Tests: python3 -m unittest discover -s tests
NOT deployed, NOT reviewed. Recert timer stays disabled. HAMMER signer paths are
Windows paths missing on Linux HAMMER; journey budget cap 120 calls / $5.00 / 4800s.

HAMMER signer re-homing is a parallel lane on a separate branch/install; this PR does not change signer paths and must be reconciled with that lane before any recert.
