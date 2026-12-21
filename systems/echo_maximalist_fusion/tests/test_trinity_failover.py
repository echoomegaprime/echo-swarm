"""Trinity judge failover and verdict checks (echo-swarm#27).

A Trinity reply the core cannot parse (cut off at the reserve, prose, no answer) used to vanish from the
fusion without a signal. It now fails the call, which the run ledger counts, and the judge's verified
backup answers in its place, which the run records in ``fallback_events``.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CORE_WHEEL = (REPO_ROOT / "systems" / "maximalist_reconstructed_core" / "vendor"
              / "maximalist_reconstructed-0.6.0.dev1-py3-none-any.whl")
sys.path.insert(0, str(CORE_WHEEL))
sys.path.insert(0, str(REPO_ROOT / "systems" / "echo_maximalist_fusion" / "src"))

from echo_fusion_worker import fleet_lanes
from maximalist_reconstructed.fusion import FusionEngine
from maximalist_reconstructed.providers import (
    ProviderCompletion,
    ProviderError,
    ProviderRequest,
)

NEMOTRON = "fireworks::accounts/fireworks/models/nemotron-3-ultra-nvfp4"
OPUS = "anthropic-api::claude-opus-5-5"
GPT = "codex_session::gpt-6-astra"
GROK = "xai::grok-4.6"
POOL_OPUS = "anthropic::claude-opus-5-5"
GOOD = json.dumps({"answer": "fused", "confidence": 0.8, "supported_claims": [], "weak_claims": [],
                   "unresolved": []})
CUT_OFF = '{"answer": "fused", "confidence": 0.8, "supported_claims": ["a claim that never'


def _lane(ref: str, *, judge_verified: bool | None, trinity_only: bool = False, family: str | None = None) -> dict:
    provider, model = ref.split("::", 1)
    return {"ref": ref, "provider": provider, "model": model,
            "family": family or fleet_lanes.model_family(provider, model),
            "input_usd_per_million": 1.0, "output_usd_per_million": 2.0,
            "pricing_source": "published_per_million", "latency_ms": 900,
            "judge_verified": judge_verified, "trinity_only": trinity_only}


def _roster(tmp_path: Path) -> fleet_lanes.FleetRoster:
    lanes = [
        _lane(OPUS, judge_verified=True, trinity_only=True),
        _lane(GPT, judge_verified=True, trinity_only=True, family="openai"),
        _lane(GROK, judge_verified=True, trinity_only=True),
        _lane(NEMOTRON, judge_verified=True),
        _lane(POOL_OPUS, judge_verified=False, trinity_only=True),
        _lane("together::meta-llama/Llama-3.3-70B-Instruct-Turbo", judge_verified=None),
        _lane("together::Qwen/Qwen2.5-72B-Instruct-Turbo", judge_verified=None),
    ]
    document = {"schema": fleet_lanes.ROSTER_SCHEMA, "generated_at": time.time(), "lanes": lanes,
                "trinity": [OPUS, GPT, GROK], "planner": lanes[5]["ref"],
                "trinity_pins": [POOL_OPUS, OPUS, GPT, GROK, NEMOTRON]}
    path = tmp_path / "roster.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return fleet_lanes.FleetRoster.load(path)


class _FakeGate:
    def __init__(self, bodies: dict[str, dict]) -> None:
        self.bodies, self.calls = bodies, []

    async def invoke(self, capability, params, *, reason, timeout=None):
        ref = f"{params['provider']}::{params['model']}"
        self.calls.append(ref)
        return self.bodies[ref]


class _FakeSession:
    def __init__(self, text: str | Exception) -> None:
        self.text, self.calls = text, 0

    async def complete(self, request: ProviderRequest) -> ProviderCompletion:
        self.calls += 1
        if isinstance(self.text, Exception):
            raise self.text
        return ProviderCompletion(text=self.text, output_tokens=10, usage_source="session_reported")


def _registry(roster, gate_bodies: dict[str, dict], session: _FakeSession | None = None):
    providers = fleet_lanes.build_fleet_providers(roster)
    gate = _FakeGate(gate_bodies)
    providers.register(fleet_lanes.FLEET_PROVIDER, fleet_lanes.FleetGateAdapter(roster, gate=gate))
    if session is not None:
        providers.register("codex_session", session)
    return providers, gate


def _judge(provider: str, model: str, phase: str = "trinity") -> ProviderRequest:
    return ProviderRequest(provider=provider, seat_id="trinity_b", model=model, role="critique",
                           prompt="fuse", context={"fusion_pass": 1}, phase=phase, max_output_tokens=1024)


@pytest.mark.parametrize("text", [
    GOOD,
    "```json\n" + GOOD + "\n```",
    "Here is the verdict: " + GOOD + " done.",
    json.dumps({"answer": {"claims": ["one"]}}),
    CUT_OFF,
    "The judges agree that the claim holds.",
    json.dumps({"answer": "   "}),
    json.dumps(["answer"]),
    "{not json}",
])
def test_verdict_check_matches_the_core_parser(text: str) -> None:
    try:
        FusionEngine._parse_candidate_mapping(text, "trinity_a")
        core_keeps = True
    except ValueError:
        core_keeps = False
    assert (fleet_lanes.trinity_verdict_error(text) is None) is core_keeps


def test_gate_rejects_a_trinity_verdict_cut_off_at_the_reserve(tmp_path: Path) -> None:
    roster = _roster(tmp_path)
    body = {"ok": True, "text": GOOD, "finish_reason": "length", "provider": "xai", "model": "grok-4.6"}
    adapter = fleet_lanes.FleetGateAdapter(roster, gate=_FakeGate({GROK: body}))
    with pytest.raises(ProviderError, match="cut off"):
        asyncio.run(adapter.complete(_judge(fleet_lanes.FLEET_PROVIDER, GROK)))
    # Seat calls keep today's behavior: the core salvages what it can from a long seat answer.
    seat = asyncio.run(adapter.complete(_judge(fleet_lanes.FLEET_PROVIDER, GROK, phase="independent")))
    assert seat.text == GOOD


def test_backups_are_verified_unseated_judges_in_ladder_order(tmp_path: Path) -> None:
    roster = _roster(tmp_path)
    assert [lane["ref"] for lane in roster.judge_backups()] == [NEMOTRON]


def test_only_trinity_calls_fail_over_to_backup_judges(tmp_path: Path) -> None:
    roster = _roster(tmp_path)
    providers, _ = _registry(roster, {}, _FakeSession(GOOD))
    backup = (fleet_lanes.FLEET_PROVIDER, NEMOTRON)
    targets = [(t.provider, t.model) for t in providers.targets_for(_judge("codex_session", "gpt-6-astra"))]
    assert targets == [("codex_session", "gpt-6-astra"), backup]
    gate_judge = [(t.provider, t.model) for t in providers.targets_for(_judge(fleet_lanes.FLEET_PROVIDER, GROK))]
    assert gate_judge == [(fleet_lanes.FLEET_PROVIDER, GROK), backup]
    # A subscription-CLI seat that fails stays failed, and gate seats get no judge backups.
    assert len(providers.targets_for(_judge("codex_session", "gpt-6-astra", phase="independent"))) == 1
    assert len(providers.targets_for(_judge(fleet_lanes.FLEET_PROVIDER, NEMOTRON, phase="independent"))) == 1
    # A backup never backs itself up.
    assert len(providers.targets_for(_judge(fleet_lanes.FLEET_PROVIDER, NEMOTRON))) == 1


def test_a_cut_off_verdict_fails_over_to_the_backup_judge(tmp_path: Path) -> None:
    roster = _roster(tmp_path)
    session = _FakeSession(CUT_OFF)
    nemotron = {"ok": True, "text": GOOD, "provider": "fireworks",
                "model": "accounts/fireworks/models/nemotron-3-ultra-nvfp4"}
    providers, gate = _registry(roster, {NEMOTRON: nemotron}, session)
    completion = asyncio.run(providers.complete(_judge("codex_session", "gpt-6-astra")))
    assert completion.text == GOOD and session.calls == 1 and gate.calls == [NEMOTRON]
    assert providers.failures == [{"provider": "codex_session", "model": "gpt-6-astra", "seat_id": "trinity_b",
                                   "phase": "trinity", "error": "ProviderError"}]


def test_a_usage_limited_judge_fails_over_to_the_backup_judge(tmp_path: Path) -> None:
    roster = _roster(tmp_path)
    session = _FakeSession(ProviderError("codex_session: usage limit reached", retryable=False))
    nemotron = {"ok": True, "text": GOOD, "provider": "fireworks",
                "model": "accounts/fireworks/models/nemotron-3-ultra-nvfp4"}
    providers, gate = _registry(roster, {NEMOTRON: nemotron}, session)
    assert asyncio.run(providers.complete(_judge("codex_session", "gpt-6-astra"))).text == GOOD
    assert gate.calls == [NEMOTRON]


def test_a_rejected_verdict_with_no_backup_left_fails_loudly(tmp_path: Path) -> None:
    roster = _roster(tmp_path)
    cut = {"ok": True, "text": CUT_OFF, "provider": "fireworks",
           "model": "accounts/fireworks/models/nemotron-3-ultra-nvfp4"}
    providers, _ = _registry(roster, {NEMOTRON: cut}, _FakeSession(CUT_OFF))
    with pytest.raises(ProviderError, match="verdict"):
        asyncio.run(providers.complete(_judge("codex_session", "gpt-6-astra")))
    assert len(providers.failures) == 2


def test_engine_records_the_failover_in_the_run(tmp_path: Path) -> None:
    """Through the core's own call path: the dropped judge is a failed call and a fallback event."""
    from maximalist_reconstructed.memory import InMemoryMemoryAdapter
    from maximalist_reconstructed.state import JsonRunStateStore, RunState

    roster = _roster(tmp_path)
    nemotron = {"ok": True, "text": GOOD, "provider": "fireworks",
                "model": "accounts/fireworks/models/nemotron-3-ultra-nvfp4"}
    providers, _ = _registry(roster, {NEMOTRON: nemotron}, _FakeSession(CUT_OFF))
    registry = fleet_lanes.fleet_registry(roster)
    gpt_seat = next(seat for seat in registry.trinity if seat.provider == "codex_session")
    costs = roster.cost_table()
    costs.free_providers.add("codex_session")
    engine = FusionEngine(providers=providers, memory=InMemoryMemoryAdapter(), registry=registry,
                          state_store=JsonRunStateStore(tmp_path / "state"), cost_table=costs)
    state = RunState(run_id="run_failover", objective="objective", caller_context={},
                     budget_policy=engine.budget_policy)
    engine.state_store.save(state)
    text = asyncio.run(engine._call(state, gpt_seat, prompt="fuse", context={"fusion_pass": 1}, phase="trinity"))
    assert text == GOOD
    assert state.fallback_events and state.fallback_events[0]["to_model"] == NEMOTRON
    assert state.execution_ledger.calls_failed == 1


def test_health_lists_the_backup_judges(tmp_path: Path, monkeypatch) -> None:
    from echo_fusion_worker.portable_core import PortableCoreEngine

    roster = _roster(tmp_path)
    monkeypatch.setenv("MAXIMALIST_FLEET_ROSTER", roster.path)
    monkeypatch.setenv("MAXIMALIST_SESSION_SEATS", "codex")
    meta = PortableCoreEngine(runtime="fleet_live", state_dir=tmp_path / "state", capability_profile="off").metadata
    assert meta["trinity_backups"] == [NEMOTRON]
