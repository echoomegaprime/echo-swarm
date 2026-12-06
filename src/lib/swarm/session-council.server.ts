import type { ModelId } from "./catalog";
import { PUBLIC_API_EDITION } from "./edition";

/**
 * Council seats on subscription-CLI OAuth logins (Commander 2026-12-04: "gpt claude gemini grok should all be
 * using cli oauth tokens").
 *
 * In the private edition, a seat named in SWARM_SESSION_SEATS answers through the fusion worker's
 * `POST /session/complete`: the same CLI, binary, login and lockdown as the worker's session seats (Codex on the
 * ChatGPT login, Grok on the grok.com login, ...). No metered provider API and no browser-held key is used for
 * that seat. The worker must stay on a loopback origin.
 */
export const SESSION_SEAT_CLI = {
  gpt: "codex",
  grok: "grok",
  claude: "claude",
  // Google retired the Gemini CLI's personal login on 2026-06-18 (UNSUPPORTED_CLIENT). Gemini 4 answers through the
  // worker's locked-down GitHub Copilot CLI session instead (Commander 2026-12-05: Copilot CLI is back on).
  gemini: "copilot",
} as const satisfies Partial<Record<ModelId, string>>;

type SessionSeatId = keyof typeof SESSION_SEAT_CLI;

// Outlast the worker so it always answers first: up to 90 s queued for the CLI's council slot, plus the CLI
// deadline (MAXIMALIST_SESSION_TIMEOUT_SECONDS, default 420 s), plus a margin.
const SESSION_TIMEOUT_MS = 540_000;
const MAX_RESPONSE_CHARS = 400_000;
const LOOPBACK = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

export interface SessionMessage {
  role: "user" | "assistant" | "tool";
  content: string;
}

export type SessionReply =
  | { ok: true; text: string; model: string; cli: string }
  | { ok: false; error: string };

function isSessionSeatId(id: string): id is SessionSeatId {
  return Object.prototype.hasOwnProperty.call(SESSION_SEAT_CLI, id);
}

/**
 * Seats answered through CLI sessions. Empty in the public edition, and empty unless FUSION_WORKER_BASE names a
 * loopback worker: there is no default port, so a council prompt never reaches an unrelated local service.
 */
export function sessionSeatIds(): Set<ModelId> {
  if (PUBLIC_API_EDITION || !workerBase()) return new Set();
  const raw = process.env.SWARM_SESSION_SEATS?.trim().toLowerCase() ?? "";
  return new Set(
    raw
      .split(",")
      .map((item) => item.trim())
      .filter(isSessionSeatId),
  );
}

export function isSessionSeat(id: ModelId): boolean {
  return sessionSeatIds().has(id);
}

function workerBase(): string | undefined {
  const raw = process.env.FUSION_WORKER_BASE?.trim();
  if (!raw) return undefined;
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return undefined;
  }
  if (!LOOPBACK.has(url.hostname) || (url.protocol !== "http:" && url.protocol !== "https:")) {
    return undefined;
  }
  return `${url.protocol}//${url.host}`;
}

/** The CLIs take one prompt per call; tool-result turns are folded into user turns. */
function councilMessages(messages: SessionMessage[]): { role: "user" | "assistant"; content: string }[] {
  const out: { role: "user" | "assistant"; content: string }[] = [];
  for (const message of messages) {
    const content = message.content?.trim();
    if (!content) continue;
    const role = message.role === "assistant" ? "assistant" : "user";
    const text = message.role === "tool" ? `Tool result: ${content}` : content;
    const last = out.at(-1);
    if (last && last.role === role) last.content = `${last.content}\n\n${text}`;
    else out.push({ role, content: text });
  }
  return out.slice(-64);
}

export async function sessionComplete(opts: {
  id: ModelId;
  model: string;
  system: string;
  messages: SessionMessage[];
  maxTokens?: number;
}): Promise<SessionReply> {
  if (!isSessionSeatId(opts.id)) {
    return { ok: false, error: `${opts.id} has no CLI session seat.` };
  }
  const base = workerBase();
  if (!base) {
    return { ok: false, error: "The CLI session worker must stay on a loopback origin." };
  }
  const messages = councilMessages(opts.messages);
  if (!messages.length) return { ok: false, error: "Nothing to send to the CLI session." };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), SESSION_TIMEOUT_MS);
  try {
    const response = await fetch(`${base}/session/complete`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        cli: SESSION_SEAT_CLI[opts.id],
        model: opts.model,
        system: opts.system.slice(0, 60_000),
        messages,
        max_output_tokens: Math.min(Math.max(opts.maxTokens ?? 4096, 64), 8192),
      }),
      signal: controller.signal,
    });
    const raw = await response.text();
    if (raw.length > MAX_RESPONSE_CHARS) {
      return { ok: false, error: "The CLI session returned an oversized reply." };
    }
    let body: Record<string, unknown> = {};
    try {
      const parsed: unknown = JSON.parse(raw);
      if (parsed && typeof parsed === "object") body = parsed as Record<string, unknown>;
    } catch {
      return { ok: false, error: `CLI session worker returned HTTP ${response.status}.` };
    }
    if (!response.ok) {
      const detail = typeof body.detail === "string" ? body.detail : `HTTP ${response.status}`;
      return { ok: false, error: `CLI session refused: ${detail}`.slice(0, 400) };
    }
    if (body.ok === true && typeof body.text === "string") {
      // The worker answers with its first seat model when the picked one is not seated on that CLI.
      return {
        ok: true,
        text: body.text,
        model: typeof body.model === "string" ? body.model : opts.model,
        cli: SESSION_SEAT_CLI[opts.id],
      };
    }
    const error = typeof body.error === "string" ? body.error : "The CLI session did not answer.";
    return { ok: false, error: error.slice(0, 400) };
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError") {
      return { ok: false, error: "The CLI session timed out." };
    }
    return { ok: false, error: "The CLI session worker is unavailable." };
  } finally {
    clearTimeout(timer);
  }
}
