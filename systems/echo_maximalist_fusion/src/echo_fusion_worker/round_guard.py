"""Worker safeguards for the pinned 0.5.3 fusion core. No provider calls during admission."""
from __future__ import annotations

import json
import logging
from contextvars import ContextVar

from maximalist_reconstructed.control import BudgetExceeded, ExecutionLedger, estimate_tokens
from maximalist_reconstructed.fusion import FusionEngine
from maximalist_reconstructed.providers import ProviderError, ProviderRequest

LOG = logging.getLogger(__name__)
# Provider registries are shared. The ledger follows only this asynchronous call tree,
# and its normal checkpoint includes both failed attempts and the successful backup.
active_ledger: ContextVar[ExecutionLedger | None] = ContextVar("fleet_ledger", default=None)


class LaneUnavailable(ProviderError):
    """A definitive quota/transport failure, persisted by type in the call ledger."""


class _KeepCandidate(Exception):
    pass


def judge_timeout(prompt: str) -> float:
    # A 40k-token packet gets 280s. The controller still enforces the operator's
    # request ceiling and remaining wall deadline, even for very large packets.
    return min(600.0, 120.0 + estimate_tokens(prompt) / 250)


class FleetFusionEngine(FusionEngine):
    async def _call(self, state, seat, **kwargs):
        token = active_ledger.set(state.execution_ledger)
        try:
            return await super()._call(state, seat, **kwargs)
        finally:
            active_ledger.reset(token)

    def _fits_next_pass(self, state, fusion_pass: int) -> bool:
        """Quote the selected chairs together, including resolved provider output floors."""
        ledger, policy = state.execution_ledger, state.budget_policy
        if ledger.budget_exceeded_reason:
            raise BudgetExceeded(ledger.budget_exceeded_reason)
        self._controller_for(state).assert_resume_safe()
        # Same bounded evidence windows as FusionEngine._trinity_fuse at core 0.5.3.
        packet = {
            **self._base_context(state),
            "phase": "trinity",
            "fusion_pass": fusion_pass,
            "ranked_findings": [item.to_dict() for item in state.ranked[:20]],
            "contradictions": [item.to_dict() for item in state.contradictions[:20]],
            "dissent": [item.to_dict() for item in state.dissent[:20]],
            "previous_candidate": state.candidate.to_dict(),
            "visible_findings": [item.finding.to_dict() for item in state.ranked[:20]],
        }
        data = json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        calls = ledger.calls_started
        inputs = max(ledger.input_tokens_reserved, ledger.input_tokens_observed)
        outputs = max(ledger.output_tokens_reserved, ledger.output_tokens_observed)
        cost = ledger.estimated_cost_usd_reserved
        for seat in self.registry.trinity:
            if seat.id not in state.selected_trinity_ids:
                continue
            request = ProviderRequest(provider=seat.provider, seat_id=seat.id, model=seat.model,
                                      role=seat.role, prompt=data, context=packet, phase="trinity",
                                      max_output_tokens=policy.max_output_tokens_per_call)
            choices = self.providers.run_targets(request, ledger)
            if not choices:
                continue
            target = choices[0]
            _, resolved = self.providers.prepare(request, provider=target.provider, model=target.model)
            # Include the chair instruction, wire delimiter and gate JSON reminder.
            tokens = estimate_tokens(data + seat.id + seat.role) + 512
            price = self.cost_table.estimate(resolved.provider, resolved.model, tokens, resolved.max_output_tokens)
            if price is None and policy.require_pricing:
                raise BudgetExceeded("missing price for next Trinity chair")
            calls += 1
            inputs += tokens
            outputs += resolved.max_output_tokens
            cost += price or 0.0
        LOG.debug("Trinity admission", extra={"fusion_pass": fusion_pass, "calls": calls,
                                              "input_tokens": inputs, "output_tokens": outputs,
                                              "estimated_usd": cost})
        return (ledger.calls_started < calls <= policy.max_calls and inputs <= policy.max_input_tokens
                and outputs <= policy.max_output_tokens and cost <= policy.max_estimated_cost_usd + 1e-9)

    async def _trinity_fuse(self, state, *, fusion_pass):
        if state.candidate is not None and state.fusion_passes and not self._fits_next_pass(state, fusion_pass):
            raise _KeepCandidate
        return await super()._trinity_fuse(state, fusion_pass=fusion_pass)

    async def _recursive_fusion(self, state, *, pause_after):
        try:
            return await super()._recursive_fusion(state, pause_after=pause_after)
        except (_KeepCandidate, BudgetExceeded) as exc:
            ledger = state.execution_ledger
            # Unexpected backups or verification calls can exhaust a reservation after
            # admission. Never mask unknown pricing, actual overruns or uncertain calls.
            if (not state.fusion_passes or state.candidate is None or ledger.budget_exceeded_reason
                    or ledger.replay_blocking_calls or (isinstance(exc, BudgetExceeded)
                    and not (str(exc).startswith("maximum ") and str(exc).endswith(" budget exhausted")))):
                raise
            controller = self._controller_for(state)
            controller._check_cancellation()
            controller._remaining_deadline()
            LOG.info("Trinity kept prior candidate", extra={"event": "fusion_budget_stop",
                     "completed_passes": state.fusion_passes, "reason": type(exc).__name__})
            self._checkpoint(state, "fusion_pass", pause_after)
