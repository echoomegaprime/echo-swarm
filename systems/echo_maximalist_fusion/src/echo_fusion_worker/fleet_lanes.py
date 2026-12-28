"""FLEET_LIVE runtime: a heterogeneous 40-seat roster over gate-brokered LLM lanes.

``anvil_live`` seats all 40 positions on one Ollama node running three small Qwen
models, so every "independent" seat shares a model family and the arbitration
agreement signal rewards clones. ``fleet_live`` instead seats the roster across
distinct model families reached through the FORGE SDK gate's ``echo.llm.call``
router (credentials stay brokered by the gate; this worker never holds a
provider key).

The roster is a file produced by ``python -m echo_fusion_worker.fleet_lanes build``:
it discovers live lanes with ``echo.llm.list``, canaries each candidate with a
512-token probe, keeps the lanes that answer as themselves within the token cap, and records pricing so the core's
budget policy can bound every run. Seat readiness (``probe``) is answered from
that roster, never by spending on a live call during ``/health``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar

import httpx

from maximalist_reconstructed import CostTable, ProviderRegistry
from maximalist_reconstructed.config import ROLE_FAMILIES, SeatConfig, SeatRegistry
from maximalist_reconstructed.control import PricingRate
from maximalist_reconstructed.providers import ProviderCompletion, ProviderError, ProviderRequest, ProviderTarget

from .round_guard import LaneUnavailable, active_ledger, judge_timeout
from .session_seats import (
    SESSION_METERING,
    TRINITY_JSON_INSTRUCTION,
    is_session_provider,
    session_judge_canary,
    session_output_floor,
)

FLEET_PROVIDER = "fleet_gate"
LANE_SEPARATOR = "::"
ROSTER_SCHEMA = "echo.maximalist.fleet-roster.v1"
DEFAULT_ROSTER_PATH = "/var/lib/echo/maximalist-fleet/roster.json"
DEFAULT_GATE_BASE = "http://127.0.0.1:8000"
DEFAULT_MAX_ROSTER_AGE_SECONDS = 36 * 3600
TRINITY_PINS_ENV = "MAXIMALIST_FLEET_TRINITY_PINS"
# Claude Max subscription lanes (gate call_kind anthropic_cli = Claude Code CLI subprocess). The gate pool
# guard admits them only for judge/premium/tournament/commander purposes, and they spend subscription
# quota, so they seat Trinity only (never the 40 independent seats) and call with purpose "judge".
SUBSCRIPTION_POOL_PROVIDERS = frozenset({"anthropic"})
POOL_PURPOSE = "judge"


EXCLUDE_PROVIDERS_ENV = "MAXIMALIST_FLEET_EXCLUDE_PROVIDERS"


def excluded_providers(raw: str | None = None) -> set[str]:
    """Providers kept out of the roster, e.g. groq while its tier caps requests (8K TPM) below seat prompt size."""
    value = os.environ.get(EXCLUDE_PROVIDERS_ENV, "") if raw is None else raw
    return {item.strip().lower() for item in value.split(",") if item.strip()}


def is_pool_lane(provider: str) -> bool:
    return provider.strip().lower() in SUBSCRIPTION_POOL_PROVIDERS
# Lanes whose default reasoning spends the whole reserved output cap before emitting text.
_REASONING_EFFORT_RULES: tuple[tuple[str, str, str], ...] = (
    (r"^openai$", r"^gpt-(5|6)", "low"),
    (r"^groq$", r"gpt-oss", "low"),
    (r"^groq$", r"qwen3", "none"),
)


LOG = logging.getLogger(__name__)
OUTPUT_FLOOR_ENV = "MAXIMALIST_FLEET_REASONING_OUTPUT_TOKENS"
# Lanes that ration small caps into pure reasoning (GPT-6 Astra: 512/1024 -> empty text on a 20K-token
# Trinity prompt, 2048 -> 0 reasoning + full answer). They get a larger reserved envelope per call; the
# core reserves and accounts for the enlarged cap, so the budget ledger stays exact.
_OUTPUT_FLOOR_RULES: tuple[tuple[str, str, str], ...] = (
    (r"^openai$", r"^gpt-6", "2048"),
    # Reasoning seat lanes that spent the whole 512-token seat cap thinking and returned no text
    # (2026-12-03 recert journeys: deepseek-v4-pro 9/9 and minimax-m3 3/3 empty calls at exactly 512
    # completion tokens; nemotron-3-ultra 3 in the canary; qwen3p8-max / gpt-oss-120b in the 2026-09-24
    # quarantine). At 2048 they answer with < 700 completion tokens.
    (r"^deepseek$", r"deepseek-v4-pro|deepseek-reasoner", "2048"),
    (r"^(fireworks|together)$", r"minimax-m3", "2048"),
    (r"^fireworks$", r"(^|/)kimi-k3(?:$|[-.])", "4096"),
    (r"^fireworks$", r"nemotron-3-ultra|qwen3p8-max|gpt-oss", "2048"),
    # Gemini thinking flash lanes: the gate does not bound thinking tokens by max_tokens, so a 512-token
    # seat reservation is overrun (2026-12-03 run_62e628f9: gemini-2.5-flash 764 -> BudgetExceeded aborted
    # the run; gemini-3.5-flash reached 898). This is a buffer, not a cap. flash-lite honors the cap.
    (r"^google$", r"^gemini-(2\.5|3(\.\d+)?)-flash$", "2048"),
    # The Claude Code CLI has no max-tokens flag, so pool lanes reserve the maximum envelope.
    (r"^anthropic$", r".", "4096"),
)


TRINITY_OUTPUT_ENV = "MAXIMALIST_FLEET_TRINITY_OUTPUT_TOKENS"


def trinity_output_floor(raw: str | None = None) -> int:
    """Trinity judges emit a full fused JSON verdict; 512 truncates it (invalid JSON on grok-4.6 / nemotron)."""
    value = os.environ.get(TRINITY_OUTPUT_ENV, "2048") if raw is None else raw
    try:
        return min(max(int(value), 0), 4096)
    except ValueError:
        return 2048


# Trinity-only widening for judges whose full verdict does not fit the shared Trinity floor; seat calls on these
# lanes keep the seat cap. 2026-12-03 judge probe: anthropic-api/claude-opus-5-5 hit finish=length at 2048 on a
# 37K-token Trinity prompt and stopped on its own at 1637 with an 8192 cap. Widening every judge to 4096 would
# reserve ~97K of the run's 100K output budget, so only the lanes that need it widen.
# Staging journey run_d4a42034 (2026-12-03): fireworks nemotron-3-ultra wrote 1231, 2048 and 2048 Trinity tokens.
# The core drops a cut-off verdict as invalid JSON, so passes 2 and 3 fused only two judges. Opus wrote 2035-2099.
_TRINITY_FLOOR_RULES: tuple[tuple[str, str, int], ...] = (
    (r"^anthropic-api$", r"opus", 4096),
    (r"^fireworks$", r"nemotron-3-ultra", 4096),
    # Subscription-CLI judges (codex_session::gpt-6-astra): a CLI has no max-tokens flag, so the seat adapter fails
    # a reply above the reserve instead of truncating it; they reserve the widest Trinity envelope.
    (r"^(codex|claude|grok|gemini)_session$", r".", 4096),
)


def trinity_lane_floor(provider: str, model: str) -> int:
    for provider_pattern, model_pattern, floor in _TRINITY_FLOOR_RULES:
        if re.search(provider_pattern, provider.lower()) and re.search(model_pattern, model.lower()):
            return floor
    return 0


def trinity_reserve(provider: str, model: str) -> int:
    """Output tokens a Trinity call on this lane reserves; the roster's judge canary uses the same envelope."""
    return max(lane_output_floor(provider, model), trinity_output_floor(), trinity_lane_floor(provider, model))


def lane_output_floor(provider: str, model: str, raw: str | None = None) -> int:
    for provider_pattern, model_pattern, default in _OUTPUT_FLOOR_RULES:
        if re.search(provider_pattern, provider.lower()) and re.search(model_pattern, model.lower()):
            if raw is None and is_pool_lane(provider):
                return int(default)
            value = os.environ.get(OUTPUT_FLOOR_ENV, default) if raw is None else raw
            try:
                return min(max(int(value), 0), 4096)
            except ValueError:
                return 2048
    return 0


def lane_call_controls(provider: str, model: str) -> dict[str, str]:
    """Extra echo.llm.call params a lane needs to answer inside the reserved token cap."""
    for provider_pattern, model_pattern, effort in _REASONING_EFFORT_RULES:
        if re.search(provider_pattern, provider.lower()) and re.search(model_pattern, model.lower()):
            return {"reasoning_effort": effort}
    return {}


TRINITY_MIN_CONTEXT_ENV = "MAXIMALIST_FLEET_TRINITY_MIN_CONTEXT"
DEFAULT_TRINITY_MIN_CONTEXT = 65536


def trinity_min_context(raw: str | None = None) -> int:
    """Smallest known context window (tokens) a non-pinned Trinity judge may have.

    Trinity prompts carry the ranked findings, contradictions, dissent and the previous candidate and
    grow each fusion pass (~20K-25K tokens in run_9a46c6d0, plus the 2048-token output floor). A 24K
    Workers AI lane answered pass 1 and returned HTTP 413 on passes 2 and 3. Lanes without a catalog
    window are not excluded; the catalog can overstate a window (it lists that lane at 32768), so the
    floor sits well above the observed prompt size.
    """
    value = os.environ.get(TRINITY_MIN_CONTEXT_ENV, str(DEFAULT_TRINITY_MIN_CONTEXT)) if raw is None else raw
    try:
        return max(int(value), 0)
    except ValueError:
        return DEFAULT_TRINITY_MIN_CONTEXT


def catalog_context_window(row: dict[str, Any]) -> int | None:
    """The gate catalog's context_window for a lane, or None when the catalog has none."""
    try:
        value = int(row.get("context_window") or 0)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def fits_trinity_window(lane: dict[str, Any], floor: int | None = None) -> bool:
    window = catalog_context_window(lane)
    return window is None or window >= (trinity_min_context() if floor is None else floor)


def trinity_pins(raw: str | None = None) -> list[str]:
    """Commander-pinned Trinity lanes (``provider::model`` refs, comma separated), in seat order."""
    value = os.environ.get(TRINITY_PINS_ENV, "") if raw is None else raw
    return [ref.strip() for ref in value.split(",") if LANE_SEPARATOR in ref.strip()]
SEAT_COUNT = 40
# Lanes without published pricing are metered at a deliberately high estimate so the
# budget policy over-counts rather than silently treating them as free.
UNPRICED_INPUT_USD_PER_MILLION = 15.0
UNPRICED_OUTPUT_USD_PER_MILLION = 75.0
# Rounded-up list prices (USD per million tokens) for catalog lanes that publish no pricing.
# A flat $15/$75 guess exhausted the $5 run budget after ~20 cheap Workers AI calls.
_LIST_PRICE_ESTIMATES: tuple[tuple[str, str, float, float], ...] = (
    (r"^openai$", r"gpt-4o-mini|gpt-4\.1-mini", 0.15, 0.6),
    (r"^openai$", r"gpt-4o|gpt-4\.1", 2.5, 10.0),
    (r"^cloudflare$", r".", 0.5, 3.0),
    (r"^groq$", r".", 0.8, 1.0),
    (r"^xai$", r"grok", 3.0, 15.0),
    (r"^openai$", r"gpt-6", 5.0, 30.0),
    (r"^anthropic-api$", r"opus", 5.0, 25.0),
    (r"^anthropic-api$", r".", 3.0, 15.0),
    (r"^google$", r"flash-lite|gemma", 0.1, 0.4),
    (r"^google$", r"flash", 0.3, 2.5),
    (r"^google$", r"pro", 2.5, 15.0),
    (r"^cohere$", r"command-r7b", 0.0375, 0.15),
    (r"^cohere$", r"command-r-08", 0.15, 0.6),
    (r"^cohere$", r"aya", 0.5, 1.5),
    (r"^cohere$", r".", 2.5, 10.0),
    (r"^deepseek$", r"flash", 0.3, 1.2),
    (r"^deepseek$", r".", 2.0, 8.0),
    (r"^fireworks$", r".", 2.0, 8.0),
)
_NON_CHAT = re.compile(
    r"audio|transcri|nova-3|parakeet|guard|image|embed|whisper|tts|rerank|lora|vision-only|safeguard",
    re.IGNORECASE,
)
_FAMILY_RULES: tuple[tuple[str, str], ...] = (
    (r"claude|anthropic", "anthropic"),
    (r"gemini|gemma|google", "google"),
    (r"(^|[/._-])(gpt|o[134]|chatgpt|openai)", "openai"),
    (r"grok|x-ai|xai", "xai"),
    (r"deepseek", "deepseek"),
    (r"kimi|moonshot", "moonshot"),
    (r"nemotron|nvidia", "nvidia"),
    (r"mistral|mixtral|codestral|magistral", "mistral"),
    (r"cohere|command|north|(^|[/._-])aya", "cohere"),
    (r"llama|meta", "meta"),
    (r"qwen|qwq|cogito|c3po", "qwen"),
    (r"allam", "sdaia"),
    (r"glm|zhipu|z-ai", "zhipu"),
    (r"minimax", "minimax"),
    (r"phi-|microsoft", "microsoft"),
    (r"granite|ibm", "ibm"),
    (r"sonar|perplexity", "perplexity"),
    (r"thinkingmachines|inkling", "thinkingmachines"),
)
# Router aliases pick an undisclosed model per request, so they have no stable family.
_ROUTER_ALIAS = re.compile(r"^(openrouter/)?(free|auto)$|(^|/)auto$", re.IGNORECASE)


def model_family(provider: str, model: str) -> str:
    haystack = f"{model} {provider}".lower()
    for pattern, family in _FAMILY_RULES:
        if re.search(pattern, haystack):
            return family
    return f"other:{provider.lower()}"


def lane_ref(provider: str, model: str) -> str:
    return f"{provider}{LANE_SEPARATOR}{model}"


def split_lane_ref(reference: str) -> tuple[str, str]:
    provider, separator, model = reference.partition(LANE_SEPARATOR)
    if not separator or not provider or not model:
        raise ProviderError(f"fleet seat model must be '<provider>{LANE_SEPARATOR}<model>': {reference!r}")
    return provider, model


def _sovereign_key() -> str:
    direct = os.environ.get("ECHO_SDK_API_KEY", "").strip()
    if direct:
        return direct
    path = Path(os.environ.get("FUSION_SOVEREIGN_KEY_FILE", "/home/forge/.echo_sovereign_key"))
    try:
        for line in path.read_text(encoding="utf-8").splitlines()[:256]:
            name, separator, value = line.partition("=")
            if separator and name.strip() in {"SOVEREIGN_KEY", "ECHO_API_KEY", "ECHO_SDK_API_KEY"} and value.strip():
                return value.strip().strip('"').strip("'")
    except OSError:
        pass
    raise ProviderError("no gate credential available for fleet lanes", retryable=False)


def _unwrap(payload: Any) -> dict[str, Any]:
    result = payload.get("result", payload) if isinstance(payload, dict) else payload
    body = result.get("body", result) if isinstance(result, dict) else result
    return body if isinstance(body, dict) else {"ok": False, "error": "gate returned a non-object body"}


def served_mismatch(body: dict[str, Any], provider: str, model: str) -> str | None:
    """The gate's router can silently fall back (e.g. a paid OpenRouter lane on 402 is served
    by ``openrouter/free``). A seat is only independent evidence if the requested lane answered."""
    served_provider = str(body.get("provider") or provider)
    served_model = str(body.get("model") or model)
    if served_provider != provider or served_model != model:
        return f"served by {served_provider}/{served_model} instead of {provider}/{model}"
    return None


# Large enough for reasoning models that honor the cap to still answer; long-form prompt so a
# lane that ignores the cap (uncapped reasoning tokens) visibly overruns it.
CANARY_MAX_TOKENS = 512
CANARY_PROMPT = ("Write READY on the first line. Then explain in detail, step by step, how a "
                 "centrifugal pump moves water in an oilfield water-transfer system.")


COMPACT_CANARY_PROMPT = ('Return only compact JSON: {"status": "READY", "summary": "<one sentence on why UPS '
                         'plus automatic restart protects a home AI cluster from storm outages>"}')


# Pinned lanes are Trinity candidates, so the roster verifies them as judges: a short fused verdict in JSON inside
# the lane's Trinity reserve. The seat canary's READY line is an instruction-following check, not a judging one
# (2026-12-03: grok-4.6 explained the pump without writing READY and missed the roster while judging well).
JUDGE_CANARY_PROMPT = ('You are a Trinity judge fusing two seat answers. Seat A: "A UPS with automatic restart '
                       'protects a home AI cluster from storm outages." Seat B: "It only covers outages shorter '
                       'than the battery runtime; longer outages still need a clean shutdown." Return only compact '
                       'JSON with keys answer, confidence (0 to 1), supported_claims, weak_claims and unresolved.')
SEAT_MAX_OUTPUT_USD_ENV = "MAXIMALIST_FLEET_SEAT_MAX_OUTPUT_USD_PER_MILLION"
DEFAULT_SEAT_MAX_OUTPUT_USD_PER_MILLION = 20.0


def seat_max_output_usd(raw: str | None = None) -> float:
    """Pinned judges priced above this output rate (USD per 1M tokens) judge only and never take fleet seats."""
    value = os.environ.get(SEAT_MAX_OUTPUT_USD_ENV, "") if raw is None else raw
    try:
        return float(value) if value.strip() else DEFAULT_SEAT_MAX_OUTPUT_USD_PER_MILLION
    except ValueError:
        return DEFAULT_SEAT_MAX_OUTPUT_USD_PER_MILLION


def _json_verdict(text: str) -> dict[str, Any] | None:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def judge_canary_error(body: dict[str, Any], provider: str, model: str, cap: int) -> str | None:
    """None when the lane returned a complete JSON verdict inside ``cap``; otherwise why it cannot judge."""
    if not body.get("ok"):
        return str(body.get("error") or "call failed")[:160]
    mismatch = served_mismatch(body, provider, model)
    if mismatch:
        return mismatch
    finish = str(body.get("finish_reason") or "").lower()
    if finish in {"length", "max_tokens"}:
        return f"verdict cut off at the {cap}-token Trinity reserve (finish_reason={finish})"
    if not honors_token_cap(body, cap):
        return "does not honor max_tokens (reported completion exceeds the Trinity reserve)"
    verdict = _json_verdict(str(body.get("text") or ""))
    if verdict is None:
        return "verdict is not a JSON object"
    if "answer" not in verdict:
        return "verdict JSON has no answer field"
    return None


TRINITY_CUT_OFF_FINISH = frozenset({"length", "max_tokens"})


def trinity_verdict_error(text: str) -> str | None:
    """Why the core would drop this Trinity reply from fusion, or None when it keeps it.

    Mirrors ``maximalist_reconstructed.fusion.FusionEngine._parse_candidate_mapping`` (core 0.5.3): strip a
    code fence, parse the JSON, else the outermost ``{...}`` slice; the value must be an object with a
    non-empty ``answer``. The core drops a reply that fails this silently (echo-swarm#27), so the worker
    fails the call instead: the ledger counts it and the judge's backup answers in its place.
    """
    cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", str(text).strip(), flags=re.IGNORECASE)
    try:
        value = json.loads(cleaned)
    except ValueError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or end <= start:
            return "verdict is not JSON (cut off or prose)"
        try:
            value = json.loads(cleaned[start:end + 1])
        except ValueError:
            return "verdict JSON does not parse (cut off or malformed)"
    if not isinstance(value, dict):
        return "verdict is not a JSON object"
    if not str(value.get("answer", "")).strip():
        return "verdict JSON has no answer"
    return None


def honors_token_cap(body: dict[str, Any], cap: int, *, slack: int = 32) -> bool:
    """The core reserves ``max_output_tokens`` per call and aborts the run on overrun, so a lane
    whose reported completion (e.g. uncapped reasoning tokens) exceeds the cap cannot be seated."""
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    reported = usage.get("completion_tokens", usage.get("output_tokens"))
    if isinstance(reported, (int, float)):
        return reported <= cap + slack
    return len(str(body.get("text") or "")) / 4 <= cap + slack


def _usd_per_million(value: Any, *, per_token: bool) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return round(number * 1_000_000, 6) if per_token else number


def lane_pricing(lane: dict[str, Any]) -> tuple[float, float, str]:
    raw = lane.get("pricing_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if isinstance(raw, dict):
        if "prompt" in raw or "completion" in raw:
            rate_in = _usd_per_million(raw.get("prompt", 0), per_token=True)
            rate_out = _usd_per_million(raw.get("completion", 0), per_token=True)
            if rate_in is not None and rate_out is not None:
                return rate_in, rate_out, "published_per_token"
        if "input" in raw or "output" in raw:
            rate_in = _usd_per_million(raw.get("input", 0), per_token=False)
            rate_out = _usd_per_million(raw.get("output", 0), per_token=False)
            if rate_in is not None and rate_out is not None:
                return rate_in, rate_out, "published_per_million"
    if str(lane.get("provider", "")).startswith("ollama-local"):
        return 0.0, 0.0, "local_zero_cost"
    if is_pool_lane(str(lane.get("provider", ""))):
        return 0.0, 0.0, "subscription_pool"
    provider = str(lane.get("provider", "")).lower()
    model = str(lane.get("model_id") or lane.get("model") or "").lower()
    for provider_pattern, model_pattern, rate_in, rate_out in _LIST_PRICE_ESTIMATES:
        if re.search(provider_pattern, provider) and re.search(model_pattern, model):
            return rate_in, rate_out, "provider_list_estimate"
    return UNPRICED_INPUT_USD_PER_MILLION, UNPRICED_OUTPUT_USD_PER_MILLION, "unpriced_conservative_estimate"


class _Gate:
    def __init__(self, base_url: str | None = None, timeout: float = 120.0) -> None:
        self.base_url = (base_url or os.environ.get("FLEET_GATE_BASE")
                         or os.environ.get("MAXIMALIST_SDK_BASE_URL") or DEFAULT_GATE_BASE).rstrip("/")
        self.timeout = timeout

    async def invoke(self, capability: str, params: dict[str, Any], *, reason: str,
                     timeout: float | None = None) -> dict[str, Any]:
        body = {"envelope_version": 1, "capability": capability, "params": params,
                "context": {"bypass_reason": reason}}
        headers = {"X-Echo-API-Key": _sovereign_key(), "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=timeout or self.timeout) as client:
            response = await client.post(f"{self.base_url}/sdk/invoke", headers=headers, json=body)
        if response.status_code >= 400:
            raise ProviderError(f"gate HTTP {response.status_code} for {capability}",
                                retryable=response.status_code in {408, 429, 500, 502, 503, 504},
                                status_code=response.status_code)
        return _unwrap(response.json())


@dataclass(slots=True)
class FleetRoster:
    generated_at: float
    lanes: list[dict[str, Any]]
    trinity: list[str]
    planner: str
    path: str = ""
    pins: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: str | Path | None = None) -> "FleetRoster":
        target = Path(path or os.environ.get("MAXIMALIST_FLEET_ROSTER", DEFAULT_ROSTER_PATH))
        data = json.loads(target.read_text(encoding="utf-8"))
        if data.get("schema") != ROSTER_SCHEMA:
            raise ValueError(f"fleet roster schema must be {ROSTER_SCHEMA}")
        lanes = [dict(item) for item in data.get("lanes") or []]
        if len({lane["family"] for lane in lanes}) < 3:
            raise ValueError("fleet roster needs at least three distinct model families")
        refs = {lane["ref"] for lane in lanes}
        trinity = [str(item) for item in data.get("trinity") or []]
        planner = str(data.get("planner") or "")
        if len(trinity) != 3 or not set(trinity) <= refs or planner not in refs:
            raise ValueError("fleet roster trinity/planner must reference roster lanes")
        pins = [str(item) for item in data.get("trinity_pins") or []]
        return cls(float(data["generated_at"]), lanes, trinity, planner, str(target), pins)

    def age_seconds(self, now: float | None = None) -> float:
        return max(0.0, (now or time.time()) - self.generated_at)

    def is_fresh(self, now: float | None = None) -> bool:
        limit = float(os.environ.get("MAXIMALIST_FLEET_MAX_AGE_SECONDS", DEFAULT_MAX_ROSTER_AGE_SECONDS))
        return self.age_seconds(now) <= limit

    def lane(self, reference: str) -> dict[str, Any] | None:
        return next((lane for lane in self.lanes if lane["ref"] == reference), None)

    def families(self) -> list[str]:
        return sorted({lane["family"] for lane in self.lanes})

    def judge_backups(self) -> list[dict[str, Any]]:
        """Judge-canary-verified lanes that are not seated in the Trinity, ladder order first.

        They answer a Trinity call when a seated judge fails or returns a verdict the core would drop. Only
        lanes that passed the judge canary (``judge_verified`` is True) qualify, so a backup meets the same
        bar as a seated judge."""
        seated = set(self.trinity)
        verified = [lane for lane in self.lanes if lane.get("judge_verified") is True and lane["ref"] not in seated]
        rank = {ref: index for index, ref in enumerate(self.pins)}
        return sorted(verified, key=lambda lane: (rank.get(lane["ref"], len(rank)), -lane_strength(lane)))

    def cost_table(self) -> CostTable:
        rates = [PricingRate(provider=FLEET_PROVIDER, model=lane["ref"],
                             input_usd_per_million=float(lane["input_usd_per_million"]),
                             output_usd_per_million=float(lane["output_usd_per_million"]))
                 for lane in self.lanes]
        return CostTable(rates=rates, free_providers=set())


@dataclass
class FleetGateAdapter:
    """ProviderAdapter over ``echo.llm.call``; seat ``model`` is ``<lane-provider>::<model>``."""

    roster: FleetRoster
    gate: _Gate = field(default_factory=_Gate)

    probe_verifies_network: ClassVar[bool] = False
    auth_mode: ClassVar[str] = "gate_brokered"
    metering: ClassVar[str] = "gate_brokered_priced"
    node_name: ClassVar[str] = "FORGE-gate"

    async def complete(self, request: ProviderRequest) -> ProviderCompletion:
        provider, model = split_lane_ref(request.model)
        trinity = request.phase == "trinity"
        prompt = request.prompt
        if is_pool_lane(provider) and not trinity:
            raise ProviderError(f"subscription-pool lane {provider}/{model} is Trinity-only", retryable=False)
        if trinity and is_pool_lane(provider):
            prompt += "\n\nKeep the entire response under 900 words."
        if trinity:
            prompt += TRINITY_JSON_INSTRUCTION
        body = await self.gate.invoke(
            "echo.llm.call",
            {"provider": provider, "model": model, "prompt": prompt,
             "max_tokens": int(request.max_output_tokens), "temperature": 0 if trinity else 0.3,
             "purpose": POOL_PURPOSE if is_pool_lane(provider) else f"maximalist_fleet:{request.phase}:{request.seat_id}",
             "allow_reroute": False, **lane_call_controls(provider, model)},
            **({"timeout": judge_timeout(prompt)} if trinity else {}),
            reason=f"MAXIMALIST fleet_live seat {request.seat_id} ({request.role}) via lane {provider}/{model}",
        )
        if not body.get("ok"):
            error = str(body.get("error") or "llm_call_failed")[:200]
            retryable = any(token in error.lower() for token in ("timeout", "429", "rate", "shed", "503", "502"))
            raise ProviderError(f"fleet lane {provider}/{model}: {error}", retryable=retryable)
        mismatch = served_mismatch(body, provider, model)
        if mismatch:
            raise ProviderError(f"fleet lane {provider}/{model} {mismatch}", retryable=False)
        finish = str(body.get("finish_reason") or "").lower()
        if trinity and finish in TRINITY_CUT_OFF_FINISH:
            raise ProviderError(f"fleet lane {provider}/{model} Trinity verdict cut off at the "
                                f"{int(request.max_output_tokens)}-token reserve (finish_reason={finish})",
                                retryable=False)
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ProviderError(f"fleet lane {provider}/{model} returned no text")
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}

        def count(*names: str) -> int | None:
            for name in names:
                value = usage.get(name, body.get(name))
                if isinstance(value, (int, float)) and value >= 0:
                    return int(value)
            return None

        return ProviderCompletion(
            text=text,
            input_tokens=count("input_tokens", "prompt_tokens"),
            output_tokens=count("output_tokens", "completion_tokens"),
            usage_source="gate_reported" if usage else "estimated",
        )

    async def probe(self, model: str) -> bool:
        return self.roster.is_fresh() and self.roster.lane(model) is not None


def fleet_registry(roster: FleetRoster, seat_count: int = SEAT_COUNT) -> SeatRegistry:
    """Seat ``seat_count`` positions round-robin across families, then lanes within a family."""
    by_family: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
    seatable = [lane for lane in roster.lanes
                if not (lane.get("trinity_only") or is_pool_lane(str(lane.get("provider", ""))))]
    for lane in sorted(seatable, key=lambda item: (item["family"], item.get("latency_ms", 0))):
        by_family.setdefault(lane["family"], []).append(lane)
    order: list[dict[str, Any]] = []
    depth = 0
    while len(order) < seat_count:
        added = False
        for lanes in by_family.values():
            if lanes:
                order.append(lanes[depth % len(lanes)])
                added = True
                if len(order) == seat_count:
                    break
        depth += 1
        if not added:
            break

    def seat(seat_id: str, lane: dict[str, Any], role: str, domains: tuple[str, ...]) -> SeatConfig:
        if is_session_provider(str(lane.get("provider", ""))):
            # A roster judge answered by a subscription CLI: its own provider, never routed through the gate.
            return SeatConfig(
                id=seat_id, provider=str(lane["provider"]), model=str(lane["model"]), role=role, domains=domains,
                provider_family=lane["family"], independence_group=lane["family"], cost_class="free",
                latency_class="slow", privacy_class="external", locality="remote",
            )
        cost = float(lane["input_usd_per_million"]) + float(lane["output_usd_per_million"])
        return SeatConfig(
            id=seat_id, provider=FLEET_PROVIDER, model=lane["ref"], role=role, domains=domains,
            provider_family=lane["family"], independence_group=lane["family"],
            cost_class="free" if cost == 0 else ("premium" if cost >= 20 else "standard"),
            latency_class="fast" if int(lane.get("latency_ms", 0)) < 4000 else "standard",
            privacy_class="local" if lane.get("pricing_source") == "local_zero_cost" else "external",
            locality="local" if lane.get("pricing_source") == "local_zero_cost" else "remote",
        )

    seats = tuple(
        seat(f"seat_{index + 1:02d}", lane, ROLE_FAMILIES[index % len(ROLE_FAMILIES)],
             (ROLE_FAMILIES[index % len(ROLE_FAMILIES)], "general"))
        for index, lane in enumerate(order)
    )
    trinity_roles = (("trinity_a", "pattern_execution_synthesis"),
                     ("trinity_b", "critique_recursive_integration"),
                     ("trinity_c", "hypothesis_expansion"))
    trinity = tuple(seat(seat_id, roster.lane(ref), role, ("synthesis",))
                    for (seat_id, role), ref in zip(trinity_roles, roster.trinity))
    return SeatRegistry(seats=seats, trinity=trinity,
                        planner=seat("planner", roster.lane(roster.planner), "planner", ("planning",)))


