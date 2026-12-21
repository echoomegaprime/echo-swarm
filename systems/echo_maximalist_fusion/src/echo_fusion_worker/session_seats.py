"""Subscription-CLI ("host session") seats for ``fleet_live``. Opt-in; OFF by default.

``fleet_live`` reaches every seat through ``fleet_gate`` (per-token API lanes). With
``MAXIMALIST_SESSION_SEATS`` set, some of the 40 seats are answered instead by CLIs that are already
logged in on the worker host (Codex, Claude Code, Grok; Gemini only when named), which bill a
subscription rather than tokens.

Core 0.6 ships ``CodexSessionAdapter``, ``ClaudeSessionAdapter`` and ``GeminiSessionAdapter`` inside
the sha-pinned wheel, so they are reused unchanged. This module adds what the wheel lacks and what a
swarm seat needs so that one CLI cannot end a whole run:

* ``GrokSessionAdapter`` - same interface as the wheel adapters.
* ``DualTokenClaudeSessionAdapter`` - the wheel's Claude seat with a second-account OAuth fallback:
  an auth-class failure on the primary account retries once on the fallback account's setup-token.
* ``BoundedSessionRunner`` - a deadline that terminates the CLI and raises ``TimeoutError`` (the
  core records an uncertain remote completion and blocks automatic replay), a hard output bound,
  and an allowlisted child environment: only the operating-system basics plus that CLI's own login
  location reach it, never the worker's gate, sovereign-key or API-key settings.
* ``SessionSeatAdapter`` - fails the seat when a reply is larger than the reserved output envelope
  (the CLIs have no max-tokens flag, and the core aborts the run on an overrun), and caches probes so
  ``/health`` does not start a CLI on every poll.
* ``SessionSeatPlan`` - one provider name per CLI (``codex_session``, ...). The core keys its circuit
  breaker and its concurrency semaphore on the provider name, so a usage limit on one CLI opens only
  that CLI's circuit, and each CLI gets its own concurrency cap.

Session providers are registered as zero marginal cost (``CostTable.free_providers``, exactly as the
core's own ``--session-provider`` flag does). No price is invented for them.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from queue import Empty, Queue
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar

from maximalist_reconstructed import CostTable, ProviderRegistry
from maximalist_reconstructed.config import ROLE_FAMILIES, SeatConfig, SeatRegistry
from maximalist_reconstructed.control import estimate_tokens
from maximalist_reconstructed.providers import ProviderCompletion, ProviderError, ProviderRequest
from maximalist_reconstructed.execution import _transport_reply
from maximalist_reconstructed.session_providers import (
    ClaudeSessionAdapter,
    CodexSessionAdapter,
    GeminiSessionAdapter,
    HostSessionAdapter,
    SessionCommandResult,
    SessionCommandRunner,
)

SESSION_SEATS_ENV = "MAXIMALIST_SESSION_SEATS"
SESSION_SEATS_PER_CLI_ENV = "MAXIMALIST_SESSION_SEATS_PER_CLI"
SESSION_CONCURRENCY_ENV = "MAXIMALIST_SESSION_CONCURRENCY"
SESSION_MODELS_ENV = "MAXIMALIST_SESSION_MODELS"
SESSION_TIMEOUT_ENV = "MAXIMALIST_SESSION_TIMEOUT_SECONDS"
SESSION_OUTPUT_ENV = "MAXIMALIST_SESSION_OUTPUT_TOKENS"
# Claude Code counts hidden thinking in usage.output_tokens (a 610-word reply measured 1572 on FORGE, 2026-12-05),
# so the envelope needs headroom far above the visible answer. The answer itself stays at SESSION_ANSWER_WORDS.
SESSION_OUTPUT_CEILING = 8192
SESSION_ANSWER_WORDS = 512
TRINITY_ANSWER_WORDS = 1024
# Per CLI: MAXIMALIST_SESSION_<CLI>_BIN (absolute path of the executable) and MAXIMALIST_SESSION_<CLI>_HOME
# (absolute path of that CLI's own login/config directory, passed to the child as CLI_HOME_VARIABLE[cli]).
SESSION_BIN_ENV = "MAXIMALIST_SESSION_{cli}_BIN"
SESSION_HOME_ENV = "MAXIMALIST_SESSION_{cli}_HOME"

SESSION_SUFFIX = "_session"
LANE_REF_SEPARATOR = "::"  # <provider>::<model>, as fleet_lanes.LANE_SEPARATOR
SESSION_CLIS = ("codex", "claude", "grok", "gemini", "copilot", "muse")
# Gemini is never implied: the Gemini CLI on these hosts may be configured for Vertex AI, which bills
# a cloud project. Copilot is never implied either: its calls draw GitHub Copilot AI credits. Muse is
# never implied for the same reason: its seats draw on the Commander's Muse subscription. Each is
# seated only when the operator names it.
DEFAULT_SESSION_CLIS = ("codex", "claude", "grok")
SESSION_FAMILIES = {"codex": "openai", "claude": "anthropic", "grok": "xai", "gemini": "google",
                    "muse": "meta"}
# Copilot serves several labs' models, so its seats take the family of the model they run.
COPILOT_MODEL_FAMILIES = (("gemini", "google"), ("mai-", "microsoft"), ("claude", "anthropic"),
                          ("gpt", "openai"), ("grok", "xai"))
DEFAULT_SESSION_MODELS: dict[str, tuple[str, ...]] = {
    "codex": ("session-default",),
    "claude": ("sonnet",),
    "grok": ("grok-4.7-build-fast", "grok-4.6"),  # Grok 1.0.96 on the worker host; chosen by measured latency
    "gemini": ("session-default",),
    # Verified on FORGE 2026-12-05 (Copilot CLI 1.0.77, echoomegaprime login): both Gemini 4 and MAI Code 2 answer.
    "copilot": ("gemini-4-neon", "gemini-4-carbon", "mai-code-2"),
    # Muse serves exactly one model, pinned at the `muse serve` host's launch (PLAN-V2 route A1);
    # the seat cycles a list of one.
    "muse": ("muse-wonder-1.0",),
}
SESSION_METERING = "host_subscription_zero_marginal_cost"
COPILOT_METERING = "github_copilot_ai_credits"


def session_family(cli: str, model: str) -> str:
    """Provider family (and independence group) of a session seat."""
    if cli == "copilot":
        lowered = model.strip().lower()
        return next((family for prefix, family in COPILOT_MODEL_FAMILIES if lowered.startswith(prefix)), "github")
    return SESSION_FAMILIES[cli]
# Appended to every Trinity call, gate lane or session CLI: the core drops a verdict that is not a JSON object.
TRINITY_JSON_INSTRUCTION = ("\n\nReturn ONLY a JSON object with keys answer (string), confidence (0-1), "
                            "supported_claims, weak_claims, unresolved (arrays of strings).")
# A roster judge canary through a CLI: a 25-33K-token Trinity prompt took 29 s on gpt-6-astra (2026-12-03).
SESSION_JUDGE_CANARY_TIMEOUT_SECONDS = 300.0
_ON_VALUES = frozenset({"1", "true", "on", "yes", "default"})
_OFF_VALUES = frozenset({"", "0", "false", "off", "no"})
_SAFE_MODEL = re.compile(r"^[A-Za-z0-9._:/-]{1,200}$")

# The child environment is an allowlist: operating-system basics, plus the variables that point a
# CLI at its own subscription login (CLI_ENVIRONMENT). Everything else the worker holds (gate base
# URLs, the sovereign-key file path, API keys, routing settings) never reaches a CLI. The denylist
# below is applied on top, so an allowlisted name can never carry a metered or gate credential.
BASE_ENVIRONMENT = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ", "TMPDIR", "TMP", "TEMP",
    "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    # Windows process basics (development hosts)
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "APPDATA", "LOCALAPPDATA", "USERPROFILE",
    "HOMEDRIVE", "HOMEPATH", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
})
_BASE_PREFIXES = ("LC_",)
CLI_HOME_VARIABLE = {"codex": "CODEX_HOME", "claude": "CLAUDE_CONFIG_DIR", "grok": "GROK_HOME",
                     "copilot": "COPILOT_HOME",
                     # Muse keeps its config, stored sign-in and session store under its home
                     # directory (the serve host reports museHome under HOME), so the variable a
                     # MAXIMALIST_SESSION_MUSE_HOME override sets is HOME itself: it points the
                     # child's whole home at the data-drive muse home, never the OS-drive one.
                     "muse": "HOME"}
CLI_ENVIRONMENT: dict[str, frozenset[str]] = {
    "codex": frozenset({"CODEX_HOME"}),
    # CLAUDE_CODE_OAUTH_TOKEN is Claude Code's subscription (setup-token) login, never an API key.
    "claude": frozenset({"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"}),
    "grok": frozenset({"GROK_HOME"}),
    "gemini": frozenset(),
    # Copilot signs in with the stored GitHub login under HOME; GH_TOKEN/GITHUB_TOKEN never reach it.
    "copilot": frozenset({"COPILOT_HOME"}),
    # Muse signs in with the stored browser session under its HOME (PLAN-V2: stored session, not an
    # API key); META_API_KEY is credential-shaped and the scrubber would drop it anyway. The entry
    # exists so a MAXIMALIST_SESSION_MUSE_HOME override (HOME) is an allowlisted CLI variable.
    "muse": frozenset({"HOME"}),
}
_SCRUBBED_ENVIRONMENT = re.compile(
    r"(_API_KEY|_SECRET|_SECRET_KEY|_AUTH_TOKEN)$|SOVEREIGN|^ECHO_SDK_"
    r"|^(GOOGLE_GENAI_USE_VERTEXAI|GOOGLE_APPLICATION_CREDENTIALS|GOOGLE_CLOUD_PROJECT"
    r"|GOOGLE_CLOUD_LOCATION|CLAUDE_CODE_USE_BEDROCK|CLAUDE_CODE_USE_VERTEX|ANTHROPIC_BASE_URL"
    r"|OPENAI_BASE_URL)$",
    re.IGNORECASE,
)


def session_provider_name(cli: str) -> str:
    return f"{cli.strip().lower()}{SESSION_SUFFIX}"


def is_session_provider(provider: str) -> bool:
    name = str(provider).strip().lower()
    return name.endswith(SESSION_SUFFIX) and name[: -len(SESSION_SUFFIX)] in SESSION_CLIS


def session_output_floor(raw: str | None = None) -> int:
    """Reserved output envelope for a session seat (0 keeps the run's per-call cap).

    A CLI cannot be told a token limit, so the seat reserves a wider envelope than a gate lane and
    fails alone if the reply still does not fit."""
    value = os.environ.get(SESSION_OUTPUT_ENV, "2048") if raw is None else raw
    try:
        return min(max(int(value), 0), SESSION_OUTPUT_CEILING)
    except ValueError:
        return 2048


def scrubbed_environment(
    source: dict[str, str] | None = None,
    *,
    allowed: frozenset[str] = frozenset(),
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """The environment a CLI child gets: allowlisted names only, minus anything credential-shaped.

    ``allowed`` adds the CLI's own login variables; ``overrides`` sets them explicitly (e.g. GROK_HOME)."""
    values = os.environ if source is None else source
    permitted = {name.upper() for name in (*BASE_ENVIRONMENT, *allowed)}

    def keep(name: str) -> bool:
        upper = name.upper()
        listed = upper in permitted or upper.startswith(_BASE_PREFIXES)
        return listed and not _SCRUBBED_ENVIRONMENT.search(name)

    environment = {name: value for name, value in values.items() if keep(name)}
    for name, value in (overrides or {}).items():
        if name.upper() not in {item.upper() for item in allowed} or not keep(name):
            raise ValueError(f"session environment override {name!r} is not an allowlisted CLI variable")
        environment[name] = value
    return environment


def _kill_group(process: asyncio.subprocess.Process) -> None:
    """Kill the CLI and everything it started. On POSIX the CLI leads its own session, so its process
    group outlives it while any descendant is alive; kill the group even when the leader has exited."""
    try:
        if os.name == "nt":
            if process.returncode is None:
                process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


async def _terminate(process: asyncio.subprocess.Process) -> None:
    _kill_group(process)
    try:
        # Drain to end-of-file so the pipes are closed with the process, not left to the collector.
        await asyncio.wait_for(process.communicate(), timeout=5.0)
    except (TimeoutError, asyncio.TimeoutError, OSError, ValueError):
        pass


@dataclass(slots=True)
class BoundedSessionRunner:
    """``SessionCommandRunner`` with a deadline, a hard output bound and a scrubbed environment."""

    timeout_seconds: float = 420.0
    max_output_bytes: int = 4 * 1024 * 1024
    allowed_environment: frozenset[str] = frozenset()
    environment_overrides: dict[str, str] = field(default_factory=dict)
    # Linux: raise the CLI's OOM score so that, if the worker's memory limit is hit, the kernel picks a
    # CLI (one failed seat) before the worker process itself (the whole run). Raising needs no privilege.
    oom_score_adj: int | None = 500

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0 or self.max_output_bytes <= 0:
            raise ValueError("session runner timeout and output bound must be positive")
        scrubbed_environment({}, allowed=self.allowed_environment, overrides=self.environment_overrides)

    async def _exchange(self, process: asyncio.subprocess.Process, payload: bytes) -> tuple[bytes, bytes]:
        async def feed() -> None:
            try:
                process.stdin.write(payload)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                try:
                    process.stdin.close()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        async def read(stream: asyncio.StreamReader) -> bytes:
            chunks: list[bytes] = []
            size = 0
            while chunk := await stream.read(65536):
                size += len(chunk)
                if size > self.max_output_bytes:
                    raise ProviderError("host session command exceeded the bounded output limit")
                chunks.append(chunk)
            return b"".join(chunks)

        tasks = [asyncio.ensure_future(step) for step in (feed(), read(process.stdout), read(process.stderr))]
        try:
            _, stdout, stderr = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        await process.wait()
        return stdout, stderr

    async def run(
        self,
        executable: str,
        arguments: list[str],
        *,
        input_text: str,
        working_directory: Path,
    ) -> SessionCommandResult:
        resolved = shutil.which(executable)
        if resolved is None:
            raise ProviderError(f"host session command is unavailable: {executable}")
        if os.name == "nt" and Path(resolved).suffix.lower() in {".bat", ".cmd"}:
            command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", resolved, *arguments]
        else:
            command = _with_oom_score([resolved, *arguments], self.oom_score_adj)
        options: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        )
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(working_directory),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=scrubbed_environment(
                    allowed=self.allowed_environment, overrides=self.environment_overrides
                ),
                **options,
            )
        except OSError as exc:
            raise ProviderError(
                f"host session command could not start: {executable} ({type(exc).__name__})"
            ) from exc
        try:
            stdout, stderr = await asyncio.wait_for(
                self._exchange(process, input_text.encode("utf-8")),
                timeout=self.timeout_seconds,
            )
        except (TimeoutError, asyncio.TimeoutError):
            await _terminate(process)
            raise TimeoutError("host session deadline elapsed; remote completion is uncertain") from None
        except BaseException:
            await _terminate(process)
            raise
        _kill_group(process)  # a descendant that outlived the CLI (detached from the pipes) dies with it
        return SessionCommandResult(
            return_code=int(process.returncode or 0),
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
        )


