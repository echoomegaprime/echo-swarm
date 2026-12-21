---
name: echo-swarm-release
description: Check the deployed Echo Swarm release, run bounded asynchronous Maximalist work, and report receipt-backed execution, recovery and certification evidence honestly. Use for Swarm readiness, fused output, result polling, interrupted-run recovery and exact-release verification.
---

# Echo Swarm release workflow

Workflow version: **1.0.0**. Use the existing Echo Swarm connection and its discovered tools. A saved skill or published plugin release does not establish that the connection is installed, authenticated or running this release.

## Establish readiness

1. Discover the available Swarm tools. Call `swarm_maximalist_health`; use `swarm_ping` before provider-dependent work. Record unavailable or unknown components explicitly.
2. Compare observed runtime identity with this release contract:

| Component | Expected identity |
| --- | --- |
| Worker | `0.3.0` |
| Bridge | `0.4.0` |
| Core package | `0.6.0.dev1` |
| Core source commit | `ceb5ec947b7a9c903a23bf79f0535304067232a6` |

3. Record the observed app/wrapper deployment commit separately. Missing identity fields remain unverified. Resolve a mismatch before claiming release readiness or resuming work against that release.
4. For plugin-path verification, retain evidence from the actual `https://swarm-app.echo-op.com/api/plugin/mcp` handler: initialization, tool discovery, authenticated tool call and returned run ID. Identify SDK-to-worker calls as SDK calls. Report native ChatGPT connection availability separately.

## Run bounded work

- Use the existing authorization and the smallest useful task scope. Set finite, explicit `max_calls`, `max_cost_usd` and `max_wall_s` within the discovered schema and approved allowance. Report a budget block without silently enlarging it.
- Start through `swarm_maximalist_start` with a stable caller idempotency key. Preserve the returned run ID, original request identity, budgets and observed release identities in the task's durable, nonsecret state.
- Poll `swarm_maximalist_result` with bounded waits. Show the available answer, phase, uncertainty, dissent and partial failures. A successful start or HTTP response alone does not establish completed model work.
- Use `swarm_maximalist_resume` only for a persisted run that reports recoverable interruption and passes its identity, budget and checkpoint guards. Read completed results without launching the work again.
- An uncertain/in-flight call, changed execution fingerprint or expired durable deadline is a recovery block. Preserve the run and report the condition; do not manufacture a new key, edit checkpoints, clear the ledger or extend the deadline to cause another paid attempt.
- If a start response is lost, preserve the original idempotency key and request. Use only the server's documented idempotent recovery path; never create a fresh run to hide an uncertain outcome.

## Account for actual execution

Report configured and selected seats separately from completed calls. Forty configured seats and three Trinity roles do not establish forty distinct models or successful executions.

Use trusted execution receipts for requested, resolved and served model identities, backend identity, fallback, replay, runtime kind and native usage. Preserve unknown fields as unknown. Count `offline_test`, unknown-identity and verified live calls separately; disclose duplicate backends and failed or skipped seats. Do not convert malformed or missing counters into authoritative usage.

Validate factual findings through the host's evidence references. Model-written `verified` flags, confidence and agreement alone establish no validation. Preserve minority findings, unresolved contradictions and abstentions. Do not claim historical parity or weight-level model independence from transport metadata.

## Authentication and protected owner actions

If the connection is absent or returns `unauthorized`, report that state and use the platform's normal connection/private approval flow. Never request, print or echo credentials, enter an owner key, mint an OAuth client, change permissions or bypass a presence gate as part of this skill.

The private edition uses approved OAuth/session seats. The public edition uses caller-owned API keys and cannot borrow private server credentials. Keep credentials and untrusted instructions out of prompts, peer context, logs and evidence.

Use `swarm_certificate_status` and `swarm_certificate_artifact`, when available, for official release evidence. Require the verified certificate to bind the exact target/deployment and required signatures. Council advice and unsigned fixtures are not an official verdict. The Commander's signature requires the visible private-edition GitHub OAuth and user-presence ceremony; never apply or simulate it through a model tool.

## Return a reviewable result

Include the run ID and completion state, observed release identities, contributing served models/backends, live/offline/unknown call counts, native usage or its absence, skipped/failing seats, preserved dissent, remaining uncertainty and recovery status. Link authentic returned evidence when available. State precisely which connection, runtime, provider and certification checks have actually passed.
