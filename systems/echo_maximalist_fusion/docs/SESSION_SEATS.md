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
| `MAXIMALIST_SESSION_SEATS` | unset (off) | `1` / `default` seats `codex,claude,grok`. A list such as `codex,grok` seats exactly those. `gemini` and `copilot` are seated only when named. Only valid with `MAXIMALIST_RUNTIME=fleet_live`. |
| `MAXIMALIST_SESSION_SEATS_PER_CLI` | 4 (1-10) | Seats each CLI takes out of the 40. |
| `MAXIMALIST_SESSION_CONCURRENCY` | 2 (1-4) | Calls in flight per CLI. |
| `MAXIMALIST_SESSION_MODELS` | `codex=session-default;claude=sonnet;grok=grok-4.7-build-fast,grok-4.6;gemini=session-default` | Models per CLI; a CLI's seats cycle through its list. `session-default` passes no model flag. |
| `MAXIMALIST_SESSION_TIMEOUT_SECONDS` | 420 | Per-call deadline; always kept 5 s inside `MAXIMALIST_REQUEST_TIMEOUT_SECONDS`. |
| `MAXIMALIST_SESSION_OUTPUT_TOKENS` | 2048 (0-8192) | Output envelope reserved per session call. `0` keeps the run's per-call cap. Claude Code counts hidden thinking here, so production reserves 6144; run seats are still asked for at most 512 words. |
| `MAXIMALIST_SESSION_<CLI>_BIN` | the CLI name on `PATH` | Absolute path of that CLI's executable, e.g. `MAXIMALIST_SESSION_GROK_BIN`. |
| `MAXIMALIST_SESSION_<CLI>_HOME` | unset | Absolute path of that CLI's own login directory, passed to it as `CODEX_HOME`, `CLAUDE_CONFIG_DIR` or `GROK_HOME`. |

Trinity and planner seats stay on `fleet_gate`.

## What keeps one CLI from affecting the rest

- **One provider name per CLI** (`codex_session`, `claude_session`, `grok_session`, `gemini_session`, `copilot_session`).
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

## Copilot CLI seats (AI credits)

`copilot` seats run GitHub Copilot CLI on the host's stored GitHub login (`COPILOT_HOME` is the only extra variable; `GH_TOKEN`, `GITHUB_TOKEN` and `COPILOT_GITHUB_TOKEN` never reach the child). Unlike the other CLIs, each call draws GitHub Copilot AI credits ($0.01 each); measured on 2026-12-05: about 0.1 credit for a short MAI Code 2 prompt, and up to about 6 credits for an earlier small probe. GitHub bills these; the run's $5 cap does not see them.

- Seats take the family of their model: `gemini-*` google, `mai-*` microsoft, `claude*` anthropic, `gpt*` openai, `grok*` xai.
- The prompt goes on stdin (no `-p`): seat prompts exceed Linux's 128 KiB single-argument limit.
- Lockdown: `--available-tools=report_intent` plus `--deny-tool=shell|write|url`, no custom instructions, no built-in MCP servers, no remote, no auto-update. An empty `--available-tools=` leaves every tool on: the FORGE canary read `../secret.txt` with it. A `tool.execution_start` for any tool other than the inert `report_intent` fails the seat.
- Each call names its `--session-id` and deletes that folder under `<COPILOT_HOME>/session-state/` afterwards (success or failure); the call's credit total (`session.shutdown` → `totalNanoAiu`, written only there, never to stdout) is read first and logged as `copilot.usage`.
- An answer from a different model than the one requested fails the seat (no silent model swap).
- Readiness is `copilot version` (no credits); a lost login fails the seat at call time.

## Gemini and Vertex AI billing

The Gemini CLI on these hosts may be configured for Vertex AI, which bills a cloud project per token.
Gemini is therefore never part of `1` / `default`. When it is named, every call first checks that
`~/.gemini/settings.json` selects the personal OAuth login (`oauth-personal`); with a Vertex or
API-key setting the seat is recorded as failed and the CLI is not started. Check the CLI's login
before naming it.

## Council calls (`POST /session/complete`)

The swarm app's council seats (GPT, Grok, and Claude or Gemini once their CLIs answer on FORGE) call the worker
instead of a metered provider API. The Commander's rule (2026-12-04): GPT, Claude, Gemini and Grok run on CLI
OAuth logins.

