type JsonRecord = Record<string, unknown>;

export type MaximalistToolName =
  | "swarm_maximalist_health"
  | "swarm_maximalist_start"
  | "swarm_maximalist_result"
  | "swarm_maximalist_resume";

type McpToolResult = {
  content: { type: "text"; text: string }[];
  structuredContent: JsonRecord;
  isError?: true;
};

const DEFAULT_WORKER_BASE = "http://127.0.0.1:8358";
const WORKER_TIMEOUT_MS = 10_000;
const MAX_RESPONSE_CHARS = 1_000_000;
const MAX_OBJECTIVE_CHARS = 12_000;
const MAX_CONTEXT_CHARS = 16_000;
const MAX_ANSWER_CHARS = 30_000;
const MAX_CALLS = 120;
const MAX_COST_USD = 5;
const MAX_WALL_SECONDS = 4_800;
const REQUIRED_WORKER_SERVICE = "echo-fusion-worker";
const REQUIRED_WORKER_VERSION = "0.3.0";
const REQUIRED_CORE_PROFILE = "MAXIMALIST_RECONSTRUCTED";
const REQUIRED_CORE_VERSION = "0.6.0.dev1";
const REQUIRED_CORE_SHA = "ceb5ec947b7a9c903a23bf79f0535304067232a6";
const REQUIRED_ROUTING_POLICIES = new Set([
  "full_40",
  "adaptive",
  "cost_bounded",
  "latency_bounded",
  "offline_private",
  "high_assurance",
  "canary",
]);
const REQUIRED_CAPABILITY_PROFILE = "echo_full_read";
const REQUIRED_CAPABILITY_IDS = [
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
] as const;
const RUN_ID = /^run_[A-Za-z0-9_-]{4,80}$/u;
const IDEMPOTENCY_KEY = /^[A-Za-z0-9._:-]{1,128}$/u;

const commonOutputSchema = {
  type: "object",
  properties: {
    ok: { type: "boolean" },
    operation: {
      type: "string",
      enum: ["health", "start", "result", "resume"],
    },
    run_id: { type: "string" },
    phase: { type: "string" },
    done: { type: "boolean" },
    service: { type: "string" },
    version: { type: "string" },
    profile: { type: "string" },
    historical_parity: { type: "boolean" },
    core_version: { type: "string" },
    core_sha: { type: "string" },
    provider_mode: { type: "string" },
    capability_profile: { type: "string" },
    capability_mode: { type: "string" },
    capability_ready: { type: "boolean" },
    ready_capability_count: { type: "integer" },
    selected_capability_ids: { type: "array", items: { type: "string" } },
    degraded_capability_ids: { type: "array", items: { type: "string" } },
    configured_seat_count: { type: "integer" },
    trinity_separate: { type: "boolean" },
    routing_policy: { type: "string" },
    routing_max_seats: { type: "integer" },
    supported_routing_policies: { type: "array", items: { type: "string" } },
    performance_persistence: { type: "boolean" },
    explicit_fallback_configured: { type: "boolean" },
    claim_topology: { type: "boolean" },
    coverage_telemetry: { type: "boolean" },
    execution_receipts: { type: "boolean" },
    guild_count: { type: "integer" },
    model_jobs_configured: { type: "integer" },
    ratings_persistence: { type: "boolean" },
    buildoff_enabled: { type: "boolean" },
    worker_state_namespace: { type: "string" },
    seats_fingerprint: { type: "string" },
    result: { type: "object" },
    error: { type: "string" },
  },
  required: ["ok", "operation"],
} as const;

const readOnlyAnnotations = {
  readOnlyHint: true,
  destructiveHint: false,
  idempotentHint: true,
  openWorldHint: false,
} as const;

const statefulAnnotations = {
  readOnlyHint: false,
  destructiveHint: false,
  idempotentHint: false,
  openWorldHint: true,
} as const;

