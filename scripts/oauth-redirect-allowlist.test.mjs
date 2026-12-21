import assert from "node:assert/strict";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

// Keep the token file out of the real tmp store for this process.
process.env.SWARM_OAUTH_TOKENS_FILE = path.join(
  os.tmpdir(),
  `swarm-oauth-redirect-test-${process.pid}.json`,
);

// Imports the real module (Node >= 22.18 strips TypeScript types natively),
// so this exercises the production allowlist rather than a mirror of it.
const { redirectAllowed, registerClient } = await import("../src/lib/swarm/oauth-store.ts");

const META_HATCH = "https://agent.meta.ai/api/hatch/oauth/callback";

describe("OAuth redirect allowlist: Meta AI Hatch callback", () => {
  it("allows the exact Meta AI Hatch callback", () => {
    assert.equal(redirectAllowed(META_HATCH), true);
  });

  it("registers a DCR client with the exact callback", () => {
    const client = registerClient([META_HATCH]);
    assert.match(client.client_id, /^swarm-[0-9a-f]{32}$/);
    assert.deepEqual(client.redirect_uris, [META_HATCH]);
  });

  it("rejects lookalikes: scheme, host, port, path, slash, query, fragment, case", () => {
    for (const bad of [
      "http://agent.meta.ai/api/hatch/oauth/callback",
      "https://other.meta.ai/api/hatch/oauth/callback",
      "https://meta.ai/api/hatch/oauth/callback",
      "https://agent.meta.ai.evil.example/api/hatch/oauth/callback",
      "https://evil.example/agent.meta.ai/api/hatch/oauth/callback",
      "https://agent.meta.ai:444/api/hatch/oauth/callback",
      "https://agent.meta.ai/api/hatch/oauth/callback/",
      "https://agent.meta.ai/api/hatch/oauth/callback?next=https://evil.example",
      "https://agent.meta.ai/api/hatch/oauth/callback#x",
      "https://agent.meta.ai/api/hatch/oauth/other",
      "https://agent.meta.ai/api/hatch/oauth/callback/../../evil",
      "https://AGENT.META.AI/api/hatch/oauth/callback",
      "https://user@agent.meta.ai/api/hatch/oauth/callback",
    ]) {
      assert.equal(redirectAllowed(bad), false, bad);
      assert.throws(() => registerClient([bad]), /invalid_redirect_uri/, bad);
    }
  });

  it("keeps the existing allowlist unchanged", () => {
    assert.equal(redirectAllowed("https://claude.ai/api/mcp/auth_callback"), true);
    assert.equal(redirectAllowed("https://chatgpt.com/connector_platform_oauth_redirect"), true);
    assert.equal(redirectAllowed("https://grok.com/oauth/callback"), true);
    assert.equal(redirectAllowed("http://127.0.0.1:3000/cb"), true);
    assert.equal(redirectAllowed("https://claude.ai/other"), false);
    assert.equal(redirectAllowed("https://evil.example/oauth/callback"), false);
  });
});
