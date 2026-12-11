#!/usr/bin/env python3
"""Exercise contradiction and minority-dissent preservation in the deployed core."""

from __future__ import annotations

import json

from maximalist_reconstructed.fusion import FusionEngine
from maximalist_reconstructed.models import HISTORICAL_PARITY, PROFILE_NAME, Finding


def finding(seat_id: str, stance: str, claim: str) -> Finding:
    return Finding(
        claim=claim,
        evidence=[f"bounded-evidence-{seat_id}"],
        confidence=0.9,
        novelty=0.4,
        importance=0.8,
        subproblem="runtime dissent negative control",
        source_refs=[f"probe:{seat_id}"],
        seat_id=seat_id,
        model="detector-negative-control",
        role="runtime-verifier",
        topic="E2E Dissent Probe",
        stance=stance,
        verified=True,
        phase="negative_control",
    )


def run_probe() -> dict[str, object]:
    findings = [
        finding("seat_01", "supports", "The bounded change should proceed."),
        finding("seat_02", "opposes", "The bounded change should not proceed."),
        finding("seat_03", "supports", "The bounded change should proceed with rollback."),
    ]
    engine = object.__new__(FusionEngine)
    contradictions, dissent = engine._detect_conflicts(findings)
    assert PROFILE_NAME == "MAXIMALIST_RECONSTRUCTED"
    assert HISTORICAL_PARITY is False
    assert len(contradictions) == 1
    assert contradictions[0].topic == "e2e dissent probe"
    assert contradictions[0].supporting_seats == ["seat_01", "seat_03"]
    assert contradictions[0].opposing_seats == ["seat_02"]
    assert all(item.contradicted for item in findings)
    assert len(dissent) == 1
    assert dissent[0].topic == "e2e dissent probe"
    assert dissent[0].dissenting_seats == ["seat_02"]
    assert dissent[0].majority_position == "supports"
    assert dissent[0].reason_rejected
    return {
        "schema_version": "echo.maximalist-reconstructed.dissent-runtime-probe.v1",
        "profile": PROFILE_NAME,
        "historical_parity": HISTORICAL_PARITY,
        "input_findings": len(findings),
        "contradictions": len(contradictions),
        "dissent_records": len(dissent),
        "minority_seats": len(dissent[0].dissenting_seats),
        "minority_preserved": True,
        "deterministic_negative_control": True,
    }


first = run_probe()
second = run_probe()
assert first == second
print(json.dumps(first, sort_keys=True, separators=(",", ":")))
print("MAXIMALIST_DISSENT_RUNTIME_PROBE_OK")