export const MAXIMALIST_MCP_TOOLS = [
  {
    name: "swarm_maximalist_health",
    description:
      "Check the live MAXIMALIST_RECONSTRUCTED Fusion Brain worker, active-run count, exact core identity, 40-seat registry, and governed Echo capability readiness.",
    inputSchema: { type: "object", additionalProperties: false, properties: {} },
    outputSchema: commonOutputSchema,
    annotations: readOnlyAnnotations,
  },
  {
    name: "swarm_maximalist_start",
    description:
      "Start an asynchronous Maximalist Fusion Brain run. Returns a run_id immediately; poll swarm_maximalist_result until done. The brain performs bounded Arcanum, Knowledge Forge, Wolfram, Echo memory/doctrine/catalog/engine, and Phoenix grounding before independent first passes, finding propagation, dynamic re-tasking, dissent preservation, evidence-weighted arbitration, separate Trinity fusion, recursive verification, and memory writeback.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      properties: {
        objective: { type: "string", minLength: 1, maxLength: MAX_OBJECTIVE_CHARS },
        context: {
          type: "object",
          description: "Optional bounded, non-secret context for this run.",
        },
        budget: {
          type: "object",
          additionalProperties: false,
          properties: {
            max_calls: { type: "integer", minimum: 1, maximum: MAX_CALLS },
            max_cost_usd: { type: "number", minimum: 0, maximum: MAX_COST_USD },
            max_wall_s: { type: "number", exclusiveMinimum: 0, maximum: MAX_WALL_SECONDS },
          },
        },
        idempotency_key: {
          type: "string",
          minLength: 1,
          maxLength: 128,
          description: "Optional caller-stable key for safe retry of run creation.",
        },
      },
      required: ["objective"],
    },
    outputSchema: commonOutputSchema,
    annotations: statefulAnnotations,
  },
  {
    name: "swarm_maximalist_result",
    description:
      "Poll an asynchronous Maximalist run by run_id. When complete, returns the fused answer, confidence, major findings, preserved dissent, unresolved uncertainty, and provenance as chat-ready text plus structured content.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      properties: { run_id: { type: "string", pattern: RUN_ID.source } },
      required: ["run_id"],
    },
    outputSchema: commonOutputSchema,
    annotations: readOnlyAnnotations,
  },
  {
    name: "swarm_maximalist_resume",
    description:
      "Resume a persisted Maximalist run by run_id after a worker interruption, preserving the run's finding bus and phase state.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      properties: { run_id: { type: "string", pattern: RUN_ID.source } },
      required: ["run_id"],
    },
    outputSchema: commonOutputSchema,
    annotations: statefulAnnotations,
  },
] as const;

const maximalistNames = new Set<MaximalistToolName>(MAXIMALIST_MCP_TOOLS.map((tool) => tool.name));

export function isMaximalistToolName(name: string): name is MaximalistToolName {
  return maximalistNames.has(name as MaximalistToolName);
}

class SafeMaximalistError extends Error {}

function asRecord(value: unknown): JsonRecord {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as JsonRecord)
    : {};
}

function workerBase(): string {
  const raw = process.env.FUSION_WORKER_BASE?.trim() || DEFAULT_WORKER_BASE;
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    throw new SafeMaximalistError("Maximalist Fusion worker configuration is invalid.");
  }
  const loopback = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);
  if (!loopback.has(url.hostname) || (url.protocol !== "http:" && url.protocol !== "https:")) {
    throw new SafeMaximalistError("Maximalist Fusion worker must remain on a loopback origin.");
  }
  if (url.username || url.password || url.search || url.hash || !["", "/"].includes(url.pathname)) {
    throw new SafeMaximalistError(
      "Maximalist Fusion worker origin must not contain credentials, path, query, or fragment.",
    );
  }
  return url.toString().replace(/\/+$/u, "");
}

async function workerJson(path: string, init?: RequestInit): Promise<JsonRecord> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), WORKER_TIMEOUT_MS);
  try {
    const response = await fetch(`${workerBase()}${path}`, {
      ...init,
      headers: {
        ...(init?.body ? { "content-type": "application/json" } : {}),
        ...init?.headers,
      },
      signal: controller.signal,
    });
    const text = await response.text();
    if (text.length > MAX_RESPONSE_CHARS) {
      throw new SafeMaximalistError("Maximalist Fusion worker returned an oversized response.");
    }
    if (!response.ok) {
      throw new SafeMaximalistError(`Maximalist Fusion worker returned HTTP ${response.status}.`);
    }
    try {
      return asRecord(JSON.parse(text));
    } catch {
      throw new SafeMaximalistError("Maximalist Fusion worker returned invalid JSON.");
    }
  } catch (error) {
    if (error instanceof SafeMaximalistError) throw error;
    if (error instanceof Error && error.name === "AbortError") {
      throw new SafeMaximalistError("Maximalist Fusion worker timed out.");
    }
    throw new SafeMaximalistError("Maximalist Fusion worker is unavailable.");
  } finally {
    clearTimeout(timer);
  }
}

