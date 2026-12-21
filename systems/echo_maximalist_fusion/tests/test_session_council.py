"""Council calls through the worker's subscription-CLI seats (fake runners only: no CLI call, no network).

Commander 2026-12-04: "gpt claude gemini grok should all be using cli oauth tokens". The swarm app's council
seats reach GPT and Grok through ``POST /session/complete``, which runs the same CLI, binary, login and
lockdown as the worker's own session seats, instead of metered provider APIs.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CORE_WHEEL = (REPO_ROOT / "systems" / "maximalist_reconstructed_core" / "vendor"
              / "maximalist_reconstructed-0.6.0.dev1-py3-none-any.whl")
sys.path.insert(0, str(CORE_WHEEL))
sys.path.insert(0, str(REPO_ROOT / "systems" / "echo_maximalist_fusion" / "src"))

import httpx
from echo_fusion_worker import fleet_lanes, session_seats
from echo_fusion_worker.app import create_app
from echo_fusion_worker.portable_core import PortableCoreEngine
from echo_fusion_worker.session_seats import SessionSeatPlan, council_transcript
from httpx import ASGITransport
from maximalist_reconstructed import CostTable
from maximalist_reconstructed.session_providers import SessionCommandResult

CODEX_REPLY = "\n".join(json.dumps(event) for event in (
    {"type": "item.completed", "item": {"type": "agent_message", "text": "Ship the UPS first."}},
    {"type": "turn.completed", "usage": {"input_tokens": 900, "output_tokens": 12}}))
MESSAGES = [
    {"role": "user", "content": "What should the swarm brain add?"},
    {"role": "assistant", "content": "Persistent memory."},
    {"role": "user", "content": "And for judges?"},
]


class FakeRunner:
    """Scripted SessionCommandRunner: records every argv, never starts a process."""

    def __init__(self, result: SessionCommandResult) -> None:
        self.result = result
        self.calls: list[dict] = []

    async def run(self, executable, arguments, *, input_text, working_directory):
        self.calls.append({"executable": executable, "arguments": list(arguments), "input_text": input_text})
        return self.result


def _plan(tmp_path: Path, runner: FakeRunner, *, judges: tuple[str, ...] = ()):
    plan = SessionSeatPlan(clis=("codex", "grok"),
                           models={"codex": ("gpt-6.2-sol",), "grok": ("grok-4.7", "grok-4.7-build-fast")},
                           seats_per_cli=2, concurrency=1, timeout_seconds=30.0, output_tokens=2048,
                           working_directory=tmp_path / "session-runtime", judges=judges)
    providers = fleet_lanes.FleetProviderRegistry()
    plan.register(providers, CostTable(rates=[], free_providers=set()))
    providers.adapter_for("codex_session").inner.runner = runner
    return plan, providers


def test_council_call_runs_the_seat_cli_with_the_whole_conversation(tmp_path: Path) -> None:
    runner = FakeRunner(SessionCommandResult(0, CODEX_REPLY, ""))
    plan, providers = _plan(tmp_path, runner, judges=("codex_session::gpt-6.2-astra",))
    result = asyncio.run(plan.council_complete(providers, cli="codex", model="gpt-6.2-astra",
                                               system="You are GPT in the Echo Swarm council.",
                                               messages=MESSAGES, max_output_tokens=1024))
    assert result["ok"] is True and result["text"] == "Ship the UPS first."
    assert result["cli"] == "codex" and result["model"] == "gpt-6.2-astra"
    assert result["metering"] == session_seats.SESSION_METERING
    argv = runner.calls[0]["arguments"]
    assert ("--model", "gpt-6.2-astra") in {(argv[i], argv[i + 1]) for i in range(len(argv) - 1)}
    sent = runner.calls[0]["input_text"]
    assert "You are GPT in the Echo Swarm council." in sent
    assert sent.index("What should the swarm brain add?") < sent.index("Persistent memory.") < sent.index(
        "And for judges?")
    # A council reply is prose; only Trinity calls carry the JSON-verdict instruction.
    assert "Return ONLY a JSON object" not in sent


def test_council_call_falls_back_to_a_seat_model_for_an_unseated_pick(tmp_path: Path) -> None:
    runner = FakeRunner(SessionCommandResult(0, CODEX_REPLY, ""))
    plan, providers = _plan(tmp_path, runner)
    result = asyncio.run(plan.council_complete(providers, cli="codex", model="gpt-4o", system="",
                                               messages=MESSAGES, max_output_tokens=512))
    assert result["ok"] is True and result["model"] == "gpt-6.2-sol"
    assert result["model_fallback"] is True and result["requested_model"] == "gpt-4o"
    argv = runner.calls[0]["arguments"]
    assert ("--model", "gpt-6.2-sol") in {(argv[i], argv[i + 1]) for i in range(len(argv) - 1)}
    assert plan.council_models("grok") == ("grok-4.7", "grok-4.7-build-fast")


def test_council_length_is_a_hint_not_the_run_seat_word_cap(tmp_path: Path) -> None:
    long_reply = "\n".join(json.dumps(event) for event in (
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Full implementation."}},
        {"type": "turn.completed", "usage": {"input_tokens": 900, "output_tokens": 5000}}))
    runner = FakeRunner(SessionCommandResult(0, long_reply, ""))
    plan, providers = _plan(tmp_path, runner)
    result = asyncio.run(plan.council_complete(providers, cli="codex", model="gpt-6.2-sol", system="s",
                                               messages=MESSAGES, max_output_tokens=900))
    # 5,000 reported tokens (a reasoning-heavy turn) still answers: the guard is the council envelope.
    assert result["ok"] is True, result
    sent = runner.calls[0]["input_text"]
    assert "Keep the entire response under" not in sent
    assert "Aim for under 675 words." in sent


def test_council_queue_is_bounded_and_starts_no_cli_when_busy(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(session_seats, "COUNCIL_QUEUE_SECONDS", 0.05)
    runner = FakeRunner(SessionCommandResult(0, CODEX_REPLY, ""))
    plan, providers = _plan(tmp_path, runner)

    async def go() -> dict:
        gate = plan.council_gates.setdefault("codex", asyncio.Semaphore(session_seats.COUNCIL_CONCURRENCY_PER_CLI))
        await gate.acquire()
        try:
            return await plan.council_complete(providers, cli="codex", model="gpt-6.2-sol", system="",
                                               messages=MESSAGES, max_output_tokens=512)
        finally:
            gate.release()

    result = asyncio.run(go())
    assert result["ok"] is False and "busy" in result["error"]
    assert runner.calls == []


def test_council_call_starts_no_cli_after_the_caller_went_away(tmp_path: Path) -> None:
    runner = FakeRunner(SessionCommandResult(0, CODEX_REPLY, ""))
    plan, providers = _plan(tmp_path, runner)

    async def gone() -> bool:
        return True

    result = asyncio.run(plan.council_complete(providers, cli="codex", model="gpt-6.2-sol", system="",
                                               messages=MESSAGES, max_output_tokens=512, is_cancelled=gone))
    assert result["ok"] is False and "went away" in result["error"]
    assert runner.calls == []


def test_council_call_refuses_a_cli_the_worker_does_not_enable(tmp_path: Path) -> None:
    plan, providers = _plan(tmp_path, FakeRunner(SessionCommandResult(0, CODEX_REPLY, "")))
    with pytest.raises(LookupError, match="gemini"):
        asyncio.run(plan.council_complete(providers, cli="gemini", model="gemini-4-neon", system="",
                                          messages=MESSAGES, max_output_tokens=512))


def test_council_call_reports_a_cli_failure_as_a_failed_seat(tmp_path: Path) -> None:
    runner = FakeRunner(SessionCommandResult(1, "", "ERROR: You've hit your usage limit."))
    plan, providers = _plan(tmp_path, runner)
    result = asyncio.run(plan.council_complete(providers, cli="codex", model="gpt-6.2-sol", system="",
                                               messages=MESSAGES, max_output_tokens=512))
    assert result["ok"] is False and result["error"] == "session_provider_failed"
    assert result["error_type"] == "ProviderError"


@pytest.mark.parametrize("uncertain", [False, True])
def test_council_public_error_never_contains_opaque_provider_text(tmp_path: Path, uncertain: bool) -> None:
    marker = "synthetic-opaque-provider-private-text"
    class FailingRunner(FakeRunner):
        async def run(self, executable, arguments, *, input_text, working_directory):
            if uncertain:
                raise TimeoutError(marker)
            return SessionCommandResult(1, "", marker)
    plan, providers = _plan(tmp_path, FailingRunner(SessionCommandResult(0, "", "")))
    result = asyncio.run(plan.council_complete(providers, cli="codex", model="gpt-6.2-sol", system="",
                                               messages=MESSAGES, max_output_tokens=512))
    assert result["ok"] is False and marker not in json.dumps(result)
    assert result["error"] == ("session_completion_uncertain" if uncertain else "session_provider_failed")
    assert bool(result.get("uncertain")) is uncertain


@pytest.mark.parametrize("messages", [
    [],
    [{"role": "tool", "content": "x"}],
    [{"role": "user", "content": 5}],
    [{"role": "user", "content": "x"}] * 65,
    [{"role": "user", "content": "x" * 200_001}],
])
def test_council_transcript_rejects_malformed_or_oversized_conversations(messages) -> None:
    with pytest.raises(ValueError):
        council_transcript("system", messages)


def test_engine_without_session_seats_has_no_council(tmp_path: Path) -> None:
    engine = PortableCoreEngine.__new__(PortableCoreEngine)
    engine.session_seats = None
    with pytest.raises(LookupError, match="not enabled"):
        asyncio.run(engine.session_complete(cli="codex", model="gpt-6.2-sol", system="", messages=MESSAGES,
                                            max_output_tokens=512))


class _CouncilEngine:
    def __init__(self, outcome) -> None:
        self.outcome = outcome
        self.calls: list[dict] = []

    async def session_complete(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _post(engine, body: dict) -> httpx.Response:
    app = create_app(engine=engine, profile="fleet_live", fingerprint="test")

    async def go() -> httpx.Response:
        async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            return await client.post("/session/complete", json=body)

    return asyncio.run(go())


BODY = {"cli": "codex", "model": "gpt-6.2-sol", "system": "s", "messages": MESSAGES, "max_output_tokens": 900}


def test_session_complete_endpoint_returns_the_seat_result() -> None:
    engine = _CouncilEngine({"ok": True, "text": "hi", "cli": "codex", "model": "gpt-6.2-sol"})
    response = _post(engine, BODY)
    assert response.status_code == 200 and response.json()["text"] == "hi"
    call = dict(engine.calls[0])
    # The endpoint hands the engine a disconnect check so a queued call never starts an abandoned CLI.
    assert callable(call.pop("is_cancelled"))
    assert call == {"cli": "codex", "model": "gpt-6.2-sol", "system": "s", "messages": MESSAGES,
                    "max_output_tokens": 900}


@pytest.mark.parametrize(("outcome", "status"), [(LookupError("gemini is not enabled"), 404),
                                                 (ValueError("model not seated"), 400)])
def test_session_complete_endpoint_maps_refusals_to_client_errors(outcome, status) -> None:
    response = _post(_CouncilEngine(outcome), BODY)
    assert response.status_code == status and response.json()["detail"]


def test_session_complete_endpoint_is_absent_without_session_seats() -> None:
    assert _post(object(), BODY).status_code == 404
