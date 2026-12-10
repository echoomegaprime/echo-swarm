import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { describe, it } from "node:test";

// Keep the OAuth token file out of the real store for this process.
process.env.SWARM_OAUTH_TOKENS_FILE = path.join(
  os.tmpdir(),
  `swarm-oauth-consent-test-${process.pid}.json`,
);

const {
  ConsentBridgeError,
  DECIDED_GRACE_SECONDS,
  MAX_PENDING_PER_CLIENT,
  MAX_PENDING_TOTAL,
  PENDING_TTL_SECONDS,
  claimPending,
  consentFingerprint,
  createPending,
  getPending,
  handleForRequestId,
  normalizeScope,
} = await import("./oauth-consent-bridge.mjs");
const { oauthAutoRegisterPlugin } = await import("./oauth-autoregister-plugin.mjs");
// The real store (Node >= 22.18 strips TypeScript types natively), handed to
// the plugin through a mock Vite server's ssrLoadModule.
const store = await import("../src/lib/swarm/oauth-store.ts");

// Exact shared-store schema (read back from the production database,
// schema only — these tests only ever touch temp databases).
const SCHEMA = `
CREATE TABLE pending(
  handle TEXT PRIMARY KEY, client_id TEXT NOT NULL, client_name TEXT NOT NULL DEFAULT '',
  redirect_uri TEXT NOT NULL, redirect_key TEXT NOT NULL, scope TEXT NOT NULL,
  resource TEXT NOT NULL, code_challenge TEXT NOT NULL, state TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
  link_hash TEXT NOT NULL, otp_hash TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending', decided_at INTEGER, decided_via TEXT,
  completed_at INTEGER, source TEXT NOT NULL DEFAULT '', user_agent TEXT NOT NULL DEFAULT '',
  paged INTEGER NOT NULL DEFAULT 0);
CREATE INDEX pending_link ON pending(link_hash);
`;

const REDIRECT = "https://claude.ai/api/mcp/auth_callback";
const RESOURCE = "https://swarm-app.echo-op.com/api/plugin/mcp";
const VERIFIER = "test-verifier-" + "x".repeat(48);
const CHALLENGE = crypto.createHash("sha256").update(VERIFIER).digest("base64url");
const now = () => Math.floor(Date.now() / 1000);

function tempDb(t, { schema = true } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "swarm-consent-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const dbPath = path.join(dir, "oauth_consent.sqlite3");
  if (schema) {
    const db = new DatabaseSync(dbPath);
    db.exec(SCHEMA);
    db.close();
  }
  return dbPath;
}

function input(overrides = {}) {
  return {
    client_id: "swarm-test-client",
    redirect_uri: REDIRECT,
    scope: "swarm.read swarm.write",
    resource: RESOURCE,
    code_challenge: CHALLENGE,
    state: "state-123",
    user_agent: "consent-test",
    ...overrides,
  };
}

/** Record a bridge-style decision directly on a temp row. */
function decide(dbPath, handle, status, { decidedAt = now(), extend = true } = {}) {
  const db = new DatabaseSync(dbPath);
  try {
    if (extend) {
      // The bridge extends expires_at to at least decided+300 on a tap.
      db.prepare(
        "UPDATE pending SET status = ?, decided_at = ?, decided_via = 'telegram', " +
          "expires_at = MAX(expires_at, ? + 300) WHERE handle = ?",
      ).run(status, decidedAt, decidedAt, handle);
    } else {
      db.prepare(
        "UPDATE pending SET status = ?, decided_at = ?, decided_via = 'telegram' WHERE handle = ?",
      ).run(status, decidedAt, handle);
    }
  } finally {
    db.close();
  }
}

function readRow(dbPath, handle) {
  const db = new DatabaseSync(dbPath);
  try {
    const row = db.prepare("SELECT * FROM pending WHERE handle = ?").get(handle);
    return row ? { ...row } : null;
  } finally {
    db.close();
  }
}

function rowCount(dbPath) {
  const db = new DatabaseSync(dbPath);
  try {
    return db.prepare("SELECT COUNT(*) AS n FROM pending").get().n;
  } finally {
    db.close();
  }
}