def _with_oom_score(command: list[str], value: int | None) -> list[str]:
    """Linux: start the CLI through ``sh`` that sets its own oom_score_adj, then ``exec``s the CLI.

    The score is in place before the CLI's first instruction, so every process it forks inherits it
    (writing it from the worker after the spawn races the CLI's own children). Raising needs no
    privilege; if /proc refuses, the CLI still starts with the inherited score."""
    if value is None or not sys.platform.startswith("linux") or not Path("/bin/sh").exists():
        return command
    score = max(-1000, min(1000, int(value)))
    script = f'echo {score} > /proc/self/oom_score_adj 2>/dev/null; exec "$@"'
    return ["/bin/sh", "-c", script, "session-cli", *command]


# Grok tools are an allowlist: ``--tools`` keeps only ``todo_write`` (no file, shell, network or media
# effect). Checked on Grok 1.0.96 on FORGE (2026-12-03): with ``--tools todo_write`` the model lists only
# ``todo_write`` and cannot read a file outside its directory. ``--tools ""`` is NOT empty - it leaves
# every tool on - so the allowlist must name a tool.
GROK_ALLOWED_TOOLS = "todo_write"
# Second layer: the 1.0.96 built-in ids that read files, run commands, schedule or watch processes, call
# other tools, generate media or send data out. ``dontAsk`` still refuses anything needing approval.
GROK_DISALLOWED_TOOLS = (
    "run_terminal_command,run_terminal_cmd,read_file,grep,list_dir,write,search_replace,task,monitor,"
    "get_command_or_subagent_output,kill_command_or_subagent,scheduler_create,scheduler_delete,"
    "scheduler_list,use_tool,search_tool,workflow,image_gen,image_edit,image_to_video,"
    "reference_to_video,send_feedback,Agent"
)


@dataclass(slots=True)
class GrokSessionAdapter(HostSessionAdapter):
    """Grok CLI seat. The prompt goes through ``--prompt-file`` (it cannot be combined with ``-p``)."""

    command: str = "grok"

    async def probe(self, model: str) -> bool:
        try:
            wanted = self._model_argument(model)
            result = await asyncio.wait_for(
                self.runner.run(
                    self.command,
                    ["models"],
                    input_text="",
                    working_directory=self.working_directory,
                ),
                timeout=self.readiness_timeout_seconds,
            )
        except (OSError, ProviderError, TimeoutError, asyncio.TimeoutError):
            return False
        combined = f"{result.stdout}\n{result.stderr}".lower()
        if result.return_code != 0 or "logged in" not in combined or "not logged in" in combined:
            return False
        if wanted is None:
            return True
        listed = re.compile(rf"^\s*[*-]\s+{re.escape(wanted.lower())}(\s|$)", re.MULTILINE)
        return listed.search(result.stdout.lower()) is not None

    async def complete(self, request: ProviderRequest) -> ProviderCompletion:
        model = self._model_argument(request.model)
        prompt_file = self.working_directory / f"grok-prompt-{uuid.uuid4().hex}.txt"
        arguments = [
            "--output-format",
            "plain",
            "--prompt-file",
            str(prompt_file),
            "--verbatim",
            "--cwd",
            str(self.working_directory),
            "--permission-mode",
            "dontAsk",
            "--sandbox",
            "strict",
            "--disable-web-search",
            "--no-subagents",
            "--tools",
            GROK_ALLOWED_TOOLS,
            "--disallowed-tools",
            GROK_DISALLOWED_TOOLS,
            "--max-turns",
            "4",
        ]
        if model is not None:
            arguments.extend(("--model", model))
        try:
            prompt_file.write_text(request.prompt, encoding="utf-8")
            result = await self.runner.run(
                self.command,
                arguments,
                input_text="",
                working_directory=self.working_directory,
            )
        finally:
            try:
                prompt_file.unlink(missing_ok=True)
            except OSError:
                pass
        if result.return_code != 0:
            raise self._failure(result)
        if "sandbox could not be applied" in result.stderr.lower():
            # Seat prompts carry retrieved evidence; an answer produced without the sandbox is not used.
            raise ProviderError("Grok host session ran without its sandbox profile; the seat is refused")
        text = result.stdout.strip()
        if not text:
            raise ProviderError("Grok host session returned no result text")
        self.last_usage = {}
        # Plain output carries no usage counters; the run controller estimates from the text.
        return self._completion(text, {}, "estimated")


