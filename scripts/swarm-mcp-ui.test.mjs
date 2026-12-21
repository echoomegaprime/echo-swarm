import assert from "node:assert/strict";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { runInNewContext } from "node:vm";
import test from "node:test";
import { createServer as createViteServer } from "vite";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const VIEW_URI = "ui://echo-swarm/council-view.html";
const TEST_SWARM_TOKEN = (process.env.SWARM_MCP_TOKEN ||= "acceptance-swarm-token-0001");

test("Echo Swarm serves the in-chat council view as an MCP App resource", async (t) => {
  const vite = await createViteServer({
    root,
    logLevel: "silent",
    server: { host: "127.0.0.1", port: 0 },
  });
  await vite.listen();
  t.after(() => vite.close());
  const endpoint = new URL("api/plugin/mcp", vite.resolvedUrls?.local[0]);
  const headers = {
    "content-type": "application/json",
    "x-echo-agent": "acceptance-test",
    authorization: `Bearer ${TEST_SWARM_TOKEN}`,
  };
  const unauthorized = await fetch(endpoint, {
    method: "POST",
    headers: { "content-type": "application/json", "x-echo-agent": "acceptance-test" },
    body: JSON.stringify({ jsonrpc: "2.0", id: 0, method: "resources/list" }),
  });
  assert.equal(unauthorized.status, 401, "UI resources must preserve the deployed bearer gate");
  assert.match(
    unauthorized.headers.get("www-authenticate") || "",
    /Bearer resource_metadata="https:\/\/swarm-app\.echo-op\.com\/\.well-known\/oauth-protected-resource"/,
    "the main UI merge must retain the deployed OAuth discovery challenge",
  );
  async function rpc(id, method, params = {}) {
    const response = await fetch(endpoint, {
      method: "POST",
      headers,
      body: JSON.stringify({ jsonrpc: "2.0", id, method, params }),
    });
    assert.equal(response.status, 200);
    return response.json();
  }

  const init = await rpc(1, "initialize", {});
  assert.deepEqual(init.result.capabilities.resources, {}, "resources capability must be declared");

  const list = await rpc(2, "tools/list");
  const tools = new Map(list.result.tools.map((tool) => [tool.name, tool]));
  for (const name of [
    "swarm_convene",
    "swarm_maximalist_result",
    "swarm_maximalist_start",
    "swarm_brain_trinity_decide",
    "swarm_brain_trinity_consult",
  ]) {
    assert.equal(
      tools.get(name)?._meta?.ui?.resourceUri,
      VIEW_URI,
      `${name} must link the council view`,
    );
  }
  for (const name of ["swarm_ping", "swarm_brief", "swarm_certificate_status"]) {
    assert.equal(tools.get(name)?._meta?.ui, undefined, `${name} stays text-only`);
  }

  const resources = await rpc(3, "resources/list");
  const view = resources.result.resources.find((r) => r.uri === VIEW_URI);
  assert(view, "council view resource must be listed");
  assert.equal(view.mimeType, "text/html;profile=mcp-app");

  const read = await rpc(4, "resources/read", { uri: VIEW_URI });
  const [content] = read.result.contents;
  assert.equal(content.mimeType, "text/html;profile=mcp-app");
  assert.match(content.text, /^<!doctype html>/);
  assert.match(content.text, /ui\/initialize/);
  assert.match(content.text, /ui\/notifications\/tool-result/);
  assert.deepEqual(content._meta.ui.csp.connectDomains, [], "view makes no network calls");
  assert.doesNotMatch(
    content.text,
    /<script[^>]+src=|<link[^>]+href=|@import/i,
    "view loads nothing external",
  );

  // Exercise the delivered script's source boundary without a browser dependency.
  // Rendering/XSS behavior remains covered by the separate real-browser scenario.
  const script = content.text.match(/<script>([\s\S]*?)<\/script>/)?.[1];
  assert(script, "the resource must contain its inline protocol handler");
  const parent = { postMessage() {} };
  const style = { setProperty() {} };
  let receive;
  const window = {
    parent,
    addEventListener(name, handler) { if (name === "message") receive = handler; },
  };
  const document = {
    getElementById() { return {}; },
    documentElement: { style, scrollHeight: 0, scrollWidth: 0 },
    body: {},
  };
  runInNewContext(script, { window, document });
  assert.equal(typeof receive, "function");
  for (const payload of [
    { jsonrpc: "2.0", method: "ui/notifications/tool-result" },
    { jsonrpc: "2.0", id: 1 },
  ]) {
    const field = payload.method ? "params" : "result";
    Object.defineProperty(payload, field, {
      get() { throw new Error("foreign-source payload must not be inspected"); },
    });
    assert.doesNotThrow(() => receive({ source: {}, data: payload }));
  }
  receive({
    source: parent,
    data: { jsonrpc: "2.0", method: "ui/notifications/host-context-changed", params: { theme: "light" } },
  });
  assert.equal(style.colorScheme, "light", "a legitimate parent notification is accepted");
  receive({ source: parent, data: { jsonrpc: "2.0", id: 1, result: { hostContext: { theme: "dark" } } } });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(style.colorScheme, "dark", "a legitimate parent RPC reply is accepted");

  const missing = await rpc(5, "resources/read", { uri: "ui://echo-swarm/nope.html" });
  assert.equal(missing.error.code, -32002);

  const legacy = await fetch(endpoint, { headers });
  const legacyBody = await legacy.json();
  assert.equal(
    legacyBody.tools.find((tool) => tool.name === "swarm_convene")._meta.ui.resourceUri,
    VIEW_URI,
  );
});
