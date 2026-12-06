// Reads seats/bars.json, the machine-readable bar table that `change` and `merge-gate` take a repo's bar from. The prose table in profile-personal.md is rendered from this file
// (scripts/render-bar-table.py); the bar is never taken from a caller's payload. Personal profile only, like the workflows that import it. BARS_PATH points the reader at another file (tests do).
//
// Pure helpers plus one file read, written so tests/t3-workflows/ts_loader.js can load them: every export is `export function`, and nothing imports another harness file.
// The one command it needs (`git remote get-url origin`) is run through a runner the caller passes in (intent-check.ts `runCommand`).
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

export interface BarRow {
  remotes: string[];
  bar: "personal" | "shared";
}
export interface Bars {
  version: number;
  rows: BarRow[];
}
export interface BarRunner {
  (bin: string, args: string[], opts: { timeout: number }): Promise<{ code: number | null; stdout: string; stderr: string }>;
}

export function barsPath(): string {
  return process.env.BARS_PATH || path.join(os.homedir(), ".local/share/agent-harness/seats/bars.json");
}

// Throws with a plain reason when the file is missing or wrong. Callers fail closed on it (`config-failed`).
export function loadBars(): Bars {
  const file = barsPath();
  let raw: any;
  try {
    raw = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (err) {
    throw new Error(`cannot read bars ${file}: ${String((err as Error).message ?? err)}`);
  }
  if (!raw || typeof raw !== "object" || typeof raw.version !== "number") throw new Error("bars.json needs a numeric version");
  if (!Array.isArray(raw.rows) || raw.rows.length === 0) throw new Error("bars.json rows must list at least one row");
  raw.rows.forEach((row: any, i: number) => {
    if (!row || typeof row !== "object") throw new Error(`rows[${i}] must be an object`);
    if (!Array.isArray(row.remotes) || row.remotes.length === 0 || !row.remotes.every((r: unknown) => typeof r === "string" && r.trim().length > 0)) {
      throw new Error(`rows[${i}].remotes must list at least one non-empty remote pattern`);
    }
    if (row.bar !== "personal" && row.bar !== "shared") throw new Error(`rows[${i}].bar must be "personal" or "shared"`);
  });
  return { version: raw.version, rows: raw.rows.map((r: any) => ({ remotes: r.remotes.map((x: string) => x.trim()), bar: r.bar })) };
}

// One spelling for every way git writes a remote, so a pattern matches however the clone was made. The same steps, in the same order, as scripts/render-bar-table.py.
//   1. strip https://, http:// or ssh://; 2. strip a leading `user@`; 3. with a scheme, strip `:port` after the host, else turn SCP form `host:path` into `host/path`;
//   4. strip a trailing `/`, then `.git`, then `/` again; 5. lowercase the host.
export function normalizeRemote(remote: string): string {
  let r = String(remote ?? "").trim();
  const scheme = /^(https?|ssh):\/\//i.test(r);
  r = r.replace(/^(https?|ssh):\/\//i, "");
  r = r.replace(/^[^/@]+@/, "");
  if (scheme) r = r.replace(/^([^/:]+):\d+(?=\/|$)/, "$1");
  else r = r.replace(/^([^/:]+):([^/].*)$/, "$1/$2");
  r = r.replace(/\/+$/, "");
  r = r.replace(/\.git$/, "");
  r = r.replace(/\/+$/, "");
  const slash = r.indexOf("/");
  return slash < 0 ? r.toLowerCase() : r.slice(0, slash).toLowerCase() + r.slice(slash);
}

function globToRegExp(pattern: string): RegExp {
  const body = pattern.split("*").map((part) => part.replace(/[.+?^${}()|[\]\\]/g, "\\$&")).join(".*");
  return new RegExp(`^${body}$`);
}

/** The bar of `remote`: the first row with a matching pattern wins. `null` when no row matches (the caller fails closed). */
export function resolveBar(bars: Bars, remote: string): "personal" | "shared" | null {
  const norm = normalizeRemote(remote);
  if (!norm) return null;
  for (const row of bars.rows) {
    for (const pattern of row.remotes) {
      if (globToRegExp(normalizeRemote(pattern)).test(norm)) return row.bar;
    }
  }
  return null;
}

/** `owner/repo`, the last two path segments of a remote: what a `Bar:` line names. */
export function repoSlug(remote: string): string {
  const parts = normalizeRemote(remote).split("/").filter(Boolean);
  return parts.length >= 3 ? parts.slice(-2).join("/") : parts.slice(1).join("/") || parts.join("/");
}

/** The remote a PR URL (`https://github.com/<owner>/<repo>/pull/<n>`) belongs to, as `github.com/<owner>/<repo>`; "" when it is not one. */
export function remoteOfPrUrl(url: string): string {
  const m = /^https:\/\/github\.com\/([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+)\/pull\/\d+/.exec(String(url ?? ""));
  return m ? `github.com/${m[1]}/${m[2]}` : "";
}

/** `git -C <dir> remote get-url origin`, through the caller's runner. Never throws: a failure comes back as ok:false and a short reason. */
export function remoteOfRepo(dir: string, run: BarRunner): Promise<{ ok: boolean; remote: string; detail: string }> {
  return (async () => {
    try {
      const res = await run("git", ["-C", dir, "remote", "get-url", "origin"], { timeout: 15_000 });
      if (res.code === null) return { ok: false, remote: "", detail: "could not run git" };
      const remote = res.stdout.trim();
      if (res.code !== 0 || !remote) return { ok: false, remote: "", detail: "no origin remote" };
      return { ok: true, remote, detail: "" };
    } catch (err) {
      return { ok: false, remote: "", detail: String((err as Error)?.message ?? err).slice(0, 120) };
    }
  })();
}
