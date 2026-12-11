#!/usr/bin/env python3
"""Independently verify and sign a Maximalist production E2E re-certification attestation on HAMMER.

v2 of hammer_sign_maximalist_e2e.py (which stays as the record of the 2026-09-02 release). v1 hardcoded
one release (echo-swarm 53fe74b4), one run id and exact journey counts, so a new live journey could never
be signed. v2 is parameterized by the exact source commit and checks structural invariants of the
v2 observation produced on FORGE by maximalist_e2e_observe.py:

* exact source: the commit is fetched independently from GitHub. The full-tree, app-subset and
  worker-subtree digests are recomputed here and must equal the digests FORGE measured on the deployed
  directories. The certificate binding source must be the reviewed server.ts.
* runtime: the app reads back the same commit, runs the live provider profile, and has zero restarts.
* journey: a new run id, never signed before (replay ledger), that completed within 3 hours before
  observation. All 40 seats succeed and contribute, the provider ledger is complete with zero
  failures and zero fallbacks, and there are 3 Trinity seats and at least 3 fusion passes.
* negative controls, governed SDK integration and the security boundaries.
* HAMMER's own external probes: the public app serves Swarm 3 times, and an unauthenticated MCP
  call is rejected.

The collector private key never leaves HAMMER, and this script never prints it.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import socket
import stat
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ATTESTATION_SCHEMA = "certforge.production-e2e.v1"
OBSERVATION_SCHEMA = "echo.maximalist-reconstructed.production-observation.v2"
PROFILE = "generic-production-v1"
REPOSITORY = "https://github.com/echoomegaprime/echo-swarm.git"
CANONICAL_TARGET = "https://swarm-app.echo-op.com"
WORKER_SUBTREE = "systems/echo_maximalist_fusion"
# Reviewed exact-target receipt binding (src/lib/certificate/server.ts). Change only after review.
CERTIFICATE_SOURCE_SHA256 = "303e076e25658bc494161752b5eb876180f84e66fa54d1a1e2cbe8f822f4b873"
# Runtime identity policy. A legitimate upgrade changes these here, reviewed, never on FORGE alone.
EXPECTED_RUNTIME = {
    "app_active": True,
    "app_restart_count": 0,
    "worker_active": True,
    "worker_ready": True,
    "bridge_active": True,
    "worker_version": "0.2.5",
    "bridge_version": "0.3.6",
    "core_version": "0.5.3",
    "core_sha": "de84ad35d6cc9a9140c6c0448ad1ba700c0a2b4f",
    "provider_mode": "live",
    "capability_mode": "live",
    "routing_policy": "full_40",
    "configured_seats": 40,
    "trinity_separate": True,
    "idempotency_persistent": True,
    "ready_capabilities": 11,
    "credential_values_exposed": False,
}
EXPECTED_JOURNEY = {
    "idempotent_start_returned_same_run": True,
    "completed": True,
    "status": "completed",
    "execution_mode": "full_40_live",
    "state_capability_mode": "live",
    "state_profile": "MAXIMALIST_RECONSTRUCTED",
    "state_historical_parity": False,
    "selected_seats": 40,
    "selected_seats_unique": 40,
    "successful_seats": 40,
    "coverage_configured_seats": 40,
    "coverage_selected_seats": 40,
    "first_pass": 40,
    "seat_contributions": 40,
    "seat_contributions_match_selection": True,
    "selected_trinity": 3,
    "calls_failed": 0,
    "fallback_events": 0,
    "call_receipts_all_completed": True,
    "answer_present": True,
    "routing_fingerprint_present": True,
    "routing_selection_matches": True,
    "provenance_profile_ok": True,
    "durable_resume_verified": True,
}
TRUE_CONTROLS = (
    "unknown_run_rejected",
    "unauthenticated_mcp_rejected",
    "request_bound_idempotency_conflict_rejected",
    "minority_dissent_preserved",
    "natural_dissent_not_fabricated",
    "certificate_fail_closed_consistent",
)
REQUIRED_CHECKS = frozenset(
    {
        "runtime_or_artifact_executed",
        "exact_identity_readback",
        "critical_journeys_complete",
        "negative_controls_pass",
        "stability_verified",
        "external_acceptance_verified",
    }
)
SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
RUN_RE = re.compile(r"^run_[0-9a-f]{32}$")
SECRET_PATTERNS = re.compile(
    r"(sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|ghs_[A-Za-z0-9]{20,}|"
    r"xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}|Bearer\s+[A-Za-z0-9._-]{20,})"
)


class AttestationError(RuntimeError):
    pass


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def parse_time(value: Any) -> datetime:
    try:
        return datetime.fromisoformat(str(value or "").replace("Z", "+00:00")).astimezone(UTC)
    except ValueError as exc:
        raise AttestationError("timestamp invalid") from exc


def digest_rows(rows: dict[str, str]) -> str:
    return sha256_bytes("\n".join(sorted(f"{path}:{digest}" for path, digest in rows.items())).encode("utf-8"))


def exact_source_tree(repository: str, commit: str) -> dict[str, str]:
    """Fetch the exact commit and return the full, app-subset and worker-subtree digests."""
    with tempfile.TemporaryDirectory(prefix="maximalist-source-") as temp:
        root = Path(temp)
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

        def git(*args: str, text: bool = False) -> Any:
            completed = subprocess.run(["git", "-C", str(root), *args], env=env, capture_output=True,
                                       text=text, check=False)
            if completed.returncode != 0:
                raise AttestationError("exact Git source acquisition failed")
            return completed.stdout

        subprocess.run(["git", "init", "--quiet", str(root)], env=env, capture_output=True, check=True)
        git("remote", "add", "origin", repository)
        git("fetch", "--quiet", "--depth", "1", "--no-tags", "origin", commit)
        if git("rev-parse", "FETCH_HEAD", text=True).strip().lower() != commit:
            raise AttestationError("Git source commit mismatch")
        rows: dict[str, str] = {}
        for record in git("ls-tree", "-r", "-z", commit).split(b"\0"):
            if not record:
                continue
            metadata, raw_path = record.split(b"\t", 1)
            mode, object_type, object_id = metadata.decode("ascii").split(" ")
            if object_type != "blob" or mode == "120000":
                continue
            rows[raw_path.decode("utf-8")] = sha256_bytes(git("cat-file", "blob", object_id))
    worker = {key: value for key, value in rows.items() if key.startswith(WORKER_SUBTREE + "/")}
    app = {key: value for key, value in rows.items() if not key.startswith(WORKER_SUBTREE + "/")}
    if not worker or not app:
        raise AttestationError("app or worker subtree missing from the exact source")
    return {
        "tree": digest_rows(rows),
        "app": digest_rows(app),
        "worker": digest_rows(worker),
        "certificate": rows.get("src/lib/certificate/server.ts", ""),
    }


def external_probes(url: str) -> list[dict[str, Any]]:
    probes: list[dict[str, Any]] = []
    context = ssl.create_default_context()
    for sequence in range(1, 4):
        try:
            request = urllib.request.Request(url + "/", headers={"User-Agent": "echo-hammer-e2e/2.0"})
            with urllib.request.urlopen(request, timeout=15, context=context) as response:
                body = response.read(2_000_000)
                status = response.status
        except (OSError, TimeoutError, urllib.error.URLError) as exc:
            raise AttestationError("public service probe failed") from exc
        if status != 200 or b"<title>Swarm</title>" not in body:
            raise AttestationError("public service identity probe failed")
        probes.append({
            "sequence": sequence,
            "observed_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "http_status": status,
            "body_sha256": sha256_bytes(body),
        })
        if sequence < 3:
            time.sleep(5)
    initialize = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                            separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(url + "/api/plugin/mcp", data=initialize, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": "echo-hammer-e2e/2.0"})
    try:
        urllib.request.urlopen(request, timeout=15, context=context)
    except urllib.error.HTTPError as exc:
        if exc.code not in {401, 403}:
            raise AttestationError("unauthenticated MCP negative control failed") from exc
    else:
        raise AttestationError("unauthenticated MCP request was not rejected")
    return probes


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AttestationError(message)


def verify_observation(observation: dict[str, Any], *, source_commit: str, source: dict[str, str],
                       signed_runs: set[str]) -> str:
    """Return the verified run id, or raise AttestationError with the first failed invariant."""
    require(observation.get("schema_version") == OBSERVATION_SCHEMA, "observation schema mismatch")
    require(not SECRET_PATTERNS.search(json.dumps(observation)), "observation contains a secret-shaped value")
    observed_at = parse_time(observation.get("observed_at"))
    age = (datetime.now(UTC) - observed_at).total_seconds()
    require(-30 <= age <= 900, "observation is stale")
    sections = {name: observation.get(name) for name in (
        "release", "runtime", "critical_journey", "negative_controls", "governed_integration", "security", "verdict")}
    require(all(isinstance(item, dict) for item in sections.values()), "observation sections incomplete")
    release, runtime, journey, controls, integration, security, verdict = sections.values()
    require(verdict.get("passed") is True and verdict.get("failures") == [], "FORGE generator verdict is not passed")
    require(observation.get("profile") == "MAXIMALIST_RECONSTRUCTED"
            and observation.get("historical_parity") is False, "profile identity mismatch")

    require(release.get("swarm_sha") == source_commit, "source commit readback mismatch")
    require(release.get("source_tree_sha256") == source["tree"], "source tree readback mismatch")
    require(source["certificate"] == CERTIFICATE_SOURCE_SHA256, "exact target-binding source is missing")
    require(release.get("certificate_source_sha256") == CERTIFICATE_SOURCE_SHA256, "certificate source readback mismatch")
    for name, expected in (("app_tree", source["app"]), ("worker_tree", source["worker"])):
        tree = release.get(name)
        require(isinstance(tree, dict), f"{name} binding missing")
        require(tree.get("matches_commit") is True and tree.get("sha256") == expected
                and tree.get("expected_sha256") == expected, f"deployed {name} does not match the exact commit")
        require(not tree.get("missing") and not tree.get("changed") and not tree.get("unexpected_extra"),
                f"deployed {name} has drift")
    require(release.get("app_tree", {}).get("excluded_subtrees") == [WORKER_SUBTREE], "app binding scope mismatch")

    require(runtime.get("app_release_sha_readback") == source_commit, "app release readback mismatch")
    failed_runtime = sorted(key for key, value in EXPECTED_RUNTIME.items() if runtime.get(key) != value)
    require(not failed_runtime, "runtime identity evidence failed: " + ",".join(failed_runtime))

    run_id = str(journey.get("run_id") or "")
    require(bool(RUN_RE.fullmatch(run_id)), "journey run id invalid")
    require(run_id not in signed_runs, "journey run was already attested (replay)")
    failed_journey = sorted(key for key, value in EXPECTED_JOURNEY.items() if journey.get(key) != value)
    require(not failed_journey, "critical journey evidence failed: " + ",".join(failed_journey))
    started, completed = parse_time(journey.get("started_at")), parse_time(journey.get("completed_at"))
    require(started < completed <= observed_at and (observed_at - completed).total_seconds() <= 3 * 3600,
            "journey timing invalid or too old")
    calls = journey.get("calls_started")
    require(isinstance(calls, int) and 40 <= calls <= 120, "provider call count out of bounds")
    require(calls == journey.get("calls_completed") == journey.get("call_receipts"), "provider ledger is incomplete")
    require(int(journey.get("fusion_passes") or 0) >= 3, "recursive Trinity fusion incomplete")
    require(int(journey.get("input_tokens_observed") or 0) <= 500_000, "input token bound exceeded")
    for key in ("finding_bus_items", "shared_findings", "retasks", "critique_results", "claim_clusters",
                "performance_writes"):
        require(int(journey.get(key) or 0) >= 1, f"journey {key} missing")
    require(journey.get("retask_results") == journey.get("retasks"), "retask results incomplete")
    require(bool(SHA256.fullmatch(str(journey.get("state_sha256") or ""))), "journey state digest missing")

    require(all(controls.get(key) is True for key in TRUE_CONTROLS), "negative control evidence failed")
    require(controls.get("deterministic_contradiction_count") == 1
            and controls.get("deterministic_dissent_count") == 1, "dissent detector evidence failed")
    require(int(controls.get("certificate_contract_tests_passed") or 0) >= 4
            and controls.get("certificate_contract_tests_failed") == 0, "certificate contract tests failed")

    require(integration.get("sdk_capabilities_registered") == 5, "SDK registration incomplete")
    require(integration.get("sdk_capabilities_invoked_ok") == 5, "SDK capabilities not all invoked through the gate")
    require(integration.get("omnipresence_live_start_ready") is True, "omnipresence live start not ready")
    require(integration.get("rollback_material_present") is True, "rollback material missing")
    require(integration.get("protected_legacy_ports_preserved") == [8157, 8357], "protected legacy ports not preserved")

    require(security.get("exact_target_receipt_binding_present") is True, "certificate binding remediation missing")
    require(security.get("certificate_commander_signature_fabricated") is False, "Commander signature boundary failed")
    require(security.get("fake_provider_used_in_live_profile") is False
            and security.get("secret_values_present") is False
            and security.get("secret_scan_passed") is True, "live provider or secret boundary failed")
    return run_id


def load_collector_key(key_path: Path) -> Any:
    """Load the Ed25519 collector key, fail-closed. On POSIX the key file must not be
    group/world accessible. The value is never printed or returned to callers as text."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:
        raise AttestationError("Ed25519 support unavailable") from exc
    if os.name == "posix":
        try:
            mode = stat.S_IMODE(key_path.stat().st_mode)
        except OSError as exc:
            raise AttestationError("collector key unavailable") from exc
        if mode & 0o077:
            raise AttestationError("collector key permissions too open (require 0600 or stricter)")
    try:
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except (OSError, TypeError, ValueError) as exc:
        raise AttestationError("collector key unavailable") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise AttestationError("collector key type invalid")
    return key


