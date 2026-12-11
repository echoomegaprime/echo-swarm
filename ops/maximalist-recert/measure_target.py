#!/usr/bin/env python3
"""Measure one immutable Echo Swarm commit with CertForge's deployed acquisition code.

Usage: measure_target.py <40-char source commit>
Prints one JSON object: artifact_sha256, canonical_ref, declared and exact target digests.
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

from echo_certification_forge.acquisition import acquire_target
from echo_certification_forge.models import TargetIdentity, declared_target_identity_digest

REPOSITORY = "https://github.com/echoomegaprime/echo-swarm.git"
TENANT = "org-echo-sovereign"


def main() -> None:
    commit = sys.argv[1].lower() if len(sys.argv) == 2 else ""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise SystemExit("MEASURE_FAIL exact 40-char commit required")
    with tempfile.TemporaryDirectory(prefix="max-cert-digest-") as temporary:
        acquired = acquire_target(
            {"type": "git", "url": REPOSITORY, "ref": commit},
            Path(temporary) / "target",
        )
    if acquired.source_commit != commit:
        raise SystemExit("MEASURE_FAIL acquired commit mismatch")
    identity = TargetIdentity(
        tenant_id=TENANT,
        target_type="git",
        canonical_ref=acquired.canonical_ref,
        artifact_sha256=acquired.artifact_sha256,
        source_commit=acquired.source_commit,
    )
    print(json.dumps({
        "artifact_sha256": acquired.artifact_sha256,
        "canonical_ref": acquired.canonical_ref,
        "declared_target_identity_digest": declared_target_identity_digest(
            TENANT, "git", acquired.artifact_sha256, acquired.source_commit, acquired.canonical_ref
        ),
        "source_commit": acquired.source_commit,
        "target_identity_digest": identity.identity_digest,
        "tenant_id": TENANT,
    }, sort_keys=True))


if __name__ == "__main__":
    main()