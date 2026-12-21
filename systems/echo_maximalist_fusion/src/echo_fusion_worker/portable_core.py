"""Adapter from the provenance-locked Fusion Worker HTTP contract to core 0.6.0.dev1.

The portable core is additive: the recovered ``echo_fusion`` engine remains
untouched and available under its existing profiles. Selecting
``FUSION_PROFILE=reconstructed_v06`` opts into this adapter explicitly.
"""
from __future__ import annotations

import os
import uuid
import json
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path
from typing import Any

from maximalist_reconstructed import (
    ANVIL_OLLAMA_DEFAULT_BASE_URL,
    BudgetPolicy,
    CapabilityCatalog,
    CostTable,
    DeterministicFakeProvider,
    EchoSDKCapabilityAdapter,
    FusionEngine,
    JsonFilePerformanceAdapter,
    JsonRunStateStore,
    ProviderRegistry,
    anvil_ollama_registry,
    build_deterministic_capability_orchestrator,
    build_deterministic_registry,
    build_live_capability_orchestrator,
    build_preflight_report,
    default_registry,
)
from maximalist_reconstructed.providers import HTTPJSONTransport
from maximalist_reconstructed.guilds import GuildRegistry
from maximalist_reconstructed.seat_jobs import SeatJobsRegistry
from maximalist_reconstructed.ratings import RatingsStore
from maximalist_reconstructed.buildoff import BuildOffPolicy
from maximalist_reconstructed.validated_evidence import reject_secret_inputs
from maximalist_reconstructed.specialization import (
    ModelJobProfile, SpecialtyRouter, ROLE_DOMAINS, canonical_domain, default_profiles,
)

from .context_budget import BoundedMemoryAdapter, bound_capability_catalog
from .factory import register_profile
from .ollama_compat import BoundedAnvilOllamaAdapter

CORE_PROFILE = "MAXIMALIST_RECONSTRUCTED"
CORE_VERSION = "0.6.0.dev1"
CORE_SHA = "ceb5ec947b7a9c903a23bf79f0535304067232a6"
HISTORICAL_PARITY = False
SUPPORTED_RUNTIMES = frozenset({"anvil_live", "fleet_live", "deterministic_test"})
SUPPORTED_ROUTING_POLICIES = frozenset(
    {
        "full_40",
        "adaptive",
        "cost_bounded",
        "latency_bounded",
        "offline_private",
        "high_assurance",
        "canary",
    }
)
DEFAULT_ROUTING_POLICY = "full_40"
DEFAULT_CAPABILITY_PROFILE = "echo_full_read"
DEFAULT_SDK_BASE_URL = "http://127.0.0.1:8002"


def release_state_file(state_dir: str | Path, configured: str | Path | None, default_name: str) -> Path:
    """Keep every v0.6 persistence file inside its exact release namespace."""
    directory = Path(state_dir).resolve()
    target = (Path(configured) if configured else directory / default_name).resolve()
    if target == directory or not target.is_relative_to(directory):
        raise ValueError("worker persistence files must remain inside the release state namespace")
    return target


def _runtime_sdk_key() -> str:
    """Resolve a credential at call time without retaining or serializing it."""
    direct = os.environ.get("ECHO_SDK_API_KEY", "").strip()
    if direct:
        return direct
    key_path = Path(
        os.environ.get(
            "FUSION_SOVEREIGN_KEY_FILE",
            "/home/forge/.echo_sovereign_key",
        )
    )
    try:
        with key_path.open("r", encoding="utf-8") as handle:
            for index, line in enumerate(handle):
                if index >= 256:
                    break
                name, separator, value = line.partition("=")
                if (
                    separator
                    and name.strip() in {"SOVEREIGN_KEY", "ECHO_API_KEY", "ECHO_SDK_API_KEY"}
                    and value.strip()
                ):
                    return value.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


@dataclass(slots=True)
class PortableRunState:
    run_id: str
    objective: str
    context: dict[str, Any]
    budget: Any


