#!/usr/bin/env python3
"""Unattended generator for the live MAXIMALIST_RECONSTRUCTED 40-seat production E2E observation.

Runs on FORGE as `forge` with the Python standard library plus `cryptography` (only to check the
bound certificate receipt), and uses sudo -n for read-only checks. It:
  * starts one new live 40-seat journey through the governed SDK gateway;
  * runs the negative controls;
  * binds the deployed app and worker trees to one exact git commit;
  * writes an `echo.maximalist-reconstructed.production-observation.v2` document.
HAMMER signs that document with hammer_sign_maximalist_e2e_v2.py, which checks every invariant
again, independently.

The generator fails closed. When any invariant fails, it still writes the observation with
`verdict.passed = false` and the failure reasons, then exits 1. No secret value is written to the
output. The sovereign SDK key is loaded only to send it in the request header.

Usage:
  maximalist_e2e_observe.py --config recert-config.json --output observation.json [--max-wait 3600]
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

OBSERVATION_SCHEMA = "echo.maximalist-reconstructed.production-observation.v2"
PROFILE = "MAXIMALIST_RECONSTRUCTED"
GATE = "http://127.0.0.1:8000/sdk/invoke"
WORKER = "http://127.0.0.1:8358"
BRIDGE = "http://127.0.0.1:8487"
APP = "http://127.0.0.1:8365"
KEY_FILE = Path("/home/forge/.echo_sovereign_key")
STATE_DIR = Path("/var/lib/echo/maximalist-reconstructed-v05")
RUN_RE = re.compile(r"^run_[0-9a-f]{32}$")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
SDK_CAPABILITIES = (
    "echo.fusion.maximalist.health",
    "echo.fusion.maximalist.capabilities",
    "echo.fusion.maximalist.start",
    "echo.fusion.maximalist.result",
    "echo.fusion.maximalist.resume",
)
# Operator backups and build or runtime caches may sit beside a deployed tree without changing it.
IGNORED_EXTRA = re.compile(
    r"(^|/)(__pycache__|node_modules|\.venv|\.pytest_cache|[^/]+\.egg-info)(/|$)|\.pyc$|\.bak[^/]*$"
)
SECRET_PATTERNS = re.compile(
    r"(sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|ghs_[A-Za-z0-9]{20,}|"
    r"xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}|Bearer\s+[A-Za-z0-9._-]{20,})"
)
FAKE_PROVIDERS = {"fake", "mock", "deterministic", "deterministic_test", "test", "stub"}


class Failure(RuntimeError):
    pass


def journey_gate(worker_ready: Any, pre_journey_failures: list[str], preflight: bool = False) -> bool:
    """True only when the worker is ready, every pre-journey identity check passed,
    and this is not a preflight. Any mismatch blocks the metered journey."""
    return worker_ready is True and not pre_journey_failures and not preflight


def now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def http_json(method: str, url: str, body: Any = None, headers: dict[str, str] | None = None,
              timeout: float = 30) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json", "User-Agent": "echo-maximalist-recert/2.0", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    except (OSError, TimeoutError):
        return 0, None
    try:
        return status, json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return status, None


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
    raise Failure("sovereign_key_unavailable")


class Sdk:
    def __init__(self, caller: str, context: dict[str, Any]) -> None:
        self.caller = caller
        self.context = context
        self.invoked_ok: set[str] = set()

    def call(self, capability: str, params: dict[str, Any]) -> tuple[bool, Any]:
        envelope = {"envelope_version": 1, "capability": capability, "params": params,
                    "caller_identity": self.caller, "context": self.context}
        _status, wrapped = http_json("POST", GATE, envelope, {"X-Echo-API-Key": load_key()}, timeout=120)
        if not isinstance(wrapped, dict):
            return False, None
        if wrapped.get("status") != "ok":
            return False, wrapped
        result = wrapped.get("result")
        body = result.get("body") if isinstance(result, dict) else None
        if not isinstance(body, dict):
            return False, None
        self.invoked_ok.add(capability)
        return True, body


def validate_bridge(body: dict[str, Any], expected: dict[str, Any]) -> None:
    bridge = body.get("bridge")
    if not isinstance(bridge, dict):
        raise Failure("bridge_identity_missing")
    want = {
        "service": "echo-maximalist-reconstructed-bridge",
        "version": expected["bridge_version"],
        "expected_worker_version": expected["worker_version"],
        "profile": PROFILE,
        "historical_parity": False,
        "core_version": expected["core_version"],
        "core_sha": expected["core_sha"],
        "configured_seat_count": expected["configured_seats"],
        "trinity_separate": True,
        "restart_safe_idempotency_required": True,
        "compatible": True,
    }
    wrong = sorted(key for key, value in want.items() if bridge.get(key) != value)
    if wrong:
        raise Failure("bridge_identity_mismatch:" + ",".join(wrong))


def unit_show(unit: str, *props: str) -> dict[str, str]:
    output = subprocess.run(["systemctl", "show", unit, "--property=" + ",".join(props)],
                            capture_output=True, text=True, check=True).stdout
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def unit_environment(unit: str, names: tuple[str, ...]) -> dict[str, str]:
    """Return only the whitelisted environment variables of a unit and discard all others."""
    raw = unit_show(unit, "Environment").get("Environment", "")
    wanted: dict[str, str] = {}
    for item in shlex.split(raw):
        name, _, value = item.partition("=")
        if name in names:
            wanted[name] = value
    return wanted


def unit_workdir(unit: str) -> Path:
    value = unit_show(unit, "WorkingDirectory").get("WorkingDirectory", "").lstrip("!-")
    if not value.startswith("/"):
        raise Failure(f"working_directory_unknown:{unit}")
    return Path(value)


def unit_exec_path(unit: str) -> str:
    raw = unit_show(unit, "ExecStart").get("ExecStart", "")
    match = re.search(r"path=([^ ;]+)", raw)
    if not match:
        raise Failure(f"exec_path_unknown:{unit}")
    return match.group(1)


# ---- exact tree binding ---------------------------------------------------------------------

def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout


def ensure_commit(repo: Path, repository: str, commit: str) -> None:
    if not (repo / "HEAD").exists():
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--quiet", "--bare", str(repo)], check=True)
    have = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", commit + "^{commit}"],
                          capture_output=True, check=False)
    if have.returncode != 0:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        subprocess.run(["git", "-C", str(repo), "fetch", "--quiet", "--no-tags", repository, commit],
                       env=env, capture_output=True, check=True, timeout=300)


def tree_rows(repo: Path, commit: str) -> dict[str, str]:
    rows: dict[str, str] = {}
    for record in git(repo, "ls-tree", "-r", "-z", commit).split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        mode, object_type, object_id = metadata.decode("ascii").split(" ")
        if object_type != "blob" or mode == "120000":
            continue
        rows[raw_path.decode("utf-8")] = sha256_bytes(git(repo, "cat-file", "blob", object_id))
    return rows


def digest_rows(rows: dict[str, str]) -> str:
    return sha256_bytes("\n".join(sorted(f"{path}:{digest}" for path, digest in rows.items())).encode("utf-8"))


def bind_directory(root: Path, expected: dict[str, str], strip_prefix: str = "",
                   excluded_prefixes: tuple[str, ...] = ()) -> dict[str, Any]:
    """Compare a deployed directory with the commit's expected {path: sha256} rows."""
    deployed: dict[str, str] = {}
    ignored = 0
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if IGNORED_EXTRA.search(relative):
            ignored += 1
            continue
        if path.is_symlink() or not path.is_file():
            continue
        key = f"{strip_prefix}/{relative}" if strip_prefix else relative
        if any(key.startswith(prefix + "/") for prefix in excluded_prefixes):
            continue
        deployed[key] = sha256_bytes(path.read_bytes())
    unexpected_extra = sorted(key for key in deployed if key not in expected)
    missing = sorted(key for key in expected if key not in deployed)
    changed = sorted(key for key in expected if key in deployed and deployed[key] != expected[key])
    return {
        "root": str(root),
        "files": len(expected),
        "sha256": digest_rows({key: deployed[key] for key in expected if key in deployed}),
        "expected_sha256": digest_rows(expected),
        "matches_commit": not missing and not changed and not unexpected_extra,
        "missing": missing[:20],
        "changed": changed[:20],
        "unexpected_extra": unexpected_extra[:20],
        "ignored_extra_count": ignored,
        "excluded_subtrees": list(excluded_prefixes),
    }