class FleetProviderRegistry(ProviderRegistry):
    """Registry that widens the reserved output envelope for lanes listed in ``_OUTPUT_FLOOR_RULES``,
    backs every Trinity judge with the roster's verified backup judges, and fails a Trinity reply the core
    would drop (echo-swarm#27)."""

    def __init__(self, roster: FleetRoster | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.roster = roster

    def run_targets(self, request: ProviderRequest, ledger: Any) -> list[ProviderTarget]:
        targets = super().targets_for(request)
        # Keep all 40 seat assignments. Independent seats retain their own CLI
        # circuit policy, even if several use the same provider and model.
        if ledger is None:
            return targets
        excluded = {(c.provider, c.model) for c in ledger.calls
                    if c.status == "failed" and c.error_type == LaneUnavailable.__name__
                    and (request.phase == "trinity" or c.phase == "trinity")}
        targets = [t for t in targets if (t.provider, t.model) not in excluded]
        if request.phase != "trinity":
            return targets
        previous = next(((c.provider, c.model) for c in reversed(ledger.calls)
                         if c.seat_id == request.seat_id and c.phase == "trinity"
                         and c.status == "completed"), None)
        targets.sort(key=lambda t: (t.provider, t.model) != previous)
        return targets

    def targets_for(self, request: ProviderRequest) -> list[ProviderTarget]:
        targets = self.run_targets(request, active_ledger.get())
        if not targets:
            raise LaneUnavailable("no remaining eligible lane for this seat", retryable=False)
        return targets

    def fallback_targets_for(self, request: ProviderRequest) -> list[Any]:
        if request.phase == "trinity":
            return self.judge_backup_targets(request)
        # A failed subscription-CLI seat stays failed: no configured fallback may answer in its place.
        return [] if is_session_provider(request.provider) else super().fallback_targets_for(request)

    def judge_backup_targets(self, request: ProviderRequest) -> list[ProviderTarget]:
        """Backups for a failed judge: same family first, then families not seated, then the rest.

        The core tries them in order once the judge's own attempts fail, and records each switch in the
        run's ``fallback_events``. A backup never backs itself up."""
        if self.roster is None:
            return []
        provider = request.provider.strip().lower()
        failing = request.model if provider == FLEET_PROVIDER else lane_ref(provider, request.model)
        failing_lane = self.roster.lane(failing)
        family = failing_lane["family"] if failing_lane else None
        seated = {lane["family"] for ref in self.roster.trinity if (lane := self.roster.lane(ref))}
        backups = [lane for lane in self.roster.judge_backups() if lane["ref"] != failing]
        backups.sort(key=lambda lane: (lane["family"] != family, lane["family"] in seated))
        targets: list[ProviderTarget] = []
        for lane in backups:
            lane_provider = str(lane["provider"]).strip().lower()
            if is_session_provider(lane_provider):
                if lane_provider in self.registered_names:
                    targets.append(ProviderTarget(lane_provider, str(lane["model"])))
            else:
                targets.append(ProviderTarget(FLEET_PROVIDER, str(lane["ref"])))
        return targets

    async def invoke(self, adapter: Any, request: ProviderRequest) -> Any:  # type: ignore[override]
        try:
            output = await adapter.complete(request)
        except (httpx.TimeoutException, TimeoutError, ProviderError) as exc:
            # A timeout raised by the adapter is distinct from outer wait_for
            # cancellation. CancelledError must reach the core's uncertain ledger.
            if active_ledger.get() is None:
                raise
            status = getattr(exc, "status_code", None)
            if (isinstance(exc, (httpx.TimeoutException, TimeoutError)) or status in {408, 429, 503, 504}
                    or re.search(r"quota|usage limit|subscription limit|rate.limit|timed? ?out|"
                                 r"before the deadline|\b(408|429|503|504)\b", str(exc), re.I)):
                LOG.info("Lane unavailable for this run", extra={"event": "fleet_lane_unavailable",
                         "seat_id": request.seat_id, "phase": request.phase, "status": status})
                raise LaneUnavailable("lane unavailable for this run", retryable=False,
                                      status_code=status) from exc
            raise
        if request.phase == "trinity":
            text = output.text if isinstance(output, ProviderCompletion) else str(output)
            reason = trinity_verdict_error(text)
            if reason:
                print(f"WARNING Trinity judge {request.provider}/{request.model} seat {request.seat_id}: {reason}; "
                      "trying its backup judge", file=sys.stderr, flush=True)
                raise ProviderError(f"Trinity judge {request.provider}/{request.model}: {reason}", retryable=False)
        return output

    def prepare(self, request: ProviderRequest, **kwargs: Any) -> tuple[Any, ProviderRequest]:
        adapter, resolved = super().prepare(request, **kwargs)
        if is_session_provider(resolved.provider):
            # The CLIs have no max-tokens flag; the seat reserves the session envelope instead, a judge its
            # Trinity envelope.
            floor = session_output_floor()
            if resolved.phase == "trinity":
                floor = max(floor, trinity_reserve(resolved.provider, str(resolved.model)))
            if floor > int(resolved.max_output_tokens):
                resolved = replace(resolved, max_output_tokens=floor)
            return adapter, resolved
        if LANE_SEPARATOR in str(resolved.model):
            provider, model = split_lane_ref(str(resolved.model))
            floor = lane_output_floor(provider, model)
            if resolved.phase == "trinity":
                floor = max(floor, trinity_output_floor(), trinity_lane_floor(provider, model))
            if floor > int(resolved.max_output_tokens):
                resolved = replace(resolved, max_output_tokens=floor)
        return adapter, resolved


def build_fleet_providers(roster: FleetRoster) -> ProviderRegistry:
    providers = FleetProviderRegistry(roster)
    providers.register(FLEET_PROVIDER, FleetGateAdapter(roster))
    return providers


# ---------------------------------------------------------------- roster builder
_TRINITY_PREFERENCE = ("anthropic", "google", "openai", "moonshot", "deepseek", "xai", "meta", "qwen", "nvidia")
_PLANNER_MODELS = ("gpt-4.1-mini", "gpt-4o-mini", "llama-3.3-70b", "gemini-3-flash")
_TRINITY_MAX_OUTPUT_USD_PER_MILLION = 30.0


_TINY = re.compile(r"(^|[^0-9.])(0\.\d+|1|1\.5|2|3)b(\b|[-_])", re.IGNORECASE)
_FRONTIER = ((r"gpt-[5-9]|claude-(opus|sonnet|fable)|grok-[4-9]", 1000), (r"gemini-3", 800),
             (r"(^|/)gpt-4(o|\.1)(?!-mini)", 500), (r"inkling|kimi-k2", 300))


def lane_strength(lane: dict[str, Any]) -> float:
    """Rough capability proxy for Trinity/planner choice: frontier markers, else parameter count."""
    model = str(lane["model"]).lower()
    score = 0.0
    for pattern, value in _FRONTIER:
        if re.search(pattern, model):
            score = max(score, float(value))
    sizes = [float(size) for size in re.findall(r"(\d+(?:\.\d+)?)b(?![a-z])", model)]
    score = max(score, max(sizes, default=0.0))
    if re.search(r"mini|nano|micro|lite", model) or _TINY.search(model):
        score = min(score, 30.0)
    return score


def select_trinity_and_planner(lanes: list[dict[str, Any]],
                               pins: list[str] | None = None) -> tuple[list[str], str]:
    """Trinity: pinned lanes first (when verified in the roster), then the strongest distinct
    families (strongest lane in each; ultra-premium published lanes above the cap are skipped).
    Planner: a cheap, JSON-reliable lane."""
    pins = trinity_pins() if pins is None else pins
    by_ref = {lane["ref"]: lane for lane in lanes}
    pinned: list[dict[str, Any]] = []
    for ref in pins:
        lane = by_ref.get(ref)
        if (lane is not None and lane.get("judge_verified") is not False
                and lane["family"] not in {item["family"] for item in pinned}):
            pinned.append(lane)
    pool = [lane for lane in lanes
            if not (lane.get("pricing_source", "").startswith("published")
                    and float(lane["output_usd_per_million"]) > _TRINITY_MAX_OUTPUT_USD_PER_MILLION)]
    floor = trinity_min_context()
    best_by_family: dict[str, dict[str, Any]] = {}
    # A lane that failed the judge canary never judges, pinned or not.
    for lane in (lane for lane in pool
                 if fits_trinity_window(lane, floor) and lane.get("judge_verified") is not False):
        current = best_by_family.get(lane["family"])
        if current is None or (lane_strength(lane), -int(lane.get("latency_ms", 0))) > (
                lane_strength(current), -int(current.get("latency_ms", 0))):
            best_by_family[lane["family"]] = lane
    taken = {lane["family"] for lane in pinned[:3]}
    ranked = sorted((lane for lane in best_by_family.values() if lane["family"] not in taken),
                    key=lambda lane: -lane_strength(lane))
    open_seats = 3 - len(pinned[:3])
    fill = [lane for lane in ranked if lane_strength(lane) > 30][:open_seats]
    if len(fill) < open_seats:
        fill = ranked[:open_seats]
    trinity = pinned[:3] + fill
    if len(trinity) < 3:
        raise ValueError("fleet roster cannot seat a three-family Trinity")
    # The planner is always a gate lane: a subscription-CLI lane is only ever a pinned judge.
    plannable = [lane for lane in lanes if not is_session_provider(str(lane.get("provider", "")))]
    planner = next((lane for marker in _PLANNER_MODELS for lane in plannable if marker in lane["model"].lower()),
                   None) or max((lane for lane in pool if lane in plannable), key=lane_strength)
    return [lane["ref"] for lane in trinity], planner["ref"]


def reselect_roster(path: Path) -> dict[str, Any]:
    """Re-derive families and Trinity/planner for an existing roster without re-running canaries."""
    document = json.loads(path.read_text(encoding="utf-8"))
    excluded = excluded_providers()
    lanes = [lane for lane in document["lanes"]
             if not _ROUTER_ALIAS.search(lane["model"]) and lane["provider"].lower() not in excluded]
    for lane in lanes:
        lane["family"] = model_family(lane["provider"], lane["model"])
        if lane.get("pricing_source") == "unpriced_conservative_estimate":
            rate_in, rate_out, source = lane_pricing({"provider": lane["provider"], "model_id": lane["model"]})
            lane.update(input_usd_per_million=rate_in, output_usd_per_million=rate_out, pricing_source=source)
    document["lanes"] = lanes
    pins = trinity_pins()
    document["trinity"], document["planner"] = select_trinity_and_planner(lanes, pins)
    record_trinity_state(document, pins)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(document, indent=1), encoding="utf-8")
    os.replace(temporary, path)
    warn_if_degraded(document)
    return document


