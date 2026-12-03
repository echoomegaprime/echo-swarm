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

## Production on FORGE (since 2026-12-03 06:33 UTC)

`echo-fusion-worker-v05` (:8358) runs with seats on. Its drop-ins:

- `20-fleet-live.conf` (the last pin to load) pins `WorkingDirectory` and `PYTHONPATH` to
  `/home/forge/releases/maximalist-reconstructed-v053/02902cea…`. That release was built with
  `git archive` from the merge of PR #20 (worker subtree `49683ca6`); its `RELEASE_SOURCE.txt` records
  this.
- `30-session-seats.conf` is `deploy/session-seats.conf`: `codex,grok`, the fleet Grok binary and login
  directory, `MemoryHigh=2G`, `MemoryMax=3G`, `OOMPolicy=continue`.

The previous release, `d2bed4ad`, is kept. Its `fleet_lanes.py` was hand-patched and equals this
branch minus the session hooks and `vertex_generate` lane admission (#49854). That admission only
matters when the roster is built, and the roster unit already builds from a release that has it. The
drop-in directory as it was before the switch is in
`/var/backups/echo-fusion-worker-v05/20261203T063334Z`.

**Rollback** (manual; run as root):

1. Copy `20-fleet-live.conf` from the backup directory back into
   `/etc/systemd/system/echo-fusion-worker-v05.service.d/`.
2. Remove `30-session-seats.conf`.
3. `systemctl daemon-reload`.
4. When `/health` shows `active_runs` 0, `systemctl restart echo-fusion-worker-v05` and check that
   `/health` has no `session_seats` block.

The daily roster reload (`echo-maximalist-worker-roster-reload.sh`, after the 09:24 roster build)
restarts the worker when it is idle. It keeps these drop-ins.

**Certification:** the worker was already without a bound certificate before the switch.
`recert-config.json` still names `b069ab08`, so recert fails closed (`deployed_worker_tree_drift`).
The new target and the blockers that predate this change are in PR #21.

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
  Codex sub-agent (started with `spawn_agent`) has the same tools and could not read the note either.
  A Codex seat therefore has no tool that reads files such as `~/.echo_sovereign_key`, even though it
  runs as `forge`.
- The Swarm's health check: every field it validates is identical to the production worker; the only
  addition is `session_seats`, which its output schema accepts.
- `tests/test_session_seats.py` and `tests/test_service_unit.py` passed on Linux (FORGE), including
  process-group termination and the OOM score checks.

## Production canary (2026-12-03, after the switch)

One run, `run_1e8ba7dc…`, posted directly to :8358. The pass criteria were written before the run.
It passed them all:

- completed in 257 s;
- Codex 4/4 and Grok 4/4;
- no uncertain calls and 0 fallback events;
- worker memory peak 260 MB.

Successful seats were 27/40, against 16-17/40 before. Every failure was a `fleet_gate` lane:
`deepseek-v4-pro`, two Fireworks models and the Cloudflare llama lane.

Only Grok children were caught by the process sampler during this run. The environment and OOM-score
evidence for Codex children comes from the staging runs above.

The Swarm MCP health check (`swarm_maximalist_health`, the app's validator) accepts the worker:
`ready`, 40 ready seats, plus the `session_seats` block.

## Not verified yet

- Claude seats (blocked by the 403 above).
- A session call cut off by the run deadline (not the per-call deadline) is still recorded by the core
  as uncertain.
- The breaker is per CLI, not per model: the models of one CLI share a circuit, because they share one
  subscription and one concurrency cap.
- `seats_fingerprint` in `/health` hashes `config/seats.yaml`, not the live `fleet_live` roster, so it
  does not change when session seats are on (true before this feature too). The `session_seats` block
  is the marker.