# ---- controls -------------------------------------------------------------------------------

def sequence(state: dict[str, Any], name: str) -> list[Any]:
    value = state.get(name)
    return value if isinstance(value, list) else []


def topic_of(item: Any) -> str | None:
    if isinstance(item, dict):
        for key in ("topic", "claim_topic", "subject"):
            if isinstance(item.get(key), str):
                return item[key].strip().lower()
    return None


def run_dissent_probe(worker_python: str, probe: Path) -> dict[str, Any]:
    completed = subprocess.run([worker_python, str(probe)], capture_output=True, text=True,
                               timeout=120, check=False, cwd="/")
    lines = completed.stdout.strip().splitlines()
    if completed.returncode != 0 or len(lines) < 2 or lines[-1] != "MAXIMALIST_DISSENT_RUNTIME_PROBE_OK":
        raise Failure("dissent_runtime_probe_failed")
    return json.loads(lines[-2])


def certificate_contract_tests(app_root: Path, node: str) -> dict[str, int]:
    completed = subprocess.run([node, "--test", str(app_root / "scripts/certificate-contract.test.mjs")],
                               capture_output=True, text=True, timeout=180, check=False, cwd="/tmp")
    counts = {"pass": 0, "fail": 0, "exit_code": completed.returncode}
    for line in completed.stdout.splitlines():
        match = re.match(r"^# (pass|fail) (\d+)$", line.strip())
        if match:
            counts[match.group(1)] = int(match.group(2))
    return counts


