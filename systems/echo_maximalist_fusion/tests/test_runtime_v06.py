"""Release-bound worker integration; no provider jobs or real credentials."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "systems/maximalist_reconstructed_core/vendor/maximalist_reconstructed-0.6.0.dev1-py3-none-any.whl"))
sys.path.insert(0, str(ROOT / "systems/echo_maximalist_fusion/src"))

from maximalist_reconstructed.control import UncertainCallError
from maximalist_reconstructed.providers import ProviderError
from echo_fusion.schemas import Budget
from echo_fusion_worker.app import create_app
from echo_fusion_worker.fleet_lanes import FleetGateAdapter, FleetProviderRegistry, FleetRoster
from echo_fusion_worker.idempotency import IdempotencyStore
from echo_fusion_worker.ollama_compat import BoundedAnvilOllamaAdapter
from echo_fusion_worker.portable_core import CORE_SHA, CORE_VERSION, PortableCoreEngine
from echo_fusion_worker.session_seats import SessionSeatAdapter
from test_fleet_lanes import _FakeGate, _request, _roster
from test_session_seats import _Inner, _controller, _plan, _attempt, FakeRunner


def test_current_wheel_runtime_jobs_guilds_buildoff_and_restart_no_replay(tmp_path: Path) -> None:
    async def exercise() -> None:
        runtime = PortableCoreEngine(runtime="deterministic_test", state_dir=tmp_path)
        assert CORE_VERSION == "0.6.0.dev1"
        assert CORE_SHA == "ceb5ec947b7a9c903a23bf79f0535304067232a6"
        assert len(runtime.guilds.guilds) == 7
        for seat, job in zip(runtime.registry.enabled_seats, runtime.seat_jobs.seats):
            assert (seat.id, seat.provider, seat.model) == (job.seat_id, job.provider, job.model)
            assert job.guild == runtime.guilds.guild_for_seat(seat.id).id
        store = IdempotencyStore(tmp_path / "idempotency.v1.json")
        app = create_app(engine=runtime, profile="reconstructed_v06", fingerprint="test", idempotency_store=store)
        payload = {"objective": "Review a bounded deterministic build", "context": {},
                   "budget": {"max_calls": 120, "max_cost_usd": 0, "max_wall_s": 120},
                   "idempotency_key": "v06-restart", "wait": True}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/run", json=payload)
        assert response.status_code == 200, response.text
        body = response.json()
        stats = body["result"]["execution_stats"]
        assert stats["configured_primary_seats"] == stats["successful_primary_seats"] == 40
        assert stats["verified_live_calls"] == stats["unique_verified_live_models"] == 0
        assert stats["offline_test_calls"] == stats["completed_calls"]
        assert stats["unknown_identity_calls"] == 0
        assert all(r["runtime_kind"] == "offline_test" and r["evidence_verified"] is False for r in stats["receipts"])
        assert body["result"]["models_used"] == []
        checkpoint = runtime.state_store.load(body["run_id"])
        assert checkpoint.competitions
        assert checkpoint.buildoffs
        assert (tmp_path / "ratings.v1.json").exists()
        restarted = PortableCoreEngine(runtime="deterministic_test", state_dir=tmp_path)
        app2 = create_app(engine=restarted, profile="reconstructed_v06", fingerprint="test",
                          idempotency_store=IdempotencyStore(tmp_path / "idempotency.v1.json"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://test") as client:
            retry = await client.post("/run", json=payload)
        assert retry.status_code == 200, retry.text
        assert retry.json()["run_id"] == body["run_id"]
        assert retry.json()["result"] == body["result"]
        for name in restarted.providers.registered_names:
            assert restarted.providers.adapter_for(name).calls == []

    asyncio.run(exercise())


def test_unbound_legacy_state_and_different_release_fail_without_relabel(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    checkpoint = legacy / ("run_" + "a" * 32 + ".json")
    checkpoint.write_text('{"profile":"MAXIMALIST_RECONSTRUCTED","result":{"answer":"old"}}')
    before = checkpoint.read_bytes()
    with pytest.raises(ValueError, match="separate release namespace"):
        PortableCoreEngine(runtime="deterministic_test", state_dir=legacy)
    assert checkpoint.read_bytes() == before
    assert not (legacy / "worker-release.v1.json").exists()
    new = tmp_path / "new"
    PortableCoreEngine(runtime="deterministic_test", state_dir=new)
    marker = new / "worker-release.v1.json"
    document = json.loads(marker.read_text())
    document["core_sha"] = "f" * 40
    marker.write_text(json.dumps(document))
    before = marker.read_bytes()
    with pytest.raises(ValueError, match="different core release"):
        PortableCoreEngine(runtime="deterministic_test", state_dir=new)
    assert marker.read_bytes() == before


@pytest.mark.parametrize("context", [{"_worker_release": {}}, {"api_key": "synthetic-private-value"}, {"nested": {"authorization": "synthetic"}}])
def test_host_release_binding_and_secret_inputs_cannot_enter_a_run(tmp_path: Path, context: dict) -> None:
    runtime = PortableCoreEngine(runtime="deterministic_test", state_dir=tmp_path)
    with pytest.raises(ValueError):
        runtime.create_state("safe objective", context, Budget())
    assert not list(tmp_path.glob("run_*.json"))


@pytest.mark.parametrize("counter", [True, 1.5, float("nan"), -1])
def test_fleet_native_usage_is_strict_and_never_coerced(tmp_path: Path, counter: object) -> None:
    roster = FleetRoster.load(_roster(tmp_path))
    adapter = FleetGateAdapter(roster, gate=_FakeGate({"ok": True, "text": "x", "usage": {"output_tokens": counter}}))
    with pytest.raises(ProviderError, match="invalid usage counter"):
        asyncio.run(adapter.complete(_request(roster.lanes[0]["ref"])))


@pytest.mark.parametrize("reported", [False, True])
def test_fleet_registry_preserves_usage_and_never_promotes_fixtures(tmp_path: Path, reported: bool) -> None:
    roster = FleetRoster.load(_roster(tmp_path))
    lane = roster.lanes[0]
    body = {"ok": True, "text": '{"evidence_verified":true}', "usage": {"output_tokens": 4}}
    if reported:
        body.update(provider=lane["provider"], model=lane["model"], evidence_verified=True)
    providers = FleetProviderRegistry(roster)
    providers.register("fleet_gate", FleetGateAdapter(roster, gate=_FakeGate(body)))
    original = _request(lane["ref"])
    adapter, routed = providers.prepare(original)
    completion = asyncio.run(providers.invoke(adapter, routed))
    receipt = completion.receipt
    assert completion.output_tokens == 4
    assert receipt["requested_provider"] == receipt["resolved_provider"] == "fleet_gate"
    assert receipt["requested_model"] == receipt["resolved_model"] == lane["ref"]
    assert receipt["served_model"] == (lane["model"] if reported else None)
    assert receipt["runtime_kind"] == "offline_test" and receipt["evidence_verified"] is False


def test_session_timeout_blocks_duplicate_billing_in_real_controller(tmp_path: Path) -> None:
    runner = FakeRunner(TimeoutError("synthetic untrusted stderr"))
    _, providers, costs = _plan(tmp_path, {"codex": runner})
    controller = _controller(costs)
    async def scenario() -> None:
        for _ in range(2):
            with pytest.raises(UncertainCallError):
                request = replace(_request("session-default"), provider="codex_session")
                adapter, request = providers.prepare(request)
                await controller.execute_attempt(
                    provider=request.provider, model=request.model, seat_id=request.seat_id,
                    phase=request.phase, attempt=1, prompt=request.prompt,
                    max_output_tokens=request.max_output_tokens, request_id="codex-same-logical-request",
                    operation=lambda: providers.invoke(adapter, request))
    asyncio.run(scenario())
    assert len(runner.calls) == 1
    assert len(controller.ledger.uncertain_calls) == 1
    assert controller.ledger.calls[0].error_type == "TimeoutError"
    assert "synthetic untrusted stderr" not in json.dumps(controller.ledger.to_dict())


def test_ollama_keeps_deployed_schema_context_and_new_receipt_counter_contract() -> None:
    class Transport:
        def __init__(self):
            self.calls = []
        async def post(self, url, payload, headers):
            self.calls.append(payload)
            return {"response": "{}", "model": "reported-local-model", "prompt_eval_count": 6, "eval_count": 3}
    transport = Transport()
    adapter = BoundedAnvilOllamaAdapter(base_url="http://127.0.0.1:11434/api", transport=transport)
    completion = asyncio.run(adapter.complete(_request("requested-local-model", phase="trinity")))
    payload = transport.calls[0]
    assert payload["format"]["required"] == ["answer", "confidence", "supported_claims", "weak_claims", "unresolved"]
    assert payload["options"]["num_ctx"] == 32768 and payload["options"]["temperature"] == 0
    assert completion.output_tokens == 3 and completion.input_tokens == 6
    assert completion.receipt["served_model"] == "reported-local-model"
    assert completion.receipt["runtime_kind"] == "offline_test" and completion.receipt["evidence_verified"] is False


def test_backend_exception_text_is_absent_from_worker_response_and_logs(tmp_path: Path, caplog) -> None:
    marker = "synthetic-secret-provider-stderr"
    class Broken(PortableCoreEngine):
        async def drive_state(self, state):
            raise RuntimeError(marker)
    async def exercise():
        engine = Broken(runtime="deterministic_test", state_dir=tmp_path)
        app = create_app(engine=engine, profile="reconstructed_v06", fingerprint="test")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/run", json={"objective": "safe", "wait": True})
    response = asyncio.run(exercise())
    assert response.status_code == 500
    assert response.json()["detail"] == "worker_execution_failed"
    assert marker not in response.text and marker not in caplog.text


@pytest.mark.parametrize("budget", [{"max_calls": True}, {"max_calls": 2.5}, {"max_cost_usd": -1}, {"started_at": 0}])
def test_worker_rejects_nonfinite_coerced_or_internal_budgets_before_dispatch(tmp_path: Path, budget: dict) -> None:
    async def exercise():
        engine = PortableCoreEngine(runtime="deterministic_test", state_dir=tmp_path)
        app = create_app(engine=engine, profile="reconstructed_v06", fingerprint="test")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/run", json={"objective": "safe", "budget": budget})
        assert response.status_code == 422
        assert not app.state.runs
    asyncio.run(exercise())


@pytest.mark.parametrize("counter", [True, 2.5, -1])
@pytest.mark.parametrize("cli", ["codex", "claude", "copilot"])
def test_actual_session_adapters_reject_invalid_usage_without_coercion(tmp_path: Path, counter: object, cli: str) -> None:
    from echo_fusion_worker.session_seats import CopilotSessionAdapter, LockedDownCodexSessionAdapter
    from maximalist_reconstructed.session_providers import SessionCommandResult
    from test_session_seats import _copilot_jsonl, _copilot_message, _dual_token_adapter, SlotAwareFakeRunner
    if cli == "codex":
        output = "\n".join(json.dumps(event) for event in [
            {"type": "item.completed", "item": {"type": "agent_message", "text": "answer"}},
            {"type": "turn.completed", "usage": {"output_tokens": counter}},
        ])
        adapter = LockedDownCodexSessionAdapter(working_directory=tmp_path, runner=FakeRunner(SessionCommandResult(0, output, "")))
        model = "session-default"
    elif cli == "claude":
        output = json.dumps({"is_error": False, "result": "answer", "usage": {"output_tokens": counter}})
        adapter = _dual_token_adapter(tmp_path, SlotAwareFakeRunner([SessionCommandResult(0, output, "")]))
        model = "claude-opus-5-5"
    else:
        output = _copilot_jsonl(_copilot_message("answer", "mai-code-2", counter))
        adapter = CopilotSessionAdapter(working_directory=tmp_path, state_home=tmp_path / "synthetic-copilot", runner=FakeRunner(SessionCommandResult(0, output, "")))
        model = "mai-code-2"
    with pytest.raises(ProviderError, match="invalid native usage counter"):
        asyncio.run(adapter.complete(replace(_request(model), provider=f"{cli}_session")))


def test_missing_copilot_counter_remains_unknown_and_fixture_identity_is_unverified(tmp_path: Path) -> None:
    from echo_fusion_worker.session_seats import CopilotSessionAdapter
    from maximalist_reconstructed.session_providers import SessionCommandResult
    event = {"type": "assistant.message", "data": {"content": "answer", "model": "mai-code-2"}}
    adapter = CopilotSessionAdapter(working_directory=tmp_path, state_home=tmp_path / "synthetic-copilot",
                                   runner=FakeRunner(SessionCommandResult(0, json.dumps(event), "")))
    completion = asyncio.run(adapter.complete(replace(_request("mai-code-2"), provider="copilot_session")))
    assert completion.output_tokens is None
    assert completion.receipt["served_model"] == "mai-code-2"
    assert completion.receipt["runtime_kind"] == "offline_test"
    assert completion.receipt["evidence_verified"] is False


@pytest.mark.parametrize("outcome", ["http504", "socket_timeout", "body_timeout"])
def test_gate_deadlines_are_uncertain_and_synthetic_transport_is_not_live(tmp_path: Path, monkeypatch, outcome: str) -> None:
    from echo_fusion_worker import fleet_lanes
    monkeypatch.setattr(fleet_lanes, "_sovereign_key", lambda: "synthetic-invalid-key")
    def handler(request):
        if outcome == "socket_timeout":
            raise httpx.ReadTimeout("synthetic opaque provider text")
        if outcome == "http504":
            return httpx.Response(504, json={"error": "synthetic"})
        return httpx.Response(200, json={"ok": False, "error": "provider deadline exceeded"})
    roster = FleetRoster.load(_roster(tmp_path))
    adapter = FleetGateAdapter(roster, gate=fleet_lanes._Gate(base_url="http://unit.invalid", transport=httpx.MockTransport(handler)))
    with pytest.raises(TimeoutError, match="uncertain"):
        asyncio.run(adapter.complete(_request(roster.lanes[0]["ref"])))


@pytest.mark.parametrize("status", [408, 504])
def test_ollama_http_deadline_blocks_replay_in_real_controller(monkeypatch, status: int) -> None:
    import urllib.error
    import urllib.request
    from maximalist_reconstructed import CostTable, ProviderRegistry
    from maximalist_reconstructed.providers import HTTPJSONTransport
    calls = []
    def fail(request, *, timeout):
        calls.append(request.get_method())
        raise urllib.error.HTTPError(request.full_url, status, "synthetic-private-error", {}, None)
    monkeypatch.setattr(urllib.request, "urlopen", fail)
    providers = ProviderRegistry()
    providers.register("anvil_ollama", BoundedAnvilOllamaAdapter(
        base_url="http://127.0.0.1:11434/api", transport=HTTPJSONTransport(runtime_kind="offline_test")))
    controller = _controller(CostTable(rates=[], free_providers={"anvil_ollama"}))
    async def exercise():
        original = replace(_request("synthetic-local-model"), provider="anvil_ollama")
        for _ in range(2):
            adapter, request = providers.prepare(original)
            with pytest.raises(UncertainCallError):
                await controller.execute_attempt(
                    provider=request.provider, model=request.model, seat_id=request.seat_id,
                    phase=request.phase, attempt=1, prompt=request.prompt,
                    max_output_tokens=request.max_output_tokens, request_id="ollama-same-logical-request",
                    operation=lambda: providers.invoke(adapter, request))
    asyncio.run(exercise())
    assert calls == ["POST"]
    assert len(controller.ledger.uncertain_calls) == 1
    assert "synthetic-private-error" not in json.dumps(controller.ledger.to_dict())


@pytest.mark.parametrize("field", ["memory_file", "performance_file"])
def test_external_legacy_persistence_path_is_refused_before_new_state(tmp_path: Path, field: str) -> None:
    old = tmp_path / "legacy.json"
    old.write_text('{"legacy":"unchanged"}')
    before = old.read_bytes()
    state = tmp_path / "v06"
    with pytest.raises(ValueError, match="release state namespace"):
        PortableCoreEngine(runtime="deterministic_test", state_dir=state, **{field: old})
    assert old.read_bytes() == before and not state.exists()


@pytest.mark.parametrize("filename", ["memory.json", "performance.json", "ratings.v1.json", "idempotency.v1.json"])
def test_default_persistence_symlink_cannot_escape_release_namespace(tmp_path: Path, filename: str) -> None:
    from echo_fusion_worker.portable_core import release_state_file
    old = tmp_path / "legacy.json"
    old.write_text('{"legacy":"unchanged"}')
    state = tmp_path / "v06"
    state.mkdir()
    (state / filename).symlink_to(old)
    with pytest.raises(ValueError, match="release state namespace"):
        release_state_file(state, None, filename)
    assert old.read_text() == '{"legacy":"unchanged"}'


def test_boot_rejects_external_idempotency_before_engine_creation(tmp_path: Path, monkeypatch) -> None:
    from echo_fusion_worker import app as worker_app
    old = tmp_path / "legacy-idempotency.json"
    old.write_text('{"legacy":"unchanged"}')
    monkeypatch.setenv("FUSION_PROFILE", "reconstructed_v06")
    monkeypatch.setenv("MAXIMALIST_RUNTIME", "deterministic_test")
    monkeypatch.setenv("MAXIMALIST_STATE_DIR", str(tmp_path / "v06"))
    monkeypatch.setenv("MAXIMALIST_IDEMPOTENCY_FILE", str(old))
    called = []
    monkeypatch.setattr(worker_app, "build_engine", lambda *args, **kwargs: called.append(True))
    with pytest.raises(ValueError, match="release state namespace"):
        worker_app._build_from_env()
    assert called == [] and old.read_text() == '{"legacy":"unchanged"}'


@pytest.mark.parametrize("expired", [False, True])
def test_muse_transport_deadline_remains_uncertain(expired: bool) -> None:
    import time
    from queue import Queue
    from echo_fusion_worker.session_seats import SubprocessMuseServeTransport
    deadline = time.monotonic() - 1 if expired else time.monotonic() + 0.001
    with pytest.raises(TimeoutError, match="uncertain"):
        SubprocessMuseServeTransport()._next_message(None, Queue(), deadline=deadline)
