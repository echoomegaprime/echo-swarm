# Trinity judges: the pin ladder

The Commander's standing order (2026-12-03) is that the three Trinity judges are always the
three best models available.

`MAXIMALIST_FLEET_TRINITY_PINS` is an ordered ladder of `provider::model` refs, strongest first.
The roster seats the first three verified pins from distinct model families. A pin that is down
drops out, and the next one moves up. When it recovers, it takes its seat back at the next roster
build.

## What went wrong

On 2026-12-03 every frontier pin missed the daily roster. The Trinity fell back to nemotron,
grok-4.20 and gemini-2.5-flash, and nothing reported it. None of the misses was about judging
quality:

| Pin | Why it missed | Fix |
|---|---|---|
| `xai::grok-4.6` | It explained the pump without writing the READY line the seat canary checks for. It judges well at Trinity size. | Pins now take a judge canary (below). |
| `anthropic::claude-opus-5-5` | The FORGE Claude CLI pool fails with an OAuth org block (403). Root cause (2026-12-05): a dead `CLAUDE_CODE_OAUTH_TOKEN` in forge's `~/.claude/settings.json` `env` block overrode every login; it now holds a fresh setup-token. | `claude_session::claude-opus-5-5` is pinned first (Claude Code CLI login, Commander's rule: all labs on CLI OAuth). `anthropic-api::claude-opus-5-5` stays as the fallback; the gate drops `temperature` for it through `limits_json.omit_params` (build-tracker PR #76). |
| `openai::gpt-6-astra` | Its catalog `auth_ref` `gate:openai::OPENAI_API_KEY` never resolved (401). After the fix: no API credits (429). | The Commander's rule: GPT runs on the Codex CLI's ChatGPT login, not metered API credits. The pin is now `codex_session::gpt-6-astra` (see Subscription-CLI judges). |

## Judge canary

Every pinned lane gets `JUDGE_CANARY_PROMPT`: a short fusion task answered in compact JSON. It runs
inside the lane's Trinity reserve (`trinity_reserve`).

The lane passes only when all of these hold:
- the call succeeded;
- the requested lane answered it;
- `finish_reason` is not `length`;
- the reported completion fits the reserve;
- the text holds a JSON object with an `answer` field.

What a pin's results mean:
- **Fails the judge canary:** it never takes a Trinity seat, pinned or filled. It can still hold a
  fleet seat if it passes the seat canary.
- **Passes the judge canary only:** it is kept as `trinity_only`, with `canary_mode` set to
  `judge_pin`.
- **Priced above `MAXIMALIST_FLEET_SEAT_MAX_OUTPUT_USD_PER_MILLION` (default 20):** it is judge-only.
  It skips the seat canary and never rotates into the 32 fleet seats. This covers Opus 5.5 at $25
  per 1M output tokens and GPT-6 Astra at $30.

## Opus Trinity reserve

`_TRINITY_FLOOR_RULES` widens only Trinity calls: `anthropic-api` Opus reserves 4096 output tokens.
- **Why it is needed:** Opus hit `finish=length` at 2048 on a 37K-token Trinity prompt, and a cut-off
  verdict is invalid JSON. With an 8192 cap it stopped on its own at 1637.
- **Why only Opus widens:** raising every judge to 4096 would reserve about 97K of the run's 100K
  output budget.
- Seat calls on these lanes keep the seat cap.

## Subscription-CLI judges

A pin of the form `<cli>_session::<model>` (`codex`, `claude`, `grok` or `gemini`) is answered by that CLI's
own subscription login on the worker host, the same path the session seats use. Today the only one is
`codex_session::gpt-6-astra`: GPT-6 Astra on the Codex CLI's ChatGPT login.

- **Roster:**
  - The judge canary runs through the CLI (`session_judge_canary`), never the gate, in `<roster dir>/session-judge-canary`.
  - A passing pin is recorded as a zero-price, `trinity_only` lane with `canary_mode` set to `session_judge`.
  - A failure (usage limit, model not served, invalid verdict) is recorded as the pin's miss reason.
  - A session lane is never the planner and never a fleet seat.
- **Worker:**
  - The judge seat runs on the CLI's own provider (`codex_session`) and reserves 4096 Trinity output tokens.
  - A reply over the reserve fails the judge; it is never truncated.
  - It gets the same JSON-only instruction as gate judges.
  - The worker refuses to start when the roster names a session judge whose CLI is missing from `MAXIMALIST_SESSION_SEATS`.
- **Binary:**
  - `gpt-6-astra` needs Codex 0.173.0 or later. 0.149.1 answers "requires a newer version of Codex".
  - `MAXIMALIST_SESSION_CODEX_BIN` points the worker and the roster unit at `/home/forge/.local/opt/codex-cli/0.173.0/node_modules/.bin/codex`.
- **Lockdown:**
  - Every Codex call adds `CODEX_LOCKDOWN_CONFIG`: web search off, subagents off, goals, memories, skill search and the sleep tool off.
  - These are config overrides because 0.149.1 rejects unknown `--disable` names.
  - Checked with a secret-file canary on both versions: no web search, no subagents, no shell, and the file was not read.
- **No silent fallback:**
  - A failed Codex judge call is a failed call.
  - ChatGPT usage limits are shared with every Codex session on the host.
- **Grok:** the same pin syntax would move Grok to its CLI (`grok_session::grok-4.6`) as a config change only.
- **Deploy:**
  - `deploy/roster-trinity-pins.conf` is the roster unit's `30-trinity-pins.conf`: the ladder plus the Codex binary for the canary.
  - `deploy/session-seats.conf` gives the worker the same binary.
  - Install the worker drop-in and confirm `/health` shows the 0.173.0 path before rebuilding the roster.
- **Staging (2026-12-03, run_479ca3ca):**
  - 70/70 calls, 0 failed, 3 fusion passes.
  - The Trinity was Opus, GPT-6 Astra and Grok; all three views were kept.
  - The Codex judge used 663 to 990 of its 4096 output tokens.
  - The observer's journey checks all passed.

## Run output cap

`MAXIMALIST_MAX_OUTPUT_TOKENS` (code default 100000) caps the output tokens a run may reserve. Reserved
output depends on routing:
- Staging run run_b132386a stopped `blocked_budget` at 99,840 reserved, after all three Trinity passes.
  Retask and verify calls had gone to 2048-token lanes.
- Worst case:
  - seats: about 50K;
  - 20 retask, critique and verify calls at 2048: 40,960;
  - the Trinity: 30,720;
  - decompose: 512.

  That is about 122K, or 128K if Nemotron replaces Grok.
- `deploy/session-seats.conf` therefore sets 150000. The per-run $5 cost cap is unchanged.

## Never silent

Both `build` and `reselect` record:
- `trinity_pin_misses`;
- `trinity_pin_miss_reasons`, a reason per missed pin;
- `trinity_degraded`, which is true when the ladder's first three families are not all seated.

When degraded, the run logs `WARNING Trinity degraded: ...` to the roster unit's journal.

## Backup judges and verdict checks

The ladder used to act only at the daily roster build. During a run, a judge that failed or returned a verdict
the core could not parse simply dropped out of the fusion (echo-swarm#27). A ChatGPT usage limit, for example,
silently cost the GPT judge.

- **Verdict check.** Every Trinity reply is checked with `trinity_verdict_error`, which mirrors the core's parser
  (`FusionEngine._parse_candidate_mapping`, core 0.5.3): strip a code fence, then parse the JSON, else the
  outermost `{...}` slice. The value must be an object with a non-empty `answer`. A gate reply with
  `finish_reason` `length` or `max_tokens` is rejected too, even when its text parses. A rejected reply is a
  failed call, which the run ledger counts in `calls_failed`, never a silently missing view.
- **Backups.** `FleetRoster.judge_backups()` lists the lanes that passed the judge canary but are not seated, in
  ladder order. In production that is Nemotron 3 Ultra. When a judge's own attempts fail, the core tries its
  backups in order:
  - a backup from the same family first;
  - then families not already seated;
  - then the rest.

  Each switch is recorded in the result's `provenance.fallback_events` (`from_model`, `to_model`, failure type).
  The worker's journal gets `WARNING Trinity judge ...: <reason>; trying its backup judge`.
- **Scope.** Only Trinity calls fail over. A failed subscription-CLI seat still stays failed. Gate seats keep
  their behavior, and a long seat answer is still salvaged by the core.
- **Health.** `/health` lists `trinity_backups`.
- **Limits:**
  - Two judges that fail in one pass can fall back to the same backup. Their views then come from one model.
  - With no backup left, the view is still missing. The run is no longer silent about it, though:
    `calls_failed` is above 0, so the recert observer, which requires 0 failed calls, fails it.
  - Recording `finish_reason` on every ledger call and flagging seat cut-offs (#27 items 1 and 4) need a core
    change.

## Ladder in production (2026-12-03)

```
anthropic::claude-opus-5-5,anthropic-api::claude-opus-5-5,codex_session::gpt-6-astra,xai::grok-4.6,
fireworks::accounts/fireworks/models/nemotron-3-ultra-nvfp4
```

- The Max-pool CLI lane comes first because it costs $0 when it works. The API lane is the same
  family and backs it up.
- `openai::gpt-6-astra` is removed from the ladder, so no Trinity judge bills the OpenAI API. Catalog `openai::` lanes
  can still be canaried as fleet seats; on 2026-12-03 none qualified (no API credits, 429). Excluding the provider
  (`MAXIMALIST_FLEET_EXCLUDE_PROVIDERS`) would also keep them out of seats.
- With Codex verified, the Trinity is Opus 5.5, GPT-6 Astra and Grok 4.6, and the roster is not
  degraded. Nemotron is the fallback when one of the three fails its judge canary.

## Verify

```bash
python -m pytest -q systems/echo_maximalist_fusion/tests/test_fleet_lanes.py
sudo systemctl start echo-maximalist-fleet-roster.service
journalctl -u echo-maximalist-fleet-roster -n 20 | grep -i trinity
python3 -c "import json; d=json.load(open('/var/lib/echo/maximalist-fleet/roster.json')); \
print(d['trinity'], d['trinity_degraded'], d['trinity_pin_miss_reasons'])"
```