def record_trinity_state(document: dict[str, Any], pins: list[str]) -> None:
    """Record how the pin ladder resolved so a fallback Trinity is never silent (2026-12-03: all three frontier
    pins missed and the roster said nothing). Degraded = the ladder's first three families are not all seated."""
    lanes = {lane["ref"]: lane for lane in document.get("lanes", [])}
    failures = {item["ref"]: item.get("error") for item in (document.get("canary") or {}).get("failures", [])}
    previous = document.get("trinity_pin_miss_reasons") or {}
    trinity = list(document.get("trinity") or [])
    seated = {lanes[ref]["family"] for ref in trinity if ref in lanes}
    head: list[str] = []
    for ref in pins:
        provider, _, model = ref.partition(LANE_SEPARATOR)
        family = model_family(provider, model)
        if family not in head:
            head.append(family)
    reasons: dict[str, str] = {}
    for ref in pins:
        if ref in trinity:
            continue
        lane = lanes.get(ref)
        if lane is None:
            reasons[ref] = str(failures.get(ref) or previous.get(ref)
                               or "not in the roster (no active catalog row, excluded or quarantined)")[:240]
        elif lane.get("judge_verified") is False:
            reasons[ref] = f"failed the judge canary: {lane.get('judge_error')}"[:240]
        elif lane["family"] in seated:
            reasons[ref] = "family already seated by a higher pin"
        else:
            reasons[ref] = "below the first three verified pins"
    document["trinity_pins"] = list(pins)
    document["trinity_pin_misses"] = list(reasons)
    document["trinity_pin_miss_reasons"] = reasons
    document["trinity_degraded"] = bool(pins) and not set(head[:3]) <= seated


def warn_if_degraded(document: dict[str, Any]) -> None:
    if document.get("trinity_degraded"):
        misses = "; ".join(f"{ref}: {why}" for ref, why in (document.get("trinity_pin_miss_reasons") or {}).items())
        print(f"WARNING Trinity degraded: seated {document.get('trinity')}; pin misses: {misses}",
              file=sys.stderr, flush=True)


def _find_lane_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        return payload
    if isinstance(payload, dict):
        for value in payload.values():
            found = _find_lane_list(value)
            if found:
                return found
    return []


# Gate call_kinds whose catalog rows answer a plain chat prompt through echo.llm.call, so the roster
# canary can seat them. vertex_generate = Google Vertex AI generateContent (google::gemini-4-argon,
# OAuth on the funded project), admitted 2026-11-04 (#49854); it was filtered out before.
SEATABLE_CALL_KINDS = frozenset({"openai_compat", "anthropic_cli", "dedicated_endpoint", "vertex_generate"})


def is_seatable_lane(lane: dict[str, Any]) -> bool:
    """An active catalog row with a chat-capable call_kind whose model id is neither a non-chat model
    (audio/image/embed/...) nor a router alias (openrouter/free, auto)."""
    model_id = str(lane.get("model_id") or "")
    return (bool(lane.get("is_active")) and lane.get("call_kind") in SEATABLE_CALL_KINDS
            and not _NON_CHAT.search(model_id) and not _ROUTER_ALIAS.search(model_id))


ROSTER_LANE_FIELDS = ("ref", "provider", "model", "family", "input_usd_per_million", "output_usd_per_million",
                      "pricing_source", "latency_ms", "canary_mode", "trinity_only", "context_window",
                      "judge_verified", "judge_error")


def roster_lane_record(item: dict[str, Any]) -> dict[str, Any]:
    """The persisted roster entry for one passing canary result."""
    return {key: item.get(key) for key in ROSTER_LANE_FIELDS}


