"""fleet_live: heterogeneous roster over gate-brokered lanes (no network in these tests)."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CORE_WHEEL = (REPO_ROOT / "systems" / "maximalist_reconstructed_core" / "vendor"
              / "maximalist_reconstructed-0.5.3-py3-none-any.whl")
sys.path.insert(0, str(CORE_WHEEL))
sys.path.insert(0, str(REPO_ROOT / "systems" / "echo_maximalist_fusion" / "src"))

from maximalist_reconstructed.providers import ProviderError, ProviderRequest  # noqa: E402

from echo_fusion_worker import fleet_lanes  # noqa: E402
from echo_fusion_worker.portable_core import PortableCoreEngine  # noqa: E402

LANES = [
    ("openrouter", "anthropic/claude-opus-4-8", 15.0, 75.0),
    ("openrouter", "google/gemini-3.5-flash", 0.3, 2.5),
    ("fireworks", "accounts/fireworks/models/kimi-k2p6", 15.0, 75.0),
    ("together", "meta-llama/Llama-3.3-70B-Instruct-Turbo", 0.88, 0.88),
    ("together", "Qwen/Qwen2.5-72B-Instruct-Turbo", 1.2, 1.2),
    ("cloudflare", "@cf/nvidia/nemotron-3-120b-a12b", 15.0, 75.0),
    ("sambanova", "Meta-Llama-3.3-70B-Instruct", 0.6, 1.2),
    ("ollama-local-forge", "echo.qwen.local.openai_chat", 0.0, 0.0),
]


def _roster(tmp_path: Path, *, age_seconds: float = 0.0) -> Path:
    lanes = []
    for provider, model, rate_in, rate_out in LANES:
        lanes.append({"ref": fleet_lanes.lane_ref(provider, model), "provider": provider, "model": model,
                      "family": fleet_lanes.model_family(provider, model), "input_usd_per_million": rate_in,
                      "output_usd_per_million": rate_out,
                      "pricing_source": "local_zero_cost" if rate_in == 0 else "published_per_token",
                      "latency_ms": 900})
    document = {"schema": fleet_lanes.ROSTER_SCHEMA, "generated_at": time.time() - age_seconds,
                "lanes": lanes, "trinity": [lanes[0]["ref"], lanes[1]["ref"], lanes[2]["ref"]],
                "planner": lanes[3]["ref"]}
    path = tmp_path / "roster.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_model_families_are_classified_by_model_not_router() -> None:
    assert fleet_lanes.model_family("openrouter", "anthropic/claude-opus-4-8") == "anthropic"
    assert fleet_lanes.model_family("openrouter", "google/gemini-3.5-flash") == "google"
    assert fleet_lanes.model_family("together", "meta-llama/Llama-3.3-70B-Instruct-Turbo") == "meta"
    assert fleet_lanes.model_family("sambanova", "Meta-Llama-3.3-70B-Instruct") == "meta"
    assert fleet_lanes.model_family("groq", "openai/gpt-oss-20b") == "openai"
    assert fleet_lanes.model_family("fireworks", "accounts/fireworks/models/kimi-k2p6") == "moonshot"
    assert fleet_lanes.model_family("together", "deepcogito/cogito-v1-preview-qwen-32B") == "qwen"


def test_pricing_parses_per_token_per_million_local_and_unpriced() -> None:
    assert fleet_lanes.lane_pricing({"pricing_json": json.dumps({"prompt": "0.000001", "completion": "0.000005"})}) == (
        1.0, 5.0, "published_per_token")
    assert fleet_lanes.lane_pricing({"pricing_json": {"input": 0.88, "output": 0.88}}) == (0.88, 0.88, "published_per_million")
    assert fleet_lanes.lane_pricing({"provider": "ollama-local-forge", "pricing_json": None})[2] == "local_zero_cost"
    rate_in, rate_out, source = fleet_lanes.lane_pricing({"provider": "cloudflare", "pricing_json": None})
    assert source == "unpriced_conservative_estimate" and rate_in > 0 and rate_out > rate_in


def test_registry_seats_forty_across_distinct_families(tmp_path: Path) -> None:
    roster = fleet_lanes.FleetRoster.load(_roster(tmp_path))
    registry = fleet_lanes.fleet_registry(roster)
    families = [seat.provider_family for seat in registry.seats]
    assert len(registry.seats) == 40
    assert len(set(families)) == len({lane["family"] for lane in roster.lanes})
    assert max(families.count(f) for f in set(families)) - min(families.count(f) for f in set(families)) <= 8
    assert all(seat.independence_group == seat.provider_family for seat in registry.seats)
    assert len({seat.provider_family for seat in registry.trinity}) == 3
    assert not ({s.id for s in registry.seats} & {s.id for s in registry.trinity})
    assert registry.planner.model == roster.planner


def test_roster_rejects_clone_rosters_and_dangling_trinity(tmp_path: Path) -> None:
    path = _roster(tmp_path)
    data = json.loads(path.read_text())
    data["lanes"] = [lane for lane in data["lanes"] if lane["family"] == "meta"]
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="three distinct model families"):
        fleet_lanes.FleetRoster.load(path)


def test_probe_is_roster_bound_and_expires(tmp_path: Path, monkeypatch) -> None:
    fresh = fleet_lanes.FleetRoster.load(_roster(tmp_path))
    adapter = fleet_lanes.FleetGateAdapter(fresh)
    ref = fresh.lanes[0]["ref"]
    assert asyncio.run(adapter.probe(ref)) is True
    assert asyncio.run(adapter.probe("nope::missing")) is False
    stale = fleet_lanes.FleetRoster.load(_roster(tmp_path, age_seconds=48 * 3600))
    assert asyncio.run(fleet_lanes.FleetGateAdapter(stale).probe(ref)) is False


def test_cost_table_prices_every_seat(tmp_path: Path) -> None:
    roster = fleet_lanes.FleetRoster.load(_roster(tmp_path))
    costs = roster.cost_table()
    for seat in fleet_lanes.fleet_registry(roster).seats:
        assert costs.estimate(seat.provider, seat.model, 1000, 1000) is not None


class _FakeGate:
    def __init__(self, body: dict) -> None:
        self.body, self.calls = body, []

    async def invoke(self, capability, params, *, reason, timeout=None):
        self.calls.append((capability, params, reason))
        return self.body


def _request(model: str, phase: str = "independent_pass") -> ProviderRequest:
    return ProviderRequest(provider="fleet_gate", seat_id="seat_01", model=model, role="critic",
                           prompt="Q", context={}, phase=phase, max_output_tokens=256)


def test_adapter_routes_the_exact_lane_and_reports_usage(tmp_path: Path) -> None:
    roster = fleet_lanes.FleetRoster.load(_roster(tmp_path))
    gate = _FakeGate({"ok": True, "text": "answer", "usage": {"prompt_tokens": 12, "completion_tokens": 7}})
    adapter = fleet_lanes.FleetGateAdapter(roster, gate=gate)
    completion = asyncio.run(adapter.complete(_request("together::meta-llama/Llama-3.3-70B-Instruct-Turbo")))
    capability, params, _ = gate.calls[0]
    assert capability == "echo.llm.call"
    assert params["provider"] == "together" and params["model"] == "meta-llama/Llama-3.3-70B-Instruct-Turbo"
    assert params["max_tokens"] == 256
    assert (completion.text, completion.input_tokens, completion.output_tokens) == ("answer", 12, 7)


def test_adapter_failures_raise_provider_errors(tmp_path: Path) -> None:
    roster = fleet_lanes.FleetRoster.load(_roster(tmp_path))
    with pytest.raises(ProviderError, match="429"):
        asyncio.run(fleet_lanes.FleetGateAdapter(roster, gate=_FakeGate({"ok": False, "error": "HTTP 429"}))
                    .complete(_request(roster.lanes[0]["ref"])))
    with pytest.raises(ProviderError, match="no text"):
        asyncio.run(fleet_lanes.FleetGateAdapter(roster, gate=_FakeGate({"ok": True, "text": " "}))
                    .complete(_request(roster.lanes[0]["ref"])))
    with pytest.raises(ProviderError, match="must be"):
        asyncio.run(fleet_lanes.FleetGateAdapter(roster, gate=_FakeGate({"ok": True, "text": "x"}))
                    .complete(_request("no-separator")))


def test_trinity_phase_asks_for_the_candidate_schema(tmp_path: Path) -> None:
    roster = fleet_lanes.FleetRoster.load(_roster(tmp_path))
    gate = _FakeGate({"ok": True, "text": "{}"})
    asyncio.run(fleet_lanes.FleetGateAdapter(roster, gate=gate).complete(_request(roster.trinity[0], "trinity")))
    assert "supported_claims" in gate.calls[0][1]["prompt"] and gate.calls[0][1]["temperature"] == 0


def test_portable_core_fleet_runtime_is_heterogeneous(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MAXIMALIST_FLEET_ROSTER", str(_roster(tmp_path)))
    runtime = PortableCoreEngine(runtime="fleet_live", state_dir=tmp_path / "state")
    meta = runtime.metadata
    assert meta["runtime"] == "fleet_live" and meta["configured_seat_count"] == 40
    assert meta["seat_model_families"] >= 6 and meta["seat_distinct_models"] == len(LANES)
    assert runtime.providers.adapter_for("fleet_gate") is not None
    assert runtime.providers.adapter_for("anvil_ollama") is None
    policy = runtime._policy(type("B", (), {"max_calls": 120, "max_cost_usd": 5, "max_wall_s": 1200})())  # noqa: SLF001
    assert policy.provider_concurrency == {"fleet_gate": 8} and policy.max_estimated_cost_usd == 5


def test_anvil_runtime_reports_its_clone_topology(tmp_path: Path) -> None:
    meta = PortableCoreEngine(runtime="anvil_live", state_dir=tmp_path).metadata
    assert meta["seat_distinct_models"] == 3 and meta["fleet_roster_age_hours"] is None


def test_router_aliases_are_not_seated_and_reselect_rederives(tmp_path: Path) -> None:
    assert fleet_lanes._ROUTER_ALIAS.search("openrouter/free")  # noqa: SLF001
    assert fleet_lanes._ROUTER_ALIAS.search("openrouter/auto")  # noqa: SLF001
    assert not fleet_lanes._ROUTER_ALIAS.search("google/gemini-3.5-flash")  # noqa: SLF001
    assert fleet_lanes.model_family("together", "thinkingmachines/Inkling") == "thinkingmachines"
    path = _roster(tmp_path)
    data = json.loads(path.read_text())
    data["lanes"].append({"ref": "openrouter::openrouter/free", "provider": "openrouter", "model": "openrouter/free",
                          "family": "other:openrouter", "input_usd_per_million": 0, "output_usd_per_million": 0,
                          "pricing_source": "published_per_token", "latency_ms": 100})
    path.write_text(json.dumps(data))
    document = fleet_lanes.reselect_roster(path)
    assert all("openrouter/free" not in lane["ref"] for lane in document["lanes"])
    roster = fleet_lanes.FleetRoster.load(path)
    assert len({roster.lane(ref)["family"] for ref in roster.trinity}) == 3


def test_trinity_prefers_strongest_published_lane_under_the_cap() -> None:
    lanes = [
        {"ref": "a::claude-fable", "model": "anthropic/claude-fable-5", "family": "anthropic",
         "input_usd_per_million": 10, "output_usd_per_million": 50, "pricing_source": "published_per_token"},
        {"ref": "a::claude-opus", "model": "anthropic/claude-opus-4.8", "family": "anthropic",
         "input_usd_per_million": 5, "output_usd_per_million": 25, "pricing_source": "published_per_token"},
        {"ref": "c::gemma", "model": "@cf/gemma-27b", "family": "google",
         "input_usd_per_million": 15, "output_usd_per_million": 75, "pricing_source": "unpriced_conservative_estimate"},
        {"ref": "o::gemini", "model": "google/gemini-3.5-flash", "family": "google",
         "input_usd_per_million": 1.5, "output_usd_per_million": 9, "pricing_source": "published_per_token"},
        {"ref": "o::gpt-luna", "model": "openai/gpt-5.6-luna", "family": "openai",
         "input_usd_per_million": 1, "output_usd_per_million": 6, "pricing_source": "published_per_token"},
        {"ref": "o::gpt-mini", "model": "openai/gpt-4.1-mini", "family": "openai",
         "input_usd_per_million": 0.4, "output_usd_per_million": 1.6, "pricing_source": "published_per_token"},
    ]
    trinity, planner = fleet_lanes.select_trinity_and_planner(lanes)
    assert set(trinity) == {"a::claude-opus", "o::gemini", "o::gpt-luna"}
    assert planner == "o::gpt-mini"


def test_silent_router_fallback_is_rejected(tmp_path: Path) -> None:
    roster = fleet_lanes.FleetRoster.load(_roster(tmp_path))
    gate = _FakeGate({"ok": True, "text": "answer", "provider": "openrouter", "model": "openrouter/free"})
    with pytest.raises(ProviderError, match="instead of openrouter/anthropic/claude-opus-4-8"):
        asyncio.run(fleet_lanes.FleetGateAdapter(roster, gate=gate).complete(
            _request("openrouter::anthropic/claude-opus-4-8")))
    assert gate.calls[0][1]["allow_reroute"] is False
    same = _FakeGate({"ok": True, "text": "ok", "provider": "openrouter", "model": "anthropic/claude-opus-4-8"})
    assert asyncio.run(fleet_lanes.FleetGateAdapter(roster, gate=same).complete(
        _request("openrouter::anthropic/claude-opus-4-8"))).text == "ok"


def test_trinity_skips_tiny_models_and_ranks_by_strength() -> None:
    lanes = [
        {"ref": "t::qwen-1.5b", "model": "arize-ai/qwen-2-1.5b-instruct", "family": "qwen",
         "input_usd_per_million": 0.1, "output_usd_per_million": 0.1, "pricing_source": "published_per_token"},
        {"ref": "o::luna", "model": "gpt-5.6-luna", "family": "openai",
         "input_usd_per_million": 1, "output_usd_per_million": 6, "pricing_source": "published_per_token"},
        {"ref": "r::ultra", "model": "nvidia/nemotron-3-ultra-550b-a55b:free", "family": "nvidia",
         "input_usd_per_million": 0, "output_usd_per_million": 0, "pricing_source": "published_per_token"},
        {"ref": "c::llama70", "model": "@cf/meta/llama-3.3-70b-instruct-fp8-fast", "family": "meta",
         "input_usd_per_million": 15, "output_usd_per_million": 75, "pricing_source": "unpriced_conservative_estimate"},
        {"ref": "c::oss", "model": "@cf/openai/gpt-oss-120b", "family": "openai",
         "input_usd_per_million": 15, "output_usd_per_million": 75, "pricing_source": "unpriced_conservative_estimate"},
    ]
    trinity, _ = fleet_lanes.select_trinity_and_planner(lanes)
    assert trinity == ["o::luna", "r::ultra", "c::llama70"]
    assert fleet_lanes.lane_strength(lanes[0]) <= 30


def test_token_cap_compliance_excludes_uncapped_reasoning_lanes() -> None:
    cap = fleet_lanes.CANARY_MAX_TOKENS
    assert fleet_lanes.honors_token_cap({"usage": {"completion_tokens": cap}, "text": "READY ..."}, cap)
    assert not fleet_lanes.honors_token_cap({"usage": {"completion_tokens": 2926}, "text": "READY"}, cap)
    assert fleet_lanes.honors_token_cap({"text": "READY " * 50}, cap)
    assert not fleet_lanes.honors_token_cap({"text": "x" * 8000}, cap)


def test_list_price_estimates_replace_the_flat_guess_for_known_providers() -> None:
    assert fleet_lanes.lane_pricing({"provider": "cloudflare", "model_id": "@cf/meta/llama-3.3-70b"}) == (
        0.5, 3.0, "provider_list_estimate")
    assert fleet_lanes.lane_pricing({"provider": "openai", "model_id": "gpt-4o"})[:2] == (2.5, 10.0)
    assert fleet_lanes.lane_pricing({"provider": "openai", "model_id": "gpt-4o-mini"})[:2] == (0.15, 0.6)
    assert fleet_lanes.lane_pricing({"provider": "mystery", "model_id": "x"})[2] == "unpriced_conservative_estimate"


def test_direct_vendor_lanes_get_list_estimates_and_families() -> None:
    from echo_fusion_worker.fleet_lanes import lane_pricing, model_family
    assert lane_pricing({"provider": "xai", "model_id": "grok-4.7"})[2] == "provider_list_estimate"
    assert lane_pricing({"provider": "google", "model_id": "gemini-2.5-flash-lite"})[:2] == (0.1, 0.4)
    assert lane_pricing({"provider": "google", "model_id": "gemini-3.5-flash"})[:2] == (0.3, 2.5)
    assert lane_pricing({"provider": "cohere", "model_id": "command-r7b-12-2024"})[:2] == (0.0375, 0.15)
    assert lane_pricing({"provider": "deepseek", "model_id": "deepseek-flash"})[:2] == (0.3, 1.2)
    assert model_family("cohere", "c4ai-aya-expanse-32b") == "cohere"
    assert model_family("xai", "grok-4.7") == "xai"


def _pin_lane(ref: str, family: str, strength_model: str | None = None) -> dict:
    provider, model = ref.split("::", 1)
    return {"ref": ref, "provider": provider, "model": strength_model or model, "family": family,
            "input_usd_per_million": 1.0, "output_usd_per_million": 5.0,
            "pricing_source": "provider_list_estimate", "latency_ms": 100}


def test_trinity_pins_take_seats_first_and_fill_the_rest_by_strength() -> None:
    from echo_fusion_worker.fleet_lanes import select_trinity_and_planner, trinity_pins
    lanes = [_pin_lane("xai::grok-4.3", "xai"), _pin_lane("xai::grok-4.6", "xai"),
             _pin_lane("openai::gpt-6-astra", "openai"), _pin_lane("openai::gpt-4o", "openai"),
             _pin_lane("together::meta-llama/Llama-3.3-70B-Instruct-Turbo", "meta"),
             _pin_lane("openrouter::nvidia/nemotron-3-ultra-550b-a55b:free", "nvidia")]
    pins = trinity_pins("openai::gpt-6-astra, xai::grok-4.6, anthropic::claude-opus-5-5")
    trinity, _ = select_trinity_and_planner(lanes, pins)
    assert trinity[:2] == ["openai::gpt-6-astra", "xai::grok-4.6"]
    assert len(trinity) == 3 and trinity[2] not in {"xai::grok-4.3", "openai::gpt-4o"}


def test_trinity_pins_ignore_missing_lanes_and_duplicate_families() -> None:
    from echo_fusion_worker.fleet_lanes import select_trinity_and_planner
    lanes = [_pin_lane("xai::grok-4.6", "xai"), _pin_lane("xai::grok-4.7", "xai"),
             _pin_lane("openai::gpt-4o", "openai"), _pin_lane("together::meta-llama/Llama-3.3-70B-Instruct-Turbo", "meta")]
    trinity, _ = select_trinity_and_planner(lanes, ["xai::grok-4.6", "xai::grok-4.7", "anthropic::claude-opus-5-5"])
    assert trinity[0] == "xai::grok-4.6" and "xai::grok-4.7" not in trinity and len(set(trinity)) == 3


def test_pinned_trinity_vendors_are_priced_and_family_mapped() -> None:
    from echo_fusion_worker.fleet_lanes import lane_pricing, model_family
    assert lane_pricing({"provider": "openai", "model_id": "gpt-6-astra"})[:2] == (5.0, 30.0)
    assert lane_pricing({"provider": "anthropic-api", "model_id": "claude-opus-5-5"})[:2] == (5.0, 25.0)
    assert model_family("anthropic-api", "claude-opus-5-5") == "anthropic"
    assert model_family("openai", "gpt-6-astra") == "openai"


def test_openai_reasoning_lanes_request_low_effort_and_others_do_not() -> None:
    from echo_fusion_worker.fleet_lanes import lane_call_controls
    assert lane_call_controls("openai", "gpt-6-astra") == {"reasoning_effort": "low"}
    assert lane_call_controls("openai", "gpt-5.6-sol") == {"reasoning_effort": "low"}
    assert lane_call_controls("openai", "gpt-4o") == {}
    assert lane_call_controls("xai", "grok-4.6") == {}


def test_gpt6_lanes_get_a_wider_reserved_output_envelope() -> None:
    from maximalist_reconstructed.providers import ProviderRequest
    from echo_fusion_worker.fleet_lanes import FLEET_PROVIDER, FleetProviderRegistry, lane_output_floor

    class _Adapter:
        name = FLEET_PROVIDER

    assert lane_output_floor("openai", "gpt-6-astra", "2048") == 2048
    assert lane_output_floor("openai", "gpt-4o", "2048") == 0
    assert lane_output_floor("openai", "gpt-6-astra", "99999") == 4096
    registry = FleetProviderRegistry()
    registry.register(FLEET_PROVIDER, _Adapter())
    base = dict(provider=FLEET_PROVIDER, seat_id="trinity_a", role="trinity", prompt="p", context={}, phase="trinity",
                max_output_tokens=512)
    _, widened = registry.prepare(ProviderRequest(model="openai::gpt-6-astra", **base))
    _, plain = registry.prepare(ProviderRequest(model="xai::grok-4.6", **base))
    assert widened.max_output_tokens == 2048 and plain.max_output_tokens == 2048  # trinity phase floor
    _, seat = registry.prepare(ProviderRequest(model="xai::grok-4.6", **{**base, "phase": "independent"}))
    assert seat.max_output_tokens == 512


def test_reasoning_seat_lanes_get_the_wider_envelope_in_every_phase(monkeypatch) -> None:
    """2026-12-03: at the 512-token seat cap these lanes spent the whole cap reasoning and returned no
    text (arcanum_sdk.llm_calls: completion_tokens == 512 on every empty call). With 2048 they answer
    with < 700 completion tokens. Two such failures in a row also open the shared fleet_gate circuit."""
    from maximalist_reconstructed.providers import ProviderRequest
    from echo_fusion_worker.fleet_lanes import FLEET_PROVIDER, FleetProviderRegistry, lane_output_floor

    class _Adapter:
        name = FLEET_PROVIDER

    monkeypatch.delenv("MAXIMALIST_FLEET_REASONING_OUTPUT_TOKENS", raising=False)
    monkeypatch.delenv("MAXIMALIST_FLEET_TRINITY_OUTPUT_TOKENS", raising=False)
    for provider, model in (("deepseek", "deepseek-v4-pro"), ("deepseek", "deepseek-reasoner"),
                            ("fireworks", "accounts/fireworks/models/minimax-m3"),
                            ("together", "MiniMaxAI/MiniMax-M3"),
                            ("fireworks", "accounts/fireworks/models/nemotron-3-ultra-nvfp4"),
                            ("fireworks", "accounts/fireworks/models/qwen3p8-max"),
                            ("fireworks", "accounts/fireworks/models/gpt-oss-120b")):
        assert lane_output_floor(provider, model) == 2048, (provider, model)
    for provider, model in (("deepseek", "deepseek-chat"), ("deepseek", "deepseek-v4-flash"),
                            ("together", "meta-llama/Llama-3.3-70B-Instruct-Turbo"), ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
                            ("fireworks", "accounts/fireworks/models/llama-v3p3-70b-instruct"),
                            ("xai", "grok-4.20-0309-non-reasoning"), ("google", "gemini-2.5-flash-lite")):
        assert lane_output_floor(provider, model) == 0, (provider, model)
    registry = FleetProviderRegistry()
    registry.register(FLEET_PROVIDER, _Adapter())
    base = dict(provider=FLEET_PROVIDER, seat_id="seat_07", role="critic", prompt="p", context={},
                phase="independent", max_output_tokens=512)
    _, reasoning = registry.prepare(ProviderRequest(model="deepseek::deepseek-v4-pro", **base))
    _, plain = registry.prepare(ProviderRequest(model="cloudflare::@cf/meta/llama-3.3-70b-instruct-fp8-fast", **base))
    assert reasoning.max_output_tokens == 2048 and plain.max_output_tokens == 512


def test_gemini_thinking_flash_lanes_reserve_the_wider_envelope(monkeypatch) -> None:
    """2026-12-03 run_62e628f9: google::gemini-2.5-flash wrote 764 completion tokens against the 512-token
    seat reservation (the gate does not bound Gemini thinking tokens by max_tokens) and the core aborted the
    whole run with BudgetExceeded. gemini-3.5-flash reached 898. flash-lite honors the cap (stops at 512)."""
    from maximalist_reconstructed.providers import ProviderRequest
    from echo_fusion_worker.fleet_lanes import FLEET_PROVIDER, FleetProviderRegistry, lane_output_floor

    class _Adapter:
        name = FLEET_PROVIDER

    monkeypatch.delenv("MAXIMALIST_FLEET_REASONING_OUTPUT_TOKENS", raising=False)
    for model in ("gemini-2.5-flash", "gemini-3.5-flash"):
        assert lane_output_floor("google", model) == 2048, model
    for model in ("gemini-2.5-flash-lite", "gemini-3.5-flash-lite"):
        assert lane_output_floor("google", model) == 0, model
    registry = FleetProviderRegistry()
    registry.register(FLEET_PROVIDER, _Adapter())
    for phase in ("independent", "retask", "critique", "verify"):
        _, resolved = registry.prepare(ProviderRequest(model="google::gemini-2.5-flash", provider=FLEET_PROVIDER,
                                                       seat_id="seat_01", role="planner", prompt="p", context={},
                                                       phase=phase, max_output_tokens=512))
        assert resolved.max_output_tokens == 2048, phase
        _, lite = registry.prepare(ProviderRequest(model="google::gemini-2.5-flash-lite", provider=FLEET_PROVIDER,
                                                   seat_id="seat_02", role="critic", prompt="p", context={},
                                                   phase=phase, max_output_tokens=512))
        assert lite.max_output_tokens == 512, phase


def test_claude_cli_pool_lanes_are_trinity_only_judge_and_subscription_priced() -> None:
    from echo_fusion_worker.fleet_lanes import (POOL_PURPOSE, is_pool_lane, lane_output_floor, lane_pricing,
                                                select_trinity_and_planner)
    assert is_pool_lane("anthropic") and not is_pool_lane("anthropic-api") and POOL_PURPOSE == "judge"
    assert lane_pricing({"provider": "anthropic", "model_id": "claude-opus-5-5"}) == (0.0, 0.0, "subscription_pool")
    assert lane_output_floor("anthropic", "claude-opus-5-5") == 4096
    lanes = [_pin_lane("openai::gpt-6-astra", "openai"), _pin_lane("xai::grok-4.6", "xai"),
             _pin_lane("anthropic::claude-opus-5-5", "anthropic"),
             _pin_lane("together::meta-llama/Llama-3.3-70B-Instruct-Turbo", "meta")]
    trinity, _ = select_trinity_and_planner(lanes, ["openai::gpt-6-astra", "xai::grok-4.6", "anthropic::claude-opus-5-5"])
    assert trinity == ["openai::gpt-6-astra", "xai::grok-4.6", "anthropic::claude-opus-5-5"]


def test_groq_reasoning_lanes_request_effort_controls() -> None:
    from echo_fusion_worker.fleet_lanes import lane_call_controls
    assert lane_call_controls("groq", "openai/gpt-oss-120b") == {"reasoning_effort": "low"}
    assert lane_call_controls("groq", "qwen/qwen3.8-27b") == {"reasoning_effort": "none"}
    assert lane_call_controls("groq", "allam-2-7b") == {}


def test_excluded_providers_parse() -> None:
    from echo_fusion_worker.fleet_lanes import excluded_providers
    assert excluded_providers("groq, Perplexity ,") == {"groq", "perplexity"}
    assert excluded_providers("") == set()


def test_vertex_generate_lanes_are_seat_candidates() -> None:
    """google::gemini-4-argon is call_kind vertex_generate on the gate (#49854): it must reach the canary
    like the OpenAI-compatible rows, while non-chat models, router aliases and inactive rows stay out."""
    from echo_fusion_worker.fleet_lanes import SEATABLE_CALL_KINDS, is_seatable_lane
    assert "vertex_generate" in SEATABLE_CALL_KINDS
    argon = {"provider": "google", "model_id": "gemini-4-argon", "call_kind": "vertex_generate",
             "is_active": True, "health_status": "ok"}
    assert is_seatable_lane(argon)
    for kind in ("openai_compat", "anthropic_cli", "dedicated_endpoint"):
        assert is_seatable_lane(dict(argon, call_kind=kind))
    assert not is_seatable_lane(dict(argon, is_active=False))
    assert not is_seatable_lane(dict(argon, call_kind="together_image_generation"))
    assert not is_seatable_lane(dict(argon, call_kind="grok_cli"))
    assert not is_seatable_lane(dict(argon, model_id="gemini-3-pro-image"))
    assert not is_seatable_lane({"provider": "openrouter", "model_id": "openrouter/free",
                                 "call_kind": "openai_compat", "is_active": True})


_WINDOW_LANES = [
    {"ref": "x::grok-4.6", "model": "grok-4.6", "family": "xai",
     "input_usd_per_million": 3, "output_usd_per_million": 15, "pricing_source": "provider_list_estimate"},
    {"ref": "c::llama70", "model": "@cf/meta/llama-3.3-70b-instruct-fp8-fast", "family": "meta", "context_window": 32768,
     "input_usd_per_million": 3, "output_usd_per_million": 3, "pricing_source": "provider_list_estimate"},
    {"ref": "c::coder32", "model": "@cf/qwen/qwen2.5-coder-32b-instruct", "family": "qwen", "context_window": 32768,
     "input_usd_per_million": 3, "output_usd_per_million": 3, "pricing_source": "provider_list_estimate"},
    {"ref": "g::flash", "model": "gemini-2.5-flash", "family": "google", "context_window": 1048576,
     "input_usd_per_million": 0.3, "output_usd_per_million": 2.5, "pricing_source": "provider_list_estimate"},
    {"ref": "f::nemotron", "model": "accounts/fireworks/models/nemotron-3-ultra-nvfp4", "family": "nvidia",
     "input_usd_per_million": 1, "output_usd_per_million": 8, "pricing_source": "provider_list_estimate"},
]


def test_trinity_skips_lanes_whose_window_cannot_hold_a_trinity_prompt(monkeypatch) -> None:
    # run_9a46c6d0: trinity_b on llama-3.3-70b-fp8-fast (24K real window) got HTTP 413 on passes 2-3
    # with a ~23.2K-token prompt + 2048 reserved output. Known windows under 64K never judge.
    monkeypatch.delenv(fleet_lanes.TRINITY_MIN_CONTEXT_ENV, raising=False)
    trinity, _ = fleet_lanes.select_trinity_and_planner([dict(lane) for lane in _WINDOW_LANES], ["x::grok-4.6"])
    assert trinity[0] == "x::grok-4.6"
    assert "c::llama70" not in trinity and "c::coder32" not in trinity
    assert set(trinity) == {"x::grok-4.6", "g::flash", "f::nemotron"}


def test_trinity_window_floor_follows_the_env(monkeypatch) -> None:
    monkeypatch.setenv(fleet_lanes.TRINITY_MIN_CONTEXT_ENV, "16000")
    assert fleet_lanes.trinity_min_context() == 16000
    trinity, _ = fleet_lanes.select_trinity_and_planner([dict(lane) for lane in _WINDOW_LANES], ["x::grok-4.6"])
    assert "c::llama70" in trinity
    monkeypatch.setenv(fleet_lanes.TRINITY_MIN_CONTEXT_ENV, "junk")
    assert fleet_lanes.trinity_min_context() == 65536


def test_roster_lane_record_keeps_the_catalog_context_window() -> None:
    item = {"ref": "c::llama70", "provider": "cloudflare", "model": "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
            "family": "meta", "input_usd_per_million": 3, "output_usd_per_million": 3,
            "pricing_source": "provider_list_estimate", "latency_ms": 900, "canary_mode": "long_form",
            "trinity_only": False, "context_window": 32768, "ok": True, "error": None}
    record = fleet_lanes.roster_lane_record(item)
    assert record["context_window"] == 32768
    assert "ok" not in record and "error" not in record
    assert fleet_lanes.catalog_context_window({"context_window": "32768"}) == 32768
    assert fleet_lanes.catalog_context_window({"context_window": None}) is None
    assert fleet_lanes.catalog_context_window({}) is None


# ---------------------------------------------------------------- Trinity = top 3 available judges (2026-12-03)
OPUS_API = "anthropic-api::claude-opus-5-5"
NEMOTRON = "fireworks::accounts/fireworks/models/nemotron-3-ultra-nvfp4"
LADDER = f"anthropic::claude-opus-5-5,{OPUS_API},openai::gpt-6-astra,xai::grok-4.6,{NEMOTRON}"


def test_opus_trinity_calls_reserve_4096_while_its_seat_calls_keep_the_seat_cap(monkeypatch) -> None:
    """2026-12-03 judge probe: anthropic-api/claude-opus-5-5 hit finish=length at 2048 on a 37K-token Trinity
    prompt and stopped on its own at 1637 with an 8192 cap. A cut-off verdict is invalid JSON (zero findings).
    Raising every judge to 4096 would reserve ~97K of the run's 100K output budget, so only Opus widens."""
    from echo_fusion_worker.fleet_lanes import (
        FLEET_PROVIDER,
        FleetProviderRegistry,
        trinity_lane_floor,
    )

    class _Adapter:
        name = FLEET_PROVIDER

    monkeypatch.delenv("MAXIMALIST_FLEET_TRINITY_OUTPUT_TOKENS", raising=False)
    monkeypatch.delenv("MAXIMALIST_FLEET_REASONING_OUTPUT_TOKENS", raising=False)
    assert trinity_lane_floor("anthropic-api", "claude-opus-5-5") == 4096
    assert trinity_lane_floor("xai", "grok-4.6") == 0
    assert trinity_lane_floor("fireworks", "accounts/fireworks/models/nemotron-3-ultra-nvfp4") == 4096
    registry = FleetProviderRegistry()
    registry.register(FLEET_PROVIDER, _Adapter())

    def reserved(model: str, phase: str) -> int:
        _, resolved = registry.prepare(ProviderRequest(model=model, provider=FLEET_PROVIDER, seat_id="trinity_a",
                                                       role="planner", prompt="p", context={}, phase=phase,
                                                       max_output_tokens=512))
        return int(resolved.max_output_tokens)

    assert reserved(OPUS_API, "trinity") == 4096
    assert reserved(OPUS_API, "independent") == 512
    assert reserved("xai::grok-4.6", "trinity") == 2048
    assert reserved(NEMOTRON, "trinity") == 4096
    assert reserved(NEMOTRON, "independent") == 2048  # its seat floor (reasoning lane) is unchanged


def test_judge_canary_requires_a_complete_json_verdict_inside_the_reserve() -> None:
    from echo_fusion_worker.fleet_lanes import judge_canary_error
    good = {"ok": True, "provider": "xai", "model": "grok-4.6", "finish_reason": "stop",
            "usage": {"completion_tokens": 300},
            "text": '```json\n{"answer": "keep the UPS", "confidence": 0.8, "unresolved": []}\n```'}
    assert judge_canary_error(good, "xai", "grok-4.6", 2048) is None
    assert "length" in judge_canary_error({**good, "finish_reason": "length"}, "xai", "grok-4.6", 2048)
    assert "JSON" in judge_canary_error({**good, "text": "The plan is risky."}, "xai", "grok-4.6", 2048)
    assert "answer" in judge_canary_error({**good, "text": '{"status": "READY"}'}, "xai", "grok-4.6", 2048)
    assert "served by" in judge_canary_error({**good, "model": "grok-4.20"}, "xai", "grok-4.6", 2048)
    assert "max_tokens" in judge_canary_error({**good, "usage": {"completion_tokens": 5000}}, "xai", "grok-4.6", 2048)
    assert "429" in judge_canary_error({"ok": False, "error": "HTTP 429: no credits"}, "openai", "gpt-6-astra", 2048)


def test_pins_that_failed_the_judge_canary_never_take_a_trinity_seat() -> None:
    from echo_fusion_worker.fleet_lanes import select_trinity_and_planner
    lanes = [{**_pin_lane("xai::grok-4.6", "xai"), "judge_verified": False},
             _pin_lane("openai::gpt-6-astra", "openai"), _pin_lane("openai::gpt-4o", "openai"),
             _pin_lane("together::meta-llama/Llama-3.3-70B-Instruct-Turbo", "meta"),
             _pin_lane("together::Qwen/Qwen2.5-72B-Instruct-Turbo", "qwen")]
    trinity, _ = select_trinity_and_planner(lanes, ["xai::grok-4.6", "openai::gpt-6-astra"])
    assert trinity[0] == "openai::gpt-6-astra" and "xai::grok-4.6" not in trinity and len(trinity) == 3


def _ladder_gate(monkeypatch, catalog: list[dict]) -> list[tuple]:
    calls: list[tuple] = []

    async def fake_invoke(self, capability, params, *, reason, timeout=None):
        if capability == "echo.llm.list":
            return {"models": catalog}
        provider, model = params["provider"], params["model"]
        judge = params["prompt"] == fleet_lanes.JUDGE_CANARY_PROMPT
        calls.append((provider, model, judge, params["max_tokens"]))
        if provider == "openai":
            return {"ok": False, "provider": provider, "model": model,
                    "error": "HTTP 429: You have no credits remaining (credit_balance_exhausted)"}
        base = {"ok": True, "provider": provider, "model": model, "finish_reason": "stop",
                "usage": {"completion_tokens": 200}}
        if judge:
            return {**base, "text": '{"answer": "keep the UPS and add a clean-shutdown hook", "confidence": 0.7}'}
        if provider == "xai":  # grok-4.6 explains the pump but never writes READY
            return {**base, "text": "A centrifugal pump moves water by converting rotational energy into flow."}
        return {**base, "text": "READY\nA centrifugal pump moves water by converting rotational energy."}

    monkeypatch.setattr(fleet_lanes._Gate, "invoke", fake_invoke)
    monkeypatch.setattr(fleet_lanes, "_sovereign_key", lambda: "test-key")
    monkeypatch.setenv("MAXIMALIST_FLEET_TRINITY_PINS", LADDER)
    for name in ("MAXIMALIST_FLEET_EXCLUDE_PROVIDERS", "MAXIMALIST_FLEET_TRINITY_OUTPUT_TOKENS",
                 "MAXIMALIST_FLEET_REASONING_OUTPUT_TOKENS", "MAXIMALIST_FLEET_TRINITY_MIN_CONTEXT"):
        monkeypatch.delenv(name, raising=False)
    return calls


def test_roster_verifies_pinned_judges_with_a_judge_canary_and_flags_a_degraded_trinity(monkeypatch, tmp_path) -> None:
    """2026-12-03: every frontier pin missed the daily roster and the Trinity fell back to nemotron, grok-4.20 and
    gemini-2.5-flash with no flag. Grok 4.6 judges well at Trinity size but ignores the seat canary's READY line;
    GPT-6 Astra had no API credits; Opus 5.5 answers only through anthropic-api (the FORGE CLI pool 403s)."""
    catalog = [{"provider": p, "model_id": m, "health_status": h, "is_active": True, "call_kind": "openai_compat"}
               for p, m, h in (("anthropic-api", "claude-opus-5-5", "down"), ("openai", "gpt-6-astra", "down"),
                               ("xai", "grok-4.6", "ok"), ("fireworks", NEMOTRON.split("::", 1)[1], "ok"),
                               ("together", "meta-llama/Llama-3.3-70B-Instruct-Turbo", "ok"),
                               ("together", "Qwen/Qwen2.5-72B-Instruct-Turbo", "ok"))]
    calls = _ladder_gate(monkeypatch, catalog)
    document = asyncio.run(fleet_lanes.build_roster(out=tmp_path / "roster.json", concurrency=4, per_family=4,
                                                     include_degraded=3, max_input_usd_per_million=20.0))
    lanes = {lane["ref"]: lane for lane in document["lanes"]}
    assert document["trinity"] == [OPUS_API, "xai::grok-4.6", NEMOTRON]
    assert lanes[OPUS_API]["trinity_only"] is True          # premium judge: never rotated into fleet seats
    assert lanes["xai::grok-4.6"]["trinity_only"] is True   # judge-verified, failed only the seat canary
    assert lanes[NEMOTRON]["trinity_only"] is False         # passed both canaries
    assert all(lane["judge_verified"] for ref, lane in lanes.items() if ref in document["trinity"])
    assert "openai::gpt-6-astra" not in lanes
    assert document["trinity_degraded"] is True
    assert "429" in document["trinity_pin_miss_reasons"]["openai::gpt-6-astra"]
    assert "anthropic::claude-opus-5-5" in document["trinity_pin_miss_reasons"]
    judge_caps = {(provider, model): cap for provider, model, judge, cap in calls if judge}
    assert judge_caps[("anthropic-api", "claude-opus-5-5")] == 4096
    assert judge_caps[("xai", "grok-4.6")] == 2048
    assert judge_caps[("fireworks", NEMOTRON.split("::", 1)[1])] == 4096
    assert not any(judge for provider, _, judge, _ in calls if provider == "together")
    assert not any(provider == "anthropic-api" and not judge for provider, _, judge, _ in calls)
    saved = json.loads((tmp_path / "roster.json").read_text(encoding="utf-8"))
    assert saved["trinity_degraded"] is True and saved["trinity"] == document["trinity"]


def test_a_full_frontier_ladder_is_not_degraded_and_reselect_keeps_the_flags(monkeypatch, tmp_path) -> None:
    catalog = [{"provider": p, "model_id": m, "health_status": "ok", "is_active": True, "call_kind": "openai_compat"}
               for p, m in (("anthropic-api", "claude-opus-5-5"), ("xai", "grok-4.6"),
                            ("fireworks", NEMOTRON.split("::", 1)[1]),
                            ("together", "meta-llama/Llama-3.3-70B-Instruct-Turbo"))]
    _ladder_gate(monkeypatch, catalog)
    monkeypatch.setenv("MAXIMALIST_FLEET_TRINITY_PINS", f"{OPUS_API},xai::grok-4.6,{NEMOTRON}")
    out = tmp_path / "roster.json"
    document = asyncio.run(fleet_lanes.build_roster(out=out, concurrency=4, per_family=4, include_degraded=3,
                                                     max_input_usd_per_million=20.0))
    assert document["trinity"] == [OPUS_API, "xai::grok-4.6", NEMOTRON] and document["trinity_degraded"] is False
    monkeypatch.setenv("MAXIMALIST_FLEET_TRINITY_PINS", LADDER)
    reselected = fleet_lanes.reselect_roster(out)
    assert reselected["trinity"] == [OPUS_API, "xai::grok-4.6", NEMOTRON]
    assert reselected["trinity_degraded"] is True
    assert set(reselected["trinity_pin_miss_reasons"]) == {"anthropic::claude-opus-5-5", "openai::gpt-6-astra"}
