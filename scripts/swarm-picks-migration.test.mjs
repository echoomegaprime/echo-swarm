import assert from "node:assert/strict";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { createServer as createViteServer } from "vite";

// Commander 2026-12-05: "u dint see astras fable etc in there". Seat model picks persist per browser, so a browser
// that picked GPT-5.6 Sol or Sonnet 5 kept them after the catalog moved to GPT-6.2, Opus 5.5 and Grok 4.7. A new
// catalog generation resets saved picks once to the catalog defaults; picks made after that persist as before.

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");

async function loadModule(t) {
  const vite = await createViteServer({ root, logLevel: "silent", server: { middlewareMode: true } });
  t.after(() => vite.close());
  return vite.ssrLoadModule("/src/lib/swarm/picks-migration.ts");
}

test("picks saved under an older catalog generation reset to the catalog defaults", async (t) => {
  const { CATALOG_GENERATION, reconcileSavedPicks } = await loadModule(t);
  const stale = reconcileSavedPicks({ picks: { gpt: "gpt-5.6-sol", claude: "anthropic/claude-sonnet-5" } });
  assert.deepEqual(stale, { picks: {}, catalogGeneration: CATALOG_GENERATION });
  const older = reconcileSavedPicks({ picks: { grok: "grok-4.3" }, catalogGeneration: "2026-09-01" });
  assert.deepEqual(older.picks, {});
});

test("picks saved under the current generation are kept", async (t) => {
  const { CATALOG_GENERATION, reconcileSavedPicks } = await loadModule(t);
  const kept = reconcileSavedPicks({ picks: { gpt: "gpt-6.2-astra" }, catalogGeneration: CATALOG_GENERATION });
  assert.deepEqual(kept, { picks: { gpt: "gpt-6.2-astra" }, catalogGeneration: CATALOG_GENERATION });
});

test("malformed saved picks become empty", async (t) => {
  const { CATALOG_GENERATION, reconcileSavedPicks } = await loadModule(t);
  for (const picks of [null, "gpt-6.2-sol", ["gpt"], 5]) {
    assert.deepEqual(reconcileSavedPicks({ picks, catalogGeneration: CATALOG_GENERATION }).picks, {});
  }
});
