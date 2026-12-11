#!/usr/bin/env python3
"""Submit, monitor and verify the exact Maximalist production re-certification through the SDK gate.

v2 of /home/forge/stage/certify_maximalist_via_sdk.py, which stays as the record of the 2026-09-02
release. v1 hardcoded echo-swarm 53fe74b4 and the request key "maximalist-53fe74b4-cert-v3", so it
could only ever replay the September request. v2 reads the exact target from recert-config.json and
mints a NEW request (idempotency) key for every submission unless one is given.

Usage (as forge on FORGE):
  certify_maximalist_recert.py --config recert-config.json queue
  certify_maximalist_recert.py --config recert-config.json submit --project-id prj_... [--request-key K]
  certify_maximalist_recert.py --config recert-config.json {status,verify,verify-verdict,publish} --run-id cert_...

`submit` refuses to start while any CertForge run is queued or running, prints one JSON line with the
run id, verdict and blockers, and exits 0 only for PRODUCTION_READY with a verified production E2E
attestation bound to the configured target and environment. The sovereign key is read from a file
and sent only in the request header; it is never printed.
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

GATE = "http://127.0.0.1:8000/sdk/invoke"
KEY_FILE = Path("/home/forge/.echo_sovereign_key")
CERTFORGE_DB = Path("/mnt/documentation/echo/certforge/certforge.sqlite3")
TENANT = "org-echo-sovereign"
POLICY = "certforge.release-strict.v2"
RUN_RE = re.compile(r"^cert_[0-9a-f]{40}$")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
ACTIVE_STATES = ("QUEUED", "PENDING", "RUNNING", "ACQUIRING", "DISPATCHED", "CLAIMED", "EXECUTING")
TERMINAL = {"COMPLETE", "COMPLETED", "FAILED", "CANCELLED", "INFRASTRUCTURE_FAILURE", "INFRA_FAILED"}


class Target:
    def __init__(self, config: dict[str, Any]) -> None:
        self.repository = str(config["repository"])
        self.commit = str(config["source_commit"])
        self.artifact_sha256 = str(config["artifact_sha256"])
        self.declared = str(config["declared_target_identity_digest"])
        self.exact = str(config["target_identity_digest"])
        self.environment = str(config["environment_identity_digest"])
        if not SHA40.fullmatch(self.commit):
            fail("config_source_commit_invalid")
        for value in (self.artifact_sha256, self.declared, self.exact, self.environment):
            if not SHA256.fullmatch(value):
                fail("config_digest_invalid")
        self.reference = f"{self.repository}@{self.commit}"


def fail(reason: str, code: int = 1) -> None:
    print(json.dumps({"passed": False, "reason": reason[:4000]}, sort_keys=True))
    raise SystemExit(code)


def load_key() -> str:
    for raw in KEY_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        if name.strip() in {"SOVEREIGN_KEY", "ECHO_API_KEY", "ECHO_SOVEREIGN_KEY"}:
            cleaned = value.strip().strip('"').strip("'")
            if cleaned:
                return cleaned
    fail("sovereign_key_unavailable")
    return ""


def invoke(target: Target, capability: str, params: dict[str, Any]) -> Any:
    request = urllib.request.Request(
        GATE,
        data=json.dumps(
            {
                "envelope_version": 1,
                "capability": capability,
                "params": params,
                "caller_identity": "maximalist-exact-release-certifier",
                "context": {
                    "profile": "MAXIMALIST_RECONSTRUCTED",
                    "historical_parity": False,
                    "swarm_sha": target.commit,
                },
            },
            separators=(",", ":"),
        ).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Echo-API-Key": load_key()},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            wrapped = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            wrapped = json.loads(exc.read().decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            fail(f"{capability}_http_{exc.code}")
    if not isinstance(wrapped, dict) or wrapped.get("status") != "ok":
        safe = ({key: value for key, value in wrapped.items() if key not in {"headers", "token", "authorization"}}
                if isinstance(wrapped, dict) else {})
        fail(f"{capability}_gate:{json.dumps(safe, sort_keys=True, separators=(',', ':'))[:1000]}")
    result = wrapped.get("result")
    body = result.get("body") if isinstance(result, dict) else None
    if not isinstance(body, (dict, list)):
        fail(f"{capability}_body_missing")
    return body


# Structural journey executed by CertForge in its sandbox against the exact acquired tree (unchanged from v1).
JOURNEY_SCRIPT = """from pathlib import Path
import json
p=json.loads(Path('package.json').read_text(encoding='utf-8'))
assert p.get('type')=='module'
cert=Path('src/lib/certificate/server.ts').read_text(encoding='utf-8')
assert 'ECHO_CERTFORGE_TARGET_IDENTITY_DIGEST' in cert
assert 'receipt.payload.target_identity_digest !== expectedTargetIdentityDigest' in cert
worker=Path('systems/echo_maximalist_fusion/src/echo_fusion_worker/app.py').read_text(encoding='utf-8')
assert 'reconstructed_v05' in worker
portable=Path('systems/echo_maximalist_fusion/src/echo_fusion_worker/portable_core.py').read_text(encoding='utf-8')
assert 'CORE_PROFILE = "MAXIMALIST_RECONSTRUCTED"' in portable
assert Path('systems/maximalist_reconstructed_core/vendor/maximalist_reconstructed-0.5.3-py3-none-any.whl').is_file()
print('MAXIMALIST_EXACT_TARGET_JOURNEY_OK')
"""


def active_runs() -> list[tuple[str, str]]:
    """Runs that are neither terminal nor cancelled, read from a read-only handle on the CertForge DB."""
    connection = sqlite3.connect(f"file:{CERTFORGE_DB}?mode=ro", uri=True, timeout=10)
    try:
        rows = connection.execute(
            "SELECT run_id, state FROM runs WHERE state NOT IN "
            "('COMPLETED','COMPLETE','CANCELLED','INFRASTRUCTURE_FAILURE','FAILED','INFRA_FAILED')"
        ).fetchall()
    finally:
        connection.close()
    return [(str(run_id), str(state)) for run_id, state in rows]


def submit(target: Target, project_id: str | None, request_key: str) -> dict[str, Any]:
    params: dict[str, Any] = {
        "command": "submit",
        "tenant_id": TENANT,
        "target": {
            "target_type": "git",
            "identity_digest": target.declared,
            "reference": target.reference,
            "artifact_sha256": target.artifact_sha256,
            "source_commit": target.commit,
            "url": target.repository,
            "ref": target.commit,
        },
        "environment": {"identity_digest": target.environment},
        "policy_version": POLICY,
        "idempotency_key": request_key,
        "journey": ["python3", "-c", JOURNEY_SCRIPT],
    }
    if project_id:
        params["project_id"] = project_id
    return invoke(target, "echo.certforge.submit", params)


def monitor(target: Target, run_id: str, deadline_seconds: int = 1200) -> dict[str, Any]:
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        snapshot = invoke(target, "echo.certforge.status", {"command": "status", "run_id": run_id})
        state = str(snapshot.get("state") or snapshot.get("status") or "").upper()
        if state in TERMINAL:
            return snapshot
        time.sleep(5)
    fail(f"run_timeout:{run_id}")
    return {}


def blockers(target: Target, snapshot: dict[str, Any]) -> list[str]:
    found: list[str] = []
    expected = {
        "run_outcome": "COMPLETE",
        "release_verdict": "PRODUCTION_READY",
        "target_identity_digest": target.exact,
        "environment_identity_digest": target.environment,
    }
    for key, value in expected.items():
        if snapshot.get(key) != value:
            found.append(f"{key}={snapshot.get(key)}")
    production = snapshot.get("production_e2e")
    if not isinstance(production, dict) or production.get("verified") is not True:
        found.append("production_e2e_not_verified")
        if isinstance(production, dict) and production.get("reason"):
            found.append(f"production_e2e_reason={production.get('reason')}")
    else:
        if production.get("target_identity_digest") != target.exact:
            found.append("production_e2e_target_mismatch")
        if production.get("environment_identity_digest") != target.environment:
            found.append("production_e2e_environment_mismatch")
        if production.get("signature_verified") is not True:
            found.append("production_e2e_signature_not_verified")
    if found:
        # Explain a non-ready verdict with whatever reason lists the status body carries.
        for key in ("reasons", "failed_rules", "mandatory_failures", "blocking_reasons"):
            value = snapshot.get(key)
            if isinstance(value, list):
                found.extend(f"{key}:{item}" for item in value[:20])
    return found


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("action", choices=("queue", "submit", "status", "verify", "verify-verdict", "publish"))
    parser.add_argument("--project-id")
    parser.add_argument("--run-id")
    parser.add_argument("--request-key")
    parser.add_argument("--output", type=Path, help="write the terminal snapshot JSON here (submit)")
    args = parser.parse_args()
    target = Target(json.loads(args.config.read_text(encoding="utf-8")))

    if args.action == "queue":
        active = active_runs()
        print(json.dumps({"idle": not active, "active": active}, sort_keys=True))
        raise SystemExit(0 if not active else 3)
    if args.action == "submit":
        active = active_runs()
        if active:
            fail(f"queue_not_idle:{active[:5]}", code=3)
        request_key = args.request_key or (
            f"maximalist-{target.commit[:8]}-recert-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}")
        created = submit(target, args.project_id, request_key)
        run_id = created.get("run_id") if isinstance(created, dict) else None
        if not isinstance(run_id, str) or not RUN_RE.fullmatch(run_id):
            fail("submit_run_id_missing")
        print(json.dumps({"submitted": run_id, "request_key": request_key}, sort_keys=True), flush=True)
        snapshot = monitor(target, run_id)
        if args.output:
            args.output.write_text(json.dumps(snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        found = blockers(target, snapshot)
        print(json.dumps({
            "run_id": run_id,
            "request_key": request_key,
            "state": snapshot.get("state"),
            "run_outcome": snapshot.get("run_outcome"),
            "release_verdict": snapshot.get("release_verdict"),
            "target_identity_digest": snapshot.get("target_identity_digest"),
            "environment_identity_digest": snapshot.get("environment_identity_digest"),
            "production_e2e": snapshot.get("production_e2e"),
            "blockers": found,
        }, sort_keys=True))
        if found:
            raise SystemExit(2)
        print("CERTFORGE_MAXIMALIST_PRODUCTION_READY")
        return
    if not args.run_id or not RUN_RE.fullmatch(args.run_id):
        fail("valid_run_id_required")
    capability = {
        "status": "echo.certforge.status",
        "verify": "echo.certforge.verify",
        "verify-verdict": "echo.certforge.verify_verdict",
        "publish": "echo.certforge.publish",
    }[args.action]
    body = invoke(target, capability, {"command": args.action, "run_id": args.run_id})
    print(json.dumps(body, sort_keys=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
