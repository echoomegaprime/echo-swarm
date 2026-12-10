/**
 * Vite dev plugin: serves the MCP OAuth discovery + a minimal self-contained
 * OAuth2/PKCE + RFC 7591 DCR server for swarm-app, so remote MCP clients (Grok,
 * ChatGPT, Claude) AUTO-REGISTER instead of being asked for manual OAuth creds.
 *
 * Runs before TanStack Start / the SPA fallback (registered in configureServer),
 * mirroring scripts/app-env-plugin.mjs + the vite.config authPopupPlugin. The
 * token store is loaded via ssrLoadModule so it shares the app's module realm.
 *
 * Owner consent runs through the shared ECHO consent store
 * (scripts/oauth-consent-bridge.mjs): /oauth/authorize queues a pending row,
 * the lyra-consent-bridge pages the owner on Telegram, and the waiting page
 * polls until that tap decides. There is no owner-key form and no fallback —
 * if the shared store is unavailable, authorize fails closed with 503.
 */
import {
  ConsentBridgeError,
  DECIDED_GRACE_SECONDS,
  claimPending,
  consentFingerprint,
  createPending,
  getPending,
  grantedScope,
  isValidClientId,
  isValidCodeChallenge,
  isValidState,
  normalizeScope,
  pinnedConsentResource,
} from "./oauth-consent-bridge.mjs";

