"""Static deployment contract for the reconstructed Fusion worker unit."""

import json
from pathlib import Path

UNIT = Path(__file__).resolve().parents[1] / "deploy" / "echo-fusion-worker.service"
RESERVATION = Path(__file__).resolve().parents[1] / "deploy" / "port-reservation.json"
SMOKE = Path(__file__).resolve().parents[1] / "smoke_live.py"


def test_service_unit_is_profile_bound_and_state_isolated() -> None:
    unit = UNIT.read_text(encoding="utf-8")

    assert "Environment=FUSION_PROFILE=reconstructed_v05" in unit
    assert "Environment=MAXIMALIST_SDK_BASE_URL=http://127.0.0.1:8000" in unit
    assert "Environment=FUSION_GATE_BASE=http://127.0.0.1:8000" in unit
    assert (
        "Environment=MAXIMALIST_STATE_DIR=/var/lib/echo/maximalist-reconstructed-v05"
        in unit
    )
    assert (
        "Environment=MAXIMALIST_MEMORY_FILE="
        "/var/lib/echo/maximalist-reconstructed-v05/memory.json"
    ) in unit
    assert (
        "Environment=MAXIMALIST_PERFORMANCE_FILE="
        "/var/lib/echo/maximalist-reconstructed-v05/performance.json"
    ) in unit
    assert (
        "Environment=MAXIMALIST_IDEMPOTENCY_FILE="
        "/var/lib/echo/maximalist-reconstructed-v05/idempotency.v1.json"
    ) in unit
    assert "Environment=MAXIMALIST_ROUTING_POLICY=full_40" in unit
    assert "Environment=MAXIMALIST_ROUTING_MAX_SEATS=40" in unit
    assert "Environment=MAXIMALIST_MAX_INPUT_TOKENS=500000" in unit
    assert "Environment=MAXIMALIST_REQUEST_TIMEOUT_SECONDS=900" in unit
    assert "StateDirectory=echo/maximalist-reconstructed-v05" in unit
    assert "StateDirectoryMode=0750" in unit
    assert (
        "ExecStart=/home/forge/echo-maximalist-swarm/.venv/bin/python -m uvicorn "
        "echo_fusion_worker.app:app --host 127.0.0.1 --port 8358 --log-level info"
    ) in unit


def test_service_unit_does_not_expose_the_worker_to_the_network() -> None:
    unit = UNIT.read_text(encoding="utf-8")

    assert "--host 0.0.0.0" not in unit
    assert "--host ::" not in unit


def test_service_unit_matches_governed_port_reservation() -> None:
    unit = UNIT.read_text(encoding="utf-8")
    reservation = json.loads(RESERVATION.read_text(encoding="utf-8"))

    assert reservation["profile"] == "MAXIMALIST_RECONSTRUCTED"
    assert reservation["historical_parity"] is False
    assert reservation["port"] == 8358
    assert reservation["bind"] == "127.0.0.1:8358"
    assert reservation["service"] == "echo-fusion-worker-v05.service"
    assert reservation["registry"]["readback_matched"] is True
    assert reservation["registry"]["listener_present_at_claim"] is False
    assert reservation["deployment_status"] == "reserved_not_deployed"
    assert reservation["certification_claim"] is False
    assert "--host 127.0.0.1 --port 8358" in unit

    protected_ports = {
        item["port"]
        for item in reservation["protected_existing_services"]
        if item["must_not_change"]
    }
    assert protected_ports == {8157, 8357}
    assert "--port 8157" not in unit
    assert "--port 8357" not in unit


def test_live_smoke_is_bound_to_the_reconstructed_live_contract() -> None:
    smoke = SMOKE.read_text(encoding="utf-8")

    assert 'EXPECTED_PROFILE = "MAXIMALIST_RECONSTRUCTED"' in smoke
    assert 'EXPECTED_CORE_VERSION = "0.5.3"' in smoke
    assert 'EXPECTED_WORKER_VERSION = "0.2.5"' in smoke
    assert 'health.get("historical_parity") is False' in smoke
    assert 'health.get("provider_mode") == "live"' in smoke
    assert 'health.get("capability_mode") == "live"' in smoke
    assert 'health.get("profile") == "stub"' not in smoke
    assert '"/resume"' in smoke
    assert '"/runs/nope-not-real"' in smoke


SESSION_DROP_IN = Path(__file__).resolve().parents[1] / "deploy" / "session-seats.conf"


def test_session_seats_drop_in_sizes_memory_and_keeps_the_worker_alive_on_cli_oom() -> None:
    text = SESSION_DROP_IN.read_text(encoding="utf-8")
    settings = dict(
        line.split("=", 1) for line in text.splitlines() if line and not line.startswith(("#", "["))
    )
    assert settings["MemoryHigh"] == "2G" and settings["MemoryMax"] == "3G"
    assert settings["OOMPolicy"] == "continue"
    environment = dict(
        line.removeprefix("Environment=").split("=", 1)
        for line in text.splitlines() if line.startswith("Environment=")
    )
    assert environment["MAXIMALIST_SESSION_SEATS"] == "codex,claude,copilot,muse"
    assert "muse=muse-wonder-1.0" in environment["MAXIMALIST_SESSION_MODELS"]
    assert environment["MAXIMALIST_SESSION_COPILOT_BIN"].startswith("/")
    assert "copilot=gemini-4-neon," in environment["MAXIMALIST_SESSION_MODELS"]
    assert environment["MAXIMALIST_SESSION_GROK_BIN"].startswith("/")
    assert environment["MAXIMALIST_SESSION_GROK_HOME"].startswith("/")
    # Claude seats run a pinned Claude Code (Fable 5.2 needs 2.1.290+); its login reaches the child through HOME.
    assert environment["MAXIMALIST_SESSION_CLAUDE_BIN"].startswith("/")
    assert "claude=claude-opus-5-5," in environment["MAXIMALIST_SESSION_MODELS"]
    assert not {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"} & set(environment)
    # The base unit stays the certified layout: session seats are only switched on by this drop-in.
    assert "MAXIMALIST_SESSION" not in UNIT.read_text(encoding="utf-8")