function assertCoreIdentity(body: JsonRecord, options: { requireLive?: boolean } = {}): void {
  const { requireLive = false } = options;
  const selectedCapabilities = new Set(
    Array.isArray(body.selected_capability_ids)
      ? body.selected_capability_ids.filter((item): item is string => typeof item === "string")
      : [],
  );
  const supportedRoutingPolicies = new Set(
    Array.isArray(body.supported_routing_policies)
      ? body.supported_routing_policies.filter((item): item is string => typeof item === "string")
      : [],
  );
  if (
    body.service !== REQUIRED_WORKER_SERVICE ||
    body.version !== REQUIRED_WORKER_VERSION ||
    body.profile !== REQUIRED_CORE_PROFILE ||
    body.historical_parity !== false ||
    body.core_version !== REQUIRED_CORE_VERSION ||
    body.core_sha !== REQUIRED_CORE_SHA ||
    body.configured_seat_count !== 40 ||
    body.trinity_separate !== true ||
    typeof body.routing_policy !== "string" ||
    !REQUIRED_ROUTING_POLICIES.has(body.routing_policy) ||
    typeof body.routing_max_seats !== "number" ||
    !Number.isInteger(body.routing_max_seats) ||
    body.routing_max_seats < 1 ||
    body.routing_max_seats > 40 ||
    supportedRoutingPolicies.size !== REQUIRED_ROUTING_POLICIES.size ||
    [...REQUIRED_ROUTING_POLICIES].some((policy) => !supportedRoutingPolicies.has(policy)) ||
    body.performance_persistence !== true ||
    typeof body.explicit_fallback_configured !== "boolean" ||
    body.claim_topology !== true ||
    body.coverage_telemetry !== true ||
    body.execution_receipts !== true ||
    body.guild_count !== 7 ||
    body.model_jobs_configured !== 40 ||
    body.ratings_persistence !== true ||
    body.buildoff_enabled !== true ||
    body.worker_state_namespace !== "v06" ||
    body.idempotency_persistent !== true ||
    body.capability_profile !== REQUIRED_CAPABILITY_PROFILE ||
    body.credential_values_exposed !== false ||
    REQUIRED_CAPABILITY_IDS.some((id) => !selectedCapabilities.has(id))
  ) {
    throw new SafeMaximalistError(
      "Maximalist Fusion worker identity does not match the certified reconstructed core.",
    );
  }
  if (
    requireLive &&
    (body.provider_mode !== "live" ||
      body.capability_mode !== "live" ||
      body.capability_ready !== true ||
      body.ready !== true)
  ) {
    throw new SafeMaximalistError(
      "Maximalist Fusion live execution is blocked by provider or capability readiness.",
    );
  }
}

async function verifiedWorkerHealth(requireLive = false): Promise<JsonRecord> {
  const body = await workerJson("/health");
  if (body.ok !== true) {
    throw new SafeMaximalistError("Maximalist Fusion worker is not healthy.");
  }
  assertCoreIdentity(body, { requireLive });
  return body;
}

