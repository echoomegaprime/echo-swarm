import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import test from "node:test";

const cwd = fileURLToPath(new URL("../", import.meta.url));

test("CertForge critical journey accepts the current provenance and vendored bytes", () => {
  const result = spawnSync("python3", ["-B", "scripts/certforge_journey.py"], {
    cwd,
    encoding: "utf8",
    timeout: 10_000,
  });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /ECHO_SWARM_CRITICAL_JOURNEY_OK/);
});

const verifyMutatedProvenance = `
import json, runpy, sys
from pathlib import Path
journey = runpy.run_path('scripts/certforge_journey.py')
provenance = json.loads(Path('systems/maximalist_reconstructed_core/SOURCE_PROVENANCE.json').read_text())
target, field, value = json.loads(sys.argv[1])
(provenance['artifact'] if target == 'artifact' else provenance)[field] = value
journey['validate_portable_core'](provenance)
`;

for (const [label, mutation, message] of [
  ["old core version", ["root", "version", "0.5.3"], "portable core version drifted"],
  ["wrong source SHA", ["root", "source_revision", "0".repeat(40)], "portable core source revision drifted"],
  ["wrong artifact length", ["artifact", "bytes", 1], "portable core artifact length does not match provenance"],
  ["wrong artifact hash", ["artifact", "sha256", "0".repeat(64)], "portable core artifact hash does not match provenance"],
]) {
  test(`CertForge core verifier rejects ${label}`, () => {
    const result = spawnSync("python3", ["-B", "-c", verifyMutatedProvenance, JSON.stringify(mutation)], {
      cwd,
      encoding: "utf8",
      timeout: 10_000,
    });
    assert.equal(result.status, 1);
    assert.ok(result.stderr.includes(message), result.stderr);
  });
}
