"""Per-call context budget for the portable core.

Core 0.5.3 puts the retrieved memories and every completed capability payload into the structured
context of every seat call (``_base_context``): independent, retask, critique, Trinity and verify.
In the 2026-12-03 re-certification journey (run_9a46c6d0) that block was ~20K characters, about
5K tokens, on each of ~70 calls. That is most of the 543,557 input tokens against the 500,000
certification bound, and it pushed one Trinity judge past its 24K-token context window.
Offline replay of that run with these defaults projects ~410K input tokens for a fully
successful journey (~595K without them).

The core stays byte-identical (core_sha is certification-bound). The worker bounds both inputs
once, at ingestion, using the core's own mechanisms:

* memories: ``JsonFileMemoryAdapter.retrieve`` already ranks records by relevance and returns at
  most three. ``BoundedMemoryAdapter`` lowers that to ``MAXIMALIST_CONTEXT_MEMORY_RECORDS``
  (default 1, range 0..3). Memory writes are unchanged.
* capability evidence: each ``CapabilitySpec.max_payload_chars`` (default 12,000) is the bound the
  core applies, with its own redaction, ``truncated`` flag and payload hash.
  ``bound_capability_catalog`` lowers it to ``MAXIMALIST_CAPABILITY_PAYLOAD_CHARS`` (default 1,500,
  range 256..12,000). It never raises a bound.
"""
from __future__ import annotations

import dataclasses
import os
from typing import Any

from maximalist_reconstructed import CapabilityCatalog, JsonFileMemoryAdapter

MEMORY_RECORDS_ENV = "MAXIMALIST_CONTEXT_MEMORY_RECORDS"
PAYLOAD_CHARS_ENV = "MAXIMALIST_CAPABILITY_PAYLOAD_CHARS"
DEFAULT_MEMORY_RECORDS = 1
MAX_MEMORY_RECORDS = 3  # the core's MAX_RETRIEVED_MEMORY_RECORDS; this module only lowers it
DEFAULT_PAYLOAD_CHARS = 1500
MIN_PAYLOAD_CHARS = 256  # CapabilitySpec rejects bounds below 256
MAX_PAYLOAD_CHARS = 12_000  # the core's default per-capability bound


def _clamped_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)).strip())
    except ValueError:
        return default
    return min(max(value, low), high)


def context_memory_records() -> int:
    """How many retrieved memory records ride on each seat call (0..3, default 1)."""
    return _clamped_int(MEMORY_RECORDS_ENV, DEFAULT_MEMORY_RECORDS, 0, MAX_MEMORY_RECORDS)


def capability_payload_chars() -> int:
    """Per-capability payload bound in characters (256..12,000, default 1,500)."""
    return _clamped_int(PAYLOAD_CHARS_ENV, DEFAULT_PAYLOAD_CHARS, MIN_PAYLOAD_CHARS, MAX_PAYLOAD_CHARS)


class BoundedMemoryAdapter(JsonFileMemoryAdapter):
    """The core's JSON memory store, returning at most ``context_memory_records()`` records.

    The bound is read on every retrieval so an operator change takes effect without a rebuild.
    The core's relevance ranking decides which records are kept.
    """

    async def retrieve(self, objective: str, limit: int = 20) -> list[dict[str, Any]]:
        bound = min(max(0, limit), context_memory_records())
        if bound == 0:
            return []
        return await super().retrieve(objective, bound)


def bound_capability_catalog(catalog: CapabilityCatalog, max_chars: int | None = None) -> CapabilityCatalog:
    """Copy of ``catalog`` whose per-capability payload bounds are at most ``max_chars``."""
    limit = capability_payload_chars() if max_chars is None else max_chars
    limit = min(max(int(limit), MIN_PAYLOAD_CHARS), MAX_PAYLOAD_CHARS)
    specs = {
        capability_id: dataclasses.replace(spec, max_payload_chars=min(spec.max_payload_chars, limit))
        for capability_id, spec in catalog.specs.items()
    }
    return dataclasses.replace(catalog, specs=specs)