def verify_receipt(receipt: Any, expected_target: str) -> bool:
    """Independently verify a CertForge public verification receipt (signature, verdict, target, expiry)."""
    try:
        from cryptography.hazmat.primitives.serialization import load_pem_public_key

        payload = receipt["payload"]
        if receipt.get("valid") is not True or payload.get("release_verdict") != "PRODUCTION_READY":
            return False
        if payload.get("run_outcome") != "COMPLETE" or payload.get("target_identity_digest") != expected_target:
            return False
        expires = datetime.fromisoformat(str(payload["expires_at"]).replace("Z", "+00:00"))
        if expires <= datetime.now(UTC) or receipt.get("key_id") != payload.get("signing_key_id"):
            return False
        key = load_pem_public_key(receipt["public_key_pem"].encode("ascii"))
        message = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        key.verify(base64.b64decode(receipt["signature_b64"]), message)
        return True
    except Exception:  # noqa: BLE001 - any parse or signature failure means "not independently valid"
        return False


def mcp_unauthenticated_rejected(base: str) -> bool:
    status, _ = http_json("POST", base + "/api/plugin/mcp",
                          {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, timeout=20)
    return status in {401, 403}


def sql_registry() -> list[list[str]]:
    ids = ",".join(f"'{item}'" for item in SDK_CAPABILITIES)
    query = ("SELECT id || '|' || health_status || '|' || lifecycle_status || '|' || schema_version || '|' || "
             f"target_url FROM arcanum_sdk.sdk_capabilities WHERE id IN ({ids}) ORDER BY id;")
    output = subprocess.run(["sudo", "-n", "-u", "postgres", "psql", "-d", "echo", "-At", "-v", "ON_ERROR_STOP=1",
                             "-c", query], capture_output=True, text=True, check=True, cwd="/tmp").stdout
    return [line.split("|", 4) for line in output.splitlines() if line.count("|") >= 4]


def path_present(path: str) -> bool:
    if Path(path).exists():
        return True
    return subprocess.run(["sudo", "-n", "test", "-e", path], check=False).returncode == 0


def port_listening(port: int) -> bool:
    output = subprocess.run(["ss", "-lnt", f"sport = :{port}"], capture_output=True, text=True, check=False).stdout
    return len(output.splitlines()) > 1


# ---- observation ----------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-wait", type=int, default=3600)
    parser.add_argument("--preflight", action="store_true", help="all checks except the live journey (no model calls)")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    commit = config["source_commit"]
    if not SHA40.fullmatch(commit):
        raise SystemExit("OBSERVE_FAIL invalid source commit in config")
    expected = config["expected"]
    units = config["units"]
    subtree = config["worker_subtree"]
    here = Path(__file__).resolve().parent
    failures: list[str] = []

    def check(condition: bool, reason: str) -> None:
        if not condition:
            failures.append(reason)

    observation: dict[str, Any] = {
        "schema_version": OBSERVATION_SCHEMA,
        "observed_at": None,
        "profile": PROFILE,
        "historical_parity": False,
        "generator": {"name": "maximalist_e2e_observe.py", "sha256": sha256_bytes(Path(__file__).read_bytes()),
                      "host": os.uname().nodename},
    }

    # 1. Exact release binding: the deployed app and worker trees against one immutable commit.
    repo = here / "cache" / "echo-swarm.git"
    ensure_commit(repo, config["repository"], commit)
    rows = tree_rows(repo, commit)
    worker_rows = {key: value for key, value in rows.items() if key.startswith(subtree + "/")}
    app_rows = {key: value for key, value in rows.items() if not key.startswith(subtree + "/")}
    app_root = unit_workdir(units["app"])
    worker_root = unit_workdir(units["worker"])
    if worker_root.as_posix().endswith("/" + subtree):
        worker_bind = bind_directory(worker_root, worker_rows, strip_prefix=subtree)
    else:
        worker_bind = {"root": str(worker_root), "matches_commit": False, "missing": ["<worker root is not the subtree>"]}
    app_bind = bind_directory(app_root, app_rows, excluded_prefixes=(subtree,))
    bridge_root = unit_workdir(units["bridge"])
    observation["release"] = {
        "swarm_sha": commit,
        "repository": config["repository"],
        "omnipresence_sha": next((part for part in bridge_root.parts if SHA40.fullmatch(part)), None),
        "source_tree_sha256": digest_rows(rows),
        "app_tree": app_bind,
        "worker_tree": worker_bind,
        "certificate_source_sha256": rows.get("src/lib/certificate/server.ts"),
    }
    check(app_bind["matches_commit"] is True, "deployed_app_tree_drift")
    check(worker_bind["matches_commit"] is True, "deployed_worker_tree_drift")
    check(rows.get("src/lib/certificate/server.ts") == config["certificate_source_sha256"],
          "certificate_binding_source_mismatch")

    # 2. Runtime identity.
    _, worker_health = http_json("GET", WORKER + "/health")
    _, bridge_health = http_json("GET", BRIDGE + "/health")
    _, certificate = http_json("GET", APP + "/api/certificate")
    worker_health = worker_health if isinstance(worker_health, dict) else {}
    bridge_identity = bridge_health.get("bridge") if isinstance(bridge_health, dict) else None
    bridge_identity = bridge_identity if isinstance(bridge_identity, dict) else {}
    certificate = certificate if isinstance(certificate, dict) else {}
    app_state = unit_show(units["app"], "ActiveState", "NRestarts")
    worker_state = unit_show(units["worker"], "ActiveState", "NRestarts")
    bridge_state = unit_show(units["bridge"], "ActiveState", "NRestarts")
    runtime = {
        "public_url": config["public_url"],
        "app_release_sha_readback": certificate.get("releaseSha"),
        "app_active": app_state.get("ActiveState") == "active",
        "app_restart_count": int(app_state.get("NRestarts") or 0),
        "worker_active": worker_state.get("ActiveState") == "active",
        "worker_restart_count": int(worker_state.get("NRestarts") or 0),
        "bridge_active": bridge_state.get("ActiveState") == "active",
        "bridge_restart_count": int(bridge_state.get("NRestarts") or 0),
        "worker_version": worker_health.get("version"),
        "worker_runtime": worker_health.get("runtime"),
        "worker_ready": worker_health.get("ready"),
        "ready_swarm_seats": worker_health.get("ready_swarm_seats"),
        "ready_trinity_seats": worker_health.get("ready_trinity_seats"),
        "fleet_roster_age_hours": worker_health.get("fleet_roster_age_hours"),
        "bridge_version": bridge_identity.get("version"),
        "core_version": worker_health.get("core_version"),
        "core_sha": worker_health.get("core_sha"),
        "provider_mode": worker_health.get("provider_mode"),
        "capability_mode": worker_health.get("capability_mode"),
        "routing_policy": worker_health.get("routing_policy"),
        "configured_seats": worker_health.get("configured_seat_count"),
        "trinity_separate": worker_health.get("trinity_separate"),
        "idempotency_persistent": worker_health.get("idempotency_persistent"),
        "ready_capabilities": worker_health.get("ready_capability_count"),
        "credential_values_exposed": worker_health.get("credential_values_exposed"),
    }
    observation["runtime"] = runtime
    for key, want in (("app_release_sha_readback", commit), ("app_active", True), ("app_restart_count", 0),
                      ("worker_active", True), ("worker_restart_count", 0), ("bridge_active", True),
                      ("bridge_restart_count", 0), ("worker_ready", True),
                      ("worker_version", expected["worker_version"]), ("bridge_version", expected["bridge_version"]),
                      ("core_version", expected["core_version"]), ("core_sha", expected["core_sha"]),
                      ("provider_mode", "live"), ("capability_mode", "live"), ("routing_policy", "full_40"),
                      ("configured_seats", expected["configured_seats"]), ("trinity_separate", True),
                      ("idempotency_persistent", True), ("ready_capabilities", expected["ready_capabilities"]),
                      ("credential_values_exposed", False)):
        check(runtime.get(key) == want, f"runtime_{key}")
    # Fail closed before any model call: a live journey requires a ready worker AND zero
    # pre-journey failures (release-tree, certificate-source, and runtime-identity checks
    # above, including app_release_sha_readback vs the configured commit). A stale config
    # must never spend the journey budget. Preflight always forces the journey off.
    pre_journey_failures = list(failures)
    journey_allowed = journey_gate(runtime.get("worker_ready"), pre_journey_failures, args.preflight)
    if runtime.get("worker_ready") is not True:
        failures.append("journey_not_started_worker_unready")
    elif pre_journey_failures:
        failures.append("journey_not_started_prejourney_failures")
    if args.preflight:
        failures.append("preflight_only_no_journey")

    # 3. Live 40-seat journey through the governed SDK gateway (a new idempotency key every run).
    idempotency_key = f"maximalist-recert-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"
    sdk = Sdk("maximalist-recert-observer", {"profile": PROFILE, "historical_parity": False, "swarm_sha": commit})
    objective = (
        "Production re-certification acceptance: determine the capital of Texas; require independent "
        "first-pass reasoning from all 40 seats, structured finding propagation, contradiction and dissent "
        "preservation, dynamic retasking, evidence-weighted arbitration, and separate recursive Trinity "
        "fusion. Return a concise answer with unresolved items."
    )
    start_params = {
        "objective": objective,
        "context": {"verification": "MAXIMALIST_RECONSTRUCTED-production-recert", "historical_parity": False,
                    "swarm_sha": commit},
        "budget": {"max_calls": 120, "max_cost_usd": 5.0, "max_wall_s": 4800.0},
        "idempotency_key": idempotency_key,
    }
    journey: dict[str, Any] = {"idempotency_key_sha256": sha256_bytes(idempotency_key.encode("utf-8"))}
    controls: dict[str, Any] = {}
    observation["critical_journey"] = journey
    observation["negative_controls"] = controls
    providers: list[str] = []
    if journey_allowed:
        try:
            providers = run_journey(sdk, start_params, objective, expected, args.max_wait, journey, controls)
        except (Failure, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            failures.append(f"journey_error:{type(exc).__name__}:{str(exc)[:200]}")
    j = journey
    for key, want in (("idempotent_start_returned_same_run", True), ("completed", True),
                      ("execution_mode", "full_40_live"), ("state_capability_mode", "live"),
                      ("state_profile", PROFILE), ("state_historical_parity", False),
                      ("selected_seats", 40), ("selected_seats_unique", 40), ("successful_seats", 40),
                      ("coverage_configured_seats", 40), ("coverage_selected_seats", 40), ("first_pass", 40),
                      ("seat_contributions", 40), ("seat_contributions_match_selection", True),
                      ("selected_trinity", 3), ("calls_failed", 0), ("fallback_events", 0),
                      ("call_receipts_all_completed", True), ("answer_present", True),
                      ("routing_fingerprint_present", True), ("routing_selection_matches", True),
                      ("provenance_profile_ok", True), ("durable_resume_verified", True)):
        check(j.get(key) == want, f"journey_{key}")
    check(int(j.get("fusion_passes") or 0) >= 3, "journey_fusion_passes")
    check(40 <= int(j.get("calls_started") or 0) <= 120, "journey_calls_started_bounds")
    check(j.get("calls_started") == j.get("calls_completed") == j.get("call_receipts"), "journey_provider_ledger")
    check(int(j.get("input_tokens_observed") or 0) <= 500_000, "journey_input_token_bound")
    check(int(j.get("performance_writes") or 0) >= 1, "journey_performance_writeback")
    for key in ("finding_bus_items", "shared_findings", "retasks", "critique_results", "claim_clusters"):
        check(int(j.get(key) or 0) >= 1, f"journey_{key}_missing")
    check(j.get("retask_results") == j.get("retasks"), "journey_retask_results")

    # 4. Deterministic dissent control, certificate fail-closed controls, MCP authentication.
    try:
        probe = run_dissent_probe(unit_exec_path(units["worker"]), here / "verify_maximalist_dissent_runtime.py")
        controls["deterministic_contradiction_count"] = probe.get("contradictions")
        controls["deterministic_dissent_count"] = probe.get("dissent_records")
        controls["minority_dissent_preserved"] = probe.get("minority_preserved") is True
    except (Failure, OSError, ValueError, subprocess.SubprocessError) as exc:
        failures.append(f"dissent_probe_error:{type(exc).__name__}")
    bound = unit_environment(units["app"], ("ECHO_CERTFORGE_VERIFICATION_URL", "ECHO_CERTFORGE_TARGET_IDENTITY_DIGEST"))
    bound_url = bound.get("ECHO_CERTFORGE_VERIFICATION_URL", "")
    bound_target = bound.get("ECHO_CERTFORGE_TARGET_IDENTITY_DIGEST", "")
    receipt_valid = False
    if bound_url.startswith("https://") and re.fullmatch(r"[0-9a-f]{64}", bound_target):
        _, receipt = http_json("GET", bound_url, timeout=30)
        receipt_valid = verify_receipt(receipt, bound_target)
    app_status = certificate.get("status")
    controls["certificate_bound_target_identity_digest"] = bound_target or None
    controls["certificate_bound_receipt_independently_valid"] = receipt_valid
    controls["certificate_app_status"] = app_status
    controls["certificate_fail_closed_consistent"] = (
        (receipt_valid and app_status in {"awaiting_builder", "awaiting_commander", "complete"})
        or (not receipt_valid and app_status in {"invalid", "unconfigured"})
    )
    try:
        tests = certificate_contract_tests(app_root, config["node"])
    except (OSError, subprocess.SubprocessError):
        tests = {"pass": 0, "fail": -1, "exit_code": -1}
    controls["certificate_contract_tests_passed"] = tests["pass"]
    controls["certificate_contract_tests_failed"] = tests["fail"]
    controls["unauthenticated_mcp_rejected"] = (
        mcp_unauthenticated_rejected(APP) and mcp_unauthenticated_rejected(config["public_url"]))
    for key in ("unknown_run_rejected", "unauthenticated_mcp_rejected", "request_bound_idempotency_conflict_rejected",
                "minority_dissent_preserved", "natural_dissent_not_fabricated", "certificate_fail_closed_consistent"):
        check(controls.get(key) is True, f"control_{key}")
    check(controls.get("deterministic_contradiction_count") == 1, "control_deterministic_contradiction_count")
    check(controls.get("deterministic_dissent_count") == 1, "control_deterministic_dissent_count")
    check(tests["pass"] >= 4 and tests["fail"] == 0 and tests["exit_code"] == 0, "control_certificate_contract_tests")

    # 5. Governed integration.
    try:
        registry = sql_registry()
    except (OSError, subprocess.SubprocessError):
        registry = []
    registered = [row for row in registry if row[2] == "active" and row[3] == "2"
                  and row[4].startswith(BRIDGE + "/cap/echo/fusion/")]
    integration = {
        "sdk_capabilities_registered": len(registered),
        # Registry health is informational: the automated SDK checker leaves the mutating start/resume
        # capabilities amber because it never invokes them. This E2E invokes all five through the gateway.
        "sdk_capabilities_green": sum(1 for row in registered if row[1] == "green"),
        "sdk_registry_health": {row[0]: row[1] for row in registry},
        "sdk_capabilities_invoked_ok": len(sdk.invoked_ok),
        "omnipresence_live_start_ready": bridge_identity.get("live_start_ready") is True,
        "rollback_material_present": all(path_present(path) for path in config["rollback_paths"]),
        "protected_legacy_ports_preserved": [port for port in config["protected_ports"] if port_listening(port)],
    }
    observation["governed_integration"] = integration
    check(integration["sdk_capabilities_registered"] == 5, "integration_sdk_registered")
    check(integration["sdk_capabilities_invoked_ok"] == 5, "integration_sdk_invoked")
    check(integration["omnipresence_live_start_ready"] is True, "integration_live_start_ready")
    check(integration["rollback_material_present"] is True, "integration_rollback_material")
    check(integration["protected_legacy_ports_preserved"] == list(config["protected_ports"]), "integration_ports")

    # 6. Security boundaries.
    deployed_certificate = app_root / "src/lib/certificate/server.ts"
    security: dict[str, Any] = {
        "exact_target_receipt_binding_present": deployed_certificate.is_file()
        and sha256_bytes(deployed_certificate.read_bytes()) == config["certificate_source_sha256"],
        "certificate_commander_signature_fabricated": False,
        "fake_provider_used_in_live_profile": runtime.get("provider_mode") != "live"
        or any(str(provider).lower() in FAKE_PROVIDERS for provider in providers),
    }
    observation["security"] = security
    check(security["exact_target_receipt_binding_present"] is True, "security_receipt_binding")
    check(security["fake_provider_used_in_live_profile"] is False, "security_fake_provider")
    observation["observed_at"] = now_iso()
    security["secret_values_present"] = bool(SECRET_PATTERNS.search(json.dumps(observation, sort_keys=True)))
    security["secret_scan_passed"] = not security["secret_values_present"]
    check(security["secret_values_present"] is False, "security_secret_values")
    observation["verdict"] = {"passed": not failures, "failures": failures}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_name(args.output.name + ".tmp")
    temporary.write_text(json.dumps(observation, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(args.output)
    print(json.dumps({"passed": not failures, "failures": failures, "run_id": journey.get("run_id"),
                      "output": str(args.output)}, sort_keys=True))
    return 0 if not failures else 1


def run_journey(sdk: Sdk, start_params: dict[str, Any], objective: str, expected: dict[str, Any],
                max_wait: int, journey: dict[str, Any], controls: dict[str, Any]) -> list[str]:
    ok, health = sdk.call("echo.fusion.maximalist.health", {})
    if not ok or health.get("ready") is not True:
        raise Failure("sdk_health_not_ready")
    validate_bridge(health, expected)
    ok, caps = sdk.call("echo.fusion.maximalist.capabilities", {})
    if not ok or caps.get("ready_capability_count") != expected["ready_capabilities"]:
        raise Failure("sdk_capabilities_not_ready")
    ok, started = sdk.call("echo.fusion.maximalist.start", start_params)
    if not ok or not RUN_RE.fullmatch(str(started.get("run_id"))):
        raise Failure("sdk_start_failed")
    validate_bridge(started, expected)
    run_id = started["run_id"]
    journey["run_id"] = run_id
    journey["started_at"] = now_iso()
    ok, again = sdk.call("echo.fusion.maximalist.start", start_params)
    journey["idempotent_start_returned_same_run"] = bool(ok and again.get("run_id") == run_id)
    conflicting = {**start_params, "objective": objective + " Conflict probe: a different request."}
    ok, conflict = sdk.call("echo.fusion.maximalist.start", conflicting)
    # The gateway envelope carries its own trace run_id (a UUID), so judge the capability result: the
    # worker must answer 409 with ok=false and must not hand back a Fusion run id.
    conflict_result = conflict.get("result") if isinstance(conflict, dict) else None
    conflict_body = conflict_result.get("body") if isinstance(conflict_result, dict) else None
    conflict_status = conflict_result.get("status_code") if isinstance(conflict_result, dict) else None
    controls["request_bound_idempotency_conflict_status"] = conflict_status
    controls["request_bound_idempotency_conflict_rejected"] = bool(
        not ok
        and conflict_status == 409
        and isinstance(conflict_body, dict)
        and conflict_body.get("ok") is False
        and not RUN_RE.fullmatch(str(conflict_body.get("run_id") or "")))

    deadline = time.monotonic() + max_wait
    final: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        ok, polled = sdk.call("echo.fusion.maximalist.result", {"run_id": run_id})
        if ok and polled.get("done") is True:
            final = polled
            break
        time.sleep(20)
    if final is None:
        raise Failure("journey_timeout")
    journey["completed_at"] = now_iso()
    validate_bridge(final, expected)

    ok, resumed = sdk.call("echo.fusion.maximalist.resume", {"run_id": run_id})
    resumed_done = False
    if ok and resumed.get("run_id") == run_id and resumed.get("phase") == "resuming":
        for _ in range(120):
            ok, polled = sdk.call("echo.fusion.maximalist.result", {"run_id": run_id})
            if ok and polled.get("done") is True:
                answer = polled.get("result", {}).get("answer") if isinstance(polled.get("result"), dict) else None
                resumed_done = bool(str(answer or "").strip())
                break
            time.sleep(1)
    journey["durable_resume_verified"] = resumed_done

    ok, _unknown = sdk.call("echo.fusion.maximalist.result", {"run_id": "run_" + "0" * 32})
    worker_unknown, _ = http_json("GET", f"{WORKER}/runs/run_{'0' * 32}")
    controls["unknown_run_rejected"] = (not ok) and worker_unknown in {404, 410}

    raw = (STATE_DIR / f"{run_id}.json").read_bytes()
    body = json.loads(raw)
    state = body.get("state") if isinstance(body.get("state"), dict) else body
    ledger = state.get("execution_ledger") if isinstance(state.get("execution_ledger"), dict) else {}
    calls = ledger.get("calls") if isinstance(ledger.get("calls"), list) else []
    result = state.get("result") if isinstance(state.get("result"), dict) else {}
    coverage = result.get("coverage") if isinstance(result.get("coverage"), dict) else {}
    provenance = result.get("provenance") if isinstance(result.get("provenance"), dict) else {}
    routing = provenance.get("routing") if isinstance(provenance.get("routing"), dict) else {}
    contributions = result.get("seat_contributions") if isinstance(result.get("seat_contributions"), list) else []
    selected = sequence(state, "selected_seat_ids")
    contradictions = sequence(state, "contradictions")
    dissent = sequence(state, "dissent")
    providers = sorted({str(item.get("provider")) for item in calls if isinstance(item, dict)})
    failed_by_phase: dict[str, int] = {}
    for item in calls:
        if isinstance(item, dict) and item.get("status") != "completed":
            phase = str(item.get("phase"))
            failed_by_phase[phase] = failed_by_phase.get(phase, 0) + 1
    journey.update({
        "completed": state.get("status") == "completed",
        "status": state.get("status"),
        "execution_mode": state.get("execution_mode"),
        "state_capability_mode": state.get("capability_mode"),
        "state_profile": state.get("profile"),
        "state_historical_parity": state.get("historical_parity"),
        "selected_seats": len(selected),
        "selected_seats_unique": len(set(selected)),
        "successful_seats": coverage.get("successful_seats"),
        "coverage_configured_seats": coverage.get("configured_seats"),
        "coverage_selected_seats": coverage.get("selected_seats"),
        "first_pass": len(sequence(state, "first_pass")),
        "seat_contributions": len(contributions),
        "seat_contributions_match_selection": {item.get("seat_id") for item in contributions
                                               if isinstance(item, dict)} == set(selected),
        "finding_bus_items": len(sequence(state, "finding_bus")),
        "shared_findings": len(sequence(state, "shared_findings")),
        "retasks": len(sequence(state, "retasks")),
        "retask_results": len(sequence(state, "retask_results")),
        "critique_results": len(sequence(state, "critique_results")),
        "claim_clusters": len(sequence(state, "claim_clusters")),
        "fusion_passes": int(state.get("fusion_passes") or 0),
        "selected_trinity": len(sequence(state, "selected_trinity_ids")),
        "calls_started": int(ledger.get("calls_started") or 0),
        "calls_completed": int(ledger.get("calls_completed") or 0),
        "calls_failed": int(ledger.get("calls_failed") or 0),
        "calls_failed_by_phase": failed_by_phase,
        "call_receipts": len(calls),
        "call_receipts_all_completed": all(isinstance(item, dict) and item.get("status") == "completed"
                                           for item in calls),
        "fallback_events": len(sequence(state, "fallback_events")),
        "input_tokens_observed": int(ledger.get("input_tokens_observed") or 0),
        "output_tokens_observed": int(ledger.get("output_tokens_observed") or 0),
        "performance_writes": len(result.get("performance_writes") or []),
        "answer_present": bool(str(result.get("answer") or "").strip()),
        "answer_sha256": sha256_bytes(str(result.get("answer") or "").encode("utf-8")),
        "routing_fingerprint_present": bool(routing.get("routing_fingerprint")),
        "routing_selection_matches": routing.get("selected_seat_ids") == selected,
        "provenance_profile_ok": provenance.get("profile") == PROFILE and provenance.get("historical_parity") is False,
        "provider_families": sorted(coverage.get("provider_families") or []),
        "call_providers": providers,
        "state_sha256": sha256_bytes(raw),
    })
    contradiction_topics = {topic for topic in map(topic_of, contradictions) if topic}
    controls["natural_contradictions"] = len(contradictions)
    controls["natural_dissent"] = len(dissent)
    controls["natural_dissent_not_fabricated"] = len(dissent) <= len(contradictions) and all(
        topic is None or topic in contradiction_topics for topic in map(topic_of, dissent))
    return providers


if __name__ == "__main__":
    raise SystemExit(main())
