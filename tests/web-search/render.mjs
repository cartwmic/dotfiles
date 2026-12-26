import { execFileSync } from "node:child_process";
import { copyFileSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const source = "dot_pi/private_agent/extensions/web-search";

// Import the same tests that ship with each profile, with their rendered dependencies.
export async function runProfileTests(testFile) {
  for (const profile of ["personal", "axon-work-computer"]) {
    const dir = mkdtempSync(join(tmpdir(), "pi-search-"));
    try {
      copyFileSync(join(source, "config.ts"), join(dir, "config.ts"));
      for (const name of ["codex.ts", testFile]) {
        const input = readFileSync(join(source, name + ".tmpl"));
        const rendered = execFileSync("chezmoi", [
          "--source", process.cwd(), "--override-data", JSON.stringify({ profile }), "execute-template",
        ], { input });
        writeFileSync(join(dir, name), rendered);
      }
      await import(pathToFileURL(join(dir, testFile)).href);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  }
}
