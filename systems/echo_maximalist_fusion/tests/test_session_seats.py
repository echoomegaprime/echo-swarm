"""Subscription-CLI session seats for fleet_live (fake runners only: no CLI call, no network)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CORE_WHEEL = (REPO_ROOT / "systems" / "maximalist_reconstructed_core" / "vendor"
              / "maximalist_reconstructed-0.6.0.dev1-py3-none-any.whl")
sys.path.insert(0, str(CORE_WHEEL))
sys.path.insert(0, str(REPO_ROOT / "systems" / "echo_maximalist_fusion" / "src"))

from maximalist_reconstructed import CostTable, ProviderRegistry  # noqa: E402
from maximalist_reconstructed.control import (  # noqa: E402
    BudgetExceeded,
    BudgetPolicy,
    ExecutionLedger,
    ProviderCircuitOpen,
    RunController,
)
from maximalist_reconstructed.providers import ProviderCompletion, ProviderError, ProviderRequest  # noqa: E402
from maximalist_reconstructed.session_providers import SessionCommandResult  # noqa: E402

from echo_fusion_worker import fleet_lanes, session_seats  # noqa: E402
from echo_fusion_worker.portable_core import PortableCoreEngine  # noqa: E402
from echo_fusion_worker.session_seats import (  # noqa: E402
    BoundedSessionRunner,
    DualTokenClaudeSessionAdapter,
    GrokSessionAdapter,
    MuseSessionAdapter,
    OAuthOnlyGeminiSessionAdapter,
    SessionSeatAdapter,
    SessionSeatPlan,
)

LANES = [
    ("openrouter", "anthropic/claude-opus-4-8", 15.0, 75.0),
    ("openrouter", "google/gemini-3.5-flash", 0.3, 2.5),
    ("fireworks", "accounts/fireworks/models/kimi-k2p6", 15.0, 75.0),
    ("together", "meta-llama/Llama-3.3-70B-Instruct-Turbo", 0.88, 0.88),
    ("together", "Qwen/Qwen2.5-72B-Instruct-Turbo", 1.2, 1.2),
    ("cloudflare", "@cf/nvidia/nemotron-3-120b-a12b", 15.0, 75.0),
    ("sambanova", "Meta-Llama-3.3-70B-Instruct", 0.6, 1.2),
    ("ollama-local-forge", "echo.qwen.local.openai_chat", 0.0, 0.0),
]
# The 40-seat layout of this roster before session seats existed, computed from a clean export of the
# base commit 9198377: the lane of every seat, and a digest over every field of every seat, Trinity
# and planner.
GOLDEN_SEAT_DIGEST = "cacb9b80b63948c01ebc1c57171575be8fab5d2a8a4601da5f2a724081af7156"
GOLDEN_SEAT_LANES = [
    "openrouter::anthropic/claude-opus-4-8",
    "openrouter::google/gemini-3.5-flash",
    "together::meta-llama/Llama-3.3-70B-Instruct-Turbo",
    "fireworks::accounts/fireworks/models/kimi-k2p6",
    "cloudflare::@cf/nvidia/nemotron-3-120b-a12b",
    "ollama-local-forge::echo.qwen.local.openai_chat",
    "together::Qwen/Qwen2.5-72B-Instruct-Turbo",
    "openrouter::anthropic/claude-opus-4-8",
    "openrouter::google/gemini-3.5-flash",
    "sambanova::Meta-Llama-3.3-70B-Instruct",
    "fireworks::accounts/fireworks/models/kimi-k2p6",
    "cloudflare::@cf/nvidia/nemotron-3-120b-a12b",
    "ollama-local-forge::echo.qwen.local.openai_chat",
    "together::Qwen/Qwen2.5-72B-Instruct-Turbo",
] * 3
GOLDEN_SEAT_LANES = GOLDEN_SEAT_LANES[:40]
SESSION_ENV = (
    session_seats.SESSION_SEATS_ENV,
    session_seats.SESSION_SEATS_PER_CLI_ENV,
    session_seats.SESSION_CONCURRENCY_ENV,
    session_seats.SESSION_MODELS_ENV,
    session_seats.SESSION_TIMEOUT_ENV,
    session_seats.SESSION_OUTPUT_ENV,
    "MAXIMALIST_FALLBACK_CONFIG",
    "MAXIMALIST_MAX_OUTPUT_TOKENS",
    "MAXIMALIST_MAX_OUTPUT_PER_CALL",
    "MAXIMALIST_REQUEST_TIMEOUT_SECONDS",
    "MAXIMALIST_FLEET_CONCURRENCY",
    "MAXIMALIST_PROVIDER_CONCURRENCY",
    *(f"MAXIMALIST_SESSION_{cli.upper()}_{kind}" for cli in session_seats.SESSION_CLIS for kind in ("BIN", "HOME")),
    "CODEX_HOME", "CLAUDE_CONFIG_DIR", "GROK_HOME",
)
BUDGET = type("B", (), {"max_calls": 120, "max_cost_usd": 5, "max_wall_s": 1200})()


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch) -> None:
    for name in SESSION_ENV:
        monkeypatch.delenv(name, raising=False)


def _roster(tmp_path: Path) -> Path:
    lanes = []
    for provider, model, rate_in, rate_out in LANES:
        lanes.append({"ref": fleet_lanes.lane_ref(provider, model), "provider": provider, "model": model,
                      "family": fleet_lanes.model_family(provider, model), "input_usd_per_million": rate_in,
                      "output_usd_per_million": rate_out,
                      "pricing_source": "local_zero_cost" if rate_in == 0 else "published_per_token",
                      "latency_ms": 900})
    document = {"schema": fleet_lanes.ROSTER_SCHEMA, "generated_at": time.time(),
                "lanes": lanes, "trinity": [lanes[0]["ref"], lanes[1]["ref"], lanes[2]["ref"]],
                "planner": lanes[3]["ref"]}
    path = tmp_path / "roster.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _runtime(tmp_path: Path, monkeypatch, **environment: str) -> PortableCoreEngine:
    monkeypatch.setenv("MAXIMALIST_FLEET_ROSTER", str(_roster(tmp_path)))
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    return PortableCoreEngine(runtime="fleet_live", state_dir=tmp_path / "state", capability_profile="off")


def _seat_rows(registry) -> list[list]:
    return [[seat.id, seat.provider, seat.model, seat.role, list(seat.domains), seat.provider_family,
             seat.independence_group, seat.cost_class, seat.latency_class, seat.privacy_class, seat.locality]
            for seat in (*registry.seats, *registry.trinity, registry.planner)]


def _request(provider: str, model: str, *, prompt: str = "question", cap: int = 2048,
             seat_id: str = "seat_02", phase: str = "independent") -> ProviderRequest:
    return ProviderRequest(provider=provider, seat_id=seat_id, model=model, role="critic", prompt=prompt,
                           context={}, phase=phase, max_output_tokens=cap)


class FakeRunner:
    """Scripted SessionCommandRunner: records every argv, never starts a process."""

    def __init__(self, result: SessionCommandResult | Exception | None = None) -> None:
        self.result = result or SessionCommandResult(0, "answer", "")
        self.calls: list[dict] = []

    async def run(self, executable, arguments, *, input_text, working_directory):
        call = {"executable": executable, "arguments": list(arguments), "input_text": input_text,
                "working_directory": Path(working_directory)}
        if "--prompt-file" in arguments:
            prompt_file = Path(arguments[arguments.index("--prompt-file") + 1])
            call["prompt_file"] = prompt_file
            call["prompt_file_text"] = prompt_file.read_text(encoding="utf-8")
        self.calls.append(call)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


GROK_MODELS = ("You are logged in with grok.com.\n\nDefault model: grok-4.7\n\nAvailable models:\n"
               "  * grok-4.7 (default)\n  - grok-4.7-build-fast\n  - grok-4.6\n  - grok-4.5\n")


# ------------------------------------------------------------------ Grok adapter
def test_grok_command_is_locked_down_and_the_prompt_travels_by_file(tmp_path: Path) -> None:
    runner = FakeRunner(SessionCommandResult(0, '  {"analysis":"ok","findings":[]}\n', "warning: x"))
    adapter = GrokSessionAdapter(working_directory=tmp_path / "grok", runner=runner)
    completion = asyncio.run(adapter.complete(_request("grok_session", "grok-4.6", prompt="seat prompt é")))
    call = runner.calls[0]
    arguments = call["arguments"]
    assert call["executable"] == "grok" and call["input_text"] == ""
    assert "-p" not in arguments and "--single" not in arguments  # cannot be combined with --prompt-file
    assert arguments[arguments.index("--output-format") + 1] == "plain"
    assert arguments[arguments.index("--model") + 1] == "grok-4.6"
    assert arguments[arguments.index("--permission-mode") + 1] == "dontAsk"
    assert arguments[arguments.index("--sandbox") + 1] == "strict"
    assert arguments[arguments.index("--cwd") + 1] == str(adapter.working_directory)
    assert {"--verbatim", "--disable-web-search", "--no-subagents", "--max-turns"} <= set(arguments)
    assert arguments[arguments.index("--tools") + 1] == "todo_write"  # allowlist; "" would allow everything
    denied = set(arguments[arguments.index("--disallowed-tools") + 1].split(","))
    assert {"run_terminal_command", "read_file", "monitor", "use_tool", "workflow", "scheduler_create",
            "get_command_or_subagent_output", "write", "search_replace", "Agent"} <= denied
    assert "--always-approve" not in arguments and "bypassPermissions" not in arguments
    prompt_file = call["prompt_file"]
    assert prompt_file.is_absolute() and prompt_file.parent == adapter.working_directory
    assert call["prompt_file_text"] == "seat prompt é" and not prompt_file.exists()
    assert completion.text == '{"analysis":"ok","findings":[]}'
    assert completion.output_tokens is None and completion.usage_source == "estimated"


def test_grok_session_default_model_omits_the_model_flag(tmp_path: Path) -> None:
    runner = FakeRunner()
    asyncio.run(GrokSessionAdapter(working_directory=tmp_path, runner=runner).complete(
        _request("grok_session", "session-default")))
    assert "--model" not in runner.calls[0]["arguments"]


@pytest.mark.parametrize(("result", "retryable"), [
    (SessionCommandResult(1, "", "You have reached your usage limit for this week."), False),
    (SessionCommandResult(1, "Error: max turns reached", ""), False),
    (SessionCommandResult(1, "", "HTTP 429 rate limited"), True),
])
def test_grok_failures_raise_provider_errors_and_remove_the_prompt_file(
        tmp_path: Path, result: SessionCommandResult, retryable: bool) -> None:
    runner = FakeRunner(result)
    adapter = GrokSessionAdapter(working_directory=tmp_path, runner=runner)
    with pytest.raises(ProviderError) as raised:
        asyncio.run(adapter.complete(_request("grok_session", "grok-4.7")))
    assert raised.value.retryable is retryable and "exit code 1" in str(raised.value)
    assert not runner.calls[0]["prompt_file"].exists()


def test_grok_empty_reply_runner_error_and_unsafe_model_are_seat_failures(tmp_path: Path) -> None:
    with pytest.raises(ProviderError, match="no result text"):
        asyncio.run(GrokSessionAdapter(working_directory=tmp_path, runner=FakeRunner(
            SessionCommandResult(0, " \n", "permission required: tool was not run"))).complete(
                _request("grok_session", "grok-4.7")))
    failing = FakeRunner(ProviderError("grok host session call exceeded 5s and was terminated"))
    with pytest.raises(ProviderError, match="terminated"):
        asyncio.run(GrokSessionAdapter(working_directory=tmp_path, runner=failing).complete(
            _request("grok_session", "grok-4.7")))
    assert not failing.calls[0]["prompt_file"].exists()
    unsafe = FakeRunner()
    with pytest.raises(ProviderError, match="unsupported characters"):
        asyncio.run(GrokSessionAdapter(working_directory=tmp_path, runner=unsafe).complete(
            _request("grok_session", "grok-4.7; rm -rf /")))
    assert unsafe.calls == []


def test_grok_reply_without_the_sandbox_profile_is_refused(tmp_path: Path) -> None:
    unsandboxed = SessionCommandResult(0, "an answer", "warning: sandbox could not be applied: this build has "
                                       "no sandbox enforcement for this platform. The 'strict' profile is not in effect.")
    with pytest.raises(ProviderError, match="without its sandbox profile"):
        asyncio.run(GrokSessionAdapter(working_directory=tmp_path, runner=FakeRunner(unsandboxed)).complete(
            _request("grok_session", "grok-4.6")))


def test_grok_probe_needs_a_login_and_the_listed_model(tmp_path: Path) -> None:
    def probe(result, model="grok-4.6") -> bool:
        return asyncio.run(GrokSessionAdapter(working_directory=tmp_path, runner=FakeRunner(result)).probe(model))

    listed = SessionCommandResult(0, GROK_MODELS, "")
    assert probe(listed) is True and probe(listed, "session-default") is True
    assert probe(listed, "grok-4.7") is True  # the "* grok-4.7 (default)" row
    assert probe(listed, "grok-9") is False and probe(listed, "grok-4") is False
    assert probe(SessionCommandResult(0, "You are not logged in.\n", "")) is False
    assert probe(SessionCommandResult(0, GROK_MODELS.replace("You are logged in with grok.com.",
                                                             "You are not authenticated."), "")) is False
    assert probe(SessionCommandResult(1, GROK_MODELS, "")) is False
    assert probe(ProviderError("host session command is unavailable: grok")) is False
    assert probe(TimeoutError()) is False
    runner = FakeRunner(listed)
    asyncio.run(GrokSessionAdapter(working_directory=tmp_path, runner=runner).probe("grok-4.5"))
    assert runner.calls[0]["arguments"] == ["models"]  # no prompt, no quota


# ------------------------------------------------------------------ bounded runner (python as the child)
def _python(code: str, *, timeout: float = 30.0, limit: int = 1024 * 1024, stdin: str = "",
            cwd: Path | None = None) -> SessionCommandResult:
    runner = BoundedSessionRunner(timeout_seconds=timeout, max_output_bytes=limit)
    return asyncio.run(runner.run(sys.executable, ["-c", code], input_text=stdin,
                                  working_directory=cwd or Path.cwd()))


def test_runner_passes_stdin_and_reports_exit_code_and_streams(tmp_path: Path) -> None:
    result = _python("import sys; data = sys.stdin.read(); print(data.upper()); print('warn', file=sys.stderr); "
                     "sys.exit(3)", stdin="hello", cwd=tmp_path)
    assert result.return_code == 3 and result.stdout.strip() == "HELLO" and result.stderr.strip() == "warn"


def _child_names(runner: BoundedSessionRunner, tmp_path: Path) -> dict[str, str]:
    code = "import os, json; print(json.dumps(dict(os.environ)))"
    result = asyncio.run(runner.run(sys.executable, ["-c", code], input_text="", working_directory=tmp_path))
    return json.loads(result.stdout)


SECRET_SHAPED = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "XAI_API_KEY", "GEMINI_API_KEY",
                 "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "ECHO_SDK_API_KEY",
                 "FUSION_SOVEREIGN_KEY_FILE", "STRIPE_SECRET")
# Names the live worker unit sets that carry no credential: the old denylist let them through.
WORKER_SETTINGS = ("FUSION_GATE_BASE", "MAXIMALIST_SDK_BASE_URL", "MAXIMALIST_STATE_DIR",
                   "MAXIMALIST_FLEET_ROSTER", "SESSION_SEAT_MARKER")


def test_runner_environment_is_an_allowlist_not_a_denylist(tmp_path: Path, monkeypatch) -> None:
    for name in (*SECRET_SHAPED, *WORKER_SETTINGS):
        monkeypatch.setenv(name, "must-not-leak")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "claude-subscription-login")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    child = _child_names(BoundedSessionRunner(), tmp_path)
    assert not [name for name, value in child.items() if value == "must-not-leak"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in child  # another CLI's login is not this child's business
    assert child.get("LC_ALL") == "C.UTF-8" and "PATH" in child
    # PWD: on Linux the CLI starts through `sh` (to set its OOM score), which exports the working directory.
    assert set(child) - {"PWD"} <= {name for name in os.environ if name.upper() in session_seats.BASE_ENVIRONMENT
                                    or name.upper().startswith("LC_")}


def test_each_cli_runner_carries_only_its_own_login_variables(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "claude-subscription-login")
    monkeypatch.setenv("CODEX_HOME", "/srv/codex-home")
    monkeypatch.setenv("FUSION_GATE_BASE", "must-not-leak")
    plan = SessionSeatPlan(clis=("codex", "claude", "grok"), models={}, seats_per_cli=1, concurrency=1,
                           timeout_seconds=30.0, output_tokens=2048, working_directory=tmp_path,
                           homes={"grok": str(tmp_path / "grok-home")})
    children = {cli: _child_names(plan.runner_for(cli), tmp_path) for cli in ("codex", "claude", "grok")}
    assert children["claude"]["CLAUDE_CODE_OAUTH_TOKEN"] == "claude-subscription-login"
    assert children["codex"]["CODEX_HOME"] == "/srv/codex-home"
    assert children["grok"]["GROK_HOME"] == str(tmp_path / "grok-home")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in children["codex"] and "CLAUDE_CODE_OAUTH_TOKEN" not in children["grok"]
    assert "GROK_HOME" not in children["claude"] and "CODEX_HOME" not in children["grok"]
    assert all("FUSION_GATE_BASE" not in child for child in children.values())


def test_runner_refuses_an_override_outside_the_cli_allowlist() -> None:
    with pytest.raises(ValueError):
        BoundedSessionRunner(allowed_environment=frozenset({"GROK_HOME"}),
                             environment_overrides={"XAI_API_KEY": "x"})
    with pytest.raises(ValueError):
        BoundedSessionRunner(environment_overrides={"GROK_HOME": "/tmp/g"})  # not allowed for this runner


def test_cli_executables_and_login_directories_come_from_absolute_paths(tmp_path: Path, monkeypatch) -> None:
    grok_bin = tmp_path / "grok-1.0.96" / "grok"
    monkeypatch.setenv("MAXIMALIST_SESSION_SEATS", "1")
    monkeypatch.setenv("MAXIMALIST_SESSION_GROK_BIN", str(grok_bin))
    monkeypatch.setenv("MAXIMALIST_SESSION_GROK_HOME", str(tmp_path / "grok-swarm"))
    plan = SessionSeatPlan.from_env(state_dir=tmp_path, request_timeout_seconds=180)
    assert plan.commands == {"grok": str(grok_bin)} and plan.homes == {"grok": str(tmp_path / "grok-swarm")}
    providers, costs = ProviderRegistry(), CostTable()
    plan.register(providers, costs)
    grok = providers.adapter_for("grok_session").inner
    assert grok.command == str(grok_bin)
    assert grok.runner.environment_overrides == {"GROK_HOME": str(tmp_path / "grok-swarm")}
    assert providers.adapter_for("codex_session").inner.command == "codex"
    described = plan.describe()
    assert described["commands"] == {"codex": "codex", "claude": "claude", "grok": str(grok_bin)}
    assert described["login_directories"] == {"grok": str(tmp_path / "grok-swarm")}
    assert described["child_environment"] == "allowlist"
    monkeypatch.setenv("MAXIMALIST_SESSION_GROK_BIN", "grok-relative")
    with pytest.raises(ValueError):
        SessionSeatPlan.from_env(state_dir=tmp_path, request_timeout_seconds=180)
    monkeypatch.delenv("MAXIMALIST_SESSION_GROK_BIN")
    monkeypatch.setenv("MAXIMALIST_SESSION_SEATS", "gemini")
    monkeypatch.setenv("MAXIMALIST_SESSION_GEMINI_HOME", str(tmp_path))
    with pytest.raises(ValueError):
        SessionSeatPlan.from_env(state_dir=tmp_path, request_timeout_seconds=180)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="oom_score_adj is Linux-only")
def test_runner_makes_the_cli_the_oom_killers_first_choice(tmp_path: Path) -> None:
    result = _python("print(open('/proc/self/oom_score_adj').read().strip())", cwd=tmp_path)
    assert result.stdout.strip() == "500"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="oom_score_adj is Linux-only")
def test_the_cli_grandchildren_inherit_the_oom_score_from_the_first_instruction(tmp_path: Path) -> None:
    code = ("import subprocess, sys; print(subprocess.run([sys.executable, '-c', "
            "\"print(open('/proc/self/oom_score_adj').read().strip())\"], capture_output=True, "
            "text=True).stdout.strip())")
    assert _python(code, cwd=tmp_path).stdout.strip() == "500"


def test_oom_wrapper_is_linux_only_and_keeps_the_argv_intact(monkeypatch) -> None:
    argv = ["/opt/grok", "--prompt-file", "a b.txt", "$HOME;rm -rf /"]
    monkeypatch.setattr(session_seats.sys, "platform", "win32")
    assert session_seats._with_oom_score(argv, 500) == argv  # noqa: SLF001
    monkeypatch.setattr(session_seats.sys, "platform", "linux")
    assert session_seats._with_oom_score(argv, None) == argv  # noqa: SLF001
    if Path("/bin/sh").exists():
        wrapped = session_seats._with_oom_score(argv, 5000)  # noqa: SLF001 - clamped to 1000
        assert wrapped[:2] == ["/bin/sh", "-c"] and "echo 1000 >" in wrapped[2] and 'exec "$@"' in wrapped[2]
        assert wrapped[4:] == argv  # arguments travel as $@, never through the shell parser


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process groups are POSIX")
def test_a_descendant_that_outlives_the_cli_is_killed_with_its_group(tmp_path: Path) -> None:
    code = ("import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(p.pid)")
    grandchild = int(_python(code, cwd=tmp_path).stdout.strip())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{grandchild}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            break  # gone
        if state == "Z":
            break  # killed, waiting for its (re-)parent to reap it
        time.sleep(0.05)
    else:
        pytest.fail("the grandchild outlived the session CLI")


def test_runner_timeout_terminates_the_cli_and_preserves_uncertain_completion(tmp_path: Path) -> None:
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="remote completion is uncertain"):
        _python("import time; time.sleep(60)", timeout=1.0, cwd=tmp_path)
    assert time.monotonic() - started < 20


def test_runner_bounds_output_and_reports_a_missing_command(tmp_path: Path) -> None:
    with pytest.raises(ProviderError, match="bounded output limit"):
        _python("import sys; sys.stdout.write('x' * 200000)", limit=4096, cwd=tmp_path)
    with pytest.raises(ProviderError, match="unavailable"):
        asyncio.run(BoundedSessionRunner().run("echo-no-such-session-cli", [], input_text="",
                                               working_directory=tmp_path))


# ------------------------------------------------------------------ seat adapter
class _Inner:
    def __init__(self, completion=None, ready: bool = True) -> None:
        self.completion = completion or ProviderCompletion(text="short answer", input_tokens=31_000,
                                                           cached_input_tokens=29_000, output_tokens=40,
                                                           usage_source="claude_session")
        self.ready, self.requests, self.probes = ready, [], 0

    async def complete(self, request):
        self.requests.append(request)
        if isinstance(self.completion, BaseException):
            raise self.completion
        return self.completion

    async def probe(self, model):
        self.probes += 1
        if isinstance(self.ready, BaseException):
            raise self.ready
        return self.ready


def test_seat_adapter_asks_for_brevity_and_keeps_harness_tokens_out_of_the_run_ledger() -> None:
    inner = _Inner()
    completion = asyncio.run(SessionSeatAdapter("claude", inner).complete(_request("claude_session", "sonnet")))
    assert inner.requests[0].prompt == "question\n\nKeep the entire response under 512 words."
    assert completion.text == "short answer" and completion.output_tokens == 40
    assert completion.input_tokens is None and completion.cached_input_tokens is None
    assert completion.usage_source == "claude_session"


def test_seat_adapter_fails_the_seat_on_overrun_timeout_and_os_errors() -> None:
    def fail(completion, cap: int = 2048) -> ProviderError:
        with pytest.raises(ProviderError) as raised:
            asyncio.run(SessionSeatAdapter("codex", _Inner(completion)).complete(
                _request("codex_session", "session-default", cap=cap)))
        return raised.value

    reported = fail(ProviderCompletion(text="x", output_tokens=5000, usage_source="codex_session"))
    assert "above the reserved 2048" in str(reported) and reported.retryable is False
    estimated = fail(ProviderCompletion(text="y" * 9000, usage_source="estimated"), cap=1024)  # 9000 bytes / 3
    assert "measured 3000 output tokens" in str(estimated)
    with pytest.raises(TimeoutError):
        asyncio.run(SessionSeatAdapter("codex", _Inner(TimeoutError())).complete(
            _request("codex_session", "session-default")))
    raised = fail(OSError("spawn failed"))
    assert "OSError" in str(raised) and not isinstance(raised, TimeoutError)
    assert fail(ProviderError("codex host session call failed with exit code 1")).retryable is False


def test_seat_adapter_turns_any_adapter_exception_into_one_failed_seat() -> None:
    class Broken:
        command = "codex"

        async def complete(self, request):
            raise ValueError("malformed CLI output")

    adapter = SessionSeatAdapter(cli="codex", inner=Broken())
    with pytest.raises(ProviderError) as caught:
        asyncio.run(adapter.complete(_request("codex_session", "session-default")))
    assert caught.value.retryable is False and "ValueError" in str(caught.value)


def test_seat_adapter_caches_probes_so_health_does_not_start_a_cli_each_poll() -> None:
    inner = _Inner(ready=True)
    adapter = SessionSeatAdapter("grok", inner)

    async def poll() -> list[bool]:
        return [await adapter.probe("grok-4.7") for _ in range(5)] + [await adapter.probe("grok-4.6")]

    assert asyncio.run(poll()) == [True] * 6 and inner.probes == 2  # one per model
    broken = SessionSeatAdapter("grok", _Inner(ready=RuntimeError("login file unreadable")))
    assert asyncio.run(broken.probe("grok-4.7")) is False
    expired = SessionSeatAdapter("grok", inner, probe_ttl_seconds=0.0)
    asyncio.run(expired.probe("grok-4.7"))
    asyncio.run(expired.probe("grok-4.7"))
    assert inner.probes == 4


def test_gemini_seat_is_ready_only_for_the_personal_oauth_login(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(session_seats.shutil, "which", lambda name: f"/usr/bin/{name}")
    settings = tmp_path / "settings.json"

    def ready(document) -> bool:
        if document is None:
            settings.unlink(missing_ok=True)
        else:
            settings.write_text(json.dumps(document), encoding="utf-8")
        adapter = OAuthOnlyGeminiSessionAdapter(working_directory=tmp_path / "gemini", settings_path=settings)
        return asyncio.run(adapter.probe("session-default"))

    assert ready({"security": {"auth": {"selectedType": "oauth-personal"}}}) is True
    assert ready({"selectedAuthType": "oauth-personal"}) is True
    assert ready({"security": {"auth": {"selectedType": "vertex-ai"}}}) is False
    assert ready({"security": {"auth": {"selectedType": "gemini-api-key"}}}) is False
    assert ready({"theme": "dark"}) is False
    # The wheel's probe answers ready for these; a metered credential never makes this seat ready.
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GEMINI_API_KEY", "metered")
    assert ready(None) is False and ready({"security": {"auth": {"selectedType": "vertex-ai"}}}) is False


# ------------------------------------------------------------------ opt-in off / on
def test_opt_in_off_is_identical_to_the_layout_before_session_seats(tmp_path: Path, monkeypatch) -> None:
    runtime = _runtime(tmp_path, monkeypatch)
    rows = _seat_rows(runtime.registry)
    assert [row[2] for row in rows[:40]] == GOLDEN_SEAT_LANES
    assert hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest() == GOLDEN_SEAT_DIGEST
    assert {seat.provider for seat in runtime.registry.seats} == {"fleet_gate"}
    assert runtime.providers.registered_names == {"fleet_gate"} and runtime.costs.free_providers == set()
    assert runtime._policy(BUDGET).provider_concurrency == {"fleet_gate": 8}  # noqa: SLF001
    assert runtime.session_seats is None and "session_seats" not in runtime.metadata
    for value in ("", "0", "off", "false", "no"):
        monkeypatch.setenv(session_seats.SESSION_SEATS_ENV, value)
        off = PortableCoreEngine(runtime="fleet_live", state_dir=tmp_path / "state", capability_profile="off")
        assert _seat_rows(off.registry) == rows and off.providers.registered_names == {"fleet_gate"}


def test_opt_in_on_mixes_twelve_session_seats_without_gemini(tmp_path: Path, monkeypatch) -> None:
    runtime = _runtime(tmp_path, monkeypatch, MAXIMALIST_SESSION_SEATS="1")
    seats = runtime.registry.seats
    assert [seat.id for seat in seats] == [f"seat_{index:02d}" for index in range(1, 41)]
    session = [seat for seat in seats if seat.provider != "fleet_gate"]
    by_provider = {name: [seat for seat in session if seat.provider == name]
                   for name in ("codex_session", "claude_session", "grok_session")}
    assert len(session) == 12 and all(len(items) == 4 for items in by_provider.values())
    assert {seat.model for seat in by_provider["codex_session"]} == {"session-default"}
    assert {seat.model for seat in by_provider["claude_session"]} == {"sonnet"}
    assert [seat.model for seat in by_provider["grok_session"]] == list(session_seats.DEFAULT_SESSION_MODELS["grok"]) * 2
    assert {(seat.provider, seat.provider_family, seat.independence_group) for seat in session} == {
        ("codex_session", "openai", "openai"), ("claude_session", "anthropic", "anthropic"),
        ("grok_session", "xai", "xai")}
    assert {(seat.cost_class, seat.latency_class, seat.privacy_class, seat.locality) for seat in session} == {
        ("free", "slow", "external", "remote")}
    # Spread through the layout, not bunched: seats 2, 5, 8, 12, 15, 18, ...
    assert [seats.index(seat) for seat in session] == [1, 5, 8, 11, 15, 18, 21, 25, 28, 31, 35, 38]
    for index, seat in enumerate(seats):
        role = session_seats.ROLE_FAMILIES[index % len(session_seats.ROLE_FAMILIES)]
        assert seat.role == role and seat.domains == (role, "general")
    # The 28 gate seats are the first 28 of today's round-robin, in the same order.
    assert [seat.model for seat in seats if seat.provider == "fleet_gate"] == GOLDEN_SEAT_LANES[:28]
    assert {seat.provider for seat in (*runtime.registry.trinity, runtime.registry.planner)} == {"fleet_gate"}
    assert runtime.providers.registered_names == {"fleet_gate", "codex_session", "claude_session", "grok_session"}
    assert runtime.costs.free_providers == {"codex_session", "claude_session", "grok_session"}
    assert runtime.costs.rate_for("codex_session", "session-default") is None  # no invented price
    assert runtime._policy(BUDGET).provider_concurrency == {  # noqa: SLF001
        "fleet_gate": 8, "codex_session": 2, "claude_session": 2, "grok_session": 2}
    described = runtime.metadata["session_seats"]
    assert described["enabled_clis"] == ["codex", "claude", "grok"] and described["seat_count"] == 12
    assert described["metering"] == "host_subscription_zero_marginal_cost"
    assert runtime.metadata["configured_seat_count"] == 40
    adapter = runtime.providers.adapter_for("grok_session")
    assert isinstance(adapter, SessionSeatAdapter) and isinstance(adapter.inner, GrokSessionAdapter)
    assert isinstance(adapter.inner.runner, BoundedSessionRunner)
    assert adapter.inner.runner.timeout_seconds == 175.0  # inside the 180 s controller timeout
    assert adapter.inner.working_directory == (tmp_path / "state" / "session-runtime" / "grok").resolve()


def test_gemini_is_seated_only_when_named_and_settings_are_validated(tmp_path: Path, monkeypatch) -> None:
    assert session_seats.requested_session_clis("default") == ("codex", "claude", "grok")
    assert session_seats.requested_session_clis("grok, codex,grok") == ("grok", "codex")
    with pytest.raises(ValueError, match="unsupported CLIs"):
        session_seats.requested_session_clis("codex,cursor")
    assert session_seats.requested_session_clis("codex,copilot") == ("codex", "copilot")
    runtime = _runtime(tmp_path, monkeypatch, MAXIMALIST_SESSION_SEATS="gemini,grok",
                       MAXIMALIST_SESSION_SEATS_PER_CLI="2", MAXIMALIST_SESSION_CONCURRENCY="9",
                       MAXIMALIST_SESSION_MODELS="grok=grok-4.5;codex=ignored-when-not-seated",
                       MAXIMALIST_SESSION_TIMEOUT_SECONDS="60")
    session = [seat for seat in runtime.registry.seats if seat.provider != "fleet_gate"]
    assert [(seat.provider, seat.model) for seat in session] == [
        ("gemini_session", "session-default"), ("grok_session", "grok-4.5")] * 2
    assert isinstance(runtime.providers.adapter_for("gemini_session").inner, OAuthOnlyGeminiSessionAdapter)
    assert runtime._policy(BUDGET).provider_concurrency["gemini_session"] == 4  # noqa: SLF001 - capped at 4
    assert runtime.providers.adapter_for("grok_session").inner.runner.timeout_seconds == 60.0
    monkeypatch.setenv("MAXIMALIST_SESSION_MODELS", "grok=bad model")
    with pytest.raises(ValueError, match="unsupported characters"):
        PortableCoreEngine(runtime="fleet_live", state_dir=tmp_path / "state", capability_profile="off")
    monkeypatch.setenv("MAXIMALIST_SESSION_MODELS", "")
    monkeypatch.setenv("MAXIMALIST_SESSION_SEATS", "codex,claude,grok,gemini")
    monkeypatch.setenv("MAXIMALIST_SESSION_SEATS_PER_CLI", "10")
    with pytest.raises(ValueError, match="do not fit"):
        PortableCoreEngine(runtime="fleet_live", state_dir=tmp_path / "state", capability_profile="off")


def test_opt_in_is_refused_outside_fleet_live_and_checks_the_output_budget(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(session_seats.SESSION_SEATS_ENV, "1")
    with pytest.raises(ValueError, match="only supported with MAXIMALIST_RUNTIME=fleet_live"):
        PortableCoreEngine(runtime="deterministic_test", state_dir=tmp_path / "other")
    with pytest.raises(ValueError, match="needs 53248, above MAXIMALIST_MAX_OUTPUT_TOKENS=41000"):
        _runtime(tmp_path, monkeypatch, MAXIMALIST_MAX_OUTPUT_TOKENS="41000")  # 28 x 1024 + 12 x 2048
    assert _runtime(tmp_path, monkeypatch, MAXIMALIST_MAX_OUTPUT_TOKENS="41000",
                    MAXIMALIST_SESSION_OUTPUT_TOKENS="0").session_seats.output_tokens == 0  # 40 x 1024


# ------------------------------------------------------------------ registry: envelope and fallbacks
def test_session_seats_reserve_the_session_envelope_and_never_fall_back(tmp_path: Path, monkeypatch) -> None:
    fallback = tmp_path / "fallback.json"
    fallback.write_text(json.dumps({"profile": "MAXIMALIST_RECONSTRUCTED", "historical_parity": False, "fallbacks": [
        {"provider": "codex_session", "model": "*", "fallback_provider": "fleet_gate",
         "fallback_model": "openrouter::google/gemini-3.5-flash"},
        {"provider": "fleet_gate", "model": "*", "fallback_provider": "fleet_gate",
         "fallback_model": "sambanova::Meta-Llama-3.3-70B-Instruct"}]}), encoding="utf-8")
    runtime = _runtime(tmp_path, monkeypatch, MAXIMALIST_SESSION_SEATS="1",
                       MAXIMALIST_FALLBACK_CONFIG=str(fallback))
    providers = runtime.providers
    session_request = _request("codex_session", "session-default", cap=1024)
    assert [(target.provider, target.model) for target in providers.targets_for(session_request)] == [
        ("codex_session", "session-default")]
    assert len(providers.targets_for(_request("fleet_gate", GOLDEN_SEAT_LANES[0]))) == 2  # gate fallbacks intact
    _, resolved = providers.prepare(session_request)
    assert resolved.max_output_tokens == 2048 and resolved.provider == "codex_session"
    _, gate = providers.prepare(_request("fleet_gate", GOLDEN_SEAT_LANES[3], cap=1024))
    assert gate.max_output_tokens == 1024
    monkeypatch.setenv(session_seats.SESSION_OUTPUT_ENV, "0")
    assert providers.prepare(session_request)[1].max_output_tokens == 1024
    monkeypatch.setenv(session_seats.SESSION_OUTPUT_ENV, "999999")
    assert providers.prepare(session_request)[1].max_output_tokens == session_seats.SESSION_OUTPUT_CEILING == 8192


# ------------------------------------------------------------------ the core's real run controller
def _controller(costs: CostTable, **policy) -> RunController:
    return RunController(
        policy=BudgetPolicy(max_calls=40, max_input_tokens=200_000, max_output_tokens=100_000,
                            max_estimated_cost_usd=5.0, max_output_tokens_per_call=1024, retry_limit=0,
                            request_timeout_seconds=30.0, **policy),
        ledger=ExecutionLedger(), costs=costs, persist=lambda: None, cancellation=lambda: (False, None))


def _plan(tmp_path: Path, runners: dict[str, FakeRunner]):
    plan = SessionSeatPlan(clis=("codex", "claude", "grok"), models=dict(session_seats.DEFAULT_SESSION_MODELS),
                           seats_per_cli=4, concurrency=2, timeout_seconds=30.0, output_tokens=2048,
                           working_directory=tmp_path / "session-runtime")
    providers = fleet_lanes.FleetProviderRegistry()
    costs = CostTable(rates=[], free_providers=set())
    plan.register(providers, costs)
    for cli, runner in runners.items():
        providers.adapter_for(f"{cli}_session").inner.runner = runner
    return plan, providers, costs


async def _attempt(controller: RunController, providers, provider: str, model: str, seat_id: str = "seat_02") -> str:
    adapter, resolved = providers.prepare(_request(provider, model, cap=1024, seat_id=seat_id))
    return await controller.execute_attempt(
        provider=resolved.provider, model=resolved.model, seat_id=resolved.seat_id, phase=resolved.phase,
        attempt=1, prompt=resolved.prompt, max_output_tokens=resolved.max_output_tokens,
        operation=lambda: providers.invoke(adapter, resolved))


CODEX_OK = "\n".join(json.dumps(event) for event in (
    {"type": "item.completed", "item": {"type": "agent_message", "text": "codex answer"}},
    {"type": "turn.completed", "usage": {"input_tokens": 18000, "cached_input_tokens": 9000, "output_tokens": 55}}))
CLAUDE_OK = json.dumps({"is_error": False, "result": "claude answer",
                        "usage": {"input_tokens": 12, "cache_read_input_tokens": 30000, "output_tokens": 44}})


def test_usage_limit_on_one_cli_opens_only_that_circuit(tmp_path: Path) -> None:
    limited = FakeRunner(SessionCommandResult(1, "", "ERROR: You've hit your usage limit. Try again in 3 days."))
    _, providers, costs = _plan(tmp_path, {"codex": limited, "claude": FakeRunner(SessionCommandResult(0, CLAUDE_OK, "")),
                                           "grok": FakeRunner(SessionCommandResult(0, "grok answer", ""))})
    controller = _controller(costs)

    async def scenario() -> list[str]:
        for seat_id in ("seat_02", "seat_12"):
            with pytest.raises(ProviderError, match="provider call failed"):
                await _attempt(controller, providers, "codex_session", "session-default", seat_id)
        with pytest.raises(ProviderCircuitOpen, match="codex_session"):
            await _attempt(controller, providers, "codex_session", "session-default", "seat_22")
        return [await _attempt(controller, providers, "claude_session", "sonnet", "seat_06"),
                await _attempt(controller, providers, "grok_session", "grok-4.7", "seat_09")]

    assert asyncio.run(scenario()) == ["claude answer", "grok answer"]
    ledger = controller.ledger
    assert len(limited.calls) == 2  # the open circuit never reached the CLI a third time
    assert [(call.provider, call.seat_id, call.status, call.error_type, call.retryable) for call in ledger.calls] == [
        ("codex_session", "seat_02", "failed", "ProviderError", False),
        ("codex_session", "seat_12", "failed", "ProviderError", False),
        ("claude_session", "seat_06", "completed", None, None),
        ("grok_session", "seat_09", "completed", None, None)]
    assert ledger.circuits["codex_session"].opened_at is not None
    assert ledger.circuits["claude_session"].opened_at is None and ledger.circuits["grok_session"].opened_at is None
    assert "fleet_gate" not in ledger.circuits and ledger.calls_failed == 2 and ledger.calls_completed == 2
    assert ledger.uncertain_calls == [] and ledger.budget_exceeded_reason is None


def test_session_calls_are_zero_cost_reserved_and_harness_tokens_are_not_counted(tmp_path: Path) -> None:
    _, providers, costs = _plan(tmp_path, {"codex": FakeRunner(SessionCommandResult(0, CODEX_OK, ""))})
    controller = _controller(costs)
    assert asyncio.run(_attempt(controller, providers, "codex_session", "session-default")) == "codex answer"
    record = controller.ledger.calls[0]
    assert record.estimated_cost_usd_reserved == 0.0 and record.output_tokens_reserved == 2048
    assert record.output_tokens_observed == 55 and record.input_tokens_observed is None
    assert record.usage_source == "codex_session" and controller.ledger.input_tokens_observed == 0
    # Without the free-provider mark the core blocks the call: pricing stays mandatory for everything else.
    unpriced = _controller(CostTable(rates=[], free_providers=set()))
    with pytest.raises(BudgetExceeded, match="pricing is not configured for provider=codex_session"):
        asyncio.run(_attempt(unpriced, providers, "codex_session", "session-default"))


def test_cli_timeout_and_oversized_reply_fail_one_seat_without_blocking_the_run(tmp_path: Path) -> None:
    timed_out = FakeRunner(ProviderError("claude host session call exceeded 30s and was terminated"))
    oversized = FakeRunner(SessionCommandResult(0, "z" * 30_000, ""))  # 10,000 estimated tokens > 2048
    _, providers, costs = _plan(tmp_path, {"claude": timed_out, "grok": oversized,
                                           "codex": FakeRunner(SessionCommandResult(0, CODEX_OK, ""))})
    controller = _controller(costs)

    async def scenario() -> str:
        with pytest.raises(ProviderError, match="provider call failed"):
            await _attempt(controller, providers, "claude_session", "sonnet", "seat_06")
        with pytest.raises(ProviderError, match="provider call failed"):
            await _attempt(controller, providers, "grok_session", "grok-4.7", "seat_09")
        return await _attempt(controller, providers, "codex_session", "session-default", "seat_02")

    assert asyncio.run(scenario()) == "codex answer"
    ledger = controller.ledger
    assert [(call.provider, call.status) for call in ledger.calls] == [
        ("claude_session", "failed"), ("grok_session", "failed"), ("codex_session", "completed")]
    # Neither failure is "uncertain" (which blocks the run) and neither latches the run budget.
    assert ledger.uncertain_calls == [] and ledger.replay_blocking_calls == []
    assert ledger.budget_exceeded_reason is None and ledger.output_tokens_observed == 55


def test_gemini_on_vertex_is_refused_at_call_time_before_the_cli_starts(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"security": {"auth": {"selectedType": "vertex-ai"}}}), encoding="utf-8")
    plan = SessionSeatPlan(clis=("gemini",), models={"gemini": ("session-default",)}, seats_per_cli=2,
                           concurrency=2, timeout_seconds=30.0, output_tokens=2048,
                           working_directory=tmp_path / "session-runtime")
    providers, costs = fleet_lanes.FleetProviderRegistry(), CostTable(rates=[], free_providers=set())
    plan.register(providers, costs)
    inner = providers.adapter_for("gemini_session").inner
    inner.runner = runner = FakeRunner(SessionCommandResult(0, json.dumps({"response": "gemini answer"}), ""))
    inner.settings_path = settings
    controller = _controller(costs)
    with pytest.raises(ProviderError, match="provider call failed"):
        asyncio.run(_attempt(controller, providers, "gemini_session", "session-default"))
    assert runner.calls == [] and [call.status for call in controller.ledger.calls] == ["failed"]
    settings.write_text(json.dumps({"security": {"auth": {"selectedType": "oauth-personal"}}}), encoding="utf-8")
    assert asyncio.run(_attempt(controller, providers, "gemini_session", "session-default")) == "gemini answer"
    assert len(runner.calls) == 1


def test_per_cli_concurrency_cap_is_enforced_by_the_controller(tmp_path: Path) -> None:
    class Slow(FakeRunner):
        active = peak = 0

        async def run(self, *args, **kwargs):
            Slow.active += 1
            Slow.peak = max(Slow.peak, Slow.active)
            await asyncio.sleep(0.05)
            Slow.active -= 1
            return await super().run(*args, **kwargs)

    plan, providers, costs = _plan(tmp_path, {"grok": Slow(SessionCommandResult(0, "grok answer", ""))})
    controller = _controller(costs, provider_concurrency=plan.provider_concurrency())

    async def scenario() -> list[str]:
        return await asyncio.gather(*(
            _attempt(controller, providers, "grok_session", "grok-4.7", f"seat_{index:02d}") for index in range(6)))

    assert asyncio.run(scenario()) == ["grok answer"] * 6 and Slow.peak == 2


# ------------------------------------------------------------------ one whole run through the core engine
def test_full_run_survives_a_usage_limited_cli_with_no_fallback_event(tmp_path: Path, monkeypatch) -> None:
    finding = json.dumps({"analysis": "a", "findings": [{
        "claim": "c", "topic": "t", "stance": "supports", "evidence": ["e"], "source_refs": [],
        "confidence": 0.7, "novelty": 0.5, "importance": 0.5}]})

    class Gate:
        probe_verifies_network = False

        async def complete(self, request):
            if request.phase == "decompose":
                return json.dumps({"subproblems": ["one", "two"]})
            if request.seat_id.startswith("trinity"):
                return json.dumps({"answer": "fused", "confidence": 0.8, "supported_claims": ["c"],
                                   "weak_claims": [], "unresolved": []})
            return finding

        async def probe(self, model):
            return True

    runtime = _runtime(tmp_path, monkeypatch, MAXIMALIST_SESSION_SEATS="1")
    runtime.providers.register("fleet_gate", Gate())
    limited = FakeRunner(SessionCommandResult(1, "", "You've hit your usage limit."))
    runtime.providers.adapter_for("codex_session").inner.runner = limited
    runtime.providers.adapter_for("claude_session").inner.runner = FakeRunner(SessionCommandResult(
        0, json.dumps({"is_error": False, "result": finding, "usage": {"output_tokens": 60}}), ""))
    runtime.providers.adapter_for("grok_session").inner.runner = FakeRunner(SessionCommandResult(0, finding, ""))
    state = runtime.create_state("objective", {}, BUDGET)
    result = asyncio.run(runtime.drive_state(state)).model_dump(mode="json")
    provenance = result["provenance"]
    assert provenance["fallback_events"] == [] and provenance["seat_count"] == 40
    assert provenance["execution_ledger"]["budget_exceeded_reason"] is None
    assert provenance["execution_ledger"]["uncertain_call_ids"] == []
    ledger = runtime.state_store.load(state.run_id).execution_ledger
    independent = [(call.provider, call.status) for call in ledger.calls if call.phase == "independent"]
    # Two Codex attempts are recorded as failed; the breaker then keeps the other two Codex seats off the CLI.
    assert independent.count(("codex_session", "failed")) == 2 and len(limited.calls) == 2
    assert independent.count(("claude_session", "completed")) == 4
    assert independent.count(("grok_session", "completed")) == 4
    assert independent.count(("fleet_gate", "completed")) == 28
    assert not any(call.provider == "codex_session" and call.status != "failed" for call in ledger.calls)
    assert ledger.circuits["codex_session"].opened_at is not None
    assert all(ledger.circuits[name].opened_at is None for name in ("claude_session", "grok_session", "fleet_gate"))


# ------------------------------------------------------------------ subscription-CLI Trinity judges
# Commander 2026-12-03: "YOU DONT USE OPEN AI CREDITS YOU USE CODEX CLI OAUTH". GPT judges run through the Codex
# CLI on its ChatGPT login (codex_session::gpt-6-astra), never the metered openai:: API lane.
CODEX_JUDGE = "codex_session::gpt-6-astra"
CODEX_VERDICT = "\n".join(json.dumps(event) for event in (
    {"type": "item.completed", "item": {"type": "agent_message",
                                        "text": '{"answer": "keep the UPS", "confidence": 0.8, "unresolved": []}'}},
    {"type": "turn.completed", "usage": {"input_tokens": 16000, "output_tokens": 120}}))


def _judge_lane(ref: str = CODEX_JUDGE) -> dict:
    provider, model = ref.split("::", 1)
    return {"ref": ref, "provider": provider, "model": model, "family": fleet_lanes.model_family(provider, model),
            "input_usd_per_million": 0.0, "output_usd_per_million": 0.0,
            "pricing_source": session_seats.SESSION_METERING, "latency_ms": 13000, "canary_mode": "session_judge",
            "trinity_only": True, "context_window": None, "judge_verified": True, "judge_error": None}


def _judge_roster(tmp_path: Path) -> Path:
    path = _roster(tmp_path)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["lanes"].append(_judge_lane())
    document["trinity"] = [document["lanes"][0]["ref"], CODEX_JUDGE, document["lanes"][2]["ref"]]
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_codex_command_turns_off_web_search_subagents_and_the_new_default_tools(tmp_path: Path) -> None:
    """Codex 0.149.1 seats exposed web__run; 0.173.0 adds subagents, goals, memories and a sleep tool. Seat prompts
    carry retrieved evidence, so every Codex call runs without them (config overrides work on both versions)."""
    runner = FakeRunner(SessionCommandResult(0, CODEX_VERDICT, ""))
    adapter = session_seats._ADAPTERS["codex"](working_directory=tmp_path / "codex", runner=runner)
    completion = asyncio.run(adapter.complete(_request("codex_session", "gpt-6-astra", prompt="judge this")))
    argv = runner.calls[0]["arguments"]
    pairs = {(argv[index], argv[index + 1]) for index in range(len(argv) - 1)}
    for setting in ('web_search="disabled"', "agents.enabled=false", "features.multi_agent=false",
                    "features.goals=false", "features.memories=false", "features.skill_search=false",
                    "features.sleep_tool=false", "mcp_servers={}"):
        assert ("-c", setting) in pairs, setting
    for feature in ("shell_tool", "unified_exec", "apps", "plugins", "remote_plugin", "browser_use"):
        assert ("--disable", feature) in pairs, feature
    assert ("--sandbox", "read-only") in pairs and ("--model", "gpt-6-astra") in pairs
    assert argv[:2] == ["exec", "-"] and "--ephemeral" in argv and "--ignore-user-config" in argv
    assert runner.calls[0]["input_text"] == "judge this"
    assert completion.text.startswith('{"answer"') and completion.output_tokens == 120
    default = FakeRunner(SessionCommandResult(0, CODEX_VERDICT, ""))
    asyncio.run(session_seats._ADAPTERS["codex"](working_directory=tmp_path / "codex", runner=default)
                .complete(_request("codex_session", "session-default")))
    assert "--model" not in default.calls[0]["arguments"]


def test_session_trinity_calls_ask_for_the_json_verdict_and_reserve_the_trinity_envelope(tmp_path: Path) -> None:
    runner = FakeRunner(SessionCommandResult(0, CODEX_VERDICT, ""))
    _, providers, _ = _plan(tmp_path, {"codex": runner})
    adapter, judge = providers.prepare(_request("codex_session", "gpt-6-astra", cap=512, seat_id="trinity_b",
                                                phase="trinity"))
    assert judge.max_output_tokens == 4096 == fleet_lanes.trinity_reserve("codex_session", "gpt-6-astra")
    assert providers.prepare(_request("codex_session", "session-default", cap=512))[1].max_output_tokens == 2048
    asyncio.run(adapter.complete(judge))
    asyncio.run(adapter.complete(_request("codex_session", "session-default", cap=2048)))
    trinity_prompt, seat_prompt = (call["input_text"] for call in runner.calls)
    assert "Return ONLY a JSON object with keys answer" in trinity_prompt
    assert "under 1024 words" in trinity_prompt
    assert "Return ONLY a JSON object" not in seat_prompt


def test_a_roster_session_judge_is_seated_through_its_cli_and_never_as_a_gate_seat(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MAXIMALIST_FLEET_ROSTER", str(_judge_roster(tmp_path)))
    monkeypatch.setenv(session_seats.SESSION_SEATS_ENV, "codex,grok")
    runtime = PortableCoreEngine(runtime="fleet_live", state_dir=tmp_path / "state", capability_profile="off")
    judges = {seat.id: seat for seat in runtime.registry.trinity}
    judge = judges["trinity_b"]
    assert (judge.provider, judge.model, judge.provider_family, judge.independence_group) == (
        "codex_session", "gpt-6-astra", "openai", "openai")
    assert (judge.cost_class, judge.latency_class) == ("free", "slow")
    assert {judges["trinity_a"].provider, judges["trinity_c"].provider, runtime.registry.planner.provider} == {
        "fleet_gate"}
    assert CODEX_JUDGE not in {seat.model for seat in runtime.registry.seats}
    assert isinstance(runtime.providers.adapter_for("codex_session"), SessionSeatAdapter)
    assert runtime.metadata["session_seats"]["trinity"] == [CODEX_JUDGE]


def test_a_session_judge_whose_cli_is_not_enabled_stops_the_worker_at_start(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MAXIMALIST_FLEET_ROSTER", str(_judge_roster(tmp_path)))
    with pytest.raises(ValueError, match=r"codex_session::gpt-6-astra.*MAXIMALIST_SESSION_SEATS"):
        PortableCoreEngine(runtime="fleet_live", state_dir=tmp_path / "state", capability_profile="off")
    monkeypatch.setenv(session_seats.SESSION_SEATS_ENV, "grok")
    with pytest.raises(ValueError, match="codex"):
        PortableCoreEngine(runtime="fleet_live", state_dir=tmp_path / "state", capability_profile="off")


def test_a_verified_session_pin_takes_the_trinity_and_is_never_the_planner() -> None:
    lanes = [_judge_lane(),
             {**_judge_lane("anthropic-api::claude-opus-5-5"), "input_usd_per_million": 5.0,
              "output_usd_per_million": 25.0, "pricing_source": "provider_list_estimate", "trinity_only": True},
             {**_judge_lane("xai::grok-4.6"), "input_usd_per_million": 3.0, "output_usd_per_million": 15.0,
              "pricing_source": "provider_list_estimate", "trinity_only": False},
             {**_judge_lane("together::Qwen/Qwen2.5-72B-Instruct-Turbo"), "input_usd_per_million": 1.2,
              "output_usd_per_million": 1.2, "pricing_source": "published_per_token", "trinity_only": False}]
    pins = ["anthropic::claude-opus-5-5", "anthropic-api::claude-opus-5-5", CODEX_JUDGE, "xai::grok-4.6"]
    trinity, planner = fleet_lanes.select_trinity_and_planner(lanes, pins)
    assert trinity == ["anthropic-api::claude-opus-5-5", CODEX_JUDGE, "xai::grok-4.6"]
    assert planner != CODEX_JUDGE and not session_seats.is_session_provider(planner.split("::", 1)[0])
    assert fleet_lanes.lane_strength({"model": "gpt-6-astra"}) >= 1000
    document = {"lanes": lanes, "trinity": trinity}
    fleet_lanes.record_trinity_state(document, pins)
    assert document["trinity_degraded"] is False
    unverified = [{**lanes[0], "judge_verified": False, "judge_error": "usage limit"}, *lanes[1:]]
    assert CODEX_JUDGE not in fleet_lanes.select_trinity_and_planner(unverified, pins)[0]


def test_roster_build_canaries_a_session_pin_through_its_cli_not_the_gate(tmp_path: Path, monkeypatch) -> None:
    catalog = [{"provider": p, "model_id": m, "health_status": "ok", "is_active": True, "call_kind": "openai_compat"}
               for p, m in (("anthropic-api", "claude-opus-5-5"), ("xai", "grok-4.6"),
                            ("together", "meta-llama/Llama-3.3-70B-Instruct-Turbo"),
                            ("together", "Qwen/Qwen2.5-72B-Instruct-Turbo"))]
    gate_calls: list[tuple] = []

    async def fake_invoke(self, capability, params, *, reason, timeout=None):
        if capability == "echo.llm.list":
            return {"models": catalog}
        gate_calls.append((params["provider"], params["model"]))
        text = ('{"answer": "keep the UPS", "confidence": 0.7}' if params["prompt"] == fleet_lanes.JUDGE_CANARY_PROMPT
                else "READY\nA pump converts rotation into flow.")
        return {"ok": True, "provider": params["provider"], "model": params["model"], "finish_reason": "stop",
                "usage": {"completion_tokens": 200}, "text": text}

    cli_calls: list[tuple] = []

    async def fake_cli_canary(provider, model, prompt, cap, *, working_directory, runner=None):
        cli_calls.append((provider, model, prompt == fleet_lanes.JUDGE_CANARY_PROMPT, cap, Path(working_directory)))
        if model == "gpt-9-missing":
            return None, "codex host session failed: model not supported", 900
        return '{"answer": "keep the UPS and add a clean-shutdown hook", "confidence": 0.8}', None, 13000

    monkeypatch.setattr(fleet_lanes._Gate, "invoke", fake_invoke)
    monkeypatch.setattr(fleet_lanes, "_sovereign_key", lambda: "test-key")
    monkeypatch.setattr(fleet_lanes, "session_judge_canary", fake_cli_canary)
    monkeypatch.setenv("MAXIMALIST_FLEET_TRINITY_PINS",
                       f"anthropic-api::claude-opus-5-5,{CODEX_JUDGE},xai::grok-4.6,codex_session::gpt-9-missing")
    for name in ("MAXIMALIST_FLEET_EXCLUDE_PROVIDERS", "MAXIMALIST_FLEET_TRINITY_OUTPUT_TOKENS",
                 "MAXIMALIST_FLEET_REASONING_OUTPUT_TOKENS", "MAXIMALIST_FLEET_TRINITY_MIN_CONTEXT"):
        monkeypatch.delenv(name, raising=False)
    out = tmp_path / "roster.json"
    document = asyncio.run(fleet_lanes.build_roster(out=out, concurrency=4, per_family=4, include_degraded=3,
                                                     max_input_usd_per_million=20.0))
    lanes = {lane["ref"]: lane for lane in document["lanes"]}
    assert document["trinity"] == ["anthropic-api::claude-opus-5-5", CODEX_JUDGE, "xai::grok-4.6"]
    assert document["trinity_degraded"] is False
    judge = lanes[CODEX_JUDGE]
    assert (judge["provider"], judge["model"], judge["family"], judge["trinity_only"], judge["judge_verified"]) == (
        "codex_session", "gpt-6-astra", "openai", True, True)
    assert judge["input_usd_per_million"] == judge["output_usd_per_million"] == 0.0
    assert judge["pricing_source"] == session_seats.SESSION_METERING and judge["canary_mode"] == "session_judge"
    assert sorted(cli_calls) == [
        ("codex_session", "gpt-6-astra", True, 4096, out.parent / "session-judge-canary"),
        ("codex_session", "gpt-9-missing", True, 4096, out.parent / "session-judge-canary")]
    assert not any(provider.endswith("_session") for provider, _ in gate_calls)
    assert "codex_session::gpt-9-missing" not in lanes
    assert "model not supported" in document["trinity_pin_miss_reasons"]["codex_session::gpt-9-missing"]
    # The quarantine step re-selects after every build: the session judge must survive it.
    reselected = fleet_lanes.reselect_roster(out)
    assert CODEX_JUDGE in {lane["ref"] for lane in reselected["lanes"]} and reselected["trinity"] == document["trinity"]
    assert fleet_lanes.FleetRoster.load(out).trinity == document["trinity"]


def test_session_judge_canary_runs_the_cli_the_worker_uses_and_reports_failures(tmp_path: Path, monkeypatch) -> None:
    good = FakeRunner(SessionCommandResult(0, CODEX_VERDICT, ""))
    text, error, _ = asyncio.run(session_seats.session_judge_canary(
        "codex_session", "gpt-6-astra", "judge prompt", 4096, working_directory=tmp_path / "canary", runner=good))
    assert error is None and json.loads(text)["answer"] == "keep the UPS"
    argv = good.calls[0]["arguments"]
    assert ("--model", "gpt-6-astra") in {(argv[i], argv[i + 1]) for i in range(len(argv) - 1)}
    assert "Return ONLY a JSON object" in good.calls[0]["input_text"]
    limited = FakeRunner(SessionCommandResult(1, "", "ERROR: You've hit your usage limit."))
    text, error, _ = asyncio.run(session_seats.session_judge_canary(
        "codex_session", "gpt-6-astra", "judge prompt", 4096, working_directory=tmp_path / "canary", runner=limited))
    assert text is None and "usage limit" in error
    monkeypatch.setenv("MAXIMALIST_SESSION_CODEX_BIN", str(tmp_path / "codex-0.173.0"))
    seen = FakeRunner(SessionCommandResult(0, CODEX_VERDICT, ""))
    asyncio.run(session_seats.session_judge_canary(
        "codex_session", "gpt-6-astra", "judge prompt", 4096, working_directory=tmp_path / "canary", runner=seen))
    assert seen.calls[0]["executable"] == str(tmp_path / "codex-0.173.0")
    with pytest.raises(ValueError, match="not a subscription-CLI"):
        asyncio.run(session_seats.session_judge_canary("openai", "gpt-6-astra", "p", 4096,
                                                       working_directory=tmp_path / "canary"))


# ------------------------------------------------------------------ budgets (Commander 2026-12-05: increase them)
def test_session_envelope_reaches_6144_so_claude_thinking_tokens_fit() -> None:
    # Claude Code counts hidden thinking in usage.output_tokens: a 610-word reply measured 1572 tokens on FORGE,
    # and recert run_2e9ae46f lost a Sonnet seat at 2535 > 2048. The envelope may now go to 8192.
    assert session_seats.session_output_floor("6144") == 6144
    assert session_seats.session_output_floor("9000") == 8192


def test_a_wider_envelope_keeps_the_answer_length_hint_at_512_words() -> None:
    # The reservation grows for thinking headroom; the visible answer the seat is asked for does not.
    inner = _Inner()
    asyncio.run(SessionSeatAdapter("claude", inner).complete(_request("claude_session", "sonnet", cap=6144)))
    assert inner.requests[0].prompt == "question\n\nKeep the entire response under 512 words."
    inner = _Inner()
    asyncio.run(SessionSeatAdapter("claude", inner).complete(_request("claude_session", "sonnet", cap=1000)))
    assert inner.requests[0].prompt == "question\n\nKeep the entire response under 250 words."


def test_a_claude_reply_with_thinking_inside_the_wider_envelope_passes() -> None:
    inner = _Inner(completion=ProviderCompletion(text="critique", output_tokens=2535, usage_source="claude_session"))
    completion = asyncio.run(SessionSeatAdapter("claude", inner).complete(_request("claude_session", "sonnet",
                                                                                     cap=6144)))
    assert completion.output_tokens == 2535


def test_run_output_cap_may_rise_past_250k(tmp_path: Path, monkeypatch) -> None:
    engine = _runtime(tmp_path, monkeypatch, MAXIMALIST_SESSION_SEATS="1", MAXIMALIST_MAX_OUTPUT_TOKENS="320000",
                      MAXIMALIST_SESSION_OUTPUT_TOKENS="6144")
    assert engine._policy(object()).max_output_tokens == 320_000
    assert engine.session_seats.output_tokens == 6144


# ------------------------------------------------------------------ Copilot CLI adapter (Commander 2026-12-05)
def _copilot_jsonl(*events: dict) -> str:
    return "\n".join(json.dumps(event) for event in events) + "\n"


def _copilot_message(content: str, model: str, output_tokens: int, tool_requests=()) -> dict:
    return {"type": "assistant.message", "data": {"content": content, "model": model,
                                                  "outputTokens": output_tokens, "toolRequests": list(tool_requests)}}


COPILOT_OK = _copilot_jsonl(
    {"type": "session.tools_updated", "data": {"model": "gemini-4-neon"}},
    {"type": "assistant.message_delta", "data": {"deltaContent": "partial"}},
    _copilot_message("final answer", "gemini-4-neon", 37),
    {"type": "result", "data": {}},
)


def test_copilot_command_is_locked_down_and_the_prompt_travels_by_stdin(tmp_path: Path) -> None:
    from echo_fusion_worker.session_seats import CopilotSessionAdapter

    runner = FakeRunner(SessionCommandResult(0, COPILOT_OK, ""))
    adapter = CopilotSessionAdapter(working_directory=tmp_path / "copilot", runner=runner)
    completion = asyncio.run(adapter.complete(_request("copilot_session", "gemini-4-neon", prompt="seat prompt é")))
    call = runner.calls[0]
    arguments = call["arguments"]
    # stdin, not -p: seat prompts exceed Linux's 128 KiB single-argument limit
    assert call["executable"] == "copilot" and call["input_text"] == "seat prompt é"
    assert "-p" not in arguments and "--prompt" not in arguments
    assert arguments[arguments.index("--output-format") + 1] == "json"
    assert arguments[arguments.index("--model") + 1] == "gemini-4-neon"
    # An empty --available-tools leaves every tool on (FORGE canary 2026-12-05 read ../secret.txt); one inert tool.
    assert "--available-tools=report_intent" in arguments
    assert {"--deny-tool=shell", "--deny-tool=write", "--deny-tool=url"} <= set(arguments)
    assert {"--no-custom-instructions", "--disable-builtin-mcps", "--no-ask-user", "--no-remote",
            "--no-auto-update"} <= set(arguments)
    assert not any(a.startswith(("--allow-all", "--yolo", "--allow-tool", "--allow-url", "--add-dir"))
                   for a in arguments)
    assert completion.text == "final answer" and completion.output_tokens == 37
    assert completion.usage_source == "copilot_session"


def test_copilot_default_model_omits_the_model_flag(tmp_path: Path) -> None:
    from echo_fusion_worker.session_seats import CopilotSessionAdapter

    runner = FakeRunner(SessionCommandResult(0, COPILOT_OK, ""))
    asyncio.run(CopilotSessionAdapter(working_directory=tmp_path, runner=runner).complete(
        _request("copilot_session", "session-default")))
    assert "--model" not in runner.calls[0]["arguments"]


@pytest.mark.parametrize(("stdout", "match"), [
    (_copilot_jsonl({"type": "tool.execution_start", "data": {"toolName": "view"}},
                    _copilot_message("secret", "gemini-4-neon", 5)), "ran a tool"),
    (_copilot_jsonl(_copilot_message("", "gemini-4-neon", 0)), "no result text"),
    (_copilot_jsonl(_copilot_message("an answer", "claude-sonnet-5", 9)), "answered as claude-sonnet-5"),
    ("not json at all\n", "no result text"),
])
def test_copilot_tool_use_empty_reply_and_model_swap_fail_the_seat(tmp_path: Path, stdout: str, match: str) -> None:
    from echo_fusion_worker.session_seats import CopilotSessionAdapter

    with pytest.raises(ProviderError, match=match):
        asyncio.run(CopilotSessionAdapter(working_directory=tmp_path, runner=FakeRunner(
            SessionCommandResult(0, stdout, ""))).complete(_request("copilot_session", "gemini-4-neon")))


def test_copilot_failures_and_probe(tmp_path: Path) -> None:
    from echo_fusion_worker.session_seats import CopilotSessionAdapter

    with pytest.raises(ProviderError, match="exit code 1") as raised:
        asyncio.run(CopilotSessionAdapter(working_directory=tmp_path, runner=FakeRunner(
            SessionCommandResult(1, "", "HTTP 429 rate limited"))).complete(_request("copilot_session", "mai-code-2")))
    assert raised.value.retryable is True

    def probe(result) -> bool:
        return asyncio.run(CopilotSessionAdapter(working_directory=tmp_path, runner=FakeRunner(result)).probe(
            "gemini-4-neon"))

    # ``copilot version`` spends no AI credits; a prompt-based probe would bill every five minutes.
    ok = FakeRunner(SessionCommandResult(0, "GitHub Copilot CLI 1.0.77.\n", ""))
    assert asyncio.run(CopilotSessionAdapter(working_directory=tmp_path, runner=ok).probe("gemini-4-neon")) is True
    assert ok.calls[0]["arguments"] == ["version"]
    assert probe(SessionCommandResult(1, "", "boom")) is False
    assert probe(SessionCommandResult(0, "something else", "")) is False
    assert probe(ProviderError("host session command is unavailable: copilot")) is False


def test_copilot_seats_take_the_family_of_their_model_and_no_github_token(tmp_path: Path, monkeypatch) -> None:
    assert session_seats.session_family("copilot", "gemini-4-neon") == "google"
    assert session_seats.session_family("copilot", "mai-code-2") == "microsoft"
    assert session_seats.session_family("copilot", "claude-opus-5-5") == "anthropic"
    assert session_seats.session_family("copilot", "gpt-6.2-sol") == "openai"
    assert session_seats.session_family("copilot", "grok-4.7") == "xai"
    assert session_seats.session_family("claude", "anything") == "anthropic"
    assert "copilot" in session_seats.SESSION_CLIS and "copilot" not in session_seats.DEFAULT_SESSION_CLIS
    environment = session_seats.scrubbed_environment(
        {"HOME": "/home/forge", "GH_TOKEN": "x", "GITHUB_TOKEN": "y", "COPILOT_GITHUB_TOKEN": "z",
         "COPILOT_HOME": "/home/forge/.copilot"},
        allowed=session_seats.CLI_ENVIRONMENT["copilot"])
    assert environment == {"HOME": "/home/forge", "COPILOT_HOME": "/home/forge/.copilot"}
    registry = _runtime(tmp_path, monkeypatch, MAXIMALIST_SESSION_SEATS="copilot",
                        MAXIMALIST_SESSION_MODELS="copilot=gemini-4-neon,mai-code-2").registry
    families = {(seat.model, seat.provider_family) for seat in registry.seats if seat.provider == "copilot_session"}
    assert families == {("gemini-4-neon", "google"), ("mai-code-2", "microsoft")}


# ------------------------------------------------------------------ review fixes (2026-12-05)
def test_trinity_hint_stays_1024_words_when_the_session_envelope_is_6144() -> None:
    # prepare() gives a session judge max(session floor, Trinity reserve) = 6144 in production.
    inner = _Inner()
    asyncio.run(SessionSeatAdapter("claude", inner).complete(_request("claude_session", "opus", cap=6144,
                                                                        phase="trinity")))
    assert inner.requests[0].prompt.endswith("Keep the entire response under 1024 words.")


class _SessionDirRunner(FakeRunner):
    """Creates the session folder Copilot would write for --session-id, then answers."""

    def __init__(self, result, state_home: Path) -> None:
        super().__init__(result)
        self.state_home = state_home

    async def run(self, executable, arguments, *, input_text, working_directory):
        session = arguments[arguments.index("--session-id") + 1]
        folder = self.state_home / "session-state" / session
        folder.mkdir(parents=True)
        # Copilot writes its credit total only here (session.shutdown), never to stdout (FORGE 2026-12-05).
        events = [{"type": "user.message", "data": {"content": input_text}},
                  {"type": "session.shutdown", "data": {"totalPremiumRequests": 1, "totalNanoAiu": 99550000}}]
        (folder / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        return await super().run(executable, arguments, input_text=input_text, working_directory=working_directory)


def test_copilot_removes_its_session_folder_and_records_ai_credits(tmp_path: Path) -> None:
    from echo_fusion_worker.session_seats import CopilotSessionAdapter

    home = tmp_path / "copilot-home"
    (home / "session-state" / "someone-else").mkdir(parents=True)
    runner = _SessionDirRunner(SessionCommandResult(0, COPILOT_OK, ""), home)
    adapter = CopilotSessionAdapter(working_directory=tmp_path / "w", runner=runner, state_home=home)
    asyncio.run(adapter.complete(_request("copilot_session", "gemini-4-neon", prompt="evidence")))
    arguments = runner.calls[0]["arguments"]
    assert "--no-remote-export" in arguments
    assert [p.name for p in (home / "session-state").iterdir()] == ["someone-else"]  # only its own folder goes
    assert adapter.last_usage["copilot_nano_aiu"] == 99550000
    failing = _SessionDirRunner(SessionCommandResult(1, "", "boom"), home)
    with pytest.raises(ProviderError):
        asyncio.run(CopilotSessionAdapter(working_directory=tmp_path / "w", runner=failing, state_home=home).complete(
            _request("copilot_session", "gemini-4-neon")))
    assert [p.name for p in (home / "session-state").iterdir()] == ["someone-else"]


def test_copilot_inert_report_intent_tool_does_not_fail_the_seat(tmp_path: Path) -> None:
    from echo_fusion_worker.session_seats import CopilotSessionAdapter

    stdout = _copilot_jsonl({"type": "tool.execution_start", "data": {"toolName": "report_intent"}},
                            {"type": "tool.execution_complete", "data": {"success": True}},
                            _copilot_message("answer", "mai-code-2", 12))
    completion = asyncio.run(CopilotSessionAdapter(working_directory=tmp_path, runner=FakeRunner(
        SessionCommandResult(0, stdout, ""))).complete(_request("copilot_session", "mai-code-2")))
    assert completion.text == "answer"


def test_production_drop_in_fits_its_own_run_output_cap(tmp_path: Path, monkeypatch) -> None:
    # The deployed drop-in (four CLIs, 16 session seats at 6144) must pass the start-up budget check, with the
    # first pass taking at most half the run cap (the rest is retask/critique/verify plus Trinity).
    conf = (Path(__file__).resolve().parents[1] / "deploy" / "session-seats.conf").read_text(encoding="utf-8")
    environment = dict(line.removeprefix("Environment=").split("=", 1)
                       for line in conf.splitlines() if line.startswith("Environment="))
    keep = ("MAXIMALIST_SESSION_SEATS", "MAXIMALIST_SESSION_MODELS", "MAXIMALIST_SESSION_OUTPUT_TOKENS",
            "MAXIMALIST_MAX_OUTPUT_TOKENS")
    engine = _runtime(tmp_path, monkeypatch, **{name: environment[name] for name in keep})
    plan = engine.session_seats
    assert plan.clis == ("codex", "claude", "copilot", "muse") and plan.seat_count == 16
    cap = engine._policy(object()).max_output_tokens
    first_pass = sum(max(plan.output_tokens, 1024) if seat.provider.endswith("_session") else 1024
                     for seat in engine.registry.seats)
    assert first_pass <= cap // 2, (first_pass, cap)


# ------------------------------------------------------------------ Muse adapter
class StubMuseTransport:
    """Scripted MuseServeTransport: records the exchange, never starts a process."""

    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.result = result if result is not None else (
            "muse answer", "muse-wonder-1.0", {"inputTokens": 11, "outputTokens": 7})
        self.error = error
        self.calls: list[dict] = []

    def complete(self, *, command, environment, working_directory, prompt, max_output_tokens,
                 timeout_seconds, oom_score_adj=500):
        self.calls.append({"command": tuple(command), "environment": dict(environment),
                           "working_directory": Path(working_directory), "prompt": prompt,
                           "max_output_tokens": max_output_tokens,
                           "timeout_seconds": timeout_seconds, "oom_score_adj": oom_score_adj})
        if self.error is not None:
            raise self.error
        return self.result


class QueueRunner(FakeRunner):
    """FakeRunner that answers each call with the next scripted result."""

    def __init__(self, results) -> None:
        super().__init__()
        self.results = list(results)

    async def run(self, executable, arguments, *, input_text, working_directory):
        self.calls.append({"executable": executable, "arguments": list(arguments),
                           "input_text": input_text, "working_directory": Path(working_directory)})
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def test_muse_is_named_only_with_the_meta_family_and_a_pinned_default_model() -> None:
    assert session_seats.requested_session_clis("muse") == ("muse",)
    assert "muse" not in session_seats.DEFAULT_SESSION_CLIS
    assert session_seats.session_family("muse", "muse-wonder-1.0") == "meta"
    assert session_seats.session_provider_name("muse") == "muse_session"
    assert session_seats.is_session_provider("muse_session")
    assert session_seats._session_models(("muse",), raw="") == {"muse": ("muse-wonder-1.0",)}


def test_muse_home_override_points_the_child_home_at_the_muse_home() -> None:
    commands, homes = session_seats._session_locations(
        ("muse",),
        source={"MAXIMALIST_SESSION_MUSE_BIN": "/mnt/forge_d/muse/bin/muse",
                "MAXIMALIST_SESSION_MUSE_HOME": "/mnt/forge_d/muse/home"},
    )
    assert commands == {"muse": "/mnt/forge_d/muse/bin/muse"}
    assert homes == {"muse": "/mnt/forge_d/muse/home"}
    environment = session_seats.scrubbed_environment(
        source={"PATH": "/usr/bin", "HOME": "/home/forge", "META_API_KEY": "never-the-childs"},
        allowed=frozenset({"HOME"}),
        overrides={"HOME": "/mnt/forge_d/muse/home"},
    )
    assert environment["HOME"] == "/mnt/forge_d/muse/home"
    assert "META_API_KEY" not in environment


def test_muse_adapter_serves_the_pinned_model_through_a_locked_down_serve_host(tmp_path: Path) -> None:
    transport = StubMuseTransport()
    adapter = MuseSessionAdapter(working_directory=tmp_path / "muse", runner=FakeRunner(),
                                 transport=transport)
    completion = asyncio.run(adapter.complete(_request("muse_session", "muse-wonder-1.0", cap=6144)))
    assert completion.text == "muse answer"
    assert completion.output_tokens == 7
    assert completion.usage_source == "muse_session"
    (call,) = transport.calls
    assert call["command"] == ("muse", "serve", "--provider", "meta", "--model", "muse-wonder-1.0",
                               "--disable-shell", "--disable-write")
    # MSP turns carry no output cap on the wire, so the seat's own reservation travels to the
    # transport unchanged; the caller enforces it from the reported usage.
    assert call["max_output_tokens"] == 6144


def test_muse_adapter_refuses_an_unpinned_request_and_a_wrong_served_model(tmp_path: Path) -> None:
    adapter = MuseSessionAdapter(working_directory=tmp_path / "muse", runner=FakeRunner(),
                                 transport=StubMuseTransport())
    with pytest.raises(ProviderError):
        asyncio.run(adapter.complete(_request("muse_session", "muse-spark-1.1")))
    wrong = MuseSessionAdapter(
        working_directory=tmp_path / "muse2", runner=FakeRunner(),
        transport=StubMuseTransport(result=("answer", "muse-spark-1.1", {})))
    with pytest.raises(ProviderError):
        asyncio.run(wrong.complete(_request("muse_session", "muse-wonder-1.0")))


def test_muse_adapter_fails_closed_on_host_failure_and_empty_text(tmp_path: Path) -> None:
    failed = MuseSessionAdapter(
        working_directory=tmp_path / "muse", runner=FakeRunner(),
        transport=StubMuseTransport(
            error=ProviderError("muse model/complete failed: no model serves this host")))
    with pytest.raises(ProviderError):
        asyncio.run(failed.complete(_request("muse_session", "muse-wonder-1.0")))
    empty = MuseSessionAdapter(
        working_directory=tmp_path / "muse2", runner=FakeRunner(),
        transport=StubMuseTransport(result=("  ", "muse-wonder-1.0", {})))
    with pytest.raises(ProviderError):
        asyncio.run(empty.complete(_request("muse_session", "muse-wonder-1.0")))


# The real transport against a fake `muse` executable that speaks the MSP session protocol: the
# lifecycle (bind verification, close on success AND failure, busy-leave retries, no process leak)
# is exercised end to end without a signed-in host.
FAKE_MUSE_HOST = r'''
import json
import os
import sys

STATE = os.environ["FAKE_MUSE_STATE"]
BIND = os.environ.get("FAKE_MUSE_BIND_MODEL", "muse-wonder-1.0")
SERVED = os.environ.get("FAKE_MUSE_SERVED_MODEL", BIND)
TEXT = os.environ.get("FAKE_MUSE_TEXT", "muse answer")
TERMINAL = os.environ.get("FAKE_MUSE_TERMINAL", "completed")
LEAVE_BUSY = int(os.environ.get("FAKE_MUSE_LEAVE_BUSY", "0"))
OMIT_MODEL = os.environ.get("FAKE_MUSE_OMIT_MODEL") == "1"
SESSION_ID = "fake-session-1"
TURN_ID = "fake-turn-1"
leave_attempts = 0

with open(STATE, "a", encoding="utf-8") as fh:
    fh.write(f"pid {os.getpid()}\n")


def record(line):
    with open(STATE, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def send(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


while True:
    raw = sys.stdin.readline()
    if not raw:
        break
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError:
        continue
    method = msg.get("method")
    if method:
        record(method)
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"],
              "result": {"serverInfo": {"name": "muse", "version": "1.5.1"}}})
    elif method == "session/start":
        session = {"sessionId": SESSION_ID, "providerId": "meta", "status": "idle"}
        if not OMIT_MODEL:
            session["modelId"] = BIND
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"session": session, "viewCursor": "v1"}})
    elif method == "turn/start":
        send({"jsonrpc": "2.0", "id": msg["id"],
              "result": {"commandId": msg["params"]["commandId"], "turnId": TURN_ID,
                         "disposition": "started", "startedNewTurn": True, "status": "accepted"}})
        usage = {"sessionId": SESSION_ID, "turnId": TURN_ID,
                 "usage": {"inputTokens": 11, "outputTokens": 7}}
        if not OMIT_MODEL:
            usage["modelId"] = SERVED
            usage["reportedModelId"] = SERVED
        send({"jsonrpc": "2.0", "method": "session/tokenUsage", "params": usage})
        send({"jsonrpc": "2.0", "method": "item/completed",
              "params": {"sessionId": SESSION_ID,
                         "item": {"id": "i1", "kind": "agentMessage", "status": "completed",
                                  "text": TEXT, "turnId": TURN_ID}}})
        params = {"sessionId": SESSION_ID, "turnId": TURN_ID, "terminal": TERMINAL}
        if TERMINAL != "completed":
            params["error"] = {"message": "the turn blew up"}
        send({"jsonrpc": "2.0", "method": "turn/completed", "params": params})
    elif method == "session/leave":
        leave_attempts += 1
        if leave_attempts <= LEAVE_BUSY:
            send({"jsonrpc": "2.0", "id": msg["id"],
                  "error": {"code": -32030,
                            "message": "session/leave command rejected: runtime_busy",
                            "data": {"kind": "commandRejected", "retryable": True}}})
        else:
            send({"jsonrpc": "2.0", "id": msg["id"],
                  "result": {"commandId": msg["params"]["commandId"], "status": "accepted"}})
            send({"jsonrpc": "2.0", "method": "session/leaveCompleted",
                  "params": {"sessionId": SESSION_ID, "commandId": msg["params"]["commandId"],
                             "outcome": "released"}})
'''


def _fake_muse(tmp_path: Path, **scenario: str):
    script = tmp_path / "fake_muse.py"
    script.write_text(FAKE_MUSE_HOST, encoding="utf-8")
    state = tmp_path / "fake_muse_state.log"
    environment = dict(os.environ)
    environment["FAKE_MUSE_STATE"] = str(state)
    for key, value in scenario.items():
        environment[f"FAKE_MUSE_{key}"] = value
    command = (sys.executable, str(script), "serve", "--provider", "meta", "--model",
               "muse-wonder-1.0", "--disable-shell", "--disable-write")
    return command, environment, state


def _fake_muse_state(state: Path) -> tuple[int, list[str]]:
    lines = state.read_text(encoding="utf-8").splitlines()
    pid = int(lines[0].split()[1])
    return pid, lines[1:]


def _assert_process_gone(pid: int) -> None:
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    raise AssertionError(f"fake muse host process {pid} survived the transport call")


def _run_fake_muse(tmp_path: Path, **scenario: str):
    command, environment, state = _fake_muse(tmp_path, **scenario)
    transport = session_seats.SubprocessMuseServeTransport()
    return transport, command, environment, state


def test_muse_session_transport_completes_a_turn_and_closes_the_session(tmp_path: Path) -> None:
    transport, command, environment, state = _run_fake_muse(tmp_path)
    text, served, usage = transport.complete(
        command=command, environment=environment, working_directory=tmp_path,
        prompt="Reply with the single word: ready", max_output_tokens=6144, timeout_seconds=30.0)
    assert text == "muse answer"
    assert served == "muse-wonder-1.0"
    assert usage == {"inputTokens": 11, "outputTokens": 7}
    pid, methods = _fake_muse_state(state)
    assert methods == ["initialize", "initialized", "session/start", "turn/start", "session/leave"]
    _assert_process_gone(pid)


def test_muse_session_transport_refuses_a_session_bound_to_another_model(tmp_path: Path) -> None:
    transport, command, environment, state = _run_fake_muse(tmp_path, BIND_MODEL="muse-spark-1.3")
    with pytest.raises(ProviderError, match="bound the session to muse-spark-1.3"):
        transport.complete(
            command=command, environment=environment, working_directory=tmp_path,
            prompt="hello", max_output_tokens=1024, timeout_seconds=30.0)
    pid, methods = _fake_muse_state(state)
    # The prompt never reaches a wrongly bound session, and the session is still closed.
    assert "turn/start" not in methods
    assert methods[-1] == "session/leave"
    _assert_process_gone(pid)


def test_muse_session_transport_reports_the_model_that_actually_served(tmp_path: Path) -> None:
    transport, command, environment, state = _run_fake_muse(tmp_path, SERVED_MODEL="muse-spark-1.3")
    text, served, _usage = transport.complete(
        command=command, environment=environment, working_directory=tmp_path,
        prompt="hello", max_output_tokens=1024, timeout_seconds=30.0)
    assert text == "muse answer"
    # The adapter refuses on this value; the transport's job is to report it faithfully.
    assert served == "muse-spark-1.3"
    pid, methods = _fake_muse_state(state)
    assert methods[-1] == "session/leave"
    _assert_process_gone(pid)


def test_muse_session_transport_closes_the_session_when_the_turn_fails(tmp_path: Path) -> None:
    transport, command, environment, state = _run_fake_muse(tmp_path, TERMINAL="failed")
    with pytest.raises(ProviderError, match="the turn blew up"):
        transport.complete(
            command=command, environment=environment, working_directory=tmp_path,
            prompt="hello", max_output_tokens=1024, timeout_seconds=30.0)
    pid, methods = _fake_muse_state(state)
    assert methods == ["initialize", "initialized", "session/start", "turn/start", "session/leave"]
    _assert_process_gone(pid)


def test_muse_session_transport_retries_a_busy_leave_until_released(tmp_path: Path) -> None:
    transport, command, environment, state = _run_fake_muse(tmp_path, LEAVE_BUSY="2")
    text, served, _usage = transport.complete(
        command=command, environment=environment, working_directory=tmp_path,
        prompt="hello", max_output_tokens=1024, timeout_seconds=30.0)
    assert (text, served) == ("muse answer", "muse-wonder-1.0")
    pid, methods = _fake_muse_state(state)
    assert methods.count("session/leave") == 3
    _assert_process_gone(pid)


def test_muse_session_transport_refuses_when_no_model_is_ever_reported(tmp_path: Path) -> None:
    transport, command, environment, state = _run_fake_muse(tmp_path, OMIT_MODEL="1")
    with pytest.raises(ProviderError, match="never reported which model"):
        transport.complete(
            command=command, environment=environment, working_directory=tmp_path,
            prompt="hello", max_output_tokens=1024, timeout_seconds=30.0)
    pid, _methods = _fake_muse_state(state)
    _assert_process_gone(pid)


def test_muse_probe_needs_the_binary_and_a_stored_signin(tmp_path: Path) -> None:
    def probe(results) -> bool:
        adapter = MuseSessionAdapter(working_directory=tmp_path / "muse", runner=QueueRunner(results))
        return asyncio.run(adapter.probe("muse-wonder-1.0"))

    version = SessionCommandResult(0, "Muse 1.5.1 (1.5.1-R11278.1)", "")
    assert probe([version, SessionCommandResult(0, "tier: muse-high-usage", "")]) is True
    assert probe([version, SessionCommandResult(1, "", "muse usage: not logged in")]) is False
    assert probe([SessionCommandResult(1, "", "missing binary")]) is False


def test_muse_plan_registers_a_free_muse_session_provider(tmp_path: Path) -> None:
    plan = SessionSeatPlan(clis=("muse",), models={"muse": ("muse-wonder-1.0",)}, seats_per_cli=4,
                           concurrency=2, timeout_seconds=60.0, output_tokens=2048,
                           working_directory=tmp_path / "state")
    providers, costs = ProviderRegistry(), CostTable(rates=[], free_providers=set())
    plan.register(providers, costs)
    assert plan.provider_names == ("muse_session",)
    assert plan.seat_count == 4
    assert "muse_session" in costs.free_providers
    seat_adapter = providers.adapter_for("muse_session")
    assert isinstance(seat_adapter, SessionSeatAdapter)
    assert isinstance(seat_adapter.inner, MuseSessionAdapter)


# ------------------------------------------------------------------ Claude dual-token fallback
_PRIMARY_TOKEN = "primary-synthetic-token"
_FALLBACK_TOKEN = "fallback-synthetic-token"


def _claude_settings(tmp_path: Path, *, primary: str | None = _PRIMARY_TOKEN,
                     fallback: str | None = _FALLBACK_TOKEN) -> Path:
    env: dict[str, str] = {}
    if primary is not None:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = primary
    if fallback is not None:
        env["CLAUDE_CODE_OAUTH_TOKEN_FALLBACK"] = fallback
    path = tmp_path / "claude-settings.json"
    path.write_text(json.dumps({"env": env}), encoding="utf-8")
    return path


def _claude_ok(text: str = "answer") -> SessionCommandResult:
    return SessionCommandResult(0, json.dumps(
        {"result": text, "is_error": False, "usage": {"input_tokens": 3, "output_tokens": 2}}), "")


def _claude_auth_failure(return_code: int, status: int) -> SessionCommandResult:
    payload: dict = {"is_error": True, "api_error_status": status}
    if status == 403:
        payload["api_error_code"] = "oauth_not_allowed_for_organization"
        payload["result"] = "Your organization has disabled Claude subscription access for Claude Code"
    else:
        payload["api_error_code"] = None
        payload["result"] = "Failed to authenticate. API Error: 401 OAuth access token is invalid."
    return SessionCommandResult(return_code, json.dumps(payload), "")


class SlotAwareFakeRunner:
    """A FakeRunner that also carries environment overrides, so a re-pointed copy is observable.

    Records, per call, the token held by the config directory the call was pointed at (None for
    the primary configuration). The scripted results and the call log are shared with copies."""

    def __init__(self, results: list) -> None:
        self.results = list(results)
        self.environment_overrides: dict[str, str] = {}
        self.calls: list[dict] = []

    async def run(self, executable, arguments, *, input_text, working_directory):
        config_directory = self.environment_overrides.get("CLAUDE_CONFIG_DIR")
        slot_token = None
        if config_directory:
            env = json.loads(
                (Path(config_directory) / "settings.json").read_text(encoding="utf-8"))["env"]
            slot_token = env["CLAUDE_CODE_OAUTH_TOKEN"]
        self.calls.append({"arguments": list(arguments), "slot_token": slot_token})
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _dual_token_adapter(tmp_path: Path, runner: SlotAwareFakeRunner, **settings) -> DualTokenClaudeSessionAdapter:
    return DualTokenClaudeSessionAdapter(
        working_directory=tmp_path / "claude", runner=runner,
        settings_path=_claude_settings(tmp_path, **settings))


def test_claude_dual_token_primary_success_never_touches_the_fallback(tmp_path: Path) -> None:
    runner = SlotAwareFakeRunner([_claude_ok()])
    adapter = _dual_token_adapter(tmp_path, runner)
    completion = asyncio.run(adapter.complete(_request("claude_session", "claude-opus-5-5")))
    assert completion.text == "answer" and completion.usage_source == "claude_session"
    assert len(runner.calls) == 1 and runner.calls[0]["slot_token"] is None
    assert adapter.last_account_slot == "primary"


def test_claude_dual_token_auth_failure_retries_once_on_the_fallback_account(tmp_path: Path) -> None:
    runner = SlotAwareFakeRunner([_claude_auth_failure(1, 403), _claude_ok("fallback answer")])
    adapter = _dual_token_adapter(tmp_path, runner)
    completion = asyncio.run(adapter.complete(_request("claude_session", "claude-opus-5-5")))
    assert completion.text == "fallback answer"
    assert [call["slot_token"] for call in runner.calls] == [None, _FALLBACK_TOKEN]
    assert adapter.last_account_slot == "fallback"
    assert not list((tmp_path / "claude").glob(".account-slot-*"))  # the slot directory is removed


def test_claude_dual_token_both_accounts_down_surfaces_the_primary_error(tmp_path: Path) -> None:
    runner = SlotAwareFakeRunner([_claude_auth_failure(1, 403), _claude_auth_failure(2, 401)])
    adapter = _dual_token_adapter(tmp_path, runner)
    with pytest.raises(ProviderError) as raised:
        asyncio.run(adapter.complete(_request("claude_session", "claude-opus-5-5")))
    assert "exit code 1" in str(raised.value)  # the primary's error, not the fallback's exit code 2
    assert len(runner.calls) == 2


def test_claude_dual_token_non_auth_failure_never_falls_back(tmp_path: Path) -> None:
    runner = SlotAwareFakeRunner(
        [SessionCommandResult(1, "", "You have reached your usage limit for this week.")])
    adapter = _dual_token_adapter(tmp_path, runner)
    with pytest.raises(ProviderError):
        asyncio.run(adapter.complete(_request("claude_session", "claude-opus-5-5")))
    assert len(runner.calls) == 1


def test_claude_dual_token_without_a_fallback_token_is_the_wheel_behavior(tmp_path: Path) -> None:
    runner = SlotAwareFakeRunner([_claude_auth_failure(1, 403)])
    adapter = _dual_token_adapter(tmp_path, runner, fallback=None)
    with pytest.raises(ProviderError) as raised:
        asyncio.run(adapter.complete(_request("claude_session", "claude-opus-5-5")))
    assert "exit code 1" in str(raised.value) and len(runner.calls) == 1