/** Drive the real plugin middleware with a mock Vite server + req/res. */
function pluginHandler() {
  let handler;
  oauthAutoRegisterPlugin().configureServer({
    middlewares: {
      use: (fn) => {
        handler = fn;
      },
    },
    ssrLoadModule: async () => store,
    config: { logger: { info: () => {} } },
  });
  return handler;
}
const handler = pluginHandler();

async function call(dbPath, url, { method = "GET" } = {}) {
  const previous = process.env.SWARM_CONSENT_DB;
  process.env.SWARM_CONSENT_DB = dbPath;
  try {
    const req = {
      url,
      method,
      headers: {
        host: "swarm-app.echo-op.com",
        "x-forwarded-proto": "https",
        "user-agent": "consent-test",
      },
      on: () => {},
    };
    const res = {
      statusCode: 0,
      headers: {},
      body: "",
      headersSent: false,
      setHeader(name, value) {
        this.headers[name.toLowerCase()] = value;
      },
      end(body = "") {
        this.body = String(body);
        this.headersSent = true;
      },
    };
    let nextCalled = false;
    await handler(req, res, () => {
      nextCalled = true;
    });
    return { ...res, nextCalled };
  } finally {
    if (previous === undefined) delete process.env.SWARM_CONSENT_DB;
    else process.env.SWARM_CONSENT_DB = previous;
  }
}

function authorizeUrl(clientId, overrides = {}) {
  const q = new URLSearchParams({
    response_type: "code",
    client_id: clientId,
    redirect_uri: REDIRECT,
    code_challenge: CHALLENGE,
    code_challenge_method: "S256",
    state: "state-123",
    ...overrides,
  });
  return `/oauth/authorize?${q}`;
}

function assertBridgeError(fn, status, code) {
  assert.throws(fn, (err) => {
    assert.ok(err instanceof ConsentBridgeError, String(err));
    assert.equal(err.status, status);
    assert.equal(err.code, code);
    return true;
  });
}