function assertResultIdentity(body: JsonRecord): void {
  if (body.done !== true) return;
  const result = asRecord(body.result);
  const provenance = asRecord(result.provenance);
  const routing = asRecord(provenance.routing);
  const coverage = asRecord(result.coverage);
  const selectedSeatIds = Array.isArray(routing.selected_seat_ids)
    ? routing.selected_seat_ids.filter((item): item is string => typeof item === "string")
    : [];
  const claimClusters = Array.isArray(result.claim_clusters) ? result.claim_clusters : [];
  const seatContributions = Array.isArray(result.seat_contributions)
    ? result.seat_contributions
    : [];
  const performanceWrites = Array.isArray(result.performance_writes)
    ? result.performance_writes
    : [];
  if (
    provenance.profile !== REQUIRED_CORE_PROFILE ||
    provenance.historical_parity !== false ||
    provenance.core_version !== REQUIRED_CORE_VERSION ||
    provenance.core_sha !== REQUIRED_CORE_SHA ||
    provenance.trinity_separate !== true ||
    provenance.provider_mode !== "live" ||
    provenance.capability_profile !== REQUIRED_CAPABILITY_PROFILE ||
    provenance.capability_mode !== "live" ||
    routing.profile !== REQUIRED_CORE_PROFILE ||
    routing.historical_parity !== false ||
    typeof routing.policy !== "string" ||
    !REQUIRED_ROUTING_POLICIES.has(routing.policy) ||
    typeof routing.routing_fingerprint !== "string" ||
    !/^[a-f0-9]{64}$/u.test(routing.routing_fingerprint) ||
    selectedSeatIds.length < 1 ||
    selectedSeatIds.length > 40 ||
    new Set(selectedSeatIds).size !== selectedSeatIds.length ||
    provenance.seat_count !== selectedSeatIds.length ||
    coverage.configured_seats !== 40 ||
    typeof coverage.selected_seats !== "number" ||
    !Number.isInteger(coverage.selected_seats) ||
    coverage.selected_seats !== selectedSeatIds.length ||
    typeof coverage.selection_ratio !== "number" ||
    !Number.isFinite(coverage.selection_ratio) ||
    Math.abs(coverage.selection_ratio - selectedSeatIds.length / 40) > Number.EPSILON ||
    claimClusters.some((item) => typeof item !== "object" || item === null) ||
    seatContributions.some((item) => typeof item !== "object" || item === null) ||
    performanceWrites.some((item) => typeof item !== "string" || item.length === 0)
  ) {
    throw new SafeMaximalistError(
      "Maximalist Fusion result provenance does not match the certified reconstructed core.",
    );
  }
  const contributions = seatContributions.map((item) => asRecord(item).seat_id);
  if (
    contributions.length !== selectedSeatIds.length ||
    new Set(contributions).size !== contributions.length ||
    selectedSeatIds.some((id) => !contributions.includes(id))
  ) {
    throw new SafeMaximalistError(
      "Maximalist Fusion contribution records do not match the selected seats.",
    );
  }
  assertExecutionReceipts(result, selectedSeatIds);
}

function assertExecutionReceipts(result: JsonRecord, selected: string[]): void {
  const stats = asRecord(result.execution_stats);
  const counters = [
    "configured_primary_seats",
    "selected_primary_seats",
    "successful_primary_seats",
    "provider_attempts",
    "completed_calls",
    "verified_live_calls",
    "offline_test_calls",
    "unknown_identity_calls",
    "unique_verified_live_models",
    "unique_verified_live_backends",
  ];
  const invalid = () =>
    new SafeMaximalistError("Maximalist Fusion execution counts do not match their receipts.");
  if (
    counters.some(
      (key) =>
        typeof stats[key] !== "number" ||
        !Number.isInteger(stats[key]) ||
        (stats[key] as number) < 0,
    )
  )
    throw invalid();
  const receipts = Array.isArray(stats.receipts) ? stats.receipts : null;
  if (
    !receipts ||
    receipts.length !== stats.completed_calls ||
    (stats.completed_calls as number) > (stats.provider_attempts as number) ||
    (stats.provider_attempts as number) > MAX_CALLS ||
    stats.configured_primary_seats !== 40 ||
    stats.selected_primary_seats !== selected.length ||
    stats.configuration_is_not_execution !== true ||
    stats.provider_reported_identity_does_not_prove_weight_independence !== true
  )
    throw invalid();
  const seen = new Set<string>(),
    primary = new Set<string>(),
    models = new Set<string>(),
    backends = new Set<string>();
  let live = 0,
    offline = 0;
  for (const raw of receipts) {
    const r = asRecord(raw);
    if (
      ["call_id", "seat_id", "phase"].some((key) => typeof r[key] !== "string" || !r[key]) ||
      seen.has(r.call_id as string) ||
      !["live", "offline_test", "unknown"].includes(String(r.runtime_kind)) ||
      typeof r.evidence_verified !== "boolean"
    )
      throw invalid();
    seen.add(r.call_id as string);
    if (r.phase === "independent" && selected.includes(r.seat_id as string))
      primary.add(r.seat_id as string);
    if (r.evidence_verified) {
      if (
        r.runtime_kind !== "live" ||
        ["served_model", "backend_id"].some((key) => typeof r[key] !== "string" || !r[key])
      )
        throw invalid();
      live += 1;
      models.add(r.served_model as string);
      backends.add(r.backend_id as string);
    } else if (r.runtime_kind === "offline_test") offline += 1;
  }
  const same = (value: unknown, expected: string[]) =>
    Array.isArray(value) && JSON.stringify(value) === JSON.stringify(expected);
  if (
    stats.successful_primary_seats !== primary.size ||
    !same(
      stats.failed_or_skipped_primary_seats,
      selected.filter((id) => !primary.has(id)).sort(),
    ) ||
    typeof stats.primary_completion_fraction !== "number" ||
    !Number.isFinite(stats.primary_completion_fraction) ||
    Math.abs(stats.primary_completion_fraction - primary.size / selected.length) > 1e-9 ||
    stats.verified_live_calls !== live ||
    stats.offline_test_calls !== offline ||
    stats.unknown_identity_calls !== receipts.length - live - offline ||
    stats.unique_verified_live_models !== models.size ||
    stats.unique_verified_live_backends !== backends.size ||
    !same(stats.verified_live_served_models, [...models].sort()) ||
    !same(result.models_used, [...models].sort())
  )
    throw invalid();
}

