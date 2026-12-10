import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer as createHttpServer } from "node:http";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { createServer as createViteServer } from "vite";

// Commander 2026-12-04: "gpt claude gemini grok should all be using cli oauth tokens". In the private edition the
// council's GPT and Grok seats answer through the fusion worker's subscription-CLI seats (Codex on the ChatGPT
// login, Grok on the grok.com login) instead of metered provider APIs.

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");

async function jsonBody(request) {
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  return chunks.length ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : undefined;
}

function setEnv(t, values) {
  for (const [name, value] of Object.entries(values)) {
    const previous = process.env[name];
    if (value === undefined) delete process.env[name];
    else process.env[name] = value;
    t.after(() => {
      if (previous === undefined) delete process.env[name];
      else process.env[name] = previous;
    });
  }
}

async function startWorker(t, reply) {
  const calls = [];
  const worker = createHttpServer(async (request, response) => {
    const body = await jsonBody(request);
    calls.push({ method: request.method, url: request.url, body });
    response.setHeader("content-type", "application/json");
    const { status, payload } = reply(body);
    response.statusCode = status;
    response.end(JSON.stringify(payload));
  });
  worker.listen(0, "127.0.0.1");
  await once(worker, "listening");
  t.after(() => worker.close());
  return { calls, base: `http://127.0.0.1:${worker.address().port}` };
}

async function loadModules(t) {
  const vite = await createViteServer({
    root,
    logLevel: "silent",
    server: { middlewareMode: true },
  });
  t.after(() => vite.close());
  const engine = await vite.ssrLoadModule("/src/lib/swarm/engine.server.ts");
  const council = await vite.ssrLoadModule("/src/lib/swarm/session-council.server.ts");
  return { engine, council };
}

const turn = (seats, picks = {}) => ({
  prompt: "What upgrades should the swarm brain get?",
  mode: "parallel",
  host: seats[0],
  seats,
  keys: {},
  auth: {},
  picks,
  history: [],
  insights: [],
});

test("private council seats GPT and Grok answer through the worker's CLI OAuth sessions", async (t) => {
  const worker = await startWorker(t, (body) => ({
    status: 200,
    payload: {
      ok: true,
      cli: body.cli,
      model: body.model,
      text: `${body.cli} says hi`,
      latency_ms: 5,
    },
  }));
  setEnv(t, {
    ECHO_SWARM_EDITION: "private-oauth",
    FUSION_WORKER_BASE: worker.base,
    SWARM_SESSION_SEATS: "gpt,grok",
    XAI_OAUTH_TOKEN: undefined,
  });
  const { engine, council } = await loadModules(t);

  assert.deepEqual([...council.sessionSeatIds()].sort(), ["gpt", "grok"]);
  assert.equal(engine.providerStatus().session.includes("gpt"), true);

  const result = await engine.runSwarm(turn(["gpt", "grok"], { gpt: "gpt-6.2-astra" }));
  assert.equal(result.ok, true, JSON.stringify(result));
  const byCli = Object.fromEntries(worker.calls.map((call) => [call.body.cli, call]));
  assert.equal(byCli.codex.url, "/session/complete");
  assert.equal(byCli.codex.body.model, "gpt-6.2-astra");
  assert.equal(byCli.grok.body.model, "grok-4.7");
  assert.equal(byCli.codex.body.messages.at(-1).role, "user");
  assert.match(byCli.codex.body.messages.at(-1).content, /swarm brain/);
  const texts = result.turns.map((turn) => turn.content).join("\n");
  assert.match(texts, /codex says hi/);
  assert.match(texts, /grok says hi/);
});

test("a CLI failure skips that seat with the worker's reason", async (t) => {
  const worker = await startWorker(t, () => ({
    status: 200,
    payload: {
      ok: false,
      cli: "codex",
      model: "gpt-6.2-sol",
      error: "codex host session: usage limit",
    },
  }));
  setEnv(t, {
    ECHO_SWARM_EDITION: "private-oauth",
    FUSION_WORKER_BASE: worker.base,
    SWARM_SESSION_SEATS: "gpt",
  });
  const { council } = await loadModules(t);
  const reply = await council.sessionComplete({
    id: "gpt",
    model: "gpt-6.2-sol",
    system: "s",
    messages: [{ role: "user", content: "hi" }],
  });
  assert.equal(reply.ok, false);
  assert.match(reply.error, /usage limit/);
});

