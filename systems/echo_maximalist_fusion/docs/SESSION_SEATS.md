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
| `MAXIMALIST_SESSION_MODELS` | `codex=session-default;claude=sonnet;grok=grok-4.7-build-fast,grok-4.6;gemini=session-default` | Models per CLI; a CLI's seats cycle through its list. `session-default` passes no model flag. |
| `MAXIMALIST_SESSION_TIMEOUT_SECONDS` | 420 | Per-call deadline; always kept 5 s inside `MAXIMALIST_REQUEST_TIMEOUT_SECONDS`. |
| `MAXIMALIST_SESSION_OUTPUT_TOKENS` | 2048 (0-4096) | Output envelope reserved per session call. `0` keeps the run's per-call cap. |
| `MAXIMALIST_SESSION_<CLI>_BIN` | the CLI name on `PATH` | Absolute path of that CLI's executable, e.g. `MAXIMALIST_SESSION_GROK_BIN`. |
| `MAXIMALIST_SESSION_<CLI>_HOME` | unset | Absolute path of that CLI's own login directory, passed to it as `CODEX_HOME`, `CLAUDE_CONFIG_DIR` or `GROK_HOME`. |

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

## Child environment (allowlist)

A CLI child gets only the operating-system basics (`PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`,
`LC_*`, `TERM`, `TZ`, temp dirs, `XDG_*`, CA bundles, proxies, and the Windows process basics) plus its
own login variables: `CODEX_HOME` for Codex, `CLAUDE_CONFIG_DIR` and `CLAUDE_CODE_OAUTH_TOKEN` for
Claude, `GROK_HOME` for Grok. Nothing else the worker holds reaches it: not `FUSION_GATE_BASE`,
`FUSION_SOVEREIGN_KEY_FILE`, `MAXIMALIST_*`, nor any API key. The credential denylist is applied on
top, so an allowlisted name can never carry a metered or gate credential. Each CLI has its own runner,
so one CLI's login variable never reaches another CLI.

On Linux the CLI starts through `sh -c 'echo 500 > /proc/self/oom_score_adj; exec "$@"'`, so the CLI and
everything it forks are the OOM killer's first choice inside the worker's cgroup.

## Turning it on (FORGE)

Install `deploy/session-seats.conf` as
`/etc/systemd/system/echo-fusion-worker-v05.service.d/30-session-seats.conf`, then `daemon-reload` and
restart the worker. It sets `MAXIMALIST_SESSION_SEATS=codex,grok`, the fleet's Grok binary and login
directory, `MemoryHigh=2G`, `MemoryMax=3G` and `OOMPolicy=continue`. Remove it to turn seats off.
A worker with seats on is outside the current certificate (see the top of this page).

Host state on 2026-12-03:

- **Codex:** ChatGPT login for `forge`; answers.
- **Grok:** the fleet uses its own Grok 1.0.96 at `/home/forge/.local/opt/grok-cli/1.0.96/grok` with
  the login directory `/home/forge/.grok-swarm` (signed in with grok.com; lists `grok-4.7`,
  `grok-4.7-build-fast`, `grok-4.6`, `grok-4.5`). The `grok` on `PATH` is Prime's 1.0.77 wrapper with
  a signed-out home; do not point seats at it.
- **Claude: not usable.** Every Claude Code subscription login on FORGE (the `~/.claude` credentials and
  the setup-token in `~/.config/echo-prime/claude-oauth.env`) gets HTTP 403
  `oauth_not_allowed_for_organization` ("Your organization has disabled Claude subscription access for
  Claude Code"). `claude auth status` still reports logged in. Leave `claude` out until `claude -p`
  answers as `forge`.
- `full_40` runs do not consult readiness probes. A CLI that is not logged in is not skipped: its first
  two seats are recorded as failed and its circuit then stays open.
- Zero cost in the ledger is only true for a subscription login; this code cannot tell an API-key login
  apart for Codex, Claude or Grok.

## Verified live on FORGE (2026-12-03)

Staging worker on port 8362 (separate state directory, idempotency, memory and performance files;
release `d2bed4ad` + this branch; `MemoryHigh=2G`, `MemoryMax=3G`, `OOMPolicy=continue`), one `full_40`
run `run_171bd4a86f7e4abb9b4593000f5d2b13`:

- The run completed in 331 s: 40/40 seats selected, 25 answered, no uncertain calls, no fallback events,
  $0.74 estimated gate cost. Codex 4/4 seats answered (10-12 s each), Grok 4/4 (23-71 s). The 15 failed
  seats were all `fleet_gate` lanes (empty replies, then the gate circuit), as in the production runs
  that day (16-17/40 answered).
- Worker memory peak 461 MB in the run; 700 MB in a burst of six concurrent calls.
- `/proc/<pid>/environ` of every CLI process (codex, node, grok, bwrap) held only OS variables and that
  CLI's own login variable; every CLI process had `oom_score_adj` 500.
- Canary: a file outside the working directory, asked to be printed. Codex replied `CANNOT`. Grok
  attempted a shell read, which `--permission-mode dontAsk` refused; the token never appeared.
- The Swarm's health check: every field it validates is identical to the production worker; the only
  addition is `session_seats`, which its output schema accepts.
- `tests/test_session_seats.py` passed on Linux (FORGE), including process-group termination and the
  OOM score checks.

## Not verified yet

- Claude seats (blocked by the 403 above).
- A session call cut off by the run deadline (not the per-call deadline) is still recorded by the core
  as uncertain.
- The breaker is per CLI, not per model: the models of one CLI share a circuit, because they share one
  subscription and one concurrency cap.
- `seats_fingerprint` in `/health` hashes `config/seats.yaml`, not the live `fleet_live` roster, so it
  does not change when session seats are on (true before this feature too). The `session_seats` block
  is the marker.
