"""Per-call context budget: memories and capability evidence ride on every one of the ~70 seat
calls, so the worker bounds them once at ingestion (recert run_9a46c6d0: 543,557 input tokens
against the 500,000 certification bound, with ~20K chars of memories + evidence per call)."""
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

from maximalist_reconstructed import CapabilityCatalog  # noqa: E402
from echo_fusion_worker import context_budget  # noqa: E402
from echo_fusion_worker.context_budget import (  # noqa: E402
    BoundedMemoryAdapter,
    bound_capability_catalog,
    capability_payload_chars,
    context_memory_records,
)
from echo_fusion_worker.portable_core import PortableCoreEngine  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(context_budget.MEMORY_RECORDS_ENV, raising=False)
    monkeypatch.delenv(context_budget.PAYLOAD_CHARS_ENV, raising=False)


def _memory_file(path: Path, count: int) -> Path:
    records = {
        f"run:{index}": {"id": f"run:{index}", "objective": "swarm certification journey",
                         "answer": "x" * 400, "confidence": 0.5, "major_findings": [], "dissent": [],
                         "unresolved": [], "profile": "MAXIMALIST_RECONSTRUCTED", "historical_parity": False}
        for index in range(count)
    }
    path.write_text(json.dumps({"version": 1, "records": records}), encoding="utf-8")
    return path


def test_memory_context_defaults_to_one_record(tmp_path: Path) -> None:
    adapter = BoundedMemoryAdapter(_memory_file(tmp_path / "memory.json", 3))
    assert len(asyncio.run(adapter.retrieve("swarm certification journey"))) == 1


def test_memory_context_records_follow_the_env_bound(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv(context_budget.MEMORY_RECORDS_ENV, "2")
    adapter = BoundedMemoryAdapter(_memory_file(tmp_path / "memory.json", 3))
    assert len(asyncio.run(adapter.retrieve("swarm certification journey", limit=20))) == 2
    monkeypatch.setenv(context_budget.MEMORY_RECORDS_ENV, "0")
    assert asyncio.run(adapter.retrieve("swarm certification journey")) == []


@pytest.mark.parametrize("raw, expected", [(None, 1), ("2", 2), ("9", 3), ("-1", 0), ("bad", 1)])
def test_memory_records_env_is_clamped(monkeypatch, raw, expected) -> None:
    if raw is not None:
        monkeypatch.setenv(context_budget.MEMORY_RECORDS_ENV, raw)
    assert context_memory_records() == expected


@pytest.mark.parametrize("raw, expected", [(None, 1500), ("900", 900), ("10", 256), ("99999", 12000), ("x", 1500)])
def test_capability_payload_env_is_clamped(monkeypatch, raw, expected) -> None:
    if raw is not None:
        monkeypatch.setenv(context_budget.PAYLOAD_CHARS_ENV, raw)
    assert capability_payload_chars() == expected


def test_capability_catalog_payload_bounds_are_lowered_never_raised() -> None:
    original = CapabilityCatalog.load()
    bounded = bound_capability_catalog(original, 2000)
    assert set(bounded.specs) == set(original.specs)
    assert bounded.profiles == original.profiles
    for capability_id, spec in bounded.specs.items():
        assert spec.max_payload_chars == min(original.specs[capability_id].max_payload_chars, 2000)
        assert spec.capability_id == original.specs[capability_id].capability_id
        assert spec.params == original.specs[capability_id].params


def test_engine_wires_the_bounded_memory_and_catalog(tmp_path: Path) -> None:
    engine = PortableCoreEngine(runtime="deterministic_test", state_dir=tmp_path)
    assert isinstance(engine.memory, BoundedMemoryAdapter)
    assert max(spec.max_payload_chars for spec in engine.capability_catalog.specs.values()) <= 1500
