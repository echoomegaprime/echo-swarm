/**
 * Echo Swarm owner consent via the shared ECHO consent store.
 *
 * Swarm used to run a standalone "Owner key" form on /oauth/authorize, so its
 * requests never reached the lyra-consent-bridge that pages the owner on
 * Telegram for every other surface. This module writes Swarm requests into
 * that shared store's `pending` table instead: the bridge polls the table,
 * pages the owner an Approve/Deny prompt, and records the decision on the
 * row (keyed by handle prefix); Swarm's waiting page polls the same row and
 * completes the authorization from it.
 *
 * Fail-closed throughout: a missing database, a missing/incompatible
 * `pending` table, or an unwritable store raises 503 — there is no owner-key
 * fallback and no code is issued. Only rows this service created
 * (`source='echo-swarm'`) are ever read back, claimed, or expired here, so
 * other surfaces sharing the database are untouched.
 *
 * Storage is node:sqlite (DatabaseSync): CI and the FORGE service both run
 * Node 22, which ships it, so no new dependency is needed. It is still
 * flagged experimental in Node 22 and logs one ExperimentalWarning per
 * process; the surface used here (prepare/run/get/all, exec) is the stable
 * core of that API.
 */
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";

export const CONSENT_SOURCE = "echo-swarm";
export const CONSENT_CLIENT_NAME = "Echo Swarm";
export const DEFAULT_CONSENT_DB = "/var/lib/echo-unified-mcp-bridge/oauth_consent.sqlite3";
export const PENDING_TTL_SECONDS = 900;
/**
 * A decided row stays completable this long past `expires_at`. The bridge
 * already extends `expires_at` to at least decision+300s when it records a
 * tap; this grace mirrors the shared store so a waiting page that polls a
 * little late still finishes, without keeping approvals alive indefinitely.
 */
export const DECIDED_GRACE_SECONDS = 300;
export const MAX_PENDING_TOTAL = 32;
export const MAX_PENDING_PER_CLIENT = 3;
export const DEFAULT_SCOPE = "swarm.read swarm.write";

const REQUEST_ID_RE = /^echo_req_[A-Za-z0-9_-]{32}$/;

const REQUIRED_COLUMNS = [
  "handle",
  "client_id",
  "client_name",
  "redirect_uri",
  "redirect_key",
  "scope",
  "resource",
  "code_challenge",
  "state",
  "created_at",
  "expires_at",
  "link_hash",
  "otp_hash",
  "attempts",
  "status",
  "decided_at",
  "decided_via",
  "completed_at",
  "source",
  "user_agent",
  "paged",
];

/** Error carrying the HTTP status + OAuth-style code the plugin should send. */
export class ConsentBridgeError extends Error {
  constructor(status, code, options) {
    super(code, options);
    this.name = "ConsentBridgeError";
    this.status = status;
    this.code = code;
  }
}

const unavailable = (cause) =>
  new ConsentBridgeError(503, "consent_unavailable", cause ? { cause } : undefined);

function sha256Hex(value) {
  return crypto.createHash("sha256").update(value).digest("hex");
}

/** The shared-store handle for a request id. The id itself is never stored. */
export function handleForRequestId(requestId) {
  return sha256Hex(String(requestId));
}

/** Short human-checkable fingerprint: first 12 handle chars, grouped by 4. */
export function consentFingerprint(handle) {
  const head = String(handle ?? "").slice(0, 12);
  return [head.slice(0, 4), head.slice(4, 8), head.slice(8, 12)].filter(Boolean).join("-");
}

/**
 * Validate a requested scope string against the allowed set.
 * Empty/absent falls back to `fallback`; duplicates collapse (first-seen
 * order). Returns the normalized space-joined scope, or null if any scope
 * is not allowed (or nothing usable remains).
 */
export function normalizeScope(requested, allowedScopes, fallback = DEFAULT_SCOPE) {
  const allowed = new Set(allowedScopes ?? []);
  const raw = String(requested ?? "").trim() || String(fallback ?? "").trim();
  if (!raw) return null;
  const scopes = [];
  for (const scope of raw.split(/\s+/)) {
    if (!allowed.has(scope)) return null;
    if (!scopes.includes(scope)) scopes.push(scope);
  }
  return scopes.length ? scopes.join(" ") : null;
}

export function consentDbPath(options = {}) {
  return options.dbPath || process.env.SWARM_CONSENT_DB || DEFAULT_CONSENT_DB;
}

function nowSeconds(options) {
  return options.now ?? Math.floor(Date.now() / 1000);
}

/**
 * Open the shared store for one operation. The file must already exist (this
 * service never creates the shared database), be readable+writable along
 * with its directory (SQLite needs the directory for its journal), and carry
 * a `pending` table with every column the shared schema defines.
 */
function openConsentDb(options) {
  const dbPath = consentDbPath(options);
  try {
    if (!fs.statSync(dbPath).isFile()) throw new Error("consent db is not a file");
    fs.accessSync(dbPath, fs.constants.R_OK | fs.constants.W_OK);
    fs.accessSync(path.dirname(dbPath), fs.constants.W_OK | fs.constants.X_OK);
  } catch (err) {
    throw unavailable(err);
  }
  let db;
  try {
    db = new DatabaseSync(dbPath);
    db.exec("PRAGMA busy_timeout = 5000");
    const columns = new Set(
      db
        .prepare("PRAGMA table_info(pending)")
        .all()
        .map((row) => row.name),
    );
    if (!REQUIRED_COLUMNS.every((column) => columns.has(column))) {
      throw new Error("pending table missing or incompatible");
    }
  } catch (err) {
    try {
      db?.close();
    } catch {
      /* already failing closed */
    }
    throw unavailable(err);
  }
  return db;
}