describe("oauth consent bridge module", () => {
  it("writes a shared-store pending row keyed by request-id hash only", (t) => {
    const dbPath = tempDb(t);
    const at = now();
    const created = createPending(input({ user_agent: "u".repeat(300) }), { dbPath, now: at });

    assert.match(created.request_id, /^echo_req_[A-Za-z0-9_-]{32}$/);
    assert.equal(created.handle, handleForRequestId(created.request_id));
    assert.equal(created.expires_at, at + PENDING_TTL_SECONDS);
    assert.equal(PENDING_TTL_SECONDS, 900);

    const row = getPending(created.request_id, { dbPath });
    assert.equal(row.handle, created.handle);
    assert.equal(row.client_id, "swarm-test-client");
    assert.equal(row.client_name, "Echo Swarm");
    assert.equal(row.redirect_uri, REDIRECT);
    assert.equal(row.redirect_key, "uri:" + REDIRECT);
    assert.equal(row.scope, "swarm.read swarm.write");
    assert.equal(row.resource, RESOURCE);
    assert.equal(row.code_challenge, CHALLENGE);
    assert.equal(row.state, "state-123");
    assert.equal(row.created_at, at);
    assert.equal(row.expires_at, at + 900);
    assert.equal(row.attempts, 0);
    assert.equal(row.status, "pending");
    assert.equal(row.decided_at, null);
    assert.equal(row.decided_via, null);
    assert.equal(row.completed_at, null);
    assert.equal(row.source, "echo-swarm");
    assert.equal(row.user_agent, "u".repeat(200));
    assert.equal(row.paged, 0);
    // Discarded-secret hashes: well-formed, independent, and neither the
    // request id nor anything derivable from it.
    for (const hash of [row.link_hash, row.otp_hash]) {
      assert.match(hash, /^[0-9a-f]{64}$/);
      assert.notEqual(hash, created.request_id);
      assert.notEqual(hash, created.handle);
    }
    assert.notEqual(row.link_hash, row.otp_hash);
    assert.ok(!JSON.stringify(row).includes(created.request_id));
    assert.equal(
      consentFingerprint(row.handle),
      [row.handle.slice(0, 4), row.handle.slice(4, 8), row.handle.slice(8, 12)].join("-"),
    );
  });

  it("enforces per-client and total live-pending limits with 429", (t) => {
    const dbPath = tempDb(t);
    for (let i = 0; i < MAX_PENDING_PER_CLIENT; i++) createPending(input(), { dbPath });
    assertBridgeError(() => createPending(input(), { dbPath }), 429, "temporarily_unavailable");

    const totalDb = tempDb(t);
    for (let i = 0; i < MAX_PENDING_TOTAL; i++) {
      createPending(input({ client_id: `client-${i}` }), { dbPath: totalDb });
    }
    assertBridgeError(
      () => createPending(input({ client_id: "one-too-many" }), { dbPath: totalDb }),
      429,
      "temporarily_unavailable",
    );
  });

  it("expired pendings stop counting and are marked expired (ours only)", (t) => {
    const dbPath = tempDb(t);
    const past = now() - PENDING_TTL_SECONDS - 10;
    const stale = createPending(input(), { dbPath, now: past });
    createPending(input(), { dbPath, now: past });
    createPending(input(), { dbPath, now: past });
    // A stale row from another surface sharing the database.
    const db = new DatabaseSync(dbPath);
    db.prepare("UPDATE pending SET source = 'other-surface' WHERE handle = ?").run(stale.handle);
    db.close();

    const fresh = createPending(input(), { dbPath });
    assert.ok(fresh.request_id);
    assert.equal(getPending(fresh.request_id, { dbPath }).status, "pending");
    // The other surface's row was not touched by Swarm's cleanup.
    assert.equal(readRow(dbPath, stale.handle).status, "pending");
    assert.equal(readRow(dbPath, stale.handle).source, "other-surface");
  });

  it("fails closed with 503 on missing db, missing table, unwritable db", (t) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "swarm-consent-"));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const missing = path.join(dir, "nope.sqlite3");
    assertBridgeError(
      () => createPending(input(), { dbPath: missing }),
      503,
      "consent_unavailable",
    );
    assertBridgeError(
      () => getPending("echo_req_" + "a".repeat(32), { dbPath: missing }),
      503,
      "consent_unavailable",
    );
    assert.equal(fs.existsSync(missing), false, "never creates the shared database");

    const noTable = path.join(dir, "empty.sqlite3");
    new DatabaseSync(noTable).close();
    assertBridgeError(
      () => createPending(input(), { dbPath: noTable }),
      503,
      "consent_unavailable",
    );

    if (typeof process.getuid !== "function" || process.getuid() !== 0) {
      const dbPath = tempDb(t);
      fs.chmodSync(dbPath, 0o444);
      try {
        assertBridgeError(() => createPending(input(), { dbPath }), 503, "consent_unavailable");
      } finally {
        fs.chmodSync(dbPath, 0o644);
      }
    }
  });

  it("claims a decided row exactly once, inside the grace window only", (t) => {
    const dbPath = tempDb(t);
    const at = now();
    const created = createPending(input(), { dbPath, now: at });
    assert.equal(claimPending(created.request_id, { dbPath }), null, "pending is not claimable");

    decide(dbPath, created.handle, "approved", { decidedAt: at, extend: false });
    const claimed = claimPending(created.request_id, {
      dbPath,
      now: created.expires_at + DECIDED_GRACE_SECONDS,
    });
    assert.equal(claimed.status, "approved");
    assert.equal(claimed.completed_at, created.expires_at + DECIDED_GRACE_SECONDS);
    assert.equal(claimPending(created.request_id, { dbPath }), null, "second claim loses");

    const late = createPending(input({ client_id: "late" }), { dbPath, now: at });
    decide(dbPath, late.handle, "approved", { decidedAt: at, extend: false });
    assert.equal(
      claimPending(late.request_id, { dbPath, now: late.expires_at + DECIDED_GRACE_SECONDS + 1 }),
      null,
      "past expires_at+300 is not claimable",
    );
  });

  it("ignores malformed ids and other surfaces' rows", (t) => {
    const dbPath = tempDb(t);
    const created = createPending(input(), { dbPath });
    const db = new DatabaseSync(dbPath);
    db.prepare("UPDATE pending SET source = 'other-surface' WHERE handle = ?").run(created.handle);
    db.close();
    assert.equal(getPending(created.request_id, { dbPath }), null);
    assert.equal(claimPending(created.request_id, { dbPath }), null);
    assert.equal(getPending("not-a-request-id", { dbPath }), null);
    assert.equal(getPending("echo_req_" + "a".repeat(32), { dbPath }), null);
  });

  it("normalizes scopes: default, dedupe, subset-only", () => {
    assert.equal(normalizeScope(null, store.OAUTH_SCOPES), "swarm.read swarm.write");
    assert.equal(normalizeScope("  ", store.OAUTH_SCOPES), "swarm.read swarm.write");
    assert.equal(
      normalizeScope("swarm.write swarm.read swarm.write offline_access", store.OAUTH_SCOPES),
      "swarm.write swarm.read offline_access",
    );
    assert.equal(normalizeScope("swarm.read admin", store.OAUTH_SCOPES), null);
    assert.equal(normalizeScope("swarm.admin", store.OAUTH_SCOPES), null);
    assert.equal(normalizeScope("", store.OAUTH_SCOPES, ""), null);
  });
});