function boundedPositive(value: unknown, fallback: number, maximum: number, label: string): number {
  if (value === undefined) return fallback;
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) {
    throw new SafeMaximalistError(`${label} must be a positive number.`);
  }
  return Math.min(value, maximum);
}

function startPayload(args: JsonRecord): JsonRecord {
  if (typeof args.objective !== "string" || !args.objective.trim()) {
    throw new SafeMaximalistError("Provide a non-empty objective for the Maximalist run.");
  }
  const objective = args.objective.trim();
  if (objective.length > MAX_OBJECTIVE_CHARS) {
    throw new SafeMaximalistError(
      `The Maximalist objective is too long (maximum ${MAX_OBJECTIVE_CHARS} characters).`,
    );
  }
  const budget = asRecord(args.budget);
  if (budget.max_calls !== undefined && !Number.isInteger(budget.max_calls)) {
    throw new SafeMaximalistError("max_calls must be an integer.");
  }
  if (
    budget.max_cost_usd !== undefined &&
    (typeof budget.max_cost_usd !== "number" ||
      !Number.isFinite(budget.max_cost_usd) ||
      budget.max_cost_usd < 0)
  ) {
    throw new SafeMaximalistError("max_cost_usd must be a finite nonnegative number.");
  }
  const payload: JsonRecord = {
    objective,
    budget: {
      max_calls: Math.floor(boundedPositive(budget.max_calls, MAX_CALLS, MAX_CALLS, "max_calls")),
      max_cost_usd: Math.min(
        (budget.max_cost_usd as number | undefined) ?? MAX_COST_USD,
        MAX_COST_USD,
      ),
      max_wall_s: boundedPositive(
        budget.max_wall_s,
        MAX_WALL_SECONDS,
        MAX_WALL_SECONDS,
        "max_wall_s",
      ),
    },
    wait: false,
  };
  if (args.context !== undefined) {
    const context = asRecord(args.context);
    if (context !== args.context) {
      throw new SafeMaximalistError("context must be a JSON object.");
    }
    if (JSON.stringify(context).length > MAX_CONTEXT_CHARS) {
      throw new SafeMaximalistError(
        `Maximalist context is too large (maximum ${MAX_CONTEXT_CHARS} characters).`,
      );
    }
    payload.context = context;
  }
  if (args.idempotency_key !== undefined) {
    if (typeof args.idempotency_key !== "string" || !IDEMPOTENCY_KEY.test(args.idempotency_key)) {
      throw new SafeMaximalistError(
        "idempotency_key must be 1-128 letters, numbers, dots, underscores, colons, or hyphens.",
      );
    }
    payload.idempotency_key = args.idempotency_key;
  }
  return payload;
}

function runId(args: JsonRecord): string {
  if (typeof args.run_id !== "string" || !RUN_ID.test(args.run_id)) {
    throw new SafeMaximalistError("Provide a valid Maximalist run_id.");
  }
  return args.run_id;
}

