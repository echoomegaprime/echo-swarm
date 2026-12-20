import assert from "node:assert/strict";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { createServer as createViteServer } from "vite";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");

async function launch() {
  try {
    const { chromium } = await import("playwright");
    return await chromium.launch();
  } catch {
    return null;
  }
}

const convene = {
  structuredContent: {
    ok: true,
    purpose: "review",
    mode: "debate",
    turns: [
      {
        modelId: "gpt",
        model: "gpt-6.3",
        content: "GPT says retry once.",
        phase: "opening",
        usage: { totalTokens: 120 },
      },
      { modelId: "grok", content: "", error: "grok lane failed: upstream 502", phase: "opening" },
      {
        modelId: "claude",
        content: '<img src=x onerror="window.__xss=1"> Claude rebuttal',
        phase: "rebuttal",
      },
    ],
    insights: [
      { title: "Decision: ship the stall guard", body: "Two of three agree.", from: "gpt" },
    ],
    skipped: [{ modelId: "deepseek", reason: "panel lane defect" }],
  },
  content: [{ type: "text", text: "# Swarm Collaboration" }],
};
const maximalist = {
  structuredContent: {
    ok: true,
    operation: "result",
    run_id: "run_view_test",
    phase: "done",
    done: true,
    result: {
      run_id: "run_view_test",
      answer: "Fused answer: keep the guard, add a lag monitor.",
      confidence: 0.82,
      major_findings: [
        {
          claim: "Stall guard can hide a real outage",
          model: "grok-4.7",
          role: "skeptic",
          confidence: 0.7,
          verified: true,
        },
        {
          claim: "Add event-loop lag tagging",
          model: "muse-wonder-1.0",
          role: "builder",
          confidence: 0.9,
        },
      ],
      dissent: [
        {
          claim: "Retry doubles load during storms",
          dissenting_seats: ["seat-7"],
          majority_position: "One retry is fine",
          vindicated: null,
        },
      ],
      unresolved: ["How long a stall may last before paging"],
      models_used: ["grok-4.7", "muse-wonder-1.0", "gpt-6.3"],
      provenance: { profile: "MAXIMALIST_RECONSTRUCTED" },
    },
  },
};
const pending = {
  structuredContent: {
    ok: true,
    operation: "result",
    run_id: "run_view_test",
    phase: "first_pass",
    done: false,
  },
};
const trinity = {
  structuredContent: {
    ok: true,
    operation: "trinity_decide",
    answer: "Decision: approve with conditions.",
    voices: [
      { voice: "Sage", output: "Approve." },
      { voice: "Skeptic", output: "Only with a cap." },
      { voice: "Builder", output: "Ship it." },
    ],
    decision: { final: "approve", votes: { approve: 2, conditional: 1 } },
  },
};

test("council view draws every model, fused result and Trinity voice without running model text", async (t) => {
  const browser = await launch();
  if (!browser) {
    t.skip("Playwright browser not installed");
    return;
  }
  t.after(() => browser.close());
  const vite = await createViteServer({
    root,
    logLevel: "silent",
    server: { middlewareMode: true },
  });
  t.after(() => vite.close());
  const { COUNCIL_VIEW_HTML } = await vite.ssrLoadModule("/src/lib/swarm/mcp-ui-view.ts");
  const page = await browser.newPage();
  await page.setContent(COUNCIL_VIEW_HTML);
  const text = () => page.locator("#app").innerText();

  // The real host path: a tool-result notification.
  await page.evaluate(
    (result) =>
      window.postMessage(
        { jsonrpc: "2.0", method: "ui/notifications/tool-result", params: result },
        "*",
      ),
    convene,
  );
  await page.waitForFunction(() => document.body.innerText.includes("Swarm council"));
  let shown = await text();
  for (const expected of [
    "gpt-6.3",
    "GPT says retry once.",
    "grok lane failed: upstream 502",
    "Claude rebuttal",
    "Decision: ship the stall guard",
    "deepseek",
    "panel lane defect",
    "2 contributed",
    "2 failed or skipped",
    "rebuttal",
  ]) {
    assert(
      shown.includes(expected) || (await page.content()).includes(expected),
      `council view missing: ${expected}`,
    );
  }
  assert.equal(
    await page.evaluate(() => window.__xss),
    undefined,
    "model output must never run as HTML",
  );
  assert.equal(await page.locator("#app img").count(), 0);

  await page.evaluate(
    (r) => window.__echoSwarmView.render(r, "swarm_maximalist_result"),
    maximalist,
  );
  shown = await text();
  for (const expected of [
    "Maximalist fusion",
    "Fused answer: keep the guard",
    "confidence 82%",
    "grok-4.7",
    "muse-wonder-1.0",
    "Stall guard can hide a real outage",
    "verified",
    "Retry doubles load during storms",
    "seat-7",
    "How long a stall may last",
    "3 models",
  ]) {
    assert(shown.includes(expected), `maximalist view missing: ${expected}`);
  }

  await page.evaluate((r) => window.__echoSwarmView.render(r, "swarm_maximalist_result"), pending);
  shown = await text();
  assert(shown.includes("phase: first_pass"));
  assert.equal(await page.getByRole("button", { name: "Check again" }).count(), 1);

  await page.evaluate(
    (r) => window.__echoSwarmView.render(r, "swarm_brain_trinity_decide"),
    trinity,
  );
  shown = await text();
  for (const expected of [
    "Trinity",
    "Decision: approve with conditions.",
    "Sage",
    "Skeptic",
    "Only with a cap.",
    "Builder",
  ]) {
    assert(shown.includes(expected), `trinity view missing: ${expected}`);
  }
});