describe("oauth authorize through the consent bridge (plugin)", () => {
  it("queues a pending row and redirects to the waiting page", async (t) => {
    const dbPath = tempDb(t);
    const client = store.registerClient([REDIRECT]);
    const res = await call(dbPath, authorizeUrl(client.client_id, { resource: RESOURCE }));

    assert.equal(res.statusCode, 302);
    assert.equal(res.headers["cache-control"], "no-store");
    const location = new URL(res.headers.location, "https://swarm-app.echo-op.com");
    assert.equal(location.pathname, "/oauth/authorize");
    assert.deepEqual([...location.searchParams.keys()], ["request_id"]);
    const requestId = location.searchParams.get("request_id");

    const row = getPending(requestId, { dbPath });
    assert.equal(row.status, "pending");
    assert.equal(row.source, "echo-swarm");
    assert.equal(row.scope, "swarm.read swarm.write");
    assert.equal(row.resource, RESOURCE);
    assert.equal(row.client_id, client.client_id);
    assert.equal(row.state, "state-123");
    assert.equal(row.paged, 0);
  });

  it("pending shows the Telegram waiting page and issues no code", async (t) => {
    const dbPath = tempDb(t);
    const created = createPending(input(), { dbPath });
    const res = await call(dbPath, `/oauth/authorize?request_id=${created.request_id}`);

    assert.equal(res.statusCode, 200);
    assert.equal(res.headers["cache-control"], "no-store");
    assert.equal(res.headers["x-frame-options"], "DENY");
    assert.match(res.headers["content-security-policy"], /default-src 'none'/);
    assert.match(res.headers["content-security-policy"], /frame-ancestors 'none'/);
    assert.equal(res.headers.location, undefined);
    assert.match(res.body, /Telegram/);
    assert.match(res.body, /<meta http-equiv="refresh" content="3">/);
    assert.ok(res.body.includes("swarm-test-client"));
    assert.ok(res.body.includes("swarm.read swarm.write"));
    assert.ok(res.body.includes(REDIRECT));
    assert.ok(res.body.includes(consentFingerprint(created.handle)));
    assert.ok(!res.body.includes(created.request_id), "request id stays out of the body");
    assert.ok(!/owner key|<form|type="password"/i.test(res.body), "no owner-key form");
    assert.ok(!/[?&]code=/.test(res.body));
    assert.equal(readRow(dbPath, created.handle).completed_at, null);
  });

  it("approved completes once with a usable code, then 409", async (t) => {
    const dbPath = tempDb(t);
    const client = store.registerClient([REDIRECT]);
    const start = await call(dbPath, authorizeUrl(client.client_id, { scope: "swarm.read" }));
    const requestId = new URL(start.headers.location, "https://x").searchParams.get("request_id");
    decide(dbPath, handleForRequestId(requestId), "approved");

    const res = await call(dbPath, `/oauth/authorize?request_id=${requestId}`);
    assert.equal(res.statusCode, 302);
    const loc = new URL(res.headers.location);
    assert.equal(loc.origin + loc.pathname, REDIRECT);
    assert.equal(loc.searchParams.get("state"), "state-123");
    const code = loc.searchParams.get("code");
    assert.ok(code);
    const exchanged = store.exchangeCode(code, VERIFIER, REDIRECT, client.client_id);
    assert.equal(exchanged.error, undefined);
    assert.equal(exchanged.scope, "swarm.read");
    assert.ok(exchanged.access);

    const again = await call(dbPath, `/oauth/authorize?request_id=${requestId}`);
    assert.equal(again.statusCode, 409);
    assert.equal(again.headers.location, undefined);
    assert.ok(!again.body.includes(code));
  });

  it("restart case: an approved row completes without the in-memory client", async (t) => {
    const dbPath = tempDb(t);
    // Never registered in this process — exactly what a restart leaves behind.
    const created = createPending(input({ client_id: "swarm-gone-after-restart" }), { dbPath });
    assert.equal(store.getClient("swarm-gone-after-restart"), undefined);
    decide(dbPath, created.handle, "approved");

    const res = await call(dbPath, `/oauth/authorize?request_id=${created.request_id}`);
    assert.equal(res.statusCode, 302);
    const loc = new URL(res.headers.location);
    const code = loc.searchParams.get("code");
    assert.ok(code);
    assert.equal(
      store.exchangeCode(code, VERIFIER, REDIRECT, "swarm-gone-after-restart").error,
      undefined,
    );
  });

  it("denied redirects access_denied once, with no code", async (t) => {
    const dbPath = tempDb(t);
    const created = createPending(input(), { dbPath });
    decide(dbPath, created.handle, "denied");

    const res = await call(dbPath, `/oauth/authorize?request_id=${created.request_id}`);
    assert.equal(res.statusCode, 302);
    const loc = new URL(res.headers.location);
    assert.equal(loc.searchParams.get("error"), "access_denied");
    assert.equal(loc.searchParams.get("state"), "state-123");
    assert.equal(loc.searchParams.get("code"), null);

    const again = await call(dbPath, `/oauth/authorize?request_id=${created.request_id}`);
    assert.equal(again.statusCode, 409);
    assert.equal(again.headers.location, undefined);
  });

  it("expired pending and past-grace approval get 410 and no code", async (t) => {
    const dbPath = tempDb(t);
    const stale = createPending(input(), { dbPath, now: now() - PENDING_TTL_SECONDS - 10 });
    const res = await call(dbPath, `/oauth/authorize?request_id=${stale.request_id}`);
    assert.equal(res.statusCode, 410);
    assert.equal(JSON.parse(res.body).error, "consent_expired");
    assert.equal(res.headers.location, undefined);

    const late = createPending(input({ client_id: "late" }), {
      dbPath,
      now: now() - PENDING_TTL_SECONDS - DECIDED_GRACE_SECONDS - 10,
    });
    decide(dbPath, late.handle, "approved", { decidedAt: now() - 1000, extend: false });
    const lateRes = await call(dbPath, `/oauth/authorize?request_id=${late.request_id}`);
    assert.equal(lateRes.statusCode, 410);
    assert.equal(lateRes.headers.location, undefined);
    assert.equal(readRow(dbPath, late.handle).completed_at, null);
  });

  it("unknown and wrong-source requests get 404", async (t) => {
    const dbPath = tempDb(t);
    const created = createPending(input(), { dbPath });
    decide(dbPath, created.handle, "approved");
    const db = new DatabaseSync(dbPath);
    db.prepare("UPDATE pending SET source = 'other-surface' WHERE handle = ?").run(created.handle);
    db.close();

    for (const id of [created.request_id, "echo_req_" + "a".repeat(32), "garbage"]) {
      const res = await call(dbPath, `/oauth/authorize?request_id=${id}`);
      assert.equal(res.statusCode, 404, id);
      assert.equal(res.headers.location, undefined);
    }
  });

  it("a claimed row that fails revalidation issues no code", async (t) => {
    const dbPath = tempDb(t);
    const badScope = createPending(input({ scope: "swarm.read admin" }), { dbPath });
    decide(dbPath, badScope.handle, "approved");
    const res = await call(dbPath, `/oauth/authorize?request_id=${badScope.request_id}`);
    assert.equal(res.statusCode, 400);
    assert.equal(res.headers.location, undefined);
    assert.notEqual(readRow(dbPath, badScope.handle).completed_at, null, "stays claimed");

    const badRedirect = createPending(
      input({ client_id: "x", redirect_uri: "https://evil.example/oauth/callback" }),
      { dbPath },
    );
    decide(dbPath, badRedirect.handle, "approved");
    const res2 = await call(dbPath, `/oauth/authorize?request_id=${badRedirect.request_id}`);
    assert.equal(res2.statusCode, 400);
    assert.equal(res2.headers.location, undefined);
  });

  it("rejects bad authorize parameters before queueing anything", async (t) => {
    const dbPath = tempDb(t);
    const client = store.registerClient([REDIRECT]);
    const cases = [
      [authorizeUrl("swarm-unregistered"), 400, "invalid_request"],
      [
        authorizeUrl(client.client_id, { redirect_uri: "https://chatgpt.com/other" }),
        400,
        "invalid_request",
      ],
      [authorizeUrl(client.client_id, { code_challenge: "" }), 400, "invalid_request"],
      [
        authorizeUrl(client.client_id, { response_type: "token" }),
        400,
        "unsupported_response_type",
      ],
      [authorizeUrl(client.client_id, { code_challenge_method: "plain" }), 400, "invalid_request"],
      [authorizeUrl(client.client_id, { scope: "swarm.read admin" }), 400, "invalid_scope"],
      [
        authorizeUrl(client.client_id, { resource: "https://swarm-app.echo-op.com/api/other" }),
        400,
        "invalid_target",
      ],
    ];
    for (const [url, status, error] of cases) {
      const res = await call(dbPath, url);
      assert.equal(res.statusCode, status, url);
      assert.equal(JSON.parse(res.body).error, error, url);
      assert.equal(res.headers.location, undefined);
    }
    assert.equal(rowCount(dbPath), 0, "nothing was queued");
  });

  it("missing shared store is 503 with no owner-key fallback", async (t) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "swarm-consent-"));
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const client = store.registerClient([REDIRECT]);
    process.env.SWARM_MCP_TOKEN = "test-only-not-a-real-token";
    t.after(() => delete process.env.SWARM_MCP_TOKEN);

    const res = await call(path.join(dir, "missing.sqlite3"), authorizeUrl(client.client_id));
    assert.equal(res.statusCode, 503);
    assert.equal(JSON.parse(res.body).error, "consent_unavailable");
    assert.equal(res.headers.location, undefined);
    assert.ok(!/owner key|<form/i.test(res.body));
  });

  it("POST authorize is 405 even with an owner key configured", async (t) => {
    const dbPath = tempDb(t);
    const client = store.registerClient([REDIRECT]);
    process.env.SWARM_MCP_TOKEN = "test-only-not-a-real-token";
    t.after(() => delete process.env.SWARM_MCP_TOKEN);

    const res = await call(dbPath, authorizeUrl(client.client_id), { method: "POST" });
    assert.equal(res.statusCode, 405);
    assert.equal(res.headers.allow, "GET");
    assert.equal(res.headers.location, undefined);
    assert.equal(rowCount(dbPath), 0);
  });

  it("limit overflow surfaces as 429 temporarily_unavailable", async (t) => {
    const dbPath = tempDb(t);
    const client = store.registerClient([REDIRECT]);
    for (let i = 0; i < MAX_PENDING_PER_CLIENT; i++) {
      assert.equal((await call(dbPath, authorizeUrl(client.client_id))).statusCode, 302);
    }
    const res = await call(dbPath, authorizeUrl(client.client_id));
    assert.equal(res.statusCode, 429);
    assert.equal(JSON.parse(res.body).error, "temporarily_unavailable");
  });
});
