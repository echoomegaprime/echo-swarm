import { createFileRoute } from "@tanstack/react-router";
import { MODEL_IDS } from "@/lib/swarm/catalog";
import { pingNodes, runSwarm } from "@/lib/swarm/engine.server";
import { authorizePluginRequest } from "@/lib/swarm/mcp-auth";
import { BRAIN_MCP_TOOLS, handleBrainTool, isBrainToolName } from "@/lib/swarm/mcp-brain.server";
import { createCollaborationPlan, formatCollaborationResult } from "@/lib/swarm/mcp-collaboration";
import {
  handleMaximalistTool,
  isMaximalistToolName,
  MAXIMALIST_MCP_TOOLS,
} from "@/lib/swarm/mcp-maximalist.server";
import { parseSwarmBody, PLUGIN_CORS as cors } from "@/lib/swarm/plugin-input";
import {
  CERTIFICATE_MCP_TOOLS,
  handleCertificateTool,
  isCertificateToolName,
} from "@/lib/certificate/mcp.server";
import { editionCredentialSummary } from "@/lib/swarm/plugin-input";
import { publicOriginForRequest } from "@/lib/swarm/public-origin";
import { listUiResources, readUiResource, withCouncilView } from "@/lib/swarm/mcp-ui";

const tools = [
  {
    name: "swarm_convene",
    description:
      "Bring other models into this chat for brainstorming, debate, build assistance, review, evidence validation, advisory certification review, planning, or a consolidated report. Runs the selected live models and returns chat-ready Markdown plus structured results; it does not apply generated files.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      properties: {
        task: {
          type: "string",
          minLength: 1,
          maxLength: 12000,
          description: "The bounded question, build brief, or evidence set for the invited models.",
        },
        purpose: {
          type: "string",
          enum: [
            "brainstorm",
            "debate",
            "build",
            "review",
            "validate",
            "certify",
            "plan",
            "report",
          ],
          description:
            "Maps to parallel, debate, Build Heavy, roundtable, or conductor mode. Defaults to brainstorm.",
        },
        models: {
          type: "array",
          minItems: 1,
          maxItems: 18,
          uniqueItems: true,
          items: { type: "string", enum: [...MODEL_IDS] },
          description: "Models to convene; omit to use the configured default live seat.",
        },
      },
      required: ["task"],
    },
    outputSchema: {
      type: "object",
      properties: {
        ok: { type: "boolean" },
        purpose: {
          type: "string",
          enum: [
            "brainstorm",
            "debate",
            "build",
            "review",
            "validate",
            "certify",
            "plan",
            "report",
          ],
        },
        mode: {
          type: "string",
          enum: ["parallel", "roundtable", "debate", "conductor", "buildheavy"],
        },
        turns: { type: "array", items: { type: "object" } },
        insights: { type: "array", items: { type: "object" } },
        skipped: { type: "array", items: { type: "object" } },
        error: { type: "string" },
        truncated: { type: "boolean" },
      },
      required: ["ok", "purpose", "mode", "turns", "insights", "skipped"],
    },
    annotations: {
      readOnlyHint: true,
      destructiveHint: false,
      idempotentHint: false,
      openWorldHint: true,
    },
  },
  {
    name: "swarm_brief",
    description:
      "Brief the Swarm council. Modes: parallel, roundtable, debate, conductor, buildheavy. Seats ride the user's OAuth/API keys plus local FORGE/TEMPER.",
    inputSchema: {
      type: "object",
      properties: {
        prompt: { type: "string" },
        mode: {
          type: "string",
          enum: ["parallel", "roundtable", "debate", "conductor", "buildheavy"],
        },
        host: { type: "string", enum: [...MODEL_IDS] },
        seats: { type: "array", items: { type: "string", enum: [...MODEL_IDS] } },
      },
      required: ["prompt"],
    },
  },
  {
    name: "swarm_ping",
    description: "Ping live labs and local FORGE/TEMPER nodes.",
    inputSchema: { type: "object", properties: {} },
  },
  ...CERTIFICATE_MCP_TOOLS,
  ...BRAIN_MCP_TOOLS,
  ...MAXIMALIST_MCP_TOOLS,
];

const listedTools = withCouncilView(tools);

const OAUTH_CHALLENGE_HEADERS = {
  ...cors,
  "WWW-Authenticate":
    'Bearer resource_metadata="https://swarm-app.echo-op.com/.well-known/oauth-protected-resource"',
};

function unauthorized(auth: { status: number; error: string }, id: unknown) {
  return Response.json(
    {
      jsonrpc: "2.0",
      id: id ?? null,
      error: { code: -32001, message: auth.error },
    },
    { status: auth.status, headers: auth.status === 401 ? OAUTH_CHALLENGE_HEADERS : cors },
  );
}