/** Run one operation against a freshly opened store; any store failure is 503. */
function withConsentDb(options, fn) {
  const db = openConsentDb(options);
  try {
    return fn(db);
  } catch (err) {
    if (err instanceof ConsentBridgeError) throw err;
    throw unavailable(err);
  } finally {
    try {
      db.close();
    } catch {
      /* close failure must not mask the operation result */
    }
  }
}

function immediateTransaction(db, fn) {
  db.exec("BEGIN IMMEDIATE");
  try {
    const result = fn();
    db.exec("COMMIT");
    return result;
  } catch (err) {
    try {
      db.exec("ROLLBACK");
    } catch {
      /* keep the original error */
    }
    throw err;
  }
}

/**
 * Create a pending consent row for a validated authorize request and return
 * the opaque request id the browser polls with. Limits count only this
 * service's live pendings (32 total, 3 per client) and are checked inside
 * the same IMMEDIATE transaction as the insert, so concurrent requests
 * cannot race past them. Expired Swarm pendings are marked expired first;
 * other surfaces' rows are never touched.
 *
 * `link_hash`/`otp_hash` are hashes of independent random secrets that are
 * discarded immediately: the columns are NOT NULL in the shared schema, but
 * Swarm issues no approval link and no OTP — the Telegram tap is the only
 * decision path.
 */
export function createPending(input, options = {}) {
  const clientId = String(input?.client_id ?? "");
  const redirectUri = String(input?.redirect_uri ?? "");
  const scope = String(input?.scope ?? "");
  const resource = String(input?.resource ?? "");
  const codeChallenge = String(input?.code_challenge ?? "");
  if (!clientId || !redirectUri || !scope || !resource || !codeChallenge) {
    throw new ConsentBridgeError(400, "invalid_request");
  }
  const now = nowSeconds(options);
  const expiresAt = now + PENDING_TTL_SECONDS;
  const requestId = "echo_req_" + crypto.randomBytes(24).toString("base64url");
  const handle = handleForRequestId(requestId);

  withConsentDb(options, (db) =>
    immediateTransaction(db, () => {
      db.prepare(
        "UPDATE pending SET status = 'expired' " +
          "WHERE source = ? AND status = 'pending' AND expires_at < ?",
      ).run(CONSENT_SOURCE, now);
      const total = db
        .prepare(
          "SELECT COUNT(*) AS n FROM pending " +
            "WHERE source = ? AND status = 'pending' AND expires_at >= ?",
        )
        .get(CONSENT_SOURCE, now).n;
      const perClient = db
        .prepare(
          "SELECT COUNT(*) AS n FROM pending " +
            "WHERE source = ? AND status = 'pending' AND expires_at >= ? AND client_id = ?",
        )
        .get(CONSENT_SOURCE, now, clientId).n;
      if (total >= MAX_PENDING_TOTAL || perClient >= MAX_PENDING_PER_CLIENT) {
        throw new ConsentBridgeError(429, "temporarily_unavailable");
      }
      db.prepare(
        "INSERT INTO pending (" +
          "handle, client_id, client_name, redirect_uri, redirect_key, scope, resource, " +
          "code_challenge, state, created_at, expires_at, link_hash, otp_hash, attempts, " +
          "status, decided_at, decided_via, completed_at, source, user_agent, paged" +
          ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'pending', NULL, NULL, NULL, ?, ?, 0)",
      ).run(
        handle,
        clientId,
        CONSENT_CLIENT_NAME,
        redirectUri,
        "uri:" + redirectUri,
        scope,
        resource,
        codeChallenge,
        String(input?.state ?? ""),
        now,
        expiresAt,
        sha256Hex(crypto.randomBytes(32)),
        sha256Hex(crypto.randomBytes(32)),
        CONSENT_SOURCE,
        String(input?.user_agent ?? "").slice(0, 200),
      );
    }),
  );
  return { request_id: requestId, handle, created_at: now, expires_at: expiresAt };
}

/** This service's row for a request id, or null (unknown, malformed, or not ours). */
export function getPending(requestId, options = {}) {
  if (!REQUEST_ID_RE.test(String(requestId ?? ""))) return null;
  return withConsentDb(options, (db) => {
    const row = db
      .prepare("SELECT * FROM pending WHERE handle = ? AND source = ?")
      .get(handleForRequestId(requestId), CONSENT_SOURCE);
    return row ? { ...row } : null;
  });
}

/**
 * Atomically claim a decided row exactly once. Succeeds only for this
 * service's approved/denied row that has never been completed and is still
 * within the decided grace window; the UPDATE re-checks every condition
 * inside an IMMEDIATE transaction, so two polling pages can never both win.
 * Returns the claimed row, or null if there was nothing claimable.
 */
export function claimPending(requestId, options = {}) {
  if (!REQUEST_ID_RE.test(String(requestId ?? ""))) return null;
  const now = nowSeconds(options);
  const handle = handleForRequestId(requestId);
  return withConsentDb(options, (db) =>
    immediateTransaction(db, () => {
      const row = db
        .prepare("SELECT * FROM pending WHERE handle = ? AND source = ?")
        .get(handle, CONSENT_SOURCE);
      if (!row) return null;
      const { changes } = db
        .prepare(
          "UPDATE pending SET completed_at = ? " +
            "WHERE handle = ? AND source = ? AND completed_at IS NULL " +
            "AND status IN ('approved', 'denied') AND expires_at + ? >= ?",
        )
        .run(now, handle, CONSENT_SOURCE, DECIDED_GRACE_SECONDS, now);
      if (Number(changes) !== 1) return null;
      return { ...row, completed_at: now };
    }),
  );
}