test("session seats stay off in the public edition and off a loopback worker", async (t) => {
  setEnv(t, {
    ECHO_SWARM_EDITION: "public-api",
    SWARM_SESSION_SEATS: "gpt,grok",
    FUSION_WORKER_BASE: undefined,
  });
  const { council } = await loadModules(t);
  assert.equal(council.sessionSeatIds().size, 0);
});

test("without FUSION_WORKER_BASE there are no session seats and no default port is tried", async (t) => {
  setEnv(t, {
    ECHO_SWARM_EDITION: "private-oauth",
    SWARM_SESSION_SEATS: "gpt,grok",
    FUSION_WORKER_BASE: undefined,
  });
  const { council } = await loadModules(t);
  assert.equal(council.sessionSeatIds().size, 0);
  const reply = await council.sessionComplete({
    id: "gpt",
    model: "gpt-6.2-sol",
    system: "s",
    messages: [{ role: "user", content: "hi" }],
  });
  assert.equal(reply.ok, false);
});

test("a CLI-session conductor is never promised call_peer and is told to answer directly", async (t) => {
  const worker = await startWorker(t, (body) => ({
    status: 200,
    payload: { ok: true, cli: body.cli, model: body.model, text: "direct answer", latency_ms: 5 },
  }));
  setEnv(t, {
    ECHO_SWARM_EDITION: "private-oauth",
    FUSION_WORKER_BASE: worker.base,
    SWARM_SESSION_SEATS: "gpt,grok",
  });
  const { engine } = await loadModules(t);
  const result = await engine.runSwarm({ ...turn(["gpt", "grok"]), mode: "conductor" });
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(worker.calls.length, 1);
  const { system, messages } = worker.calls[0].body;
  assert.doesNotMatch(system, /call_peer/);
  assert.doesNotMatch(messages.at(-1).content, /call_peer/);
  assert.match(messages.at(-1).content, /answer the brief directly/);
});

test("a non-loopback worker base is refused", async (t) => {
  setEnv(t, {
    ECHO_SWARM_EDITION: "private-oauth",
    SWARM_SESSION_SEATS: "gpt",
    FUSION_WORKER_BASE: "http://203.0.113.9:8358",
  });
  const { council } = await loadModules(t);
  const reply = await council.sessionComplete({
    id: "gpt",
    model: "gpt-6.2-sol",
    system: "s",
    messages: [{ role: "user", content: "hi" }],
  });
  assert.equal(reply.ok, false);
  assert.match(reply.error, /loopback/);
});

// Commander 2026-12-05: Google retired the Gemini CLI's personal login (UNSUPPORTED_CLIENT); Copilot CLI is back on
// and serves Gemini 4. The Gemini seat answers through the worker's locked-down Copilot CLI session.
test("the Gemini seat answers through the worker's Copilot CLI session with its picked Gemini 4 model", async (t) => {
  const worker = await startWorker(t, (body) => ({
    status: 200,
    payload: { ok: true, cli: body.cli, model: body.model, text: `${body.model} via ${body.cli}`, latency_ms: 5 },
  }));
  setEnv(t, {
    ECHO_SWARM_EDITION: "private-oauth",
    FUSION_WORKER_BASE: worker.base,
    SWARM_SESSION_SEATS: "gpt,grok,claude,gemini",
  });
  const { engine, council } = await loadModules(t);
  assert.equal(council.SESSION_SEAT_CLI.gemini, "copilot");
  assert.equal(council.sessionSeatIds().has("gemini"), true);
  const result = await engine.runSwarm(turn(["gemini"], { gemini: "gemini-4-carbon" }));
  assert.equal(result.ok, true, JSON.stringify(result));
  assert.equal(worker.calls.length, 1);
  assert.equal(worker.calls[0].body.cli, "copilot");
  assert.equal(worker.calls[0].body.model, "gemini-4-carbon");
  assert.match(result.turns.map((turn) => turn.content).join("\n"), /gemini-4-carbon via copilot/);
});