function redact(text: string): string {
  return text
    .replace(/Bearer\s+\S+/giu, "Bearer ***")
    .replace(/sk-[a-zA-Z0-9._-]+/gu, "sk-***")
    .replace(/xai-[a-zA-Z0-9._-]+/gu, "xai-***")
    .replace(/gh[pousr]_[a-zA-Z0-9_]+/gu, "gh*_***")
    .replace(/github_pat_[a-zA-Z0-9_]+/gu, "github_pat_***")
    .replace(/\bAIza[a-zA-Z0-9_-]{20,}\b/gu, "AIza***")
    .replace(
      /\b(api[_-]?key|access[_-]?token|client[_-]?secret|password)\s*([:=])\s*["']?[^\s"',;]+["']?/giu,
      "$1$2***",
    );
}

function safeJson(value: unknown, depth = 0, path = ""): unknown {
  if (depth > 8) return "[depth limited]";
  if (typeof value === "string") return redact(value).slice(0, MAX_ANSWER_CHARS);
  if (typeof value === "number" || typeof value === "boolean" || value === null) return value;
  if (Array.isArray(value)) {
    const limit = path.endsWith(".execution_stats.receipts") ? MAX_CALLS : 50;
    return value.slice(0, limit).map((entry) => safeJson(entry, depth + 1, `${path}[]`));
  }
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value as JsonRecord)
        .slice(0, 100)
        .map(([key, entry]) => [key, safeJson(entry, depth + 1, `${path}.${key}`)]),
    );
  }
  return undefined;
}

function ok(operation: string, data: JsonRecord, text: string): McpToolResult {
  const sanitized = asRecord(safeJson(data));
  return {
    content: [{ type: "text", text: redact(text).slice(0, MAX_ANSWER_CHARS) }],
    structuredContent: { ...sanitized, ok: true, operation },
  };
}

function fail(operation: string, error: unknown): McpToolResult {
  const message = redact(error instanceof Error ? error.message : "Maximalist Fusion call failed.");
  return {
    isError: true,
    content: [
      { type: "text", text: `# Swarm Maximalist Fusion\n\n**Status:** failed\n\n${message}` },
    ],
    structuredContent: { ok: false, operation, error: message },
  };
}

function resultText(body: JsonRecord): string {
  const run = typeof body.run_id === "string" ? body.run_id : "unknown";
  const phase = typeof body.phase === "string" ? body.phase : "unknown";
  if (body.done !== true) {
    return [
      "# Swarm Maximalist Fusion",
      "",
      "**Status:** running",
      `**Run ID:** \`${run}\``,
      `**Phase:** ${phase}`,
      "",
      "Poll `swarm_maximalist_result` with this run ID.",
    ].join("\n");
  }
  const result = asRecord(body.result);
  const answer = typeof result.answer === "string" ? result.answer : "(no fused answer returned)";
  const confidence =
    typeof result.confidence === "number" ? result.confidence.toFixed(3) : "unknown";
  const lines = [
    "# Swarm Maximalist Fusion",
    "",
    "**Status:** complete",
    `**Run ID:** \`${run}\``,
    `**Confidence:** ${confidence}`,
    "",
    answer,
  ];
  const execution = asRecord(result.execution_stats);
  lines.push(
    "",
    "## Execution evidence",
    "",
    `- Primary seats completed: ${String(execution.successful_primary_seats)}/${String(execution.selected_primary_seats)} selected (${String(execution.configured_primary_seats)} configured)`,
    `- Transport-verified live calls: ${String(execution.verified_live_calls)}`,
    `- Verified served models: ${String(execution.unique_verified_live_models)}; verified backend identities: ${String(execution.unique_verified_live_backends)}`,
    `- Offline test calls: ${String(execution.offline_test_calls)}; calls with unknown identity: ${String(execution.unknown_identity_calls)}`,
    "Configured seats and provider-reported identities do not establish independent model weights.",
  );
  const dissent = Array.isArray(result.dissent) ? result.dissent.slice(0, 10) : [];
  if (dissent.length) {
    lines.push("", "## Preserved dissent", "");
    for (const item of dissent) {
      const record = asRecord(item);
      if (typeof record.claim === "string") lines.push(`- ${record.claim}`);
    }
  }
  const unresolved = Array.isArray(result.unresolved) ? result.unresolved.slice(0, 10) : [];
  if (unresolved.length) {
    lines.push("", "## Unresolved", "");
    for (const item of unresolved) if (typeof item === "string") lines.push(`- ${item}`);
  }
  const capabilityResults = Array.isArray(result.capability_results)
    ? result.capability_results.slice(0, REQUIRED_CAPABILITY_IDS.length)
    : [];
  if (capabilityResults.length) {
    const completed = capabilityResults.filter(
      (item) => asRecord(item).status === "completed",
    ).length;
    const degraded = capabilityResults.filter((item) => {
      const status = asRecord(item).status;
      return status !== "completed" && status !== "skipped";
    }).length;
    lines.push(
      "",
      "## Capability grounding",
      "",
      `- Completed: ${completed}`,
      `- Degraded: ${degraded}`,
    );
  }
  const coverage = asRecord(result.coverage);
  if (
    typeof coverage.selected_seats === "number" &&
    typeof coverage.configured_seats === "number"
  ) {
    lines.push(
      "",
      "## Fusion coverage",
      "",
      `- Seats: ${coverage.selected_seats}/${coverage.configured_seats}`,
      `- Claim clusters: ${Array.isArray(result.claim_clusters) ? result.claim_clusters.length : 0}`,
      `- Preserved contribution records: ${Array.isArray(result.seat_contributions) ? result.seat_contributions.length : 0}`,
    );
  }
  return lines.join("\n");
}