# Copilot tools are an allowlist of one inert tool. Checked on Copilot CLI 1.0.77 on FORGE (2026-12-05) with a
# secret-file canary: an EMPTY ``--available-tools=`` leaves every tool on (``view`` read ../secret.txt), while
# ``--available-tools=report_intent`` exposes nothing that reads, writes, runs or fetches. The deny rules are a
# second layer; deny always beats allow in Copilot's permission model.
COPILOT_LOCKDOWN = (
    "--available-tools=report_intent",
    "--deny-tool=shell",
    "--deny-tool=write",
    "--deny-tool=url",
    "--no-custom-instructions",
    "--disable-builtin-mcps",
    "--no-ask-user",
    "--no-remote",
    "--no-remote-export",
    "--no-auto-update",
)
# The one tool the allowlist exposes; it only announces intent and touches nothing.
COPILOT_INERT_TOOLS = frozenset({"report_intent"})
_LOG = logging.getLogger(__name__)


def _copilot_session_credits(events_file: Path) -> int | None:
    """The call's GitHub Copilot AI credits in nano-AIU, or None.

    Copilot CLI 1.0.77 writes the total only to the session's events.jsonl (the ``session.shutdown`` event's
    ``totalNanoAiu``), never to stdout; measured on FORGE 2026-12-05 (MAI Code 2, one short prompt: 99,550,000)."""
    try:
        lines = events_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if '"session.shutdown"' not in line:
            continue
        try:
            value = (json.loads(line).get("data") or {}).get("totalNanoAiu")
        except (ValueError, AttributeError):
            return None
        return value if isinstance(value, int) and value >= 0 else None
    return None


@dataclass(slots=True)
class CopilotSessionAdapter(HostSessionAdapter):
    """GitHub Copilot CLI seat on the stored GitHub login. Calls draw Copilot AI credits.

    The prompt goes through stdin (no ``-p``): seat prompts exceed Linux's 128 KiB single-argument limit, and
    Copilot reads a non-interactive prompt from stdin. Output is JSONL; the answer is the last assistant message."""

    command: str = "copilot"
    # Copilot keeps every session (prompt included) under <COPILOT_HOME>/session-state/<id>; each call names its
    # session id and removes that folder afterwards, so seat evidence does not pile up on the host disk.
    state_home: Path | None = None

    async def probe(self, model: str) -> bool:
        # ``copilot version`` spends no credits; a prompt-based probe would bill every probe interval. A lost
        # login or an unavailable model therefore fails the seat at call time, inside that seat.
        try:
            self._model_argument(model)
            result = await asyncio.wait_for(
                self.runner.run(self.command, ["version"], input_text="", working_directory=self.working_directory),
                timeout=self.readiness_timeout_seconds,
            )
        except (OSError, ProviderError, TimeoutError, asyncio.TimeoutError):
            return False
        return result.return_code == 0 and "copilot cli" in result.stdout.lower()

    async def complete(self, request: ProviderRequest) -> ProviderCompletion:
        model = self._model_argument(request.model)
        session_id = str(uuid.uuid4())
        arguments = ["--output-format", "json", "--session-id", session_id, *COPILOT_LOCKDOWN]
        if model is not None:
            arguments.extend(("--model", model))
        home = self.state_home if self.state_home is not None else Path.home() / ".copilot"
        session_folder = Path(home) / "session-state" / session_id
        try:
            result = await self.runner.run(
                self.command, arguments, input_text=request.prompt, working_directory=self.working_directory
            )
        finally:
            nano_aiu = _copilot_session_credits(session_folder / "events.jsonl")
            shutil.rmtree(session_folder, ignore_errors=True)
        if result.return_code != 0:
            raise self._failure(result)
        text, answered_as, output_tokens, ran_tool = "", None, None, False
        for line in result.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = str(event.get("type", ""))
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            if kind == "tool.execution_start" and str(data.get("toolName", "")) not in COPILOT_INERT_TOOLS:
                ran_tool = True
            elif kind == "assistant.message":
                text = str(data.get("content") or "")
                answered_as = data.get("model") or answered_as
                tokens = data.get("outputTokens")
                if tokens is not None:
                    if type(tokens) is not int or tokens < 0:
                        raise ProviderError("Copilot returned an invalid native usage counter", retryable=False)
                    output_tokens = (output_tokens or 0) + tokens
        if ran_tool:
            # Seat prompts carry retrieved evidence; an answer that used a tool is not used.
            raise ProviderError("Copilot host session ran a tool despite the lockdown; the seat is refused")
        text = text.strip()
        if not text:
            raise ProviderError("Copilot host session returned no result text")
        if model is not None and answered_as and str(answered_as) != model:
            raise ProviderError(f"Copilot host session answered as {answered_as}, not the requested {model}")
        self.last_usage = {"output_tokens": output_tokens} if output_tokens is not None else {}
        if nano_aiu is not None:
            # GitHub Copilot AI credits (1 AIU = 1 credit = $0.01) bill outside the run's cost cap; log them.
            self.last_usage["copilot_nano_aiu"] = nano_aiu
            _LOG.info("copilot.usage model=%s ai_credits=%.4f", answered_as or model, nano_aiu / 1e9)
        reply = _transport_reply(
            text, served_model=answered_as, backend_id="copilot_cli",
            runtime_kind="live" if type(self.runner) is BoundedSessionRunner else "offline_test",
            evidence_source="copilot_jsonl.model" if type(self.runner) is BoundedSessionRunner else "offline_fixture",
        )
        return self._completion(reply, {"output_tokens": output_tokens} if output_tokens is not None else {}, "copilot_session")


