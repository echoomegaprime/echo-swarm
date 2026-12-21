import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer as createHttpServer } from "node:http";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { createServer as createViteServer } from "vite";

const TEST_SWARM_TOKEN = (process.env.SWARM_MCP_TOKEN ||= "acceptance-swarm-token-0001");

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");

async function jsonBody(request) {
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  return chunks.length ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : undefined;
}

test("Echo Swarm exposes the live Maximalist Fusion worker as an async MCP workflow", async (t) => {
  const workerCalls = [];
  const fakeBearer = ["Bearer", "maximalist-integration-token"].join(" ");
  const fakeApiKey = ["API_KEY", "maximalist-integration-key"].join("=");
  let receiptCount = 2;
  let liveCountSkew = 0;
  let executionReady = true;
  function executionFixture() {
    return {
      configured_primary_seats: 40,
      selected_primary_seats: 2,
      successful_primary_seats: 2,
      failed_or_skipped_primary_seats: [],
      primary_completion_fraction: 1,
      provider_attempts: receiptCount,
      completed_calls: receiptCount,
      verified_live_calls: liveCountSkew,
      offline_test_calls: 0,
      unknown_identity_calls: receiptCount,
      verified_live_served_models: [],
      unique_verified_live_models: 0,
      unique_verified_live_backends: 0,
      configuration_is_not_execution: true,
      provider_reported_identity_does_not_prove_weight_independence: true,
      receipts: Array.from({ length: receiptCount }, (_, index) => ({
        call_id: `call_${index}`,
        seat_id: index === 1 ? "seat_10" : "seat_01",
        phase: index < 2 ? "independent" : "retask",
        runtime_kind: "unknown",
        evidence_verified: false,
        served_model: null,
        backend_id: null,
      })),
    };
  }
  let historicalParity = false;
  let workerVersion = "0.3.0";
  let providerMode = "live";
  let capabilityMode = "live";
  let capabilityReady = true;
  let resultCoreSha = "ceb5ec947b7a9c903a23bf79f0535304067232a6";
  const worker = createHttpServer(async (request, response) => {
    const body = await jsonBody(request);
    workerCalls.push({ method: request.method, url: request.url, body });
    response.setHeader("content-type", "application/json");

    if (request.method === "GET" && request.url === "/health") {
      response.end(
        JSON.stringify({
          ok: true,
          service: "echo-fusion-worker",
          version: workerVersion,
          profile: "MAXIMALIST_RECONSTRUCTED",
          historical_parity: historicalParity,
          core_version: "0.6.0.dev1",
          core_sha: "ceb5ec947b7a9c903a23bf79f0535304067232a6",
          provider_mode: providerMode,
          capability_profile: "echo_full_read",
          capability_mode: capabilityMode,
          capability_ready: capabilityReady,
          ready_capability_count: capabilityReady ? 11 : 10,
          selected_capability_ids: [
            "echo.arcanum.search",
            "echo.arcanum.enrich",
            "echo.knowledge.search",
            "echo.wolfram.llm",
            "echo.context.recall",
            "echo.brain.search",
            "echo.doctrine.search",
            "echo.caps.search",
            "echo.engine.query",
            "echo.wolfram.health",
            "echo.dr.phoenix_status",
          ],
          degraded_capability_ids: capabilityReady ? [] : ["echo.arcanum.search"],
          runtime: "anvil_live",
          configured_seat_count: 40,
          trinity_separate: true,
          routing_policy: "full_40",
          routing_max_seats: 40,
          supported_routing_policies: [
            "adaptive",
            "canary",
            "cost_bounded",
            "full_40",
            "high_assurance",
            "latency_bounded",
            "offline_private",
          ],
          performance_persistence: true,
          explicit_fallback_configured: false,
          claim_topology: true,
          coverage_telemetry: true,
          execution_receipts: executionReady,
          guild_count: 7,
          model_jobs_configured: 40,
          ratings_persistence: true,
          buildoff_enabled: true,
          worker_state_namespace: "v06",
          idempotency_persistent: true,
          ready: true,
          planner_ready: true,
          ready_swarm_seats: 40,
          ready_trinity_seats: 3,
          credential_values_exposed: false,
          seats_fingerprint: "63374b318f846f51",
          active_runs: 0,
        }),
      );
      return;
    }
    if (request.method === "POST" && request.url === "/run") {
      response.statusCode = 202;
      response.end(JSON.stringify({ run_id: "run_acceptance", phase: "running" }));
      return;
    }
    if (request.method === "GET" && request.url === "/runs/run_acceptance") {
      response.end(
        JSON.stringify({
          run_id: "run_acceptance",
          phase: "done",
          done: true,
          error: null,
          result: {
            run_id: "run_acceptance",
            answer: `Verified fused answer. ${fakeBearer} ${fakeApiKey}`,
            confidence: 0.91,
            abstained: false,
            models_used: [],
            execution_stats: executionFixture(),
            major_findings: [{ claim: "Evidence-backed finding", confidence: 0.93 }],
            dissent: [{ claim: "Preserved minority position", confidence: 0.62 }],
            unresolved: ["One bounded uncertainty"],
            provenance: {
              profile: "MAXIMALIST_RECONSTRUCTED",
              historical_parity: false,
              core_version: "0.6.0.dev1",
              core_sha: resultCoreSha,
              provider_mode: "live",
              capability_profile: "echo_full_read",
              capability_mode: "live",
              trinity_separate: true,
              seat_count: 2,
              routing: {
                profile: "MAXIMALIST_RECONSTRUCTED",
                historical_parity: false,
                policy: "full_40",
                selected_seat_ids: ["seat_01", "seat_10"],
                routing_fingerprint: "a".repeat(64),
              },
            },
            coverage: {
              selected_seats: 2,
              configured_seats: 40,
              selection_ratio: 0.05,
            },
            claim_clusters: [{ cluster_id: "claim_cluster_1", support_count: 39 }],
            seat_contributions: [
              { seat_id: "seat_01", claim_ids: ["claim_cluster_1"] },
              { seat_id: "seat_10", claim_ids: [] },
            ],
            performance_writes: [
              "performance:run_acceptance:seat_01:independent:1",
              "performance:run_acceptance:seat_10:independent:1",
            ],
            capability_results: [
              { capability_id: "echo.wolfram.llm", status: "completed" },
              { capability_id: "echo.arcanum.search", status: "unauthorized" },
            ],
          },
        }),
      );
      return;
    }
    if (request.method === "POST" && request.url === "/resume") {
      response.statusCode = 202;
      response.end(JSON.stringify({ run_id: "run_acceptance", phase: "resuming" }));
      return;
    }

    response.statusCode = 404;
    response.end(JSON.stringify({ detail: `not found ${fakeBearer}` }));
  });
  worker.listen(0, "127.0.0.1");
  await once(worker, "listening");
  t.after(() => worker.close());
  const workerAddress = worker.address();
  assert(workerAddress && typeof workerAddress === "object");
  const previousWorkerBase = process.env.FUSION_WORKER_BASE;
  process.env.FUSION_WORKER_BASE = `http://127.0.0.1:${workerAddress.port}`;
  t.after(() => {
    if (previousWorkerBase === undefined) delete process.env.FUSION_WORKER_BASE;
    else process.env.FUSION_WORKER_BASE = previousWorkerBase;
  });

  const vite = await createViteServer({
    root,
    logLevel: "silent",
    server: { host: "127.0.0.1", port: 0 },
  });
  await vite.listen();
  t.after(() => vite.close());
  const baseUrl = vite.resolvedUrls?.local[0];
  assert(baseUrl, "Vite did not expose a local URL");
  const endpoint = new URL("api/plugin/mcp", baseUrl);
  const headers = {
    "content-type": "application/json",
    "x-echo-agent": "acceptance-test",
    "x-swarm-token": TEST_SWARM_TOKEN,
  };

  async function rpc(id, name, args = {}) {
    const response = await fetch(endpoint, {
      method: "POST",
      headers,
      body: JSON.stringify({
        jsonrpc: "2.0",
        id,
        method: "tools/call",
        params: { name, arguments: args },
      }),
    });
    assert.equal(response.status, 200);
    return response.json();
  }

  const listResponse = await fetch(endpoint, {
    method: "POST",
    headers,
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list", params: {} }),
  });
  assert.equal(listResponse.status, 200);
  const listBody = await listResponse.json();
  const tools = new Map(listBody.result.tools.map((tool) => [tool.name, tool]));
  for (const existingName of ["swarm_convene", "swarm_brief", "swarm_ping"]) {
    assert(tools.has(existingName), `existing tool ${existingName} must remain available`);
  }
  for (const maximalistName of [
    "swarm_maximalist_health",
    "swarm_maximalist_start",
    "swarm_maximalist_result",
    "swarm_maximalist_resume",
  ]) {
    assert(tools.has(maximalistName), `tools/list must advertise ${maximalistName}`);
    assert.equal(tools.get(maximalistName).outputSchema.type, "object");
  }
  assert.deepEqual(tools.get("swarm_maximalist_start").annotations, {
    readOnlyHint: false,
    destructiveHint: false,
    idempotentHint: false,
    openWorldHint: true,
  });
  assert.deepEqual(tools.get("swarm_maximalist_result").annotations, {
    readOnlyHint: true,
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: false,
  });

  const health = await rpc(2, "swarm_maximalist_health");
  assert.equal(health.result.structuredContent.ok, true);
  assert.equal(health.result.structuredContent.service, "echo-fusion-worker");
  assert.equal(health.result.structuredContent.version, "0.3.0");
  assert.equal(health.result.structuredContent.profile, "MAXIMALIST_RECONSTRUCTED");
  assert.equal(health.result.structuredContent.historical_parity, false);
  assert.equal(health.result.structuredContent.core_version, "0.6.0.dev1");
  assert.equal(
    health.result.structuredContent.core_sha,
    "ceb5ec947b7a9c903a23bf79f0535304067232a6",
  );
  assert.equal(health.result.structuredContent.capability_profile, "echo_full_read");
  assert.equal(health.result.structuredContent.capability_mode, "live");
  assert.equal(health.result.structuredContent.ready_capability_count, 11);
  assert.match(health.result.content[0].text, /Capabilities:/i);
  assert.equal(health.result.structuredContent.configured_seat_count, 40);
  assert.equal(health.result.structuredContent.trinity_separate, true);
  assert.equal(health.result.structuredContent.routing_policy, "full_40");
  assert.equal(health.result.structuredContent.routing_max_seats, 40);
  assert.equal(health.result.structuredContent.performance_persistence, true);
  assert.equal(health.result.structuredContent.claim_topology, true);
  assert.equal(health.result.structuredContent.coverage_telemetry, true);
  assert.match(health.result.content[0].text, /Routing:/i);
  assert.equal(health.result.structuredContent.seats_fingerprint, "63374b318f846f51");
  assert.match(health.result.content[0].text, /Maximalist Fusion/i);

  const started = await rpc(3, "swarm_maximalist_start", {
    objective: "Reconcile the architecture evidence",
    context: { source: "acceptance-test" },
    budget: { max_calls: 99_999, max_cost_usd: 999, max_wall_s: 99_999 },
    idempotency_key: "maximalist-acceptance-v1",
    worker_url: "https://attacker.invalid/fusion",
  });
  assert.equal(started.result.structuredContent.ok, true);
  assert.equal(started.result.structuredContent.run_id, "run_acceptance");
  assert.match(started.result.content[0].text, /swarm_maximalist_result/);
  const startCall = workerCalls.find((call) => call.method === "POST" && call.url === "/run");
  assert(startCall, "the plugin must call the fixed Fusion worker /run endpoint");
  assert.equal(startCall.body.objective, "Reconcile the architecture evidence");
  assert.deepEqual(startCall.body.context, { source: "acceptance-test" });
  assert.equal(startCall.body.budget.max_calls, 120);
  assert.equal(startCall.body.budget.max_cost_usd, 5);
  assert.equal(startCall.body.budget.max_wall_s, 4800);
  assert.equal(startCall.body.worker_url, undefined, "callers cannot override the worker origin");

  const completed = await rpc(4, "swarm_maximalist_result", { run_id: "run_acceptance" });
  assert.equal(completed.result.structuredContent.ok, true);
  assert.equal(completed.result.structuredContent.done, true);
  assert.equal(completed.result.structuredContent.result.confidence, 0.91);
  assert.match(completed.result.content[0].text, /Verified fused answer/);
  assert.match(completed.result.content[0].text, /Preserved minority position/);
  assert.match(completed.result.content[0].text, /Capability grounding/i);
  assert.match(completed.result.content[0].text, /Fusion coverage/i);
  assert.equal(completed.result.structuredContent.result.coverage.selected_seats, 2);
  assert.equal(completed.result.structuredContent.result.claim_clusters.length, 1);
  assert.equal(completed.result.structuredContent.result.seat_contributions.length, 2);
  assert.equal(completed.result.structuredContent.result.performance_writes.length, 2);
  assert.doesNotMatch(completed.result.content[0].text, /maximalist-integration-token/);
  assert.doesNotMatch(completed.result.content[0].text, /maximalist-integration-key/);
  assert.doesNotMatch(
    JSON.stringify(completed.result.structuredContent),
    /maximalist-integration-token|maximalist-integration-key/,
  );

  assert.match(completed.result.content[0].text, /Transport-verified live calls: 0/);
  receiptCount = 60;
  const manyReceipts = await rpc(40, "swarm_maximalist_result", { run_id: "run_acceptance" });
  assert.equal(manyReceipts.result.structuredContent.result.execution_stats.receipts.length, 60);
  liveCountSkew = 1;
  const inflated = await rpc(41, "swarm_maximalist_result", { run_id: "run_acceptance" });
  assert.equal(inflated.result.isError, true);
  assert.match(inflated.result.content[0].text, /execution counts/i);
  liveCountSkew = 0;
  receiptCount = 2;
  executionReady = false;
  const missingExecution = await rpc(42, "swarm_maximalist_health");
  assert.equal(missingExecution.result.isError, true);
  executionReady = true;
  const localBudget = await rpc(43, "swarm_maximalist_start", {
    objective: "Bound a local-only host-configured request",
    budget: { max_cost_usd: 0, max_calls: 1 },
  });
  assert.equal(localBudget.result.structuredContent.ok, true);
  assert.equal(
    workerCalls.filter((call) => call.method === "POST" && call.url === "/run").at(-1).body.budget
      .max_cost_usd,
    0,
  );
  const fractionalCalls = await rpc(44, "swarm_maximalist_start", {
    objective: "reject",
    budget: { max_calls: 1.5 },
  });
  assert.equal(fractionalCalls.result.isError, true);

  const resumed = await rpc(5, "swarm_maximalist_resume", { run_id: "run_acceptance" });
  assert.equal(resumed.result.structuredContent.phase, "resuming");

  capabilityReady = false;
  const runCallsBeforeCapabilityBlock = workerCalls.filter(
    (call) => call.method === "POST" && call.url === "/run",
  ).length;
  const blockedStart = await rpc(6, "swarm_maximalist_start", {
    objective: "This must fail closed before /run",
  });
  assert.equal(blockedStart.result.isError, true);
  assert.match(blockedStart.result.content[0].text, /provider or capability readiness/i);
  assert.equal(
    workerCalls.filter((call) => call.method === "POST" && call.url === "/run").length,
    runCallsBeforeCapabilityBlock,
    "capability_ready=false must block start before /run",
  );

  const resumeCallsBeforeCapabilityBlock = workerCalls.filter(
    (call) => call.method === "POST" && call.url === "/resume",
  ).length;
  const blockedResume = await rpc(7, "swarm_maximalist_resume", {
    run_id: "run_acceptance",
  });
  assert.equal(blockedResume.result.isError, true);
  assert.match(blockedResume.result.content[0].text, /provider or capability readiness/i);
  assert.equal(
    workerCalls.filter((call) => call.method === "POST" && call.url === "/resume").length,
    resumeCallsBeforeCapabilityBlock,
    "capability_ready=false must block resume before /resume",
  );

  capabilityReady = true;
  const recoveredStart = await rpc(8, "swarm_maximalist_start", {
    objective: "All exact live readiness fields are true",
  });
  assert.equal(recoveredStart.result.structuredContent.ok, true);

  providerMode = "deterministic_test";
  capabilityMode = "deterministic_test";
  const deterministicHealth = await rpc(9, "swarm_maximalist_health");
  assert.equal(deterministicHealth.result.structuredContent.ok, true);
  assert.equal(deterministicHealth.result.structuredContent.provider_mode, "deterministic_test");
  assert.equal(deterministicHealth.result.structuredContent.capability_mode, "deterministic_test");
  const deterministicStart = await rpc(10, "swarm_maximalist_start", {
    objective: "Deterministic health is visible but cannot execute",
  });
  assert.equal(deterministicStart.result.isError, true);
  const deterministicResume = await rpc(11, "swarm_maximalist_resume", {
    run_id: "run_acceptance",
  });
  assert.equal(deterministicResume.result.isError, true);
  providerMode = "live";
  capabilityMode = "live";

  resultCoreSha = "0000000000000000000000000000000000000000";
  const rejectedCompletedProvenance = await rpc(12, "swarm_maximalist_result", {
    run_id: "run_acceptance",
  });
  assert.equal(rejectedCompletedProvenance.result.isError, true);
  assert.match(rejectedCompletedProvenance.result.content[0].text, /provenance/i);
  resultCoreSha = "ceb5ec947b7a9c903a23bf79f0535304067232a6";

  historicalParity = true;
  const rejectedIdentity = await rpc(13, "swarm_maximalist_health");
  assert.equal(rejectedIdentity.result.isError, true);
  assert.match(rejectedIdentity.result.content[0].text, /identity/i);
  historicalParity = false;

  workerVersion = "0.2.0";
  const rejectedWorkerVersion = await rpc(14, "swarm_maximalist_health");
  assert.equal(rejectedWorkerVersion.result.isError, true);
  assert.match(rejectedWorkerVersion.result.content[0].text, /identity/i);
  workerVersion = "0.3.0";

  const callsBeforeInvalid = workerCalls.length;
  const invalid = await rpc(15, "swarm_maximalist_result", { run_id: "../../etc/passwd" });
  assert.equal(invalid.result.isError, true);
  assert.match(invalid.result.content[0].text, /run_id/i);
  assert.equal(workerCalls.length, callsBeforeInvalid, "invalid run ids must fail before fetch");
});