export function oauthAutoRegisterPlugin() {
  return {
    name: "swarm:oauth-autoregister",
    apply: "serve",
    configureServer(server) {
      const originOf = (req) => {
        const host = String(
          req.headers["x-forwarded-host"] ?? req.headers.host ?? "swarm-app.echo-op.com",
        );
        const proto = String(req.headers["x-forwarded-proto"] ?? "https")
          .split(",")[0]
          .trim();
        return `${proto}://${host}`;
      };
      const cors = (res) => {
        res.setHeader("access-control-allow-origin", "*");
        res.setHeader("access-control-allow-headers", "*");
        res.setHeader("access-control-allow-methods", "GET,POST,OPTIONS");
      };
      const sendJson = (res, code, obj) => {
        res.statusCode = code;
        res.setHeader("content-type", "application/json");
        cors(res);
        res.end(JSON.stringify(obj));
      };
      const readBody = (req) =>
        new Promise((resolve) => {
          let d = "";
          req.on("data", (c) => (d += c));
          req.on("end", () => resolve(d));
          req.on("error", () => resolve(""));
        });

      server.middlewares.use(async (req, res, next) => {
        try {
          const rawUrl = req.url ?? "";
          const pathOnly = rawUrl.split("?", 1)[0] ?? "";
          const isOurs =
            pathOnly.startsWith("/.well-known/oauth") ||
            pathOnly === "/.well-known/openid-configuration" ||
            pathOnly.startsWith("/oauth/");
          if (!isOurs) {
            next();
            return;
          }
          const method = (req.method ?? "GET").toUpperCase();
          if (method === "OPTIONS" && pathOnly !== "/oauth/authorize") {
            res.statusCode = 204;
            cors(res);
            res.end();
            return;
          }
          const origin = originOf(req);
          const store = await server.ssrLoadModule("/src/lib/swarm/oauth-store.ts");

          if (
            method === "GET" &&
            (pathOnly === "/.well-known/oauth-protected-resource" ||
              pathOnly.startsWith("/.well-known/oauth-protected-resource/"))
          ) {
            sendJson(res, 200, {
              resource: origin + "/api/plugin/mcp",
              authorization_servers: [origin],
              scopes_supported: store.OAUTH_SCOPES,
            });
            return;
          }
          if (
            method === "GET" &&
            (pathOnly === "/.well-known/oauth-authorization-server" ||
              pathOnly.startsWith("/.well-known/oauth-authorization-server/") ||
              pathOnly === "/.well-known/openid-configuration" ||
              pathOnly.startsWith("/.well-known/openid-configuration/"))
          ) {
            sendJson(res, 200, {
              issuer: origin,
              authorization_endpoint: origin + "/oauth/authorize",
              token_endpoint: origin + "/oauth/token",
              registration_endpoint: origin + "/oauth/register",
              scopes_supported: store.OAUTH_SCOPES,
              response_types_supported: ["code"],
              grant_types_supported: ["authorization_code", "refresh_token"],
              code_challenge_methods_supported: ["S256"],
              token_endpoint_auth_methods_supported: ["none", "client_secret_post"],
            });
            return;
          }
          if (method === "POST" && pathOnly === "/oauth/register") {
            let b = {};
            try {
              b = JSON.parse((await readBody(req)) || "{}");
            } catch {
              b = {};
            }
            try {
              const c = store.registerClient(b.redirect_uris || []);
              sendJson(res, 201, {
                client_id: c.client_id,
                redirect_uris: c.redirect_uris,
                token_endpoint_auth_method: "none",
                grant_types: ["authorization_code", "refresh_token"],
                response_types: ["code"],
              });
            } catch {
              sendJson(res, 400, { error: "invalid_redirect_uri" });
            }
            return;
          }
          if (pathOnly === "/oauth/authorize") {
            // GET only. The old owner-key POST is gone on purpose: nothing a
            // browser can submit here approves a request — the owner's
            // Telegram tap, recorded on the shared pending row, is the only
            // decision path.
            if (method !== "GET") {
              res.setHeader("allow", "GET");
              sendJson(res, 405, { error: "method_not_allowed" });
              return;
            }
            const q = new URL(rawUrl, "https://swarm.invalid").searchParams;
            const esc = (v) =>
              String(v ?? "").replace(
                /[&<>"']/g,
                (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
              );
            const redirect = (location) => {
              res.statusCode = 302;
              res.setHeader("location", location);
              res.setHeader("cache-control", "no-store");
              res.setHeader("referrer-policy", "no-referrer");
              res.end();
            };
            try {
              const requestId = q.get("request_id");
              if (requestId) {
                // Poll a queued request. Everything needed to finish lives
                // on the row, so this survives a service restart that lost
                // the in-memory DCR client.
                const row = getPending(requestId);
                if (!row) {
                  sendJson(res, 404, { error: "consent_not_found" });
                  return;
                }
                const now = Math.floor(Date.now() / 1000);
                if (row.completed_at !== null && row.completed_at !== undefined) {
                  sendJson(res, 409, { error: "consent_already_completed" });
                  return;
                }
                if (row.status === "pending" && now <= row.expires_at) {
                  // No script, no form: a meta refresh re-polls this URL.
                  // `default-src 'none'` does not block meta refresh, and
                  // the request id never appears in the page body.
                  res.statusCode = 200;
                  res.setHeader("content-type", "text/html; charset=utf-8");
                  res.setHeader("cache-control", "no-store");
                  res.setHeader("x-frame-options", "DENY");
                  res.setHeader("x-content-type-options", "nosniff");
                  res.setHeader("referrer-policy", "no-referrer");
                  res.setHeader(
                    "content-security-policy",
                    "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
                  );
                  res.end(`<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="3"><title>Authorize Echo Swarm</title>
<style>body{font-family:system-ui,sans-serif;max-width:440px;margin:10vh auto;padding:0 16px;color:#111}code{word-break:break-all}</style></head>
<body><h2>Authorize Echo Swarm</h2><p>Waiting for the owner to approve this request on <strong>Telegram</strong>. This page checks again automatically — leave it open.</p>
<p>Client <code>${esc(row.client_id)}</code> requests <code>${esc(row.scope)}</code>.</p>
<p>Redirect: <code>${esc(row.redirect_uri)}</code></p>
<p>Request fingerprint: <code>${esc(consentFingerprint(row.handle))}</code> — it must match the Telegram prompt.</p></body></html>`);
                  return;
                }
                if (row.status !== "approved" && row.status !== "denied") {
                  // Expired pending, or a status this service never writes.
                  sendJson(res, row.status === "pending" || row.status === "expired" ? 410 : 400, {
                    error:
                      row.status === "pending" || row.status === "expired"
                        ? "consent_expired"
                        : "invalid_request",
                  });
                  return;
                }
                if (now > row.expires_at + DECIDED_GRACE_SECONDS) {
                  sendJson(res, 410, { error: "consent_expired" });
                  return;
                }
                // One-shot: the atomic claim wins or loses before any code
                // exists, and a row that fails revalidation stays claimed.
                const claimed = claimPending(requestId);
                if (!claimed) {
                  sendJson(res, 409, { error: "consent_already_completed" });
                  return;
                }
                // Exact revalidation: the row must still name this service's
                // pinned resource and carry an already-granted scope (never
                // re-normalized, which could upgrade what the owner saw).
                const scope = grantedScope(claimed.scope);
                if (
                  claimed.resource !== pinnedConsentResource() ||
                  !store.redirectAllowed(claimed.redirect_uri) ||
                  !scope ||
                  !isValidClientId(claimed.client_id) ||
                  !isValidCodeChallenge(claimed.code_challenge) ||
                  !isValidState(claimed.state)
                ) {
                  sendJson(res, 400, { error: "invalid_request" });
                  return;
                }
                const loc = new URL(claimed.redirect_uri);
                if (claimed.status === "denied") {
                  loc.searchParams.set("error", "access_denied");
                } else {
                  loc.searchParams.set(
                    "code",
                    store.issueCode(
                      claimed.client_id,
                      claimed.redirect_uri,
                      claimed.code_challenge,
                      scope,
                    ),
                  );
                }
                if (claimed.state) loc.searchParams.set("state", claimed.state);
                redirect(loc.toString());
                return;
              }

              // Fresh authorize: validate exactly as before (registered
              // client, exact registered redirect still on the allowlist,
              // PKCE challenge), plus the parameters discovery advertises.
              const client_id = q.get("client_id");
              const redirect_uri = q.get("redirect_uri");
              const challenge = q.get("code_challenge");
              const client = store.getClient(client_id);
              if (
                !client ||
                !redirect_uri ||
                !client.redirect_uris.includes(redirect_uri) ||
                !store.redirectAllowed(redirect_uri) ||
                !challenge
              ) {
                sendJson(res, 400, { error: "invalid_request" });
                return;
              }
              const responseType = q.get("response_type");
              if (responseType !== null && responseType !== "code") {
                sendJson(res, 400, { error: "unsupported_response_type" });
                return;
              }
              const challengeMethod = q.get("code_challenge_method");
              if (challengeMethod !== null && challengeMethod !== "S256") {
                sendJson(res, 400, { error: "invalid_request" });
                return;
              }
              const scope = normalizeScope(q.get("scope"), store.OAUTH_SCOPES);
              if (!scope) {
                sendJson(res, 400, { error: "invalid_scope" });
                return;
              }
              // Pinned to the configured public origin, never to the
              // request's forwarded headers (see pinnedConsentResource).
              const resource = pinnedConsentResource();
              const requestedResource = q.get("resource");
              if (requestedResource !== null && requestedResource !== resource) {
                sendJson(res, 400, { error: "invalid_target" });
                return;
              }
              const pending = createPending({
                client_id,
                redirect_uri,
                scope,
                resource,
                code_challenge: challenge,
                state: q.get("state") || "",
                user_agent: req.headers["user-agent"] ?? "",
              });
              redirect(`/oauth/authorize?request_id=${encodeURIComponent(pending.request_id)}`);
              return;
            } catch (err) {
              if (err instanceof ConsentBridgeError) {
                // 503 store unavailable / 429 limits: fail closed, no code,
                // no owner-key fallback.
                console.error("[swarm:oauth] consent bridge:", err.code, err.cause ?? "");
                sendJson(res, err.status, { error: err.code });
                return;
              }
              throw err;
            }
          }
          if (method === "POST" && pathOnly === "/oauth/token") {
            const form = new URLSearchParams(await readBody(req));
            const gt = form.get("grant_type");
            if (gt === "authorization_code") {
              const r = store.exchangeCode(
                form.get("code") || "",
                form.get("code_verifier") || "",
                form.get("redirect_uri") || "",
                form.get("client_id") || "",
              );
              if (r.error) {
                sendJson(res, 400, { error: r.error });
                return;
              }
              sendJson(res, 200, {
                access_token: r.access,
                token_type: "Bearer",
                expires_in: 3600,
                refresh_token: r.refresh,
                scope: r.scope,
              });
              return;
            }
            if (gt === "refresh_token") {
              const r = store.refreshToken(
                form.get("refresh_token") || "",
                form.get("client_id") || "",
              );
              if (r.error) {
                sendJson(res, 400, { error: r.error });
                return;
              }
              sendJson(res, 200, {
                access_token: r.access,
                token_type: "Bearer",
                expires_in: 3600,
                scope: r.scope,
              });
              return;
            }
            sendJson(res, 400, { error: "unsupported_grant_type" });
            return;
          }
          next();
        } catch (err) {
          console.error("[swarm:oauth] handler failed:", err);
          if (!res.headersSent) {
            res.statusCode = 500;
            res.setHeader("content-type", "application/json");
            res.end(JSON.stringify({ error: "server_error" }));
          }
        }
      });
      server.config.logger.info("[swarm:oauth] auto-register middleware active");
    },
  };
}