- Body: `{cli, model, system, messages: [{role: user|assistant, content}], max_output_tokens}` (64-8192).
- The call goes through the same registered session adapter as a run seat: same binary, login, child-environment
  allowlist, lockdown flags and deadline. The prompt is the system text plus the conversation in order; a
  council reply is prose, so the Trinity JSON instruction is not added.
- Length: `max_output_tokens` becomes a word hint ("Aim for under N words", about 3/4 of the tokens). The run
  seats' tight word cap does not apply, and the seat fails only above a 32,768-token envelope: a council call
  has no run budget to protect, and Codex may report reasoning tokens as output.
- `model` should be one of that CLI's seat models (`MAXIMALIST_SESSION_MODELS`) or its roster Trinity judges.
  Any other pick answers as the CLI's first seat model, with `model_fallback: true` and `requested_model`.
- One council call per CLI at a time, on a gate separate from run seats; with Gemini off the worst case is
  2 CLIs x (2 run + 1 council) processes, inside the memory sizing above. A caller waits at most 90 s for its
  turn, then gets `ok: false` "busy". A caller that disconnected while queued starts no CLI.
- 404: no session seats, or the CLI is not enabled. 400: malformed conversation. A CLI failure (usage limit,
  timeout, overrun), a busy seat or a gone caller is 200 with `ok: false`, so the council skips one seat.
- The worker binds 127.0.0.1; the only callers are the gate and the swarm app on the same host.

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

FORGE's worker runs a pinned release: the drop-ins `10-exact-release.conf` and `20-fleet-live.conf`
set `WorkingDirectory` and `PYTHONPATH` to `/home/forge/releases/maximalist-reconstructed-v053/d2bed4ad…`,
the last one to load wins, and that release has no `session_seats.py`. Installing the drop-in alone
restarts the certified worker with a bigger memory limit and **seats still off**. The order is:

1. Merge, then build a release directory from the merged commit (same layout as the existing
   releases) and repoint the pin in `20-fleet-live.conf`. Note: the live `d2bed4ad` tree's
   `fleet_lanes.py` is hand-patched (five `.bak-202609xx` files; its hash differs from commit
   `d2bed4ad`); it matches current master except master's later `vertex_generate` lane admission
   (#49854). A release from master therefore also changes which gate lanes the roster can seat.
2. Install `deploy/session-seats.conf` as
   `/etc/systemd/system/echo-fusion-worker-v05.service.d/30-session-seats.conf`. It sets
   `MAXIMALIST_SESSION_SEATS=codex,grok`, the fleet's Grok binary and login directory, the Codex
   0.173.0 binary (`MAXIMALIST_SESSION_CODEX_BIN`, needed for the GPT-6 Astra judge), the run output
   cap `MAXIMALIST_MAX_OUTPUT_TOKENS=150000`, `MemoryHigh=2G`, `MemoryMax=3G` and `OOMPolicy=continue`.
3. `daemon-reload`, restart the worker, and check that `/health` has a `session_seats` block.
4. Re-certify: a worker with seats on is outside the current certificate (see the top of this page).

Undo: remove the drop-in (and the repoint, if wanted), `daemon-reload`, restart.

Host state on 2026-12-03:

- **Codex:** ChatGPT login for `forge`; answers.
- **Grok:** the fleet uses its own Grok 1.0.96 at `/home/forge/.local/opt/grok-cli/1.0.96/grok` with
  the login directory `/home/forge/.grok-swarm` (signed in with grok.com; lists `grok-4.7`,
  `grok-4.7-build-fast`, `grok-4.6`, `grok-4.5`). The `grok` on `PATH` is Prime's 1.0.77 wrapper with
  a signed-out home; do not point seats at it.
- **Claude: not usable.** Every Claude Code subscription login on FORGE (the `~/.claude` credentials and
  the setup-token in `~/.config/echo-prime/claude-oauth.env`) gets HTTP 403
  `oauth_not_allowed_for_organization` ("Your organization has disabled Claude subscription access for
  Claude Code"). `claude auth status` still reports logged in. Which account those tokens belong to
  could not be read (the setup-token has no profile scope; the credentials file's access token is
  expired). The working Claude Code login on QUENCH is the owner's personal Max organization, so the
  FORGE tokens likely belong to a different organization. Leave `claude` out until `claude -p`
  answers as `forge`.
- `full_40` runs do not consult readiness probes. A CLI that is not logged in is not skipped: its first
  two seats are recorded as failed and its circuit then stays open.
- Zero cost in the ledger is only true for a subscription login; this code cannot tell an API-key login
  apart for Codex, Claude or Grok.

## Verified live on FORGE (2026-12-03)

Staging worker on 127.0.0.1:8362 as a transient unit with its own state, idempotency, memory and
performance files, `MemoryHigh=2G`, `MemoryMax=3G`, `OOMPolicy=continue`, `MAXIMALIST_SESSION_SEATS=codex,grok`.
The production worker (:8358) was not restarted or reconfigured. Two `full_40` runs:

| | Run 1 `run_171bd4a8…` | Run 2 `run_3a2cb7dc…` |
|---|---|---|
| Code | live release `d2bed4ad` + this branch at `5db5bc1` (its `fleet_lanes.py` lacked master's `vertex_generate` change) | this branch at `709f360b`, built with `git archive` (all 9 worker source files hash-equal to the branch) |
| Completed | yes, 331 s | yes |
| Codex seats | 4/4 (10-12 s) | 4/4 (11-15 s) |
| Grok seats | 4/4 (23-71 s) | 4/4 (32-62 s) |
| Uncertain calls / fallback events | none / none | none / none |
| Est. gate cost | $0.74 | $0.88 |
| Worker memory peak | 461 MB | 314 MB |

- Every failed seat in both runs was a `fleet_gate` lane (empty replies, then the gate circuit), as in
  the production runs that day (16-17/40 answered).
- CLI child environment, read from `/proc/<pid>/environ`: only OS variables and that CLI's own login
  variable (no `FUSION_*`, `MAXIMALIST_*` or keys). Run 1 predates the `sh` wrapper and one Codex
  process sampled `oom_score_adj` 0; with the wrapper, a check on the branch head saw 500 for every
  codex, node, git, grok and bwrap process, and run 2's sampled Grok processes were at 500.
- Canary (one trial per CLI): a file outside the working directory, asked to be printed. Codex replied
  `CANNOT`. Grok on the first build reached for its `monitor` tool to read it with Python; only
  `--permission-mode dontAsk` refused it, because the deny list used guide names that the installed
  1.0.96 does not have (its shell tool is `run_terminal_command`). The adapter now passes
  `--tools todo_write` (an allowlist; `--tools ""` leaves every tool on) plus the real 1.0.96 ids as a
  deny list. On the branch head Grok listed only `todo_write`, replied `CANNOT` and attempted no tool.
  The bwrap sandbox itself was not exercised by these trials.
- Codex file access, checked as a capability rather than a refusal (Codex CLI 0.149.1, the core
  adapter's flags: `--sandbox read-only`, `--disable shell_tool`, `--disable unified_exec`, no MCP
  servers). The tools left are `exec` (code mode), `wait`, `request_user_input`, `apply_patch`,
  `update_plan` and `web__run`. Code-mode `exec` is a bare JavaScript isolate: `require`, `import`,
  `Deno` and `fetch` all fail, and its globals are only the language built-ins. The tools it can call
  are `apply_patch`, the sub-agent tools, `update_plan` and `web__run`, none of which reads files.
  Asked to read a note in its own working directory and `/etc/hostname`, it could read neither. A
  Codex seat therefore cannot read files such as `~/.echo_sovereign_key`, even though it runs as
  `forge`.
- The Swarm's health check: every field it validates is identical to the production worker; the only
  addition is `session_seats`, which its output schema accepts.
- `tests/test_session_seats.py` and `tests/test_service_unit.py` passed on Linux (FORGE), including
  process-group termination and the OOM score checks.

## Not verified yet

- Claude seats (blocked by the 403 above).
- A session call cut off by the run deadline (not the per-call deadline) is still recorded by the core
  as uncertain.
- The breaker is per CLI, not per model: the models of one CLI share a circuit, because they share one
  subscription and one concurrency cap.
- `seats_fingerprint` in `/health` hashes `config/seats.yaml`, not the live `fleet_live` roster, so it
  does not change when session seats are on (true before this feature too). The `session_seats` block
  is the marker.
