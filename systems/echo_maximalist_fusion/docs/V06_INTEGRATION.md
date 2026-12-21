# Maximalist v0.6 worker, bridge and plugin integration

The worker 0.3.0, bridge 0.4.0 and chat adapter pin core 0.6.0.dev1 at `ceb5ec947b7a9c903a23bf79f0535304067232a6`. The worker source starts from deployed Echo Swarm `2ae3e698e2ae0dd1d18d21764f5e21689f841c78`, with the exact later session implementation, tests and non-secret deployed drop-in preserved. The four additive default-branch commits are reconciled independently. The bridge starts from deployed `e8e58c650848b1cd4fd6f0cd8be2b7a469b44653`; its isolated subtree is added to current master without replacing unrelated systems.

## Runtime contract

The worker keeps `GET /health`, async `POST /run`, `GET /runs/{run_id}`, `POST /resume`, and the existing session council endpoint. The SDK bridge keeps `echo.fusion.maximalist.health`, `.capabilities`, `.start`, `.result`, `.resume`; the plugin keeps its four `swarm_maximalist_*` tools and authenticated `/api/plugin/mcp` route. Provider OAuth/session handling, Telegram consent, loopback restrictions and broker custody remain governed by the existing host.

Seven guilds, all forty configured model-job bindings, explicit declared role/domain priors, persistent ratings and bounded build-offs are supplied by the worker factory. These priors are not measured claims of model superiority. The bridge and plugin require execution receipts and recompute completed, offline, unknown and transport-verified model/backend counts. `models_used` contains only verified served names. The chat renderer preserves up to the full 120-call receipt budget and labels selected/completed seats separately from models.

## State and failure handling

Set `FUSION_PROFILE=reconstructed_v06`, choose an existing supported `MAXIMALIST_RUNTIME`, and select a fresh `MAXIMALIST_STATE_DIR`. Keep `MAXIMALIST_MEMORY_FILE`, `MAXIMALIST_PERFORMANCE_FILE` and `MAXIMALIST_IDEMPOTENCY_FILE` inside it; external paths are rejected before use. `ratings.v1.json` and `worker-release.v1.json` derive from that directory. The exact-release marker refuses unbound legacy run data or a different core SHA. Old results cannot be relabeled as this release. Do not copy v0.5 checkpoints into the new namespace.

The async request-bound idempotency mapping is preserved. Completed replays do not launch a new provider call. Session, gateway and Ollama POST deadlines remain uncertain outcomes and block automatic replay. Errors crossing the worker/registry boundary use fixed messages and typed classifications, not raw provider stderr. Native usage counters reject booleans, fractions and negative values; absent counters remain unknown and use bounded estimation.

## Canary, promotion and rollback

No source artifact alone authorizes production promotion. Use the existing admitted NodeDeploy manifest/plan/deploy route, exact-source hosted CodeQL, Certification Forge, Release Sentinel and the independent production E2E collector with its existing signer. A side-by-side canary uses operator-reserved loopback ports and a fresh state namespace; callers cannot set the worker origin or routing policy. Record exact wrapper Git SHAs, service source readback, health, real request, restart behavior and rollback before promotion. Keep the old worker, bridge, app artifacts, drop-ins and v0.5 state available for rollback; restore their exact version/pin set together through the same admitted release route.

For zero-dollar model inference, host-select `anvil_live`, disable session seats, retain the private ANVIL Ollama origin and request `{max_calls:120,max_cost_usd:0,max_wall_s:4800}` with a stable idempotency key. The registry maps forty positions to three configured local models and one backend. Health verifies model tags; only an actual response verifies a served model. A shorter host `canary` policy selects four seats and cannot satisfy a forty-seat production gate. The engine decides actual fusion passes from convergence and budget; never manufacture a third pass for certification.

Core dollar accounting does not constrain Copilot AI-credit charges outside that ledger. Do not use the production session mix as a zero-cost canary or invent provider prices. Capability grounding has its own bounded read-only call budget. Local/offline verification must remain distinct from a real provider run and signed production evidence.
