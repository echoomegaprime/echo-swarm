"""echo-fusion-worker · FastAPI app — the async host for echo.fusion.run.

Async-first by design: a live fusion run is minutes of multi-seat fan-out, so a
synchronous POST proxied through the gate would time out. `POST /run` returns 202
+ run_id immediately and drives the engine as a background task; `GET /runs/{id}`
polls phase/result. `wait:true` is a bounded (~30s) convenience for stub/selftest.

Binds 127.0.0.1 only — the sole caller is the SDK gate on the same host, which
removes the worker-auth question for this skeleton. Structured logs carry run_id
on every line.
"""

from __future__ import annotations

import asyncio
import logging
import json
import math
import os
import sys
from typing import Any

from echo_fusion.schemas import Budget, RunState
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .config import load_seats, seats_fingerprint
from .factory import build_engine, clamp_budget
from .idempotency import (
    IdempotencyConflict,
    IdempotencyStore,
    IdempotencyStoreError,
    key_sha256,
    request_sha256,
)

WORKER_VERSION = "0.3.0"
WAIT_CAP_SECONDS = 30.0

logging.basicConfig(
    level=os.environ.get("FUSION_LOG_LEVEL", "INFO"),
    format='{"ts":"%(asctime)s","lvl":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
    stream=sys.stdout,
)
log = logging.getLogger("echo_fusion_worker.app")