async def build_roster(*, out: Path, concurrency: int, per_family: int, include_degraded: int,
                       max_input_usd_per_million: float) -> dict[str, Any]:
    gate = _Gate(timeout=90.0)
    listing = await gate.invoke("echo.llm.list", {}, reason="MAXIMALIST fleet roster discovery", timeout=60)
    lanes = [lane for lane in _find_lane_list(listing) if is_seatable_lane(lane)]
    candidates = [lane for lane in lanes if lane.get("health_status") == "ok"]
    degraded: dict[str, int] = {}
    for lane in lanes:
        if lane.get("health_status") == "degraded" and degraded.get(lane["provider"], 0) < include_degraded:
            degraded[lane["provider"]] = degraded.get(lane["provider"], 0) + 1
            candidates.append(lane)
    pins = trinity_pins()
    for lane in lanes:
        if f"{lane.get('provider')}{LANE_SEPARATOR}{lane.get('model_id')}" in pins and lane not in candidates:
            candidates.append(lane)
    excluded = excluded_providers()
    candidates = [lane for lane in candidates
                  if str(lane.get("provider", "")).lower() not in excluded
                  and not is_pool_lane(str(lane.get("provider", "")))
                  or f"{lane.get('provider')}{LANE_SEPARATOR}{lane.get('model_id')}" in pins]
    semaphore = asyncio.Semaphore(concurrency)

    async def canary(lane: dict[str, Any]) -> dict[str, Any]:
        provider, model = str(lane["provider"]), str(lane["model_id"])
        rate_in, rate_out, source = lane_pricing(lane)
        record = {"ref": lane_ref(provider, model), "provider": provider, "model": model,
                  "family": model_family(provider, model), "input_usd_per_million": rate_in,
                  "output_usd_per_million": rate_out, "pricing_source": source,
                  "catalog_health": lane.get("health_status"), "trinity_only": is_pool_lane(provider),
                  "context_window": catalog_context_window(lane)}
        if rate_in > max_input_usd_per_million:
            return {**record, "ok": False, "error": "input price above roster ceiling"}
        pinned = record["ref"] in pins
        judge_only = pinned and not is_pool_lane(provider) and rate_out > seat_max_output_usd()

        async def call(prompt: str, cap: int) -> tuple[dict[str, Any] | None, int, str | None]:
            async with semaphore:
                started = time.monotonic()
                try:
                    body = await gate.invoke("echo.llm.call", {
                        "provider": provider, "model": model, "prompt": prompt,
                        "max_tokens": cap, "temperature": 0,
                        "purpose": POOL_PURPOSE if is_pool_lane(provider) else "maximalist_fleet_roster_canary",
                        "allow_reroute": False, **lane_call_controls(provider, model)},
                        reason=f"MAXIMALIST fleet roster canary ({cap} tokens) for lane {provider}/{model}",
                        timeout=75 if cap <= CANARY_MAX_TOKENS else 180)
                except Exception as exc:  # noqa: BLE001 - every failure is recorded, none is fatal
                    return None, 0, f"{type(exc).__name__}: {str(exc)[:120]}"
                return body, int((time.monotonic() - started) * 1000), None

        async def probe(prompt: str) -> tuple[bool, int, str | None]:
            body, latency, failure = await call(prompt, CANARY_MAX_TOKENS)
            if body is None:
                return False, 0, failure
            text = str(body.get("text") or "")
            mismatch = served_mismatch(body, provider, model) if body.get("ok") else None
            if body.get("ok") and not mismatch and not honors_token_cap(body, CANARY_MAX_TOKENS):
                mismatch = "does not honor max_tokens (reported completion exceeds the reserved cap)"
            ok = bool(body.get("ok")) and not mismatch and "ready" in text.lower()
            return ok, latency, None if ok else str(mismatch or body.get("error") or text[:80] or "no text")[:160]

        judge_verified: bool | None = None
        judge_error: str | None = None
        judge_latency = 0
        if pinned:
            cap = trinity_reserve(provider, model)
            body, judge_latency, judge_error = await call(JUDGE_CANARY_PROMPT, cap)
            if body is not None:
                judge_error = judge_canary_error(body, provider, model, cap)
            judge_verified = judge_error is None
        if judge_only:
            seat_ok, latency, error, mode = False, judge_latency, "premium pinned judge: not seated", "judge_pin"
        else:
            seat_ok, latency, error = await probe(CANARY_PROMPT)
            mode = "long_form"
            if not seat_ok and pinned and any(marker in str(error) for marker in ("empty content", "does not honor max_tokens", "Timeout", "timed out")):
                # Pinned lanes that spend a long-form budget on reasoning still get seated when they answer a
                # compact Trinity-style prompt inside the same cap; seat failures at runtime stay non-fatal.
                seat_ok, latency, compact_error = await probe(COMPACT_CANARY_PROMPT)
                mode = "compact_pin"
                error = None if seat_ok else f"{error}; compact: {compact_error}"
        ok = seat_ok or bool(judge_verified)
        if ok and not seat_ok:
            mode, latency = "judge_pin", judge_latency
        if not ok and judge_error:
            error = f"{error}; judge: {judge_error}"
        return {**record, "ok": ok, "latency_ms": latency, "canary_mode": mode, "error": None if ok else error,
                "trinity_only": is_pool_lane(provider) or not seat_ok, "judge_verified": judge_verified,
                "judge_error": judge_error}

    # Subscription-CLI pins (codex_session::gpt-6-astra) are not catalog rows: their judge canary runs through the
    # same CLI, binary, login and lockdown the worker's judge seat uses, never through the gate. Commander
    # 2026-12-03: GPT judges use the Codex CLI's ChatGPT login, not metered OpenAI API credits.
    session_pins = [ref for ref in pins if is_session_provider(ref.partition(LANE_SEPARATOR)[0])]

    async def session_judge(ref: str) -> dict[str, Any]:
        provider, _, model = ref.partition(LANE_SEPARATOR)
        text, error, latency = await session_judge_canary(
            provider, model, JUDGE_CANARY_PROMPT, trinity_reserve(provider, model),
            working_directory=out.parent / "session-judge-canary")
        if error is None:
            verdict = _json_verdict(text or "")
            if verdict is None:
                error = "verdict is not a JSON object"
            elif not str(verdict.get("answer", "")).strip():
                error = "verdict JSON has no answer field"
        return {"ref": ref, "provider": provider, "model": model, "family": model_family(provider, model),
                "input_usd_per_million": 0.0, "output_usd_per_million": 0.0, "pricing_source": SESSION_METERING,
                "catalog_health": None, "trinity_only": True, "context_window": None, "ok": error is None,
                "latency_ms": latency, "canary_mode": "session_judge", "error": error,
                "judge_verified": error is None, "judge_error": error}

    results = await asyncio.gather(*(canary(lane) for lane in candidates),
                                   *(session_judge(ref) for ref in session_pins))
    passing = sorted((item for item in results if item["ok"]), key=lambda item: (item["family"], item["latency_ms"]))
    kept: list[dict[str, Any]] = []
    for family in sorted({item["family"] for item in passing}):
        kept.extend([item for item in passing if item["family"] == family][:per_family])
    kept.extend(item for item in passing if item["ref"] in pins and item not in kept)
    # Provider diversity: every provider with a passing lane keeps at least its fastest one, so a fast
    # vendor (e.g. Groq) is never crowded out of a family by other vendors serving the same family.
    for provider in sorted({item["provider"] for item in passing} - {item["provider"] for item in kept}):
        kept.append(min((item for item in passing if item["provider"] == provider), key=lambda item: item["latency_ms"]))
    families = {item["family"] for item in kept}
    if len(families) < 3:
        raise SystemExit(f"only {len(families)} model families passed the canary; refusing to write a clone roster")

    trinity, planner = select_trinity_and_planner(kept, pins)
    document = {
        "schema": ROSTER_SCHEMA, "generated_at": time.time(),
        "generated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "profile": "MAXIMALIST_RECONSTRUCTED", "historical_parity": False,
        "lanes": [roster_lane_record(item) for item in kept],
        "trinity": trinity, "planner": planner,
        "canary": {"candidates": len(candidates), "passed": len(passing),
                   "failures": [{"ref": item["ref"], "error": item["error"]} for item in results if not item["ok"]]},
    }
    record_trinity_state(document, pins)
    out.parent.mkdir(parents=True, exist_ok=True)
    temporary = out.with_suffix(".tmp")
    temporary.write_text(json.dumps(document, indent=1), encoding="utf-8")
    os.replace(temporary, out)
    warn_if_degraded(document)
    return document


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="echo_fusion_worker.fleet_lanes")
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="discover, canary, and write the fleet roster")
    build.add_argument("--out", default=os.environ.get("MAXIMALIST_FLEET_ROSTER", DEFAULT_ROSTER_PATH))
    build.add_argument("--concurrency", type=int, default=6)
    build.add_argument("--per-family", type=int, default=4)
    build.add_argument("--include-degraded", type=int, default=3)
    build.add_argument("--max-input-usd-per-million", type=float, default=20.0)
    reselect = sub.add_parser("reselect", help="re-derive families and Trinity/planner without canaries")
    reselect.add_argument("--roster", default=os.environ.get("MAXIMALIST_FLEET_ROSTER", DEFAULT_ROSTER_PATH))
    show = sub.add_parser("show", help="summarize the current roster and its 40-seat layout")
    show.add_argument("--roster", default=None)
    args = parser.parse_args(argv)
    if args.command == "build":
        document = asyncio.run(build_roster(out=Path(args.out), concurrency=args.concurrency,
                                            per_family=args.per_family, include_degraded=args.include_degraded,
                                            max_input_usd_per_million=args.max_input_usd_per_million))
        families = sorted({lane["family"] for lane in document["lanes"]})
        print(json.dumps({"out": args.out, "lanes": len(document["lanes"]), "families": families,
                          "trinity": document["trinity"], "planner": document["planner"],
                          "canary": {k: v for k, v in document["canary"].items() if k != "failures"}}, indent=1))
        return 0
    if args.command == "reselect":
        document = reselect_roster(Path(args.roster))
        print(json.dumps({"lanes": len(document["lanes"]), "trinity": document["trinity"],
                          "planner": document["planner"]}, indent=1))
        return 0
    roster = FleetRoster.load(args.roster)
    registry = fleet_registry(roster)
    families = [seat.provider_family for seat in registry.seats]
    print(json.dumps({"roster": roster.path, "age_hours": round(roster.age_seconds() / 3600, 2),
                      "fresh": roster.is_fresh(), "seats": len(registry.seats),
                      "distinct_lanes": len({seat.model for seat in registry.seats}),
                      "distinct_families": len(set(families)),
                      "family_seats": {family: families.count(family) for family in sorted(set(families))},
                      "trinity": [(seat.provider_family, seat.model) for seat in registry.trinity],
                      "planner": registry.planner.model}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
