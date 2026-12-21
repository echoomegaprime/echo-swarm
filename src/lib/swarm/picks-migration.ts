import type { Picks } from "./catalog";

/**
 * Bump when the catalog's default models move to a new generation. Browsers persist each seat's model pick, so
 * without this a seat picked before the move (GPT-5.6 Sol, Sonnet 5) keeps it forever. A saved state from an older
 * generation starts again from the catalog defaults once; picks made afterwards persist as before.
 *
 * 2026-12-04: GPT-6.2 Sol/Astra, Claude Opus 5.5/Fable 5.2, Grok 4.7, Gemini 4 Neon/Carbon/Argon/Hydrogen.
 */
export const CATALOG_GENERATION = "2026-12-04";

export interface SavedPicks {
  picks: Picks;
  catalogGeneration: string;
}

export function reconcileSavedPicks(saved: { picks?: unknown; catalogGeneration?: unknown }): SavedPicks {
  const current = saved.catalogGeneration === CATALOG_GENERATION;
  const raw = saved.picks;
  const valid = raw !== null && typeof raw === "object" && !Array.isArray(raw);
  return { picks: current && valid ? (raw as Picks) : {}, catalogGeneration: CATALOG_GENERATION };
}