class RunRequest(BaseModel):
    objective: str = Field(min_length=1, max_length=12_000)
    context: dict[str, Any] | None = None
    budget: dict[str, Any] | None = None
    wait: bool = False
    idempotency_key: str | None = Field(default=None, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class ResumeRequest(BaseModel):
    run_id: str = Field(min_length=1, max_length=96)


class SessionCompleteRequest(BaseModel):
    """One swarm-council reply through a subscription-CLI seat (Codex, Grok, ... on their OAuth logins)."""

    cli: str = Field(min_length=1, max_length=16)
    model: str = Field(min_length=1, max_length=200)
    system: str = Field(default="", max_length=60_000)
    messages: list[dict[str, Any]] = Field(min_length=1, max_length=64)
    max_output_tokens: int = Field(default=2048, ge=64, le=8192)


def create_app(
    *,
    engine: Any,
    profile: str,
    fingerprint: str,
    idempotency_store: IdempotencyStore | None = None,
) -> FastAPI:
    """Build the worker app around an already-constructed FusionEngine.

    Tests build the engine explicitly; the service builds it from seats.yaml at
    import (below). Keeping construction out of the app makes every path testable
    with no files or env.
    """
    app = FastAPI(title="echo-fusion-worker", version=WORKER_VERSION)
    app.state.engine = engine
    app.state.profile = profile
    app.state.fingerprint = fingerprint
    app.state.runs = {}  # run_id -> {phase, done, result, error}
    app.state.idempotency = idempotency_store or IdempotencyStore()
    app.state.start_lock = asyncio.Lock()

    async def _drive(run_id: str, state: RunState) -> None:
        rec = app.state.runs[run_id]
        try:
            result = await engine.drive_state(state)
            rec["result"] = result.model_dump(mode="json")
            rec["phase"] = "done"
            log.info(
                "run.done run_id=%s confidence=%.3f abstained=%s",
                run_id,
                result.confidence,
                result.abstained,
            )
        except Exception as exc:
            rec["error"] = "worker_execution_failed"
            rec["phase"] = "error"
            log.error("run.error run_id=%s error_code=worker_execution_failed", run_id)
        finally:
            rec["done"] = True

    def _new_state(objective: str, context: dict[str, Any], budget: Budget) -> RunState:
        create_state = getattr(engine, "create_state", None)
        return (
            create_state(objective, context, budget)
            if callable(create_state)
            else RunState(objective=objective, budget=budget)
        )

    def _schedule(state: RunState, objective: str, budget: Budget) -> str:
        run_id = state.run_id
        app.state.runs[run_id] = {
            "phase": "running",
            "done": False,
            "result": None,
            "error": None,
        }
        log.info(
            "run.start run_id=%s max_calls=%d",
            run_id,
            budget.max_calls,
        )
        asyncio.create_task(_drive(run_id, state))
        return run_id

    async def _await_run(run_id: str, cap: float) -> None:
        rec = app.state.runs[run_id]
        waited = 0.0
        while not rec["done"] and waited < cap:
            await asyncio.sleep(0.05)
            waited += 0.05

    @app.get("/health")
    async def health() -> dict:
        health_metadata = getattr(engine, "health_metadata", None)
        metadata = await health_metadata() if callable(health_metadata) else {}
        return {
            "ok": True,
            "service": "echo-fusion-worker",
            "version": WORKER_VERSION,
            "profile": app.state.profile,
            "seats_fingerprint": app.state.fingerprint,
            "active_runs": sum(1 for r in app.state.runs.values() if not r["done"]),
            "idempotency_persistent": app.state.idempotency.persistent,
            "idempotency_entries": app.state.idempotency.entry_count,
            **metadata,
        }

    @app.post("/run")
    async def run(req: RunRequest) -> JSONResponse:
        try:
            raw_budget = req.budget or {}
            if set(raw_budget) - {"max_calls", "max_cost_usd", "max_wall_s"}:
                raise ValueError("unsupported budget field")
            for key, value in raw_budget.items():
                if type(value) not in {int, float} or not math.isfinite(value):
                    raise ValueError("budget must contain finite numbers")
                if key == "max_calls" and type(value) is not int:
                    raise ValueError("max_calls must be an integer")
                if value < 0 or (key != "max_cost_usd" and value == 0):
                    raise ValueError("budget is outside its permitted range")
            budget = clamp_budget(Budget(**raw_budget) if raw_budget else None)
        except (ValueError, TypeError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail="invalid run budget") from exc
        try:
            context_bytes = json.dumps(req.context or {}, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if len(context_bytes) > 16_384 or len(req.objective.encode("utf-8")) > 12_000:
                raise ValueError("bounded run input exceeded")
            request_digest = request_sha256(
                objective=req.objective, context=req.context or {}, budget=budget
            )
        except (ValueError, TypeError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail="invalid or oversized run input") from exc
        rid: str | None = None
        rec: dict[str, Any] | None = None
        restored = False
        async with app.state.start_lock:
            if req.idempotency_key:
                try:
                    rid = app.state.idempotency.lookup(
                        req.idempotency_key, request_digest
                    )
                except IdempotencyConflict as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except IdempotencyStoreError as exc:
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
            if rid is not None:
                log.info(
                    "run.idempotent_hit key_sha256=%s run_id=%s",
                    key_sha256(req.idempotency_key or ""),
                    rid,
                )
                rec = app.state.runs.get(rid)
                if rec is None:
                    restore = getattr(engine, "get_run", None)
                    try:
                        rec = restore(rid) if callable(restore) else None
                    except ValueError as exc:
                        raise HTTPException(status_code=409, detail="run state belongs to a different release") from exc
                    restored = rec is not None
                if rec is None:
                    raise HTTPException(
                        status_code=503,
                        detail="idempotency record points to missing durable run state",
                    )
            else:
                try:
                    state = _new_state(req.objective, req.context or {}, budget)
                except (ValueError, TypeError) as exc:
                    raise HTTPException(status_code=422, detail="invalid or reserved run context") from exc
                rid = state.run_id
                if req.idempotency_key:
                    try:
                        # Commit before create_task: no provider work can start without
                        # a durable key -> run mapping.
                        app.state.idempotency.bind(
                            req.idempotency_key, request_digest, rid
                        )
                    except IdempotencyConflict as exc:
                        raise HTTPException(status_code=409, detail=str(exc)) from exc
                    except IdempotencyStoreError as exc:
                        raise HTTPException(status_code=503, detail=str(exc)) from exc
                _schedule(state, req.objective, budget)
                rec = app.state.runs[rid]

        assert rid is not None and rec is not None
        if restored and not rec["done"]:
            raise HTTPException(
                status_code=409,
                detail=(
                    "idempotent run has incomplete durable state after restart; "
                    "inspect it and use the explicit resume endpoint"
                ),
            )
        if (
            req.idempotency_key
            and app.state.idempotency.lookup(req.idempotency_key, request_digest) == rid
        ):
            if req.wait and rec is not None:
                if not rec["done"]:
                    await _await_run(rid, WAIT_CAP_SECONDS)
                    rec = app.state.runs[rid]
                if rec["done"]:
                    if rec["error"]:
                        raise HTTPException(status_code=500, detail=rec["error"])
                    return JSONResponse(
                        status_code=200,
                        content={
                            "run_id": rid,
                            "phase": "done",
                            "done": True,
                            "result": rec["result"],
                        },
                    )
            return JSONResponse(
                status_code=202,
                content={"run_id": rid, "phase": (rec or {}).get("phase", "running")},
            )
        if req.wait:
            await _await_run(rid, WAIT_CAP_SECONDS)
            rec = app.state.runs[rid]
            if rec["done"]:
                if rec["error"]:
                    raise HTTPException(status_code=500, detail=rec["error"])
                return JSONResponse(
                    status_code=200,
                    content={
                        "run_id": rid,
                        "phase": "done",
                        "done": True,
                        "result": rec["result"],
                    },
                )
        return JSONResponse(
            status_code=202, content={"run_id": rid, "phase": "running"}
        )

    @app.get("/runs/{run_id}")
    async def get_run(run_id: str) -> dict:
        rec = app.state.runs.get(run_id)
        if rec is None:
            restore = getattr(engine, "get_run", None)
            try:
                rec = restore(run_id) if callable(restore) else None
            except ValueError as exc:
                raise HTTPException(status_code=409, detail="run state belongs to a different release") from exc
        if rec is None:
            raise HTTPException(status_code=404, detail=f"unknown run_id {run_id}")
        return {
            "run_id": run_id,
            "phase": rec["phase"],
            "done": rec["done"],
            "result": rec["result"],
            "error": rec["error"],
        }

    @app.post("/resume")
    async def resume(req: ResumeRequest) -> JSONResponse:
        rid = req.run_id
        log.info("run.resume run_id=%s", rid)

        # Publish the state transition before scheduling the resume task.  A
        # caller polling immediately after the 202 must never mistake the old
        # completed record for proof that the new resume attempt completed.
        app.state.runs[rid] = {
            "phase": "resuming",
            "done": False,
            "result": None,
            "error": None,
        }

        async def _do_resume() -> None:
            try:
                result = await engine.resume(rid)
                app.state.runs[rid] = {
                    "phase": "done",
                    "done": True,
                    "result": result.model_dump(mode="json"),
                    "error": None,
                }
            except Exception as exc:
                log.error("resume.error run_id=%s error_code=worker_resume_failed", rid)
                app.state.runs[rid] = {
                    "phase": "error",
                    "done": True,
                    "result": None,
                    "error": "worker_resume_failed",
                }

        asyncio.create_task(_do_resume())
        return JSONResponse(
            status_code=202, content={"run_id": rid, "phase": "resuming"}
        )

    @app.post("/session/complete")
    async def session_complete(req: SessionCompleteRequest, http_request: Request) -> dict:
        """Council seats on subscription CLIs: same binary, login and lockdown as the run's session seats.

        404 when this worker has no session seats or does not enable that CLI; 400 for a malformed
        conversation. An unseated model answers as the CLI's first seat model (model_fallback). A CLI failure,
        a busy seat, or a caller that disconnected while queued is a 200 with ok=false: the council skips one seat.
        """
        complete = getattr(engine, "session_complete", None)
        if not callable(complete):
            raise HTTPException(status_code=404, detail="subscription-CLI session seats are not enabled")
        try:
            result = await complete(cli=req.cli, model=req.model, system=req.system, messages=req.messages,
                                    max_output_tokens=req.max_output_tokens,
                                    is_cancelled=http_request.is_disconnected)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="session route is unavailable") from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail="invalid session request") from exc
        log.info("session.complete ok=%s latency_ms=%s", result.get("ok"), result.get("latency_ms"))
        return result

    @app.post("/selftest")
    async def selftest() -> dict:
        """Run a fixed objective through the configured engine end-to-end."""
        budget = clamp_budget(None)
        create_state = getattr(engine, "create_state", None)
        state = (
            create_state(
                "selftest: name one U.S. state capital", {"selftest": True}, budget
            )
            if callable(create_state)
            else RunState(
                objective="selftest: name one U.S. state capital", budget=budget
            )
        )
        result = await engine.drive_state(state)
        ok = bool(result.answer)
        log.info("selftest ok=%s run_id=%s", ok, result.run_id)
        return {
            "ok": ok,
            "run_id": result.run_id,
            "answer": result.answer,
            "confidence": result.confidence,
            "abstained": result.abstained,
            "profile": app.state.profile,
        }

    return app