class PortableResult:
    """Expose the small result surface expected by the existing worker app."""

    def __init__(self, result: Any) -> None:
        self._result = result
        self.run_id = result.run_id
        self.answer = result.answer
        self.confidence = result.confidence
        self.abstained = not bool(str(result.answer).strip())

    def model_dump(self, *, mode: str = "json") -> dict[str, Any]:
        del mode
        data = self._result.to_dict()
        data["abstained"] = self.abstained
        provenance = dict(data.get("provenance") or {})
        provenance.update(
            {
                "profile": CORE_PROFILE,
                "historical_parity": HISTORICAL_PARITY,
                "core_version": CORE_VERSION,
                "core_sha": CORE_SHA,
                "trinity_separate": True,
            }
        )
        data["provenance"] = provenance
        return data


class PortableCoreEngine:
    """Build isolated core engines over one durable state and memory boundary."""

    def __init__(
        self,
        *,
        runtime: str,
        state_dir: str | Path,
        memory_file: str | Path | None = None,
        performance_file: str | Path | None = None,
        anvil_base_url: str | None = None,
        capability_profile: str | None = None,
        sdk_base_url: str | None = None,
        routing_policy: str | None = None,
        routing_max_seats: int | None = None,
        fallback_config: str | Path | None = None,
    ) -> None:
        if runtime not in SUPPORTED_RUNTIMES:
            raise ValueError(
                f"MAXIMALIST_RUNTIME must be one of {sorted(SUPPORTED_RUNTIMES)}; got {runtime!r}"
            )
        self.runtime = runtime
        state_dir = Path(state_dir).resolve()
        memory_path = release_state_file(state_dir, memory_file, "memory.json")
        performance_path = release_state_file(state_dir, performance_file, "performance.json")
        self.state_store = JsonRunStateStore(state_dir)
        self._bind_state_release(Path(state_dir))
        # Memories ride on every seat call; the worker bounds how many (context_budget).
        self.memory = BoundedMemoryAdapter(memory_path)
        self.performance = JsonFilePerformanceAdapter(performance_path)
        selected_routing_policy = (
            routing_policy
            or os.environ.get("MAXIMALIST_ROUTING_POLICY", "").strip()
            or DEFAULT_ROUTING_POLICY
        )
        if selected_routing_policy not in SUPPORTED_ROUTING_POLICIES:
            raise ValueError(
                "MAXIMALIST_ROUTING_POLICY must be one of "
                f"{sorted(SUPPORTED_ROUTING_POLICIES)}; got {selected_routing_policy!r}"
            )
        self.routing_policy = selected_routing_policy
        default_routing_limit = 40 if selected_routing_policy == "full_40" else 12
        self.routing_max_seats = self._positive_int(
            routing_max_seats
            if routing_max_seats is not None
            else os.environ.get("MAXIMALIST_ROUTING_MAX_SEATS"),
            default_routing_limit,
            40,
        )
        selected_fallback_config = (
            os.fspath(fallback_config)
            if fallback_config is not None
            else os.environ.get("MAXIMALIST_FALLBACK_CONFIG", "").strip()
        )
        self.explicit_fallback_configured = bool(selected_fallback_config)
        # Capability payloads also ride on every seat call; lower each payload bound (context_budget).
        self.capability_catalog = bound_capability_catalog(CapabilityCatalog.load())
        selected_profile = (
            capability_profile
            or os.environ.get("MAXIMALIST_CAPABILITY_PROFILE", "").strip()
            or DEFAULT_CAPABILITY_PROFILE
        )
        capability_limit = self._positive_int(
            os.environ.get("MAXIMALIST_MAX_CAPABILITY_CALLS"),
            12,
            32,
        )
        if runtime == "deterministic_test":
            self.registry = default_registry()
            names = {
                seat.provider
                for seat in (*self.registry.seats, *self.registry.trinity, self.registry.planner)
            }
            self.providers, fake = build_deterministic_registry(names)
            if not isinstance(fake, DeterministicFakeProvider):
                raise TypeError("deterministic registry did not return its explicit test provider")
            self.costs = CostTable(free_providers=names)
            self.provider_mode = "deterministic_test"
            self.capabilities, self.fake_capabilities = (
                build_deterministic_capability_orchestrator(
                    self.capability_catalog,
                    selected_profile,
                    max_calls=capability_limit,
                )
            )
        else:
            self.registry = anvil_ollama_registry()
            self.providers = ProviderRegistry()
            self.providers.register(
                "anvil_ollama",
                BoundedAnvilOllamaAdapter(
                    base_url=(
                        anvil_base_url
                        or os.environ.get("ANVIL_OLLAMA_BASE_URL", "").strip()
                        or ANVIL_OLLAMA_DEFAULT_BASE_URL
                    ),
                    transport=HTTPJSONTransport(
                        timeout_seconds=self._positive_float(
                            os.environ.get("MAXIMALIST_REQUEST_TIMEOUT_SECONDS"),
                            180.0,
                            900.0,
                        )
                    ),
                ),
            )
            self.costs = CostTable(free_providers={"anvil_ollama"})
            self.provider_mode = "live"
            self.fake_capabilities = None
            sdk_adapter = EchoSDKCapabilityAdapter(
                sdk_base_url
                or os.environ.get("MAXIMALIST_SDK_BASE_URL", "").strip()
                or os.environ.get("FUSION_GATE_BASE", "").strip()
                or DEFAULT_SDK_BASE_URL,
                api_key_loader=_runtime_sdk_key,
            )
            self.capabilities = build_live_capability_orchestrator(
                self.capability_catalog,
                selected_profile,
                adapter=sdk_adapter,
                max_calls=capability_limit,
            )
        self.fleet_roster = None
        self.session_seats = None
        from .session_seats import SESSION_SEATS_ENV, SessionSeatPlan, requested_session_clis

        if runtime != "fleet_live" and requested_session_clis():
            raise ValueError(f"{SESSION_SEATS_ENV} is only supported with MAXIMALIST_RUNTIME=fleet_live")
        if runtime == "fleet_live":
            # Heterogeneous roster over gate-brokered lanes (see fleet_lanes). The ANVIL
            # adapter built above is discarded; capabilities and memory are shared.
            from .fleet_lanes import FleetRoster, build_fleet_providers, fleet_registry

            self.fleet_roster = FleetRoster.load()
            self.registry = fleet_registry(self.fleet_roster)
            self.providers = build_fleet_providers(self.fleet_roster)
            self.costs = self.fleet_roster.cost_table()
            # Opt-in subscription-CLI seats (see session_seats). Unset = today's fleet_gate-only layout.
            self.session_seats = SessionSeatPlan.from_env(
                state_dir=state_dir,
                request_timeout_seconds=self._positive_float(
                    os.environ.get("MAXIMALIST_REQUEST_TIMEOUT_SECONDS"), 180.0, 900.0
                ),
            )
            if self.session_seats is not None:
                self.registry = self.session_seats.mix_into(self.registry)
                self.session_seats.register(self.providers, self.costs)
                self.session_seats.check_output_budget(
                    self.registry,
                    per_call_cap=self._positive_int(
                        os.environ.get("MAXIMALIST_MAX_OUTPUT_PER_CALL"), 1024, 4096
                    ),
                    max_output_tokens=self._positive_int(
                        os.environ.get("MAXIMALIST_MAX_OUTPUT_TOKENS"), 100_000, 500_000
                    ),
                )
            # Roster Trinity judges answered by a subscription CLI need that CLI registered; refuse to start
            # rather than lose the judge on every fusion pass.
            from .session_seats import is_session_provider

            judges = [seat for seat in self.registry.trinity if is_session_provider(seat.provider)]
            enabled = set(self.session_seats.provider_names) if self.session_seats is not None else set()
            missing = [f"{seat.provider}::{seat.model}" for seat in judges if seat.provider not in enabled]
            if missing:
                raise ValueError(
                    f"roster Trinity judges {missing} run on subscription CLIs that {SESSION_SEATS_ENV} does "
                    f"not enable; add their CLIs (e.g. codex) to {SESSION_SEATS_ENV}"
                )
            if self.session_seats is not None:
                self.session_seats.judges = tuple(f"{seat.provider}::{seat.model}" for seat in judges)
        if selected_fallback_config:
            self.providers.load_fallback_config(selected_fallback_config)
        defaults = files("maximalist_reconstructed").joinpath("defaults")
        self.guilds = GuildRegistry.from_dict(
            json.loads(defaults.joinpath("guilds.json").read_text(encoding="utf-8")),
            seats=self.registry,
        )
        templates = SeatJobsRegistry.from_dict(
            json.loads(defaults.joinpath("seat_jobs.json").read_text(encoding="utf-8"))
        )
        by_role = {entry.role: entry for entry in templates.seats}
        jobs = []
        for seat in self.registry.enabled_seats:
            template = by_role.get(seat.role)
            if template is None:
                raise ValueError("active seat role has no reviewed job template")
            jobs.append(replace(
                template, seat_id=seat.id, provider=seat.provider, model=seat.model,
                role=seat.role, guild=self.guilds.guild_for_seat(seat.id).id,
                strong_areas=tuple(dict.fromkeys((*seat.domains, *template.strong_areas))),
                cost_class=seat.cost_class, speed_class=seat.latency_class,
                lane_note="Configured role/domain prior; not measured model superiority",
            ))
        self.seat_jobs = SeatJobsRegistry(tuple(jobs), dict(templates.buildoff))
        # The live fleet/session providers are wrapper adapters, absent from the
        # portable core's default compatibility table. Bind their actual configured
        # route to declared text/role priors without inventing held-out evidence.
        profile_map = {(item.provider, item.model): item for item in default_profiles()}
        role_priors: dict[tuple[str, str], dict[str, float]] = {}
        for seat in self.registry.enabled_seats:
            key = (seat.provider, seat.model)
            priors = role_priors.setdefault(key, {"general": 50.0})
            for domain in (*seat.domains, ROLE_DOMAINS.get(seat.role, "general")):
                canonical = canonical_domain(domain)
                priors[canonical] = max(priors.get(canonical, 0.0), 50.0 if canonical == "general" else 60.0)
        for (provider, model), priors in role_priors.items():
            existing = profile_map.get((provider, model))
            merged = {**(dict(existing.job_priors) if existing else {}), **priors}
            profile_map[(provider, model)] = ModelJobProfile(
                provider, model, merged,
                source_ref="worker role/domain configuration; declared prior, not measured model strength",
            )
        self.model_job_profiles = tuple(profile_map.values())
        self.buildoff_policy = BuildOffPolicy.from_dict(self.seat_jobs.buildoff)
        self.ratings = RatingsStore(release_state_file(state_dir, None, "ratings.v1.json"))

    @staticmethod
    def _release_identity() -> dict[str, Any]:
        return {"schema": 1, "profile": CORE_PROFILE, "core_version": CORE_VERSION,
                "core_sha": CORE_SHA, "worker_state_namespace": "v06"}

    def _bind_state_release(self, directory: Path) -> None:
        """Refuse unbound legacy state or a different exact core release."""
        target = directory / "worker-release.v1.json"
        expected = self._release_identity()
        if target.exists():
            try:
                found = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError("worker state release marker is unreadable") from exc
            if found != expected:
                raise ValueError("worker state belongs to a different core release")
            return
        if (any(directory.glob("run_*.json")) or any(directory.glob("idempotency*.json"))
                or any((directory / name).exists() for name in
                       ("memory.json", "performance.json", "ratings.v1.json"))):
            raise ValueError("legacy worker state requires a separate release namespace")
        try:
            with target.open("x", encoding="utf-8") as handle:
                json.dump(expected, handle, sort_keys=True, allow_nan=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError:
            if json.loads(target.read_text(encoding="utf-8")) != expected:
                raise ValueError("worker state belongs to a different core release") from None

    def _validate_run_release(self, state: Any) -> None:
        context = state.context if isinstance(state, PortableRunState) else state.caller_context
        if context.get("_worker_release") != self._release_identity():
            raise ValueError("run state is not bound to this exact worker release")

    async def session_complete(self, *, cli: str, model: str, system: str, messages: list[dict[str, Any]],
                               max_output_tokens: int, is_cancelled: Any = None) -> dict[str, Any]:
        """A swarm-council reply through this worker's subscription-CLI seats (see SessionSeatPlan)."""
        if self.session_seats is None:
            raise LookupError("subscription-CLI session seats are not enabled on this worker")
        return await self.session_seats.council_complete(
            self.providers, cli=cli, model=model, system=system, messages=messages,
            max_output_tokens=max_output_tokens, is_cancelled=is_cancelled,
        )

    @property
    def metadata(self) -> dict[str, Any]:
        session = {"session_seats": self.session_seats.describe()} if self.session_seats else {}
        return {
            **session,
            "profile": CORE_PROFILE,
            "historical_parity": HISTORICAL_PARITY,
            "core_version": CORE_VERSION,
            "core_sha": CORE_SHA,
            "provider_mode": self.provider_mode,
            "runtime": self.runtime,
            "configured_seat_count": len(self.registry.seats),
            "seat_distinct_models": len({seat.model for seat in self.registry.seats}),
            "seat_model_families": len(
                {seat.provider_family or seat.provider for seat in self.registry.seats}
            ),
            "fleet_roster_age_hours": (
                round(self.fleet_roster.age_seconds() / 3600, 2) if self.fleet_roster else None
            ),
            "trinity_backups": (
                [lane["ref"] for lane in self.fleet_roster.judge_backups()] if self.fleet_roster else []
            ),
            "trinity_separate": True,
            "routing_policy": self.routing_policy,
            "routing_max_seats": self.routing_max_seats,
            "supported_routing_policies": sorted(SUPPORTED_ROUTING_POLICIES),
            "performance_persistence": True,
            "explicit_fallback_configured": self.explicit_fallback_configured,
            "claim_topology": True,
            "coverage_telemetry": True,
            "execution_receipts": True,
            "guild_count": len(self.guilds.guilds),
            "model_jobs_configured": len(self.seat_jobs.seats),
            "ratings_persistence": True,
            "buildoff_enabled": self.buildoff_policy is not None,
            "worker_state_namespace": "v06",
            "capability_profile": self.capabilities.profile,
            "capability_mode": self.capabilities.mode,
            "selected_capability_ids": self.capabilities.selected_ids,
        }

    async def health_metadata(self) -> dict[str, Any]:
        report = await build_preflight_report(
            self.registry,
            self.providers,
            self.costs,
            runtime="fake" if self.provider_mode == "deterministic_test" else "live",
        )
        ready = report.planner_ready and bool(report.ready_swarm_seats) and bool(
            report.ready_trinity_seats
        )
        capability_preflight = await self.capabilities.preflight()
        capability_states = capability_preflight["capabilities"]
        capability_degraded = [
            item["capability_id"]
            for item in capability_states
            if item["status"] != "ready"
        ]
        return {
            **self.metadata,
            "ready": ready,
            "planner_ready": report.planner_ready,
            "ready_swarm_seats": len(report.ready_swarm_seats),
            "ready_trinity_seats": len(report.ready_trinity_seats),
            "capability_ready": not capability_degraded,
            "ready_capability_count": len(capability_states) - len(capability_degraded),
            "degraded_capability_ids": capability_degraded,
            "capability_preflight": capability_preflight,
            "credential_values_exposed": False,
        }

    def create_state(
        self,
        objective: str,
        context: dict[str, Any],
        budget: Any,
    ) -> PortableRunState:
        reject_secret_inputs(context)
        if "_worker_release" in context:
            raise ValueError("worker release binding is reserved for the host")
        return PortableRunState(
            run_id="run_" + uuid.uuid4().hex,
            objective=objective,
            context={**context, "_worker_release": self._release_identity()},
            budget=budget,
        )

    @staticmethod
    def _positive_int(value: Any, fallback: int, ceiling: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = fallback
        return min(max(1, parsed), ceiling)

    @staticmethod
    def _positive_float(value: Any, fallback: float, ceiling: float) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            parsed = fallback
        return min(max(0.001, parsed), ceiling)

    def _policy(self, budget: Any) -> BudgetPolicy:
        return BudgetPolicy(
            max_calls=self._positive_int(getattr(budget, "max_calls", None), 120, 120),
            max_input_tokens=self._positive_int(
                os.environ.get("MAXIMALIST_MAX_INPUT_TOKENS"), 500_000, 1_000_000
            ),
            max_output_tokens=self._positive_int(
                os.environ.get("MAXIMALIST_MAX_OUTPUT_TOKENS"), 100_000, 500_000
            ),
            max_estimated_cost_usd=min(
                max(0.0, float(getattr(budget, "max_cost_usd", 5.0))), 5.0
            ),
            max_output_tokens_per_call=self._positive_int(
                os.environ.get("MAXIMALIST_MAX_OUTPUT_PER_CALL"), 1024, 4096
            ),
            deadline_seconds=self._positive_float(
                getattr(budget, "max_wall_s", None), 1_200.0, 4_800.0
            ),
            request_timeout_seconds=self._positive_float(
                os.environ.get("MAXIMALIST_REQUEST_TIMEOUT_SECONDS"), 180.0, 900.0
            ),
            retry_limit=0,
            default_provider_concurrency=self._positive_int(
                os.environ.get("MAXIMALIST_PROVIDER_CONCURRENCY"), 1, 4
            ),
            provider_concurrency=(
                {
                    "fleet_gate": self._positive_int(os.environ.get("MAXIMALIST_FLEET_CONCURRENCY"), 8, 16),
                    **(self.session_seats.provider_concurrency() if self.session_seats else {}),
                }
                if self.runtime == "fleet_live"
                else {}
            ),
            require_pricing=self.provider_mode != "deterministic_test",
        )

    def _engine(self, policy: BudgetPolicy) -> FusionEngine:
        return FusionEngine(
            providers=self.providers,
            memory=self.memory,
            registry=self.registry,
            state_store=self.state_store,
            max_fusion_passes=3,
            max_concurrency=10,
            provider_mode=self.provider_mode,
            budget_policy=policy,
            cost_table=self.costs,
            capabilities=self.capabilities,
            performance=self.performance,
            guilds=self.guilds,
            seat_jobs=self.seat_jobs,
            specialty_router=SpecialtyRouter(profiles=self.model_job_profiles),
            ratings_store=self.ratings,
            buildoff_policy=self.buildoff_policy,
        )

    async def drive_state(self, state: PortableRunState) -> PortableResult:
        self._validate_run_release(state)
        eligible_seat_ids = None
        if self.provider_mode == "live" and self.routing_policy != "full_40":
            report = await build_preflight_report(
                self.registry,
                self.providers,
                self.costs,
                runtime="live",
            )
            if not report.planner_ready or not report.ready_trinity_seats:
                raise RuntimeError(
                    "adaptive live routing requires a ready planner and at least one Trinity seat"
                )
            eligible_seat_ids = report.ready_swarm_seats
        result = await self._engine(self._policy(state.budget)).run(
            state.objective,
            state.context,
            run_id=state.run_id,
            execution_mode=(
                f"deterministic_{self.routing_policy}"
                if self.provider_mode == "deterministic_test"
                else f"{self.routing_policy}_live"
            ),
            routing_policy=self.routing_policy,
            routing_max_seats=self.routing_max_seats,
            eligible_seat_ids=eligible_seat_ids,
        )
        return PortableResult(result)

    async def resume(self, run_id: str) -> PortableResult:
        self._validate_run_release(self.state_store.load(run_id))
        default_budget = type(
            "ResumeBudget",
            (),
            {"max_calls": 120, "max_cost_usd": 5.0, "max_wall_s": 4_800.0},
        )()
        result = await self._engine(self._policy(default_budget)).resume(run_id)
        return PortableResult(result)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        if not self.state_store.exists(run_id):
            return None
        state = self.state_store.load(run_id)
        self._validate_run_release(state)
        result = PortableResult(state.result).model_dump(mode="json") if state.result else None
        done = result is not None or state.status in {
            "cancelled",
            "blocked_budget",
            "blocked_deadline",
            "blocked_uncertain",
        }
        error = None if state.status in {"running", "completed"} else state.status
        return {
            "run_id": run_id,
            "phase": "done" if result is not None else state.last_completed_phase,
            "done": done,
            "result": result,
            "error": error,
        }


def _build_portable_engine(cfg: dict[str, Any]) -> PortableCoreEngine:
    del cfg
    runtime = os.environ.get("MAXIMALIST_RUNTIME", "").strip()
    if not runtime:
        raise RuntimeError(
            "MAXIMALIST_RUNTIME is required for reconstructed_v05; choose anvil_live, fleet_live or deterministic_test"
        )
    state_dir = os.environ.get("MAXIMALIST_STATE_DIR", "runtime/maximalist-reconstructed-v06")
    memory_file = os.environ.get("MAXIMALIST_MEMORY_FILE", "").strip() or None
    performance_file = os.environ.get("MAXIMALIST_PERFORMANCE_FILE", "").strip() or None
    return PortableCoreEngine(
        runtime=runtime,
        state_dir=state_dir,
        memory_file=memory_file,
        performance_file=performance_file,
    )


register_profile("reconstructed_v05", _build_portable_engine)
register_profile("reconstructed_v06", _build_portable_engine)