export async function handleMaximalistTool(
  name: MaximalistToolName,
  args: JsonRecord,
): Promise<McpToolResult> {
  const operation = name.replace("swarm_maximalist_", "");
  try {
    if (name === "swarm_maximalist_health") {
      const body = await verifiedWorkerHealth();
      return ok(
        operation,
        body,
        [
          "# Swarm Maximalist Fusion",
          "",
          "**Status:** healthy",
          `**Worker:** ${String(body.service ?? "unknown")} ${String(body.version ?? "unknown")}`,
          `**Profile:** ${String(body.profile ?? "unknown")}`,
          `**Core:** ${String(body.core_version ?? "unknown")} @ ${String(body.core_sha ?? "unknown")}`,
          `**Provider mode:** ${String(body.provider_mode ?? "unknown")}`,
          `**Routing:** ${String(body.routing_policy ?? "unknown")} (max ${String(body.routing_max_seats ?? "unknown")})`,
          `**Performance persistence:** ${String(body.performance_persistence ?? false)}`,
          `**Capabilities:** ${String(body.capability_profile ?? "unknown")} (${String(body.ready_capability_count ?? "unknown")}/${REQUIRED_CAPABILITY_IDS.length} ready)`,
          `**Seats fingerprint:** ${String(body.seats_fingerprint ?? "unknown")}`,
          `**Active runs:** ${String(body.active_runs ?? "unknown")}`,
        ].join("\n"),
      );
    }
    if (name === "swarm_maximalist_start") {
      await verifiedWorkerHealth(true);
      const body = await workerJson("/run", {
        method: "POST",
        body: JSON.stringify(startPayload(args)),
      });
      const id = runId({ run_id: body.run_id });
      return ok(
        operation,
        body,
        [
          "# Swarm Maximalist Fusion",
          "",
          "**Status:** started",
          `**Run ID:** \`${id}\``,
          `**Phase:** ${String(body.phase ?? "running")}`,
          "",
          "Poll `swarm_maximalist_result` with this run ID until `done` is true.",
        ].join("\n"),
      );
    }
    if (name === "swarm_maximalist_result") {
      const id = runId(args);
      const body = await workerJson(`/runs/${encodeURIComponent(id)}`);
      if (body.error) {
        throw new SafeMaximalistError("The Maximalist run ended with an error.");
      }
      assertResultIdentity(body);
      return ok(operation, body, resultText(asRecord(safeJson(body))));
    }
    const id = runId(args);
    await verifiedWorkerHealth(true);
    const body = await workerJson("/resume", {
      method: "POST",
      body: JSON.stringify({ run_id: id }),
    });
    return ok(
      operation,
      body,
      [
        "# Swarm Maximalist Fusion",
        "",
        "**Status:** resume requested",
        `**Run ID:** \`${id}\``,
        `**Phase:** ${String(body.phase ?? "resuming")}`,
      ].join("\n"),
    );
  } catch (error) {
    return fail(operation, error);
  }
}
