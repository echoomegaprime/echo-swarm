# Per-call context budget and the Trinity window floor

The portable core (0.5.3, `core_sha de84ad35`) sends the same base context with every seat call: the
objective, the retrieved memories and every completed capability payload (`_base_context`). A
40-seat journey makes about 70 calls, so whatever that block holds is paid about 70 times.

## What happened (re-certification, 2026-12-03)

Journey `run_9a46c6d0548b4bc1a36f7a3bd4e27799` failed five observer checks from three failed calls
and the input bound:

| Failure | Cause |
|---|---|
| `journey_input_token_bound` | 543,557 input tokens against 500,000. About 20K characters of memories (3 records, 9.1K) and capability evidence (10.5K) rode on every call. |
| Trinity judge B, passes 2 and 3 | HTTP 413 from Workers AI: a ~23.2K-token Trinity prompt plus the 2048-token output floor exceeded `@cf/meta/llama-3.3-70b-instruct-fp8-fast`'s 24,000-token window. The gate catalog lists that lane at 32,768. |
| seat_35 | `xai::grok-4.7` read timeout (3 gate attempts of 60 s; p95 over 7 days was 50.6 s). Handled by the fleet quarantine policy, not by this code. |

`journey_successful_seats`, `journey_calls_failed`, `journey_call_receipts_all_completed` and
`journey_provider_ledger` count the same three failed calls.

## The fix (worker only; the core is unchanged)

`echo_fusion_worker.context_budget` bounds both inputs once, at ingestion, using the core's own
mechanisms:

| Setting | Default | Range | Effect |
|---|---|---|---|
| `MAXIMALIST_CONTEXT_MEMORY_RECORDS` | 1 | 0..3 | How many relevance-ranked memory records ride on each call. Memory writes are unchanged. |
| `MAXIMALIST_CAPABILITY_PAYLOAD_CHARS` | 1500 | 256..12000 | Lowers each capability's `max_payload_chars`; the core truncates, sets `truncated`, and hashes the bounded payload. It never raises a bound. |

Offline replay of `run_9a46c6d0` with the defaults projects about 410K input tokens for a fully
successful journey (about 595K without them), using ~3.85 characters per token calibrated from
seat_35's gate-reported prompt.

`fleet_lanes.select_trinity_and_planner` no longer seats an unpinned Trinity judge whose catalog
context window is known and below `MAXIMALIST_FLEET_TRINITY_MIN_CONTEXT` (default 65,536 tokens).
Lanes with no catalog window are not excluded. Pins remain Commander overrides. The roster now
records each lane's `context_window`, so the floor applies from the next roster build; a
`reselect` of an older roster without the field keeps its existing judges.

## Verify

```bash
python -m pytest -q systems/echo_maximalist_fusion/tests/test_context_budget.py \
  systems/echo_maximalist_fusion/tests/test_fleet_lanes.py
```

After deploying, rebuild the roster (`systemctl start echo-maximalist-fleet-roster.service`) and
check that `trinity` in `/var/lib/echo/maximalist-fleet/roster.json` holds no lane whose
`context_window` is below the floor.
