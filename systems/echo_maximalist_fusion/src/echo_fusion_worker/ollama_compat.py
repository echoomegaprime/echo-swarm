"""Preserve deployed Ollama resource/schema bounds around the reviewed core.

The retained v0.5.3 wheel supplied the Trinity schema and 2K..32K context
policy. The v0.6 adapter owns transport receipts and strict native usage.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from maximalist_reconstructed.providers import AnvilOllamaAdapter, ProviderCompletion, ProviderError, ProviderRequest


_TRINITY_CANDIDATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "minLength": 1},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "supported_claims": {"type": "array", "items": {"type": "string"}},
        "weak_claims": {"type": "array", "items": {"type": "string"}},
        "unresolved": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["answer", "confidence", "supported_claims", "weak_claims", "unresolved"],
    "additionalProperties": False,
}


def _bounded_context() -> int:
    raw = os.environ.get("ANVIL_OLLAMA_NUM_CTX", "").strip()
    try:
        value = int(raw) if raw else 32768
    except ValueError as exc:
        raise ValueError("ANVIL_OLLAMA_NUM_CTX must be an integer") from exc
    if not 2048 <= value <= 32768:
        raise ValueError("ANVIL_OLLAMA_NUM_CTX must be between 2048 and 32768")
    return value


@dataclass(slots=True)
class _PhaseBoundTransport:
    inner: Any
    phase: str
    num_ctx: int

    async def post(self, url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        body = dict(payload)
        options = dict(body.get("options") or {})
        options["num_ctx"] = self.num_ctx
        if self.phase == "trinity":
            options["temperature"] = 0
            body["format"] = _TRINITY_CANDIDATE_SCHEMA
        body["options"] = options
        try:
            return await self.inner.post(url, body, headers)
        except ProviderError as exc:
            if exc.status_code in {408, 504}:
                # A POST deadline does not prove that remote generation stopped.
                # The core ledger must retain uncertainty rather than retry it.
                raise TimeoutError("Ollama deadline elapsed; remote completion is uncertain") from None
            raise


@dataclass(slots=True)
class BoundedAnvilOllamaAdapter(AnvilOllamaAdapter):
    num_ctx: int = field(default_factory=_bounded_context)

    def __post_init__(self) -> None:
        AnvilOllamaAdapter.__post_init__(self)
        if type(self.num_ctx) is not int or not 2048 <= self.num_ctx <= 32768:
            raise ValueError("ANVIL Ollama num_ctx must be an integer between 2048 and 32768")

    async def complete(self, request: ProviderRequest) -> ProviderCompletion:
        # Per-call wrapping avoids mutating shared transport state during fan-out.
        adapter = AnvilOllamaAdapter(
            base_url=self.base_url,
            transport=_PhaseBoundTransport(self.transport, request.phase, self.num_ctx),
        )
        return await adapter.complete(request)