def collector_key_id(key: Any) -> str:
    from cryptography.hazmat.primitives import serialization
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return "ed25519:" + sha256_bytes(raw)[:32]


def sign_attestation(payload: dict[str, Any], key_path: Path,
                     expected_key_id: str | None = None) -> tuple[dict[str, Any], str]:
    from cryptography.hazmat.primitives import serialization
    key = load_collector_key(key_path)
    public = key.public_key()
    key_id = collector_key_id(key)
    if expected_key_id and key_id != expected_key_id:
        raise AttestationError("collector key id mismatch")
    payload["signing_key_id"] = key_id
    signature = key.sign(canonical_json(payload).encode("utf-8"))
    public_pem = public.public_bytes(serialization.Encoding.PEM,
                                     serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
    envelope = {
        "payload": payload,
        "signature_b64": base64.b64encode(signature).decode("ascii"),
        "key_id": key_id,
        "public_key_pem": public_pem,
    }
    return envelope, key_id


def load_ledger(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": "echo.hammer.maximalist-signed-runs.v1", "runs": []}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("runs"), list):
        raise AttestationError("signed-run ledger is corrupt")
    return value


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--observation", type=Path, required=True)
    parser.add_argument("--key", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--target-identity-digest", required=True)
    parser.add_argument("--environment-identity-digest", required=True)
    parser.add_argument("--expected-key-id", default=os.environ.get("RECERT_EXPECTED_KEY_ID") or None)
    parser.add_argument("--ledger", type=Path, default=Path(__file__).resolve().parent / "signed-runs.json")
    args = parser.parse_args()
    if not SHA40.fullmatch(args.source_commit):
        raise SystemExit("HAMMER_ATTESTATION_FAIL invalid_source_commit")
    if not SHA256.fullmatch(args.target_identity_digest) or not SHA256.fullmatch(args.environment_identity_digest):
        raise SystemExit("HAMMER_ATTESTATION_FAIL invalid_identity_digest")
    try:
        try:
            observation = json.loads(args.observation.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise AttestationError("observation is not valid JSON") from exc
        require(isinstance(observation, dict), "observation must be an object")
        ledger = load_ledger(args.ledger)
        signed_runs = {str(item.get("run_id")) for item in ledger["runs"] if isinstance(item, dict)}
        source = exact_source_tree(REPOSITORY, args.source_commit)
        run_id = verify_observation(observation, source_commit=args.source_commit, source=source,
                                    signed_runs=signed_runs)
        probes = external_probes(CANONICAL_TARGET)
        now = datetime.now(UTC)
        checks = {name: True for name in sorted(REQUIRED_CHECKS)}
        payload = {
            "schema_version": ATTESTATION_SCHEMA,
            "attestation_id": f"maximalist-e2e-{args.source_commit[:16]}-{run_id[4:20]}",
            "profile": PROFILE,
            "target_identity_digest": args.target_identity_digest,
            "environment_identity_digest": args.environment_identity_digest,
            "source_commit": args.source_commit,
            "deployment_sha": args.source_commit,
            "canonical_target": CANONICAL_TARGET,
            "required_checks": sorted(REQUIRED_CHECKS),
            "checks": checks,
            "stability_probe_count": len(probes),
            "observed_at": now.isoformat().replace("+00:00", "Z"),
            "expires_at": (now + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
        }
        envelope, key_id = sign_attestation(payload, args.key, args.expected_key_id)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(canonical_json(envelope) + "\n", encoding="utf-8")
        envelope_sha256 = sha256_bytes(args.output.read_bytes())
        report = {
            "schema_version": "echo.hammer.maximalist-e2e-report.v2",
            "collector_host": socket.gethostname() or "hammer",
            "collector_key_id": key_id,
            "source_commit": args.source_commit,
            "source_tree_sha256": source["tree"],
            "app_tree_sha256": source["app"],
            "worker_tree_sha256": source["worker"],
            "target_identity_digest": args.target_identity_digest,
            "environment_identity_digest": args.environment_identity_digest,
            "journey_run_id": run_id,
            "observation_sha256": sha256_bytes(args.observation.read_bytes()),
            "checks": checks,
            "stability_probes": probes,
            "attestation_id": payload["attestation_id"],
            "attestation_envelope_sha256": envelope_sha256,
            "expires_at": payload["expires_at"],
            "private_key_exported": False,
            "completed_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        args.report.write_text(canonical_json(report) + "\n", encoding="utf-8")
        ledger["runs"].append({"run_id": run_id, "source_commit": args.source_commit,
                               "attestation_id": payload["attestation_id"], "signed_at": payload["observed_at"],
                               "envelope_sha256": envelope_sha256})
        temporary = args.ledger.with_name(args.ledger.name + ".tmp")
        temporary.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        temporary.replace(args.ledger)
    except (AttestationError, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"HAMMER_ATTESTATION_FAIL {exc}") from exc
    print(f"HAMMER_ATTESTATION_OK key_id={key_id} run_id={run_id} envelope_sha256={envelope_sha256}")


if __name__ == "__main__":
    main()