def _strict_session_usage(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {}
    counters = {"input_tokens", "inputTokens", "prompt_tokens", "output_tokens", "outputTokens",
                "completion_tokens", "cached_input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"}
    result: dict[str, int] = {}
    for key in counters:
        value = usage.get(key)
        if value is not None:
            if type(value) is not int or value < 0:
                raise ProviderError("session adapter returned an invalid native usage counter", retryable=False)
            result[key] = value
    return result


# Codex tools are switched off by config overrides, not ``--disable`` names: Codex 0.149.1 rejects a feature
# name it does not know ("Unknown feature flag: sleep_tool") while both 0.149.1 and 0.173.0 accept these keys.
# Checked on FORGE 2026-12-03 with a secret-file canary: 0.149.1 seats exposed ``web__run``; 0.173.0 (needed for
# gpt-6-astra on the ChatGPT login) adds subagents (collaboration.*), goals, memories, skill search and a sleep
# tool by default. With these overrides neither version offers web search, subagents or a shell, and neither read
# the file. Seat and Trinity prompts carry retrieved evidence, so none of those tools may run.
CODEX_LOCKDOWN_CONFIG = (
    'web_search="disabled"',
    "agents.enabled=false",
    "features.multi_agent=false",
    "features.goals=false",
    "features.memories=false",
    "features.skill_search=false",
    "features.sleep_tool=false",
)
CODEX_DISABLED_FEATURES = (
    "apps", "browser_use", "computer_use", "hooks", "image_generation", "in_app_browser", "plugins",
    "remote_plugin", "shell_tool", "skill_mcp_dependency_install", "tool_suggest", "unified_exec", "view_image",
)
_SECRET_SHAPES = re.compile(r"(?i)(bearer\s+)\S+|\b(sk-|eyJ)[A-Za-z0-9._-]{8,}")


def _stderr_reason(stderr: str) -> str:
    """The CLI's last own stderr line (MCP transport noise skipped), bounded and with token shapes removed."""
    lines = [line.strip() for line in stderr.splitlines()
             if line.strip() and "rmcp::" not in line and "www_authenticate" not in line]
    if not lines:
        return ""
    return _SECRET_SHAPES.sub(lambda match: f"{match.group(1) or ''}<redacted>", lines[-1])[:160]


@dataclass(slots=True)
class LockedDownCodexSessionAdapter(CodexSessionAdapter):
    """The core's Codex seat with web search, subagents and the newer default tools switched off.

    The invocation and the JSON event parsing match ``CodexSessionAdapter.complete`` in core 0.5.3; only the
    ``CODEX_LOCKDOWN_CONFIG`` overrides are added, and a failure names the CLI's own reason (e.g. a usage limit)."""

    async def complete(self, request: ProviderRequest) -> ProviderCompletion:
        arguments = [
            "exec", "-", "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
            "--ignore-rules", "--color", "never", "--cd", str(self.working_directory), "--json",
            "-c", "mcp_servers={}",
        ]
        for setting in CODEX_LOCKDOWN_CONFIG:
            arguments.extend(("-c", setting))
        for feature in CODEX_DISABLED_FEATURES:
            arguments.extend(("--disable", feature))
        model = self._model_argument(request.model)
        if model is not None:
            arguments.extend(("--model", model))
        result = await self.runner.run(
            self.command,
            arguments,
            input_text=request.prompt,
            working_directory=self.working_directory,
        )
        if result.return_code != 0:
            failure = self._failure(result)
            reason = _stderr_reason(result.stderr)
            raise ProviderError(f"{failure}: {reason}" if reason else str(failure), retryable=failure.retryable)
        messages: list[str] = []
        usage: dict[str, int] = {}
        for line in result.stdout.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            item = event.get("item")
            if (event.get("type") == "item.completed" and isinstance(item, dict)
                    and item.get("type") == "agent_message" and isinstance(item.get("text"), str)):
                messages.append(item["text"])
            if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                usage = _strict_session_usage(event["usage"])
        if not messages:
            raise ProviderError("Codex host session returned no final agent message")
        self.last_usage = usage
        return self._completion(messages[-1], usage, "codex_session")


@dataclass(slots=True)
class OAuthOnlyGeminiSessionAdapter(GeminiSessionAdapter):
    """Gemini seat that is ready only on positive evidence of the personal OAuth login.

    The wheel's probe also answers ready for ``GEMINI_API_KEY`` or ``GOOGLE_GENAI_USE_VERTEXAI``;
    both are metered (Vertex AI bills a cloud project), so neither makes this seat ready."""

    settings_path: Path | None = None

    async def probe(self, model: str) -> bool:
        return shutil.which(self.command) is not None and self._personal_oauth_selected()

    async def complete(self, request: ProviderRequest) -> ProviderCompletion:
        # full_40 runs do not consult probes, so the billing guard is enforced on every call.
        if not self._personal_oauth_selected():
            raise ProviderError(
                "Gemini host session is not on the personal OAuth login (Vertex AI and API keys are "
                "metered); the seat is refused",
                retryable=False,
            )
        return await GeminiSessionAdapter.complete(self, request)

    def _personal_oauth_selected(self) -> bool:
        settings = self.settings_path or Path.home() / ".gemini" / "settings.json"
        try:
            payload = json.loads(settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        selected: set[str] = set()

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                for key, value in node.items():
                    if key in {"selectedType", "selectedAuthType"} and isinstance(value, str):
                        selected.add(value.strip().lower())
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(payload)
        return selected == {"oauth-personal"}


# Claude Code takes its OAuth token from the env block of its config directory's settings.json in
# preference to the process environment (verified on FORGE, 2026-12-19: a valid-shaped token placed
# in the child env was ignored while the settings token answered, and a different config directory's
# settings token was the one used). A second account therefore cannot be selected through the
# runner's environment; it is selected by pointing CLAUDE_CONFIG_DIR at a directory whose
# settings.json carries that account's token under the standard key name.
CLAUDE_PRIMARY_TOKEN_VARIABLE = "CLAUDE_CODE_OAUTH_TOKEN"
CLAUDE_FALLBACK_TOKEN_VARIABLE = "CLAUDE_CODE_OAUTH_TOKEN_FALLBACK"


class _AuthClassFailure(ProviderError):
    """Internal to the dual-token Claude adapter: the serving account's auth standing failed.

    Carries the plain ProviderError the wheel's adapter would have raised, so nothing outside the
    adapter ever sees this subclass."""

    def __init__(self, error: ProviderError) -> None:
        super().__init__(str(error), retryable=error.retryable)
        self.provider_error = error


def _claude_auth_failure(result: SessionCommandResult, payload: Any) -> bool:
    """True when a failed Claude call blames the serving account's authentication standing."""
    if isinstance(payload, dict):
        status = payload.get("api_error_status")
        if isinstance(status, int) and status in (401, 403):
            return True
        code = payload.get("api_error_code")
        if isinstance(code, str) and ("oauth" in code.lower() or "auth" in code.lower()):
            return True
    combined = f"{result.stdout}\n{result.stderr}".lower()
    return any(marker in combined for marker in (
        "oauth_not_allowed_for_organization", "failed to authenticate", "invalid authentication",
        "not logged in", "please log in", "unauthorized",
    ))


@dataclass(slots=True)
class DualTokenClaudeSessionAdapter(ClaudeSessionAdapter):
    """Claude seat with a second-account OAuth fallback (Bob's order, 2026-12-19).

    Both setup-tokens live in the env block of the Claude config's settings.json:
    ``CLAUDE_CODE_OAUTH_TOKEN`` (primary account) and ``CLAUDE_CODE_OAUTH_TOKEN_FALLBACK`` (the
    second account). A call runs on the primary exactly as the wheel's adapter runs it. Only an
    auth-class failure (the API answering 401/403 for the token, e.g. the primary organisation
    has disabled subscription access) retries, once, on the fallback account; a usage limit, an
    overload or any other failure raises at once, and if the fallback also fails auth the
    primary's error is the one raised. The retry runs with ``CLAUDE_CONFIG_DIR`` pointed at a
    private slot directory whose settings.json carries the fallback token under the standard key
    name; the directory is created per attempt under the seat's working directory (its
    settings.json is mode 0600) and removed when the attempt ends. Token values never reach a
    log, an error or a completion: provenance records only the slot label, in
    ``last_account_slot``.
    """

    settings_path: Path | None = None
    last_account_slot: str | None = field(default=None, init=False)

    async def complete(self, request: ProviderRequest) -> ProviderCompletion:
        slots = self._token_slots()
        if len(slots) < 2:
            # No fallback token placed (or the settings are unreadable): the wheel's behavior,
            # one attempt on the runner as configured.
            try:
                completion = await self._attempt(self.runner, request)
            except _AuthClassFailure as failure:
                raise failure.provider_error from None
            if slots:
                self.last_account_slot = slots[0][0]
            return completion
        primary_error: ProviderError | None = None
        for label, token in slots:
            try:
                if label == "primary":
                    completion = await self._attempt(self.runner, request)
                else:
                    with self._slot_runner(token) as runner:
                        completion = await self._attempt(runner, request)
            except _AuthClassFailure as failure:
                if label == "primary":
                    primary_error = failure.provider_error
                continue
            self.last_account_slot = label
            if label != "primary":
                _LOG.info(
                    "claude session served by the %s account slot after a primary auth failure", label)
            return completion
        raise primary_error if primary_error is not None else ProviderError(
            "Claude host session failed on every account slot")

    async def _attempt(self, runner: SessionCommandRunner,
                       request: ProviderRequest) -> ProviderCompletion:
        """One call: the wheel's ClaudeSessionAdapter.complete, on the given runner."""
        arguments = [
            "-p", "--output-format", "json", "--permission-mode", "plan", "--tools=",
            "--no-session-persistence", "--safe-mode", "--disable-slash-commands",
            "--effort", "low",
        ]
        model = self._model_argument(request.model)
        if model is not None:
            arguments.extend(("--model", model))
        result = await runner.run(
            self.command,
            arguments,
            input_text=request.prompt,
            working_directory=self.working_directory,
        )
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            payload = None
        if result.return_code != 0 or not isinstance(payload, dict) or payload.get("is_error") is True:
            error = self._failure(result)
            if _claude_auth_failure(result, payload):
                raise _AuthClassFailure(error)
            raise error
        text = payload.get("result")
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("Claude host session returned no result text")
        usage = payload.get("usage", {})
        self.last_usage = _strict_session_usage(usage)
        return self._completion(text, self.last_usage, "claude_session")

    def _token_slots(self) -> list[tuple[str, str]]:
        """(slot label, token) pairs from the settings env block, primary first; values stay local."""
        path = self.settings_path or Path.home() / ".claude" / "settings.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        env = payload.get("env") if isinstance(payload, dict) else None
        if not isinstance(env, dict):
            return []
        slots: list[tuple[str, str]] = []
        for label, variable in (("primary", CLAUDE_PRIMARY_TOKEN_VARIABLE),
                                ("fallback", CLAUDE_FALLBACK_TOKEN_VARIABLE)):
            value = env.get(variable)
            if isinstance(value, str) and value.strip() and all(value != held for _, held in slots):
                slots.append((label, value))
        return slots

    @contextlib.contextmanager
    def _slot_runner(self, token: str):
        """The seat's runner re-pointed at a private config directory holding ``token``.

        A runner without environment overrides cannot be re-pointed; it is yielded unchanged and
        the attempt runs on the primary configuration (the production runner always carries
        overrides)."""
        runner = self.runner
        if not hasattr(runner, "environment_overrides"):
            yield runner
            return
        slot_directory = Path(tempfile.mkdtemp(prefix=".account-slot-", dir=self.working_directory))
        try:
            settings = slot_directory / "settings.json"
            settings.write_text(
                json.dumps({"env": {CLAUDE_PRIMARY_TOKEN_VARIABLE: token}}), encoding="utf-8")
            settings.chmod(0o600)
            attempt = copy.copy(runner)
            attempt.environment_overrides = {
                **runner.environment_overrides, "CLAUDE_CONFIG_DIR": str(slot_directory)}
            yield attempt
        finally:
            shutil.rmtree(slot_directory, ignore_errors=True)


# Muse (Meta) speaks the Muse Session Protocol (MSP, schema version 1) through `muse serve`. The
# seat call was originally the sessionless `model/complete` method (PLAN-V2 route A1, approved
# 2026-12-18), but on 2026-12-20 the provider's sessionless route was proven to substitute
# muse-spark-1.3 for the pinned muse-wonder-1.0 on this account (every other pin honored, sessions
# unaffected; see the maximalist-reconstructed evidence record
# .evidence/2026-12-20-muse-wonder-completion-remap.md, PR #8). Bob approved rebuilding the lane on
# the MSP session route the same day. The wire shape below is the one the FORGE host (Muse 1.5.1)
# answered on 2026-12-20: `initialize` requires a clientInfo, an `initialized` notification must
# follow before any method, `session/start` takes a UUIDv7 commandId plus the modelId and binds the
# session to that model (the start result's Session carries the bound modelId), `turn/start` takes a
# UUIDv7 commandId and [{type: "text", text}] input parts, the reply arrives as `item/completed`
# notifications whose item kind is `agentMessage` (its text is the accumulated reply), per-call usage
# and the serving model arrive as `session/tokenUsage` (modelId and reportedModelId), the turn ends
# with a `turn/completed` notification (terminal completed|failed|cancelled), and `session/leave`
# releases the session (admission ack, then a `session/leaveCompleted` notification). A leave issued
# immediately after a turn is rejected `commandRejected: runtime_busy` while the host settles the
# turn; it is retryable and an immediate retry is accepted (measured 2026-12-20).
#
# Two sessionless constraints do NOT carry over (both probed on FORGE 2026-12-20): the
# 12,000-character admission limit lives only on `model/complete` — session turns accepted prompts
# of 17k, 63k and 130k characters (the model's context limit is ~1M tokens), so no caller-side
# split/trim is needed on this route; and MSP turns carry no maxTokens field, so the seat's output
# envelope is enforced by the caller (SessionSeatAdapter) from the reported usage, exactly as for
# the other CLIs. The host is still launched per call, pinned to the seat's one model, with shell
# and write disabled, and is always torn down; the session's bound model and every usage report's
# serving model are verified against the pin, fail closed.
MUSE_WONDER_MODEL = "muse-wonder-1.0"
MUSE_CLIENT_INFO = {"name": "echo_fusion_worker", "version": "0.2.5"}
# The seat is non-interactive: a mode the host already defines is selected, never constructed.
# denyUnmatched denies anything no policy matches instead of asking a client that cannot answer;
# with shell and write disabled at the host there is nothing for a text turn to ask about (probed
# 2026-12-20: plain turns under denyUnmatched raise no approval or user-input requests).
MUSE_SESSION_APPROVAL_MODE = "denyUnmatched"
# The close phase after a turn: leave is retried inside this budget, then the host dies regardless.
MUSE_LEAVE_BUDGET_SECONDS = 20.0
MUSE_LEAVE_RETRY_SECONDS = 1.0


def _uuid7() -> str:
    """A UUIDv7 command id; the MSP host validates the version and variant bits of a commandId."""
    millis = int(time.time() * 1000)
    rand_a = int.from_bytes(os.urandom(2), "big") & 0x0FFF
    rand_b = int.from_bytes(os.urandom(8), "big") & 0x3FFF_FFFF_FFFF_FFFF
    value = (millis << 80) | (0x7 << 76) | (rand_a << 64) | (0x2 << 62) | rand_b
    return str(uuid.UUID(int=value))


class SubprocessMuseServeTransport:
    """One MSP session exchange with a freshly spawned `muse serve` host over stdio.

    The host is launched pinned to one model for its whole lifetime, with shell and write disabled.
    The exchange is initialize -> initialized -> session/start (pinned model, denyUnmatched) ->
    turn/start -> item/completed + session/tokenUsage notifications -> turn/completed ->
    session/leave -> session/leaveCompleted. The session is closed on every path (a leave rejected
    while the host settles the turn is retried inside a bounded budget) and the host process group
    is always torn down when the exchange ends, whether it succeeded or not. Definite failures
    surface as ProviderError; elapsed deadlines remain uncertain TimeoutError results.
    """

    def complete(
        self,
        *,
        command: tuple[str, ...],
        environment: dict[str, str],
        working_directory: Path,
        prompt: str,
        max_output_tokens: int,
        timeout_seconds: float,
        oom_score_adj: int | None = 500,
    ) -> tuple[str, str | None, dict[str, int]]:
        # max_output_tokens is the caller's reserved envelope. MSP turns carry no output cap, so it
        # is not sent on the wire; the caller enforces it from the usage reported here.
        deadline = time.monotonic() + timeout_seconds
        argv = _with_oom_score(list(command), oom_score_adj)
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env=environment,
                cwd=str(working_directory),
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise ProviderError(f"muse CLI is not available: {exc.filename or command[0]}") from exc
        except OSError as exc:
            raise ProviderError(f"muse serve host could not be started: {exc}") from exc
        lines: Queue[str | None] = Queue()

        def _pump() -> None:
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    lines.put(line)
            except Exception:  # noqa: BLE001 - a dead stream ends the exchange via the None sentinel
                pass
            lines.put(None)

        threading.Thread(target=_pump, daemon=True).start()
        session_id: str | None = None
        turn_settled = False
        try:
            pinned = self._pinned_model(command)
            self._send(process, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                 "params": {"clientInfo": MUSE_CLIENT_INFO}})
            self._await_response(process, lines, request_id=1, deadline=deadline)
            self._send(process, {"jsonrpc": "2.0", "method": "initialized", "params": {}})
            session_id, bound = self._start_session(process, lines, pinned=pinned, deadline=deadline)
            if bound is not None and bound != pinned:
                raise ProviderError(
                    f"muse serve host bound the session to {bound} instead of the pinned {pinned}; "
                    "refusing the session",
                    retryable=False,
                )
            result = self._run_turn(process, lines, session_id=session_id, prompt=prompt,
                                    pinned=pinned, bound=bound, deadline=deadline)
            turn_settled = True
            return result
        finally:
            if session_id is not None:
                self._close_session(process, lines, session_id=session_id,
                                    timeout_seconds=timeout_seconds, stop=not turn_settled)
            self._teardown(process)

    @staticmethod
    def _pinned_model(command: tuple[str, ...]) -> str:
        for index, part in enumerate(command):
            if part == "--model" and index + 1 < len(command):
                return command[index + 1]
        raise ProviderError("muse serve command carries no --model pin to bind the session to")

    def _start_session(self, process: subprocess.Popen, lines: Queue, *, pinned: str,
                       deadline: float) -> tuple[str, str | None]:
        self._send(process, {"jsonrpc": "2.0", "id": 2, "method": "session/start",
                             "params": {"commandId": _uuid7(), "modelId": pinned,
                                        "approvalMode": MUSE_SESSION_APPROVAL_MODE}})
        result = self._await_response(process, lines, request_id=2, deadline=deadline)
        session = result.get("session") if isinstance(result, dict) else None
        if not isinstance(session, dict) or not isinstance(session.get("sessionId"), str):
            raise ProviderError("muse serve host returned no session for session/start")
        bound = session.get("modelId")
        return session["sessionId"], bound if isinstance(bound, str) else None

    def _run_turn(self, process: subprocess.Popen, lines: Queue, *, session_id: str, prompt: str,
                  pinned: str, bound: str | None,
                  deadline: float) -> tuple[str, str | None, dict[str, int]]:
        self._send(process, {"jsonrpc": "2.0", "id": 3, "method": "turn/start",
                             "params": {"commandId": _uuid7(), "sessionId": session_id,
                                        "input": [{"type": "text", "text": prompt}]}})
        ack = self._await_response(process, lines, request_id=3, deadline=deadline)
        turn_id = ack.get("turnId") if isinstance(ack, dict) else None
        if not isinstance(turn_id, str) or not turn_id:
            raise ProviderError("muse serve host returned no turnId for turn/start")
        texts: list[str] = []
        usage: dict[str, int] = {}
        reported_served: str | None = None
        mismatch: str | None = None
        while True:
            message = self._next_message(process, lines, deadline=deadline)
            params = message.get("params")
            if not isinstance(params, dict) or params.get("sessionId") != session_id:
                continue
            method = message.get("method")
            if method == "item/completed":
                item = params.get("item")
                if (isinstance(item, dict) and item.get("kind") == "agentMessage"
                        and item.get("turnId") in (None, turn_id)):
                    text = item.get("text")
                    if isinstance(text, str):
                        texts.append(text)
            elif method == "session/tokenUsage":
                if params.get("turnId") not in (None, turn_id):
                    continue
                for reporter in ("reportedModelId", "modelId"):
                    reported = params.get(reporter)
                    if isinstance(reported, str) and reported:
                        if reported != pinned and mismatch is None:
                            mismatch = reported
                        reported_served = reported
                        break
                raw_usage = params.get("usage")
                if isinstance(raw_usage, dict):
                    for key in ("inputTokens", "outputTokens"):
                        if isinstance(raw_usage.get(key), int) and raw_usage[key] >= 0:
                            usage[key] = usage.get(key, 0) + raw_usage[key]
            elif method == "turn/completed" and params.get("turnId") == turn_id:
                terminal = params.get("terminal")
                if terminal != "completed":
                    detail = params.get("reason")
                    error = params.get("error")
                    if not isinstance(detail, str) or not detail:
                        detail = error.get("message") if isinstance(error, dict) else None
                    raise ProviderError(
                        f"muse session turn {terminal or 'did not complete'}"
                        + (f": {detail}" if isinstance(detail, str) and detail else "")
                    )
                served = mismatch if mismatch is not None else (reported_served or bound)
                if served is None:
                    raise ProviderError(
                        "muse serve host never reported which model served the turn; "
                        "refusing the response",
                        retryable=False,
                    )
                return "".join(texts), served, usage

    def _close_session(self, process: subprocess.Popen, lines: Queue, *, session_id: str,
                       timeout_seconds: float, stop: bool) -> None:
        # Best-effort by design: the verdict of the call is already made, and the host process group
        # is torn down right after this returns either way. A leave sent while the host is still
        # settling the turn is rejected commandRejected (runtime_busy, retryable), so retry inside
        # the budget; any other rejection ends the attempt. Nothing here may raise.
        budget = min(MUSE_LEAVE_BUDGET_SECONDS, max(3.0, timeout_seconds * 0.25))
        deadline = time.monotonic() + budget
        retry = min(MUSE_LEAVE_RETRY_SECONDS, budget / 5.0)
        request_id = 4
        while True:
            request_id += 1
            try:
                self._send(process, {"jsonrpc": "2.0", "id": request_id, "method": "session/leave",
                                     "params": {"commandId": _uuid7(), "sessionId": session_id,
                                                "stop": stop}})
                self._await_response(process, lines, request_id=request_id, deadline=deadline)
            except ProviderError as exc:
                if "commandRejected" not in str(exc) and "runtime_busy" not in str(exc):
                    return
                if time.monotonic() + retry >= deadline:
                    return
                time.sleep(retry)
                continue
            except Exception:  # noqa: BLE001 - close is best-effort; teardown is the guarantee
                return
            break
        # The ack is admission only; the release lands as session/leaveCompleted. Wait out the
        # rest of the budget for it, but never past it.
        while time.monotonic() < deadline:
            try:
                message = self._next_message(process, lines, deadline=deadline)
            except Exception:  # noqa: BLE001
                return
            params = message.get("params")
            if (message.get("method") == "session/leaveCompleted" and isinstance(params, dict)
                    and params.get("sessionId") == session_id):
                return

    @staticmethod
    def _teardown(process: subprocess.Popen) -> None:
        # The serve host leads its own session (start_new_session), so the whole group dies with it:
        # a descendant that outlived the host must not outlive the seat call either.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.terminate()
            except Exception:  # noqa: BLE001 - teardown is best-effort, the verdict is already made
                pass
        try:
            process.wait(timeout=5)
        except Exception:  # noqa: BLE001 - escalate to SIGKILL below
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    process.kill()
                except Exception:  # noqa: BLE001
                    pass
            try:
                process.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _send(process: subprocess.Popen, payload: dict[str, Any]) -> None:
        assert process.stdin is not None
        try:
            process.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
            process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise ProviderError("muse serve host closed its input stream") from exc

    def _next_message(self, process: subprocess.Popen, lines: Queue, *, deadline: float) -> dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("muse serve deadline elapsed; remote completion is uncertain")
        try:
            line = lines.get(timeout=remaining)
        except Empty as exc:
            raise TimeoutError("muse serve deadline elapsed; remote completion is uncertain") from None
        if line is None:
            raise ProviderError("muse serve host closed the stream before completing the request")
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            return {}
        if not isinstance(value, dict):
            return {}
        if "method" in value and "id" in value:
            # A server->client request (approval/userInput). The seat is non-interactive and
            # answers none of them; refusing unblocks the host to fail the call closed instead
            # of waiting on a decision this client will never make.
            self._send(process, {"jsonrpc": "2.0", "id": value["id"],
                                 "error": {"code": -32603,
                                           "message": "the muse seat client answers no server requests"}})
            return {}
        return value

    def _await_response(self, process: subprocess.Popen, lines: Queue, *, request_id: int,
                        deadline: float) -> Any:
        # Notifications may interleave; scan until the matching response id or the deadline.
        # Notifications seen here are dropped: the turn's own notifications are consumed by
        # _run_turn, and no request before it emits any the caller needs.
        while True:
            message = self._next_message(process, lines, deadline=deadline)
            if message.get("id") == request_id:
                if isinstance(message.get("error"), dict):
                    error = message["error"]
                    raise ProviderError(
                        f"muse serve host rejected the request: {error.get('message', error)}"
                    )
                result = message.get("result")
                return result if isinstance(result, dict) else {}


@dataclass(slots=True)
class MuseSessionAdapter(HostSessionAdapter):
    """Muse seat: one MSP session (start -> one turn -> leave) through a `muse serve` host.

    The host is launched per call, pinned to muse-wonder-1.0, with shell and write disabled, and is
    always torn down. The adapter serves only its pinned model: the session's bound model is
    verified at start and the serving model reported with the turn's usage is verified per call,
    and any response whose reported serving model differs is refused. Absent binary, absent
    sign-in (the host then refuses the session or fails the turn, verified on FORGE 2026-12-19
    before Bob's sign-in), host errors and empty replies are ProviderError. Deadlines preserve
    uncertainty so the run cannot automatically replay possibly completed provider work.
    """

    command: str = "muse"
    pinned_model: str = MUSE_WONDER_MODEL
    transport: SubprocessMuseServeTransport = field(default_factory=SubprocessMuseServeTransport)

    async def probe(self, model: str) -> bool:
        # `muse --version` proves the binary; `muse usage` is a local auth read that exits 0 only
        # on a stored sign-in (exit 1 "not logged in" on FORGE 2026-12-19). Neither calls a model.
        try:
            version = await asyncio.wait_for(
                self.runner.run(
                    self.command,
                    ["--version"],
                    input_text="",
                    working_directory=self.working_directory,
                ),
                timeout=self.readiness_timeout_seconds,
            )
            if version.return_code != 0 or "muse" not in version.stdout.lower():
                return False
            usage = await asyncio.wait_for(
                self.runner.run(
                    self.command,
                    ["usage"],
                    input_text="",
                    working_directory=self.working_directory,
                ),
                timeout=self.readiness_timeout_seconds,
            )
        except (OSError, ProviderError, TimeoutError, asyncio.TimeoutError):
            return False
        return usage.return_code == 0

    async def complete(self, request: ProviderRequest) -> ProviderCompletion:
        wanted = self._model_argument(request.model)
        if wanted is not None and wanted != self.pinned_model:
            raise ProviderError(
                f"muse session seats serve only the pinned {self.pinned_model}; {wanted} is refused",
                retryable=False,
            )
        runner = self.runner
        environment = scrubbed_environment(
            allowed=getattr(runner, "allowed_environment", frozenset()),
            overrides=getattr(runner, "environment_overrides", {}),
        )
        timeout = float(getattr(runner, "timeout_seconds", 420.0))
        try:
            text, served, usage = await asyncio.wait_for(
                asyncio.to_thread(
                    self.transport.complete,
                    command=(
                        self.command,
                        "serve",
                        "--provider",
                        "meta",
                        "--model",
                        self.pinned_model,
                        "--disable-shell",
                        "--disable-write",
                    ),
                    environment=environment,
                    working_directory=self.working_directory,
                    prompt=request.prompt,
                    max_output_tokens=int(request.max_output_tokens),
                    timeout_seconds=timeout,
                    oom_score_adj=getattr(runner, "oom_score_adj", 500),
                ),
                # The transport's own deadline governs the turn; this grace covers its bounded
                # session-close phase (leave retries) before the host is torn down.
                timeout=timeout + MUSE_LEAVE_BUDGET_SECONDS + 10.0,
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise TimeoutError("muse session deadline elapsed; remote completion is uncertain") from exc
        if served is not None and served != self.pinned_model:
            raise ProviderError(
                f"muse serve host answered as {served} instead of the pinned {self.pinned_model}; "
                "refusing the response",
                retryable=False,
            )
        if not text.strip():
            raise ProviderError("muse serve host returned no result text")
        self.last_usage = usage
        live_transport = type(self.transport) is SubprocessMuseServeTransport
        reply = _transport_reply(
            text, served_model=served, backend_id="muse_msp:meta",
            runtime_kind="live" if live_transport else "offline_test",
            evidence_source="muse_msp_turn.served_model" if live_transport else "offline_fixture",
        )
        return self._completion(reply, _strict_session_usage(usage), "muse_session")


_ADAPTERS: dict[str, type[HostSessionAdapter]] = {
    "codex": LockedDownCodexSessionAdapter,
    "claude": DualTokenClaudeSessionAdapter,
    "grok": GrokSessionAdapter,
    "gemini": OAuthOnlyGeminiSessionAdapter,
    "copilot": CopilotSessionAdapter,
    "muse": MuseSessionAdapter,
}


@dataclass
class SessionSeatAdapter:
    """ProviderAdapter around one host CLI adapter; every failure stays inside its own seat."""

    cli: str
    inner: HostSessionAdapter
    probe_ttl_seconds: float = 300.0
    failed_probe_ttl_seconds: float = 60.0
    _probes: dict[str, tuple[float, bool]] = field(default_factory=dict, init=False, repr=False)

    probe_verifies_network: ClassVar[bool] = False
    auth_mode: ClassVar[str] = "host_session"
    metering: ClassVar[str] = SESSION_METERING

    async def complete(self, request: ProviderRequest) -> ProviderCompletion:
        cap = int(request.max_output_tokens)
        if request.phase == COUNCIL_PHASE:
            # A council turn sets its own length (a build-heavy implementer writes whole files).
            hint = request.context.get("length_hint_words") if isinstance(request.context, dict) else None
            prompt = request.prompt + (f"\n\nAim for under {int(hint)} words." if hint else "")
        else:
            trinity = request.phase == "trinity"
            prompt = request.prompt + (TRINITY_JSON_INSTRUCTION if trinity else "")
            # A wider envelope buys thinking headroom, not a longer answer: run seats stay at 512 words.
            # A session judge reserves max(session floor, Trinity reserve), so its cap can be 6144; its verdict
            # stays at the 1024 words it was asked for at the 4096 Trinity reserve.
            words = max(120, min(cap // 4, TRINITY_ANSWER_WORDS if trinity else SESSION_ANSWER_WORDS))
            prompt = f"{prompt}\n\nKeep the entire response under {words} words."
        try:
            completion = await self.inner.complete(replace(request, prompt=prompt))
        except (ProviderError, TimeoutError):
            raise
        except Exception as exc:  # noqa: BLE001 - CancelledError is a BaseException and still propagates
            # Deadlines deliberately reach the controller as uncertain outcomes; any
            # other surprise from a CLI adapter (e.g. malformed output) must fail this seat, not the run.
            raise ProviderError(
                f"{self.cli} host session call failed: {type(exc).__name__}", retryable=False
            ) from exc
        observed = (
            completion.output_tokens
            if completion.output_tokens is not None
            else estimate_tokens(completion.text)
        )
        if observed > cap:
            raise ProviderError(
                f"{self.cli} host session reply measured {observed} output tokens, above the reserved "
                f"{cap}; the seat fails instead of overrunning the run budget",
                retryable=False,
            )
        # A CLI reports the tokens of its own harness (system prompt, cache), which this run neither
        # reserved nor pays for. They stay in ``inner.last_usage``; the run ledger keeps its own
        # reservation for the prompt it sent and the output tokens observed here.
        return ProviderCompletion(
            text=completion.text,
            output_tokens=completion.output_tokens,
            usage_source=completion.usage_source,
        )

    async def probe(self, model: str) -> bool:
        now = time.monotonic()
        cached = self._probes.get(model)
        if cached is not None:
            ttl = self.probe_ttl_seconds if cached[1] else self.failed_probe_ttl_seconds
            if now - cached[0] < ttl:
                return cached[1]
        try:
            ready = bool(await self.inner.probe(model))
        except Exception:  # noqa: BLE001 - an unreadable login is "not ready", never a crash in /health
            ready = False
        self._probes[model] = (now, ready)
        return ready


def _default_command(cli: str) -> str:
    """The adapter's own executable name (slotted dataclasses keep defaults only in their fields)."""
    return next(item.default for item in fields(_ADAPTERS[cli]) if item.name == "command")


def _bounded_int(value: Any, fallback: int, floor: int, ceiling: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = fallback
    return min(max(floor, parsed), ceiling)


async def session_judge_canary(provider: str, model: str, prompt: str, cap: int, *, working_directory: str | Path,
                               runner: Any = None) -> tuple[str | None, str | None, int]:
    """One Trinity-phase call through the same CLI, binary, login and lockdown the worker's judge seat uses.

    Returns ``(text, error, latency_ms)``; ``error`` is set and ``text`` is None when the CLI call fails."""
    if not is_session_provider(provider):
        raise ValueError(f"{provider!r} is not a subscription-CLI provider (expected <cli>{SESSION_SUFFIX})")
    cli = provider.strip().lower()[: -len(SESSION_SUFFIX)]
    commands, homes = _session_locations((cli,))
    plan = SessionSeatPlan(clis=(cli,), models={cli: (model,)}, seats_per_cli=1, concurrency=1,
                           timeout_seconds=SESSION_JUDGE_CANARY_TIMEOUT_SECONDS, output_tokens=cap,
                           working_directory=Path(working_directory), runner=runner, commands=commands, homes=homes)
    providers = ProviderRegistry()
    plan.register(providers, CostTable(rates=[], free_providers=set()))
    request = ProviderRequest(provider=session_provider_name(cli), seat_id="roster_judge_canary", model=model,
                              role="judge", prompt=prompt, context={}, phase="trinity", max_output_tokens=int(cap))
    started = time.monotonic()
    try:
        completion = await providers.adapter_for(request.provider).complete(request)
    except ProviderError as exc:
        return None, str(exc)[:240], int((time.monotonic() - started) * 1000)
    return completion.text, None, int((time.monotonic() - started) * 1000)


COUNCIL_PHASE = "council"
COUNCIL_MAX_MESSAGES = 64
COUNCIL_MAX_PROMPT_CHARS = 200_000
COUNCIL_MAX_OUTPUT_TOKENS = 8192
# A council caller names a length (64-8192 tokens); the CLI gets it as a word hint, and the seat fails only
# above this envelope. A council call has no run budget to protect, and Codex may count reasoning tokens.
COUNCIL_OUTPUT_ENVELOPE = 32_768
# One council call per CLI at a time, beside the run's own seats: with Codex, Grok and Claude on, the worst case is
# 3 CLIs x (2 run + 1 council) processes. Council calls are rare; deploy/session-seats.conf's MemoryHigh throttles
# before MemoryMax, and CLI children carry oom_score_adj 500, so pressure fails one seat, not the worker.
# A caller waits at most COUNCIL_QUEUE_SECONDS for its turn (well under the app's 480 s), then gets "busy".
COUNCIL_CONCURRENCY_PER_CLI = 1
COUNCIL_QUEUE_SECONDS = 90.0
_COUNCIL_ROLES = {"user": "USER", "assistant": "ASSISTANT"}


def council_transcript(system: str, messages: list[dict[str, Any]]) -> str:
    """One prompt for a CLI from a chat turn: the seat's system text, then the conversation in order.

    The CLIs take a single prompt, not a message list. Roles other than user/assistant, non-text content and
    oversized conversations are refused, so a council caller cannot smuggle tool results or blow the window."""
    if not isinstance(system, str):
        raise TypeError("system must be text")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list")
    if len(messages) > COUNCIL_MAX_MESSAGES:
        raise ValueError(f"at most {COUNCIL_MAX_MESSAGES} messages per council call")
    lines: list[str] = []
    for message in messages:
        role = message.get("role") if isinstance(message, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if role not in _COUNCIL_ROLES or not isinstance(content, str):
            raise ValueError("each message needs role 'user' or 'assistant' and text content")
        lines.append(f"{_COUNCIL_ROLES[role]}: {content.strip()}")
    prompt = (f"{system.strip()}\n\nConversation so far:\n" + "\n\n".join(lines)
              + "\n\nReply to the last USER message as your seat. Answer in plain text; do not run tools.")
    if len(prompt) > COUNCIL_MAX_PROMPT_CHARS:
        raise ValueError(f"council prompt is {len(prompt)} characters; the limit is {COUNCIL_MAX_PROMPT_CHARS}")
    return prompt


def requested_session_clis(raw: str | None = None) -> tuple[str, ...]:
    """CLIs named by ``MAXIMALIST_SESSION_SEATS``; empty when the opt-in is off."""
    value = (os.environ.get(SESSION_SEATS_ENV, "") if raw is None else raw).strip().lower()
    if value in _OFF_VALUES:
        return ()
    if value in _ON_VALUES:
        return DEFAULT_SESSION_CLIS
    names = [item.strip() for item in value.split(",") if item.strip()]
    unknown = sorted(set(names) - set(SESSION_CLIS))
    if unknown:
        raise ValueError(
            f"{SESSION_SEATS_ENV} names unsupported CLIs {unknown}; choose from {list(SESSION_CLIS)}"
        )
    return tuple(dict.fromkeys(names))


def _session_models(clis: tuple[str, ...], raw: str | None = None) -> dict[str, tuple[str, ...]]:
    """``codex=gpt-a,gpt-b;grok=grok-4.6`` overrides the default model list of the named CLIs."""
    models = {cli: DEFAULT_SESSION_MODELS[cli] for cli in clis}
    value = os.environ.get(SESSION_MODELS_ENV, "") if raw is None else raw
    for entry in (item.strip() for item in value.split(";") if item.strip()):
        cli, separator, listed = entry.partition("=")
        cli = cli.strip().lower()
        chosen = tuple(dict.fromkeys(item.strip() for item in listed.split(",") if item.strip()))
        if not separator or cli not in SESSION_CLIS or not chosen:
            raise ValueError(f"{SESSION_MODELS_ENV} entry must be '<cli>=<model>[,<model>]': {entry!r}")
        if any(not _SAFE_MODEL.fullmatch(model) for model in chosen):
            raise ValueError(f"{SESSION_MODELS_ENV} has a model id with unsupported characters: {entry!r}")
        if cli in models:
            models[cli] = chosen
    return models


def _session_locations(clis: tuple[str, ...], source: dict[str, str] | None = None
                       ) -> tuple[dict[str, str], dict[str, str]]:
    """Per-CLI executable and login-directory overrides; both must be absolute paths."""
    values = os.environ if source is None else source
    commands: dict[str, str] = {}
    homes: dict[str, str] = {}
    for cli in clis:
        for template, target in ((SESSION_BIN_ENV, commands), (SESSION_HOME_ENV, homes)):
            name = template.format(cli=cli.upper())
            raw = (values.get(name) or "").strip()
            if not raw:
                continue
            if not Path(raw).is_absolute():
                raise ValueError(f"{name} must be an absolute path: {raw!r}")
            if target is homes and cli not in CLI_HOME_VARIABLE:
                raise ValueError(f"{name} is not supported: {cli} has no login-directory variable")
            target[cli] = raw
    return commands, homes


@dataclass(slots=True)
class SessionSeatPlan:
    """Which CLIs take seats, how many, and the limits that keep one CLI from affecting the rest."""

    clis: tuple[str, ...]
    models: dict[str, tuple[str, ...]]
    seats_per_cli: int
    concurrency: int
    timeout_seconds: float
    output_tokens: int
    working_directory: Path
    runner: Any = None
    commands: dict[str, str] = field(default_factory=dict)
    homes: dict[str, str] = field(default_factory=dict)
    # Roster Trinity judges answered by these CLIs (``<cli>_session::<model>``); set by the engine.
    judges: tuple[str, ...] = ()
    # Per-CLI cap on concurrent council calls (POST /session/complete), separate from run seats.
    council_gates: dict[str, asyncio.Semaphore] = field(default_factory=dict, repr=False)

    @classmethod
    def from_env(cls, *, state_dir: str | Path, request_timeout_seconds: float) -> "SessionSeatPlan | None":
        clis = requested_session_clis()
        if not clis:
            return None
        try:
            wanted_timeout = float(os.environ.get(SESSION_TIMEOUT_ENV, "") or 420.0)
        except ValueError:
            wanted_timeout = 420.0
        # Strictly inside the controller's own timeout, so the CLI deadline always fires first.
        timeout = min(max(1.0, wanted_timeout), max(1.0, float(request_timeout_seconds) - 5.0))
        commands, homes = _session_locations(clis)
        return cls(
            clis=clis,
            models=_session_models(clis),
            seats_per_cli=_bounded_int(os.environ.get(SESSION_SEATS_PER_CLI_ENV), 4, 1, 10),
            concurrency=_bounded_int(os.environ.get(SESSION_CONCURRENCY_ENV), 2, 1, 4),
            timeout_seconds=timeout,
            output_tokens=session_output_floor(),
            working_directory=Path(state_dir) / "session-runtime",
            commands=commands,
            homes=homes,
        )

    @property
    def provider_names(self) -> tuple[str, ...]:
        return tuple(session_provider_name(cli) for cli in self.clis)

    @property
    def seat_count(self) -> int:
        return self.seats_per_cli * len(self.clis)

    def provider_concurrency(self) -> dict[str, int]:
        return {name: self.concurrency for name in self.provider_names}

    def _lanes(self) -> list[tuple[str, str]]:
        """(cli, model) per session seat: CLIs alternate, each CLI cycles through its own models."""
        return [
            (cli, self.models[cli][turn % len(self.models[cli])])
            for turn in range(self.seats_per_cli)
            for cli in self.clis
        ]

    def mix_into(self, registry: SeatRegistry) -> SeatRegistry:
        """Replace ``seat_count`` of the swarm seats with session seats, spread evenly.

        Gate seats keep their round-robin order (the first ``N - session`` of today's layout); seat
        ids and roles are re-derived from the final position exactly as ``fleet_registry`` does.
        Trinity and planner are untouched."""
        total = len(registry.seats)
        lanes = self._lanes()
        if len(lanes) >= total:
            raise ValueError(
                f"{len(lanes)} session seats do not fit a {total}-seat registry; lower "
                f"{SESSION_SEATS_PER_CLI_ENV} or name fewer CLIs in {SESSION_SEATS_ENV}"
            )
        positions = {((2 * index + 1) * total) // (2 * len(lanes)): lane for index, lane in enumerate(lanes)}
        gate_seats = iter(registry.seats[: total - len(lanes)])
        seats: list[SeatConfig] = []
        for index in range(total):
            role = ROLE_FAMILIES[index % len(ROLE_FAMILIES)]
            identity = {"id": f"seat_{index + 1:02d}", "role": role, "domains": (role, "general")}
            lane = positions.get(index)
            if lane is None:
                seats.append(replace(next(gate_seats), **identity))
                continue
            cli, model = lane
            seats.append(
                SeatConfig(
                    provider=session_provider_name(cli),
                    model=model,
                    # The model family, not the CLI: a Codex seat is not independent of a gate GPT lane.
                    provider_family=session_family(cli, model),
                    independence_group=session_family(cli, model),
                    cost_class="free",
                    latency_class="slow",
                    privacy_class="external",
                    locality="remote",
                    **identity,
                )
            )
        mixed = SeatRegistry(seats=tuple(seats), trinity=registry.trinity, planner=registry.planner)
        mixed.validate(require_seats=total)
        return mixed

    def register(self, providers: ProviderRegistry, costs: CostTable) -> None:
        """Register one provider per CLI beside ``fleet_gate`` and mark each zero marginal cost."""
        for cli, name in zip(self.clis, self.provider_names):
            inner = _ADAPTERS[cli](
                working_directory=self.working_directory / cli,
                runner=self.runner or self.runner_for(cli),
                **({"command": self.commands[cli]} if cli in self.commands else {}),
                **({"settings_path": Path(self.homes[cli]) / "settings.json"}
                   if cli == "claude" and cli in self.homes else {}),
            )
            providers.register(name, SessionSeatAdapter(cli=cli, inner=inner))
            costs.free_providers.add(name)

    def council_models(self, cli: str) -> tuple[str, ...]:
        """Models a council call may name on ``cli``: its seat models plus its roster Trinity judges."""
        provider = session_provider_name(cli)
        judged = tuple(ref.partition(LANE_REF_SEPARATOR)[2] for ref in self.judges
                       if ref.partition(LANE_REF_SEPARATOR)[0] == provider)
        return tuple(dict.fromkeys((*self.models.get(cli, ()), *judged)))

    async def council_complete(self, providers: ProviderRegistry, *, cli: str, model: str, system: str,
                               messages: list[dict[str, Any]], max_output_tokens: int,
                               is_cancelled: Callable[[], Awaitable[bool]] | None = None) -> dict[str, Any]:
        """One swarm-council reply through a registered session CLI (same binary, login and lockdown as seats).

        Raises LookupError for a CLI this worker does not enable and ValueError/TypeError for a malformed
        conversation. A model the CLI does not seat answers as its first seat model (``model_fallback``).
        A CLI failure (usage limit, timeout, overrun), a full queue, or a caller that went away while queued
        is returned as ok=False; the last two start no CLI."""
        cli = str(cli).strip().lower()
        if cli not in self.clis:
            raise LookupError(f"{cli!r} is not an enabled session CLI on this worker; enabled: {list(self.clis)}")
        allowed = self.council_models(cli)
        if not allowed:
            raise LookupError(f"{cli} has no seat models on this worker")
        requested = str(model)
        model = requested if requested in allowed else allowed[0]
        prompt = council_transcript(system, messages)
        name = session_provider_name(cli)
        adapter = providers.adapter_for(name)
        if adapter is None:
            raise LookupError(f"{name} is not registered on this worker")
        wanted = _bounded_int(max_output_tokens, 2048, 64, COUNCIL_MAX_OUTPUT_TOKENS)
        request = ProviderRequest(provider=name, seat_id="council", model=model, role="council", prompt=prompt,
                                  context={"length_hint_words": max(150, wanted * 3 // 4)}, phase=COUNCIL_PHASE,
                                  max_output_tokens=COUNCIL_OUTPUT_ENVELOPE)
        base: dict[str, Any] = {"cli": cli, "model": model, "provider": name, "metering": SESSION_METERING}
        if model != requested:
            base.update(requested_model=requested, model_fallback=True)
        gate = self.council_gates.setdefault(cli, asyncio.Semaphore(COUNCIL_CONCURRENCY_PER_CLI))
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        try:
            await asyncio.wait_for(gate.acquire(), timeout=COUNCIL_QUEUE_SECONDS)
        except TimeoutError:
            return {**base, "ok": False, "error": f"the {cli} council seat is busy; try again shortly",
                    "latency_ms": elapsed()}
        try:
            if is_cancelled is not None and await is_cancelled():
                return {**base, "ok": False, "error": "the caller went away before the CLI started",
                        "latency_ms": elapsed()}
            try:
                completion = await adapter.complete(request)
            except TimeoutError:
                return {**base, "ok": False, "error": "session_completion_uncertain",
                        "error_type": "TimeoutError", "uncertain": True, "latency_ms": elapsed()}
            except ProviderError:
                return {**base, "ok": False, "error": "session_provider_failed",
                        "error_type": "ProviderError", "latency_ms": elapsed()}
        finally:
            gate.release()
        return {**base, "ok": True, "text": completion.text, "output_tokens": completion.output_tokens,
                "latency_ms": elapsed()}

    def runner_for(self, cli: str) -> BoundedSessionRunner:
        """One runner per CLI: each child sees only its own login variables, never another CLI's."""
        overrides = {CLI_HOME_VARIABLE[cli]: self.homes[cli]} if cli in self.homes else {}
        return BoundedSessionRunner(
            timeout_seconds=self.timeout_seconds,
            allowed_environment=CLI_ENVIRONMENT[cli],
            environment_overrides=overrides,
        )

    def check_output_budget(self, registry: SeatRegistry, *, per_call_cap: int, max_output_tokens: int) -> None:
        """Fail at start, not mid-run, when the first pass alone cannot be reserved."""
        session_reservation = max(self.output_tokens, per_call_cap)
        needed = sum(
            session_reservation if is_session_provider(seat.provider) else per_call_cap
            for seat in registry.seats
        )
        if needed > max_output_tokens:
            raise ValueError(
                f"session seats reserve {session_reservation} output tokens each; one pass over "
                f"{len(registry.seats)} seats needs {needed}, above MAXIMALIST_MAX_OUTPUT_TOKENS="
                f"{max_output_tokens}. Raise it or lower {SESSION_OUTPUT_ENV}/{SESSION_SEATS_PER_CLI_ENV}."
            )

    def describe(self) -> dict[str, Any]:
        return {
            "enabled_clis": list(self.clis),
            "provider_names": list(self.provider_names),
            "models": {cli: list(self.models[cli]) for cli in self.clis},
            "seat_count": self.seat_count,
            "seats_per_cli": self.seats_per_cli,
            "concurrency_per_cli": self.concurrency,
            "timeout_seconds": self.timeout_seconds,
            "reserved_output_tokens": self.output_tokens,
            "metering": SESSION_METERING,
            "metering_by_cli": {cli: COPILOT_METERING if cli == "copilot" else SESSION_METERING
                                for cli in self.clis},
            "trinity": list(self.judges),
            "planner": "fleet_gate",
            "commands": {cli: self.commands.get(cli, _default_command(cli)) for cli in self.clis},
            "login_directories": {cli: self.homes[cli] for cli in self.clis if cli in self.homes},
            "child_environment": "allowlist",
        }
