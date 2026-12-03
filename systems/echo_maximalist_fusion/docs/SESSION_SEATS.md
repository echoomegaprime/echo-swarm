# Subscription-CLI session seats (`fleet_live`, opt-in)

By default every `fleet_live` seat is answered through `fleet_gate` (per-token API lanes). Setting
`MAXIMALIST_SESSION_SEATS` lets some of the 40 seats be answered by CLIs that are already logged in
on the worker host (Codex, Claude Code, Grok), which draw on a subscription instead of API tokens.

**Unset means off.** With the variable unset the seat list, the registered providers, the cost table,
the concurrency limits and the health metadata are the same as before this feature
(`tests/test_session_seats.py::test_opt_in_off_is_identical_to_the_layout_before_session_seats`).

**A run with it on needs a new certification.** The existing certificate covers the `fleet_gate`-only
layout. Session seats change which models answer, add subprocess execution on the worker host and add
a `session_seats` block to `/health`; none of that is covered by the current certificate or by the
Swarm-side health validation, which has not been tested against the new block.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `MAXIMALIST_SESSION_SEATS` | unset (off) | `1` / `default` seats `codex,claude,grok`. A list such as `codex,grok` seats exactly those. `gemini` is seated only when named. Only valid with `MAXIMALIST_RUNTIME=fleet_live`. |
| `MAXIMALIST_SESSION_SEATS_PER_CLI` | 4 (1-10) | Seats each CLI takes out of the 40. |
| `MAXIMALIST_SESSION_CONCURRENCY` | 2 (1-4) | Calls in flight per CLI. |
| `MAXIMALIST_SESSION_MODELS` | `codex=session-default;claude=sonnet;grok=grok-4.6,grok-4.5;gemini=session-default` | Models per CLI; a CLI's seats cycle through its list. `session-default` passes no model flag. |
| `MAXIMALIST_SESSION_TIMEOUT_SECONDS` | 420 | Per-call deadline; always kept 5 s inside `MAXIMALIST_REQUEST_TIMEOUT_SECONDS`. |
| `MAXIMALIST_SESSION_OUTPUT_TOKENS` | 2048 (0-4096) | Output envelope reserved per session call. `0` keeps the run's per-call cap. |

Trinity and planner seats stay on `fleet_gate`.

## What keeps one CLI from affecting the rest

- **One provider name per CLI** (`codex_session`, `claude_session`, `grok_session`, `gemini_session`).
  The core's circuit breaker (2 consecutive failures, 60 s) and its concurrency limit are keyed on the
  provider name, so a usage limit on Codex opens only the Codex circuit.
- **A failed session seat is recorded as failed.** No configured fallback (`MAXIMALIST_FALLBACK_CONFIG`)
  is applied to a session provider, so no other model answers in its place and `fallback_events` is
  not touched.
- **A CLI deadline, not a controller timeout.** The core treats its own timeout as an uncertain call
  and blocks the whole run; the session runner stops the CLI first and fails only that seat.
- **An oversized reply fails the seat.** The CLIs have no max-tokens flag, and the core aborts a run
  when a reply exceeds its reservation. Session seats reserve a wider envelope, ask for a short
  answer, and fail alone if the reply still does not fit.
- **Independence is by model family.** A Codex seat is grouped with `openai`, Claude with `anthropic`,
  Grok with `xai`, so a CLI seat is not counted as independent of a gate lane of the same family.

## Cost and metering

Session providers are entered in the cost table as free providers (zero marginal cost), the same way
the core's own `--session-provider` flag does it. No price is assigned. The ledger records each call
with a reserved cost of 0, the output tokens the CLI reported (Grok: estimated from the text), and no
input-token observation: a CLI reports the tokens of its own harness, which the run did not send.

Zero marginal cost is not unlimited. Each subscription has usage windows, and Claude session seats
draw on the same Max pool as the `anthropic` Trinity lanes.

## Gemini and Vertex AI billing

The Gemini CLI on these hosts may be configured for Vertex AI, which bills a cloud project per token.
Gemini is therefore never part of `1` / `default`. When it is named, every call first checks that
`~/.gemini/settings.json` selects the personal OAuth login (`oauth-personal`); with a Vertex or
API-key setting the seat is recorded as failed and the CLI is not started. Check the CLI's login
before naming it.

## Host requirements before turning it on

- Each CLI is logged in **with its subscription** for the service user. Zero cost in the ledger is
  only true for a subscription login; this code cannot tell an API-key login apart for Codex, Claude
  or Grok. Check `codex login status` ("Logged in using ChatGPT"), `claude auth status`
  (`authMethod` is not an API key) and `grok models` ("You are logged in with ...").
  On the worker host on 2026-12-02: Codex showed a ChatGPT login, Claude an OAuth token, and Grok
  was **not authenticated** and listed only `grok-4.6` and `grok-4.5`.
- `full_40` runs do not consult readiness probes. A CLI that is not logged in is not skipped: its
  first two seats are recorded as failed and its circuit then stays open.
- The CLIs run as child processes of the worker, inside its unit limits. `deploy/echo-fusion-worker.service`
  sets `MemoryMax=768M`; up to `2 x <CLIs>` CLI processes at once will not fit without a larger limit.
- API-key and gate credentials are removed from the CLI's environment, so a key in the worker's
  environment cannot switch a CLI to metered billing.
- Grok is started with `--permission-mode dontAsk`, `--sandbox strict`, web search and subagents off
  and its file and shell tools on the deny list. A reply from a run that reports the sandbox was not
  applied is refused. The tool names come from the Grok 1.0.96 guide and are not confirmed for
  1.0.77: before enabling, run one Grok seat on the host against a prompt that asks it to read a
  canary file and confirm it cannot. Codex and Claude use the flags of the core's own adapters.

## Not verified yet

- No live run has been made with this change. The flags were checked against `--help` on the worker
  host (codex 0.149.1, claude 2.1.280, gemini 0.49.0, grok 1.0.77); the Grok command line was run
  on Grok 1.0.96 on Windows only, where the sandbox profile is not enforced (so that reply would now
  be refused). The Codex and Claude command lines were not run at all.
- The tests ran on Windows. The Linux process-group termination path has not been executed.
- A session call cut off by the run deadline (not the per-call deadline) is still recorded by the core
  as uncertain.
- The breaker is per CLI, not per model: the models of one CLI share a circuit, because they share one
  subscription and one concurrency cap.
- Whether Codex and Claude replies fit the 2048-token envelope in practice (their reported output
  tokens include reasoning).