export const Route = createFileRoute("/api/plugin/mcp")({
  server: {
    handlers: {
      OPTIONS: async () => new Response(null, { status: 204, headers: cors }),
      GET: async ({ request }) => {
        const auth = authorizePluginRequest(request);
        if (!auth.ok) {
          return Response.json(
            { ok: false, error: auth.error },
            { status: auth.status, headers: auth.status === 401 ? OAUTH_CHALLENGE_HEADERS : cors },
          );
        }
        return Response.json(
          {
            protocol: "mcp",
            name: "echo-swarm",
            version: "1.4.0",
            transport: "streamable-http",
            agent: auth.agent,
            ...editionCredentialSummary(),
            tools: listedTools,
          },
          { headers: cors },
        );
      },
      POST: async ({ request }) => {
        const auth = authorizePluginRequest(request);
        let body: unknown;
        try {
          body = await request.json();
        } catch {
          return Response.json(
            { jsonrpc: "2.0", error: { code: -32700, message: "Parse error" } },
            { status: 400, headers: cors },
          );
        }
        const rec = body && typeof body === "object" ? (body as Record<string, unknown>) : {};
        const id = "id" in rec ? rec.id : undefined;
        const method = typeof rec.method === "string" ? rec.method : "";
        const params =
          rec.params && typeof rec.params === "object"
            ? (rec.params as Record<string, unknown>)
            : {};
        // JSON-RPC notifications (no id) — acknowledge without auth hard-fail body for init handshake
        if (method.startsWith("notifications/")) {
          if (!auth.ok) {
            return new Response(null, { status: auth.status, headers: auth.status === 401 ? OAUTH_CHALLENGE_HEADERS : cors });
          }
          return new Response(null, { status: 204, headers: cors });
        }

        if (!auth.ok) {
          return unauthorized(auth, id ?? null);
        }

        if (method === "initialize") {
          return Response.json(
            {
              jsonrpc: "2.0",
              id,
              result: {
                protocolVersion: "2025-03-26",
                capabilities: { tools: {}, resources: {} },
                serverInfo: { name: "echo-swarm", version: "1.4.0" },
                instructions:
                  "Interactive multi-LLM council, recovered sovereign Echo Swarm Brain, asynchronous MAXIMALIST_RECONSTRUCTED Fusion Worker, and signed release certificates. Call swarm_convene for collaboration; swarm_brain_* for recovered Trinity and hybrid routes; swarm_maximalist_* for deep fused output; or swarm_certificate_* for exact-release signature state and downloadable certificate artifacts.",
              },
            },
            { headers: cors },
          );
        }
        if (method === "tools/list" || method === "tools/listChanged") {
          return Response.json(
            { jsonrpc: "2.0", id, result: { tools: listedTools } },
            { headers: cors },
          );
        }
        if (method === "resources/list") {
          return Response.json(
            { jsonrpc: "2.0", id, result: { resources: listUiResources() } },
            { headers: cors },
          );
        }
        if (method === "resources/templates/list") {
          return Response.json(
            { jsonrpc: "2.0", id, result: { resourceTemplates: [] } },
            { headers: cors },
          );
        }
        if (method === "resources/read") {
          const resource = readUiResource(params.uri);
          if (!resource) {
            return Response.json(
              { jsonrpc: "2.0", id, error: { code: -32002, message: "Resource not found" } },
              { headers: cors },
            );
          }
          return Response.json({ jsonrpc: "2.0", id, result: resource }, { headers: cors });
        }
        if (method === "ping") {
          return Response.json({ jsonrpc: "2.0", id, result: {} }, { headers: cors });
        }
        if (method === "tools/call") {
          const name = typeof params.name === "string" ? params.name : "";
          const args =
            params.arguments && typeof params.arguments === "object"
              ? (params.arguments as Record<string, unknown>)
              : {};
          if (name === "swarm_ping") {
            const ping = await pingNodes({});
            return Response.json(
              {
                jsonrpc: "2.0",
                id,
                result: {
                  content: [
                    {
                      type: "text",
                      text: JSON.stringify({ ...ping, agent: auth.agent }),
                    },
                  ],
                },
              },
              { headers: cors },
            );
          }
          if (name === "swarm_brief") {
            const input = parseSwarmBody({ ...args }, request);
            const result = await runSwarm(input);
            return Response.json(
              {
                jsonrpc: "2.0",
                id,
                result: { content: [{ type: "text", text: JSON.stringify(result) }] },
              },
              { headers: cors },
            );
          }
          if (name === "swarm_convene") {
            const plan = createCollaborationPlan(args.task, args.purpose);
            if ("error" in plan) {
              return Response.json(
                {
                  jsonrpc: "2.0",
                  id,
                  result: {
                    isError: true,
                    content: [{ type: "text", text: plan.error }],
                    structuredContent: {
                      ok: false,
                      purpose: plan.purpose,
                      mode: plan.mode,
                      turns: [],
                      insights: [],
                      skipped: [],
                      error: plan.error,
                    },
                  },
                },
                { headers: cors },
              );
            }
            const models = Array.isArray(args.models) ? args.models : undefined;
            const input = parseSwarmBody(
              {
                prompt: plan.prompt,
                mode: plan.mode,
                ...(models ? { seats: models, host: models[0] } : {}),
              },
              request,
            );
            const result = await runSwarm(input);
            return Response.json(
              {
                jsonrpc: "2.0",
                id,
                result: formatCollaborationResult(plan, result),
              },
              { headers: cors },
            );
          }
          if (isBrainToolName(name)) {
            const result = await handleBrainTool(name, args);
            return Response.json({ jsonrpc: "2.0", id, result }, { headers: cors });
          }
          if (isMaximalistToolName(name)) {
            const result = await handleMaximalistTool(name, args);
            return Response.json({ jsonrpc: "2.0", id, result }, { headers: cors });
          }
          if (isCertificateToolName(name)) {
            const result = await handleCertificateTool(name, publicOriginForRequest(request));
            return Response.json({ jsonrpc: "2.0", id, result }, { headers: cors });
          }
          return Response.json(
            { jsonrpc: "2.0", id, error: { code: -32601, message: `Unknown tool ${name}` } },
            { headers: cors },
          );
        }
        return Response.json(
          { jsonrpc: "2.0", id, error: { code: -32601, message: `Unknown method ${method}` } },
          { headers: cors },
        );
      },
    },
  },
});
