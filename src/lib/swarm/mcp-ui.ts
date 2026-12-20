import { COUNCIL_VIEW_HTML } from "@/lib/swarm/mcp-ui-view";

/** MCP Apps view that renders Swarm tool results in the chat (council turns, Maximalist fusion, Trinity). */
export const COUNCIL_VIEW_URI = "ui://echo-swarm/council-view.html";
export const MCP_APP_MIME_TYPE = "text/html;profile=mcp-app";

/** Tools whose results the view knows how to draw. Ping, brief and certificate tools stay text-only. */
export const VIEW_TOOL_NAMES = new Set([
  "swarm_convene",
  "swarm_maximalist_start",
  "swarm_maximalist_result",
  "swarm_maximalist_resume",
  "swarm_brain_think",
  "swarm_brain_hybrid",
  "swarm_brain_trinity_consult",
  "swarm_brain_trinity_decide",
]);

const VIEW_RESOURCE_META = {
  ui: {
    // The view is fully self-contained: no network, scripts, styles or frames from anywhere.
    csp: { connectDomains: [], resourceDomains: [], frameDomains: [] },
    prefersBorder: true,
  },
};

type ToolDefinition = { name: string; _meta?: Record<string, unknown> } & Record<string, unknown>;

/** Return the tool list with `_meta.ui.resourceUri` on every tool the view renders. */
export function withCouncilView<T extends ToolDefinition>(tools: readonly T[]): T[] {
  return tools.map((tool) =>
    VIEW_TOOL_NAMES.has(tool.name)
      ? {
          ...tool,
          _meta: {
            ...(tool._meta ?? {}),
            ui: { resourceUri: COUNCIL_VIEW_URI },
          },
        }
      : tool,
  );
}

export function listUiResources() {
  return [
    {
      uri: COUNCIL_VIEW_URI,
      name: "Echo Swarm council view",
      description:
        "Shows every model's output, skipped seats, insights, Trinity voices and decisions, and the Maximalist fused answer with confidence, findings, dissent and provenance.",
      mimeType: MCP_APP_MIME_TYPE,
      _meta: VIEW_RESOURCE_META,
    },
  ];
}

/** resources/read result for a known UI resource, or null when the URI is not one. */
export function readUiResource(uri: unknown) {
  if (uri !== COUNCIL_VIEW_URI) return null;
  return {
    contents: [
      {
        uri: COUNCIL_VIEW_URI,
        mimeType: MCP_APP_MIME_TYPE,
        text: COUNCIL_VIEW_HTML,
        _meta: VIEW_RESOURCE_META,
      },
    ],
  };
}