def _build_from_env() -> FastAPI:
    seats_path = os.environ.get(
        "FUSION_SEATS_PATH",
        os.path.join(
            os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            ),
            "config",
            "seats.yaml",
        ),
    )
    profile = os.environ.get("FUSION_PROFILE", "stub")
    if profile == "live":
        import echo_fusion_worker.live_adapters
    elif profile in {"reconstructed_v05", "reconstructed_v06"}:
        import echo_fusion_worker.portable_core  # noqa: F401 — exact v0.6 portable core
    cfg = load_seats(seats_path)  # fail-closed: bad/missing config aborts boot
    fingerprint = seats_fingerprint(cfg)
    log.info(
        "boot seats=%s profile=%s fingerprint=%s", seats_path, profile, fingerprint
    )
    idempotency_path = os.environ.get("MAXIMALIST_IDEMPOTENCY_FILE", "").strip()
    if profile in {"reconstructed_v05", "reconstructed_v06"}:
        from .portable_core import release_state_file

        state_dir = os.environ.get(
            "MAXIMALIST_STATE_DIR", "runtime/maximalist-reconstructed-v06"
        )
        idempotency_path = str(release_state_file(state_dir, idempotency_path or None, "idempotency.v1.json"))
    engine = build_engine(cfg, profile=profile)
    idempotency_store = IdempotencyStore(idempotency_path or None)
    return create_app(
        engine=engine,
        profile=profile,
        fingerprint=fingerprint,
        idempotency_store=idempotency_store,
    )


# Module-level ASGI app for `uvicorn echo_fusion_worker.app:app`.
app = _build_from_env()
