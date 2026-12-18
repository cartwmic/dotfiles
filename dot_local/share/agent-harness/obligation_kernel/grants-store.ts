// Shared obl-grants store initialization and locked JSONL append helpers (AGENT-441).
// Written with `export function` and `export type` only so tests/t3-workflows/ts_loader.js loads it directly.
import { closeSync, constants, fsyncSync, lstatSync, mkdirSync, openSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const GRANT_HISTORIES = ["revocations.jsonl", "holds.jsonl", "consumed-messages.jsonl"] as const;

function isPlainObj(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function isPreGrantDecisionDir(dirPath: string): boolean {
  let names: string[];
  try {
    names = readdirSync(dirPath);
  } catch {
    return false;
  }
  if (names.length === 0) return false;
  for (const name of names) {
    const p = join(dirPath, name);
    const st = name.endsWith(".json") ? lstatSync(p, { throwIfNoEntry: false }) : undefined;
    if (!st || !st.isFile()) return false;
    let doc: unknown;
    try {
      doc = JSON.parse(readFileSync(p, "utf8"));
    } catch {
      return false;
    }
    if (!isPlainObj(doc) || doc.schema !== 1 || (doc.path !== "human-only" && doc.path !== "blocked")) return false;
    if (doc.grantId != null || doc.grantDigest != null || doc.authorizedAtUtc != null) return false;
    const rc = doc.refusalContext;
    if (
      rc !== undefined &&
      (!isPlainObj(rc) || rc.termsAvailable !== false || rc.grantId !== null || rc.grantDigest !== null || rc.terms !== null)
    ) {
      return false;
    }
  }
  return true;
}

/**
 * Validate or safely bootstrap `obl-grants` store layout under an exclusive `obl-grants/lock`.
 * Supports fresh state, legitimate pre-grant human-only/blocked `decisions/` records, and valid legacy histories
 * (all three histories present without `initialized`), while failing closed on missing histories after initialization.
 */
export function ensureGrantsStoreLocked(gDir: string, bootstrap: boolean): { ok: true } | { ok: false; reason: string } {
  const dirStat = lstatSync(gDir, { throwIfNoEntry: false });
  if (dirStat !== undefined && !dirStat.isDirectory()) return { ok: false, reason: "grant-store-corrupt" };
  const missing: string[] = [];
  for (const name of GRANT_HISTORIES) {
    const st = lstatSync(join(gDir, name), { throwIfNoEntry: false });
    if (st === undefined) missing.push(name);
    else if (!st.isFile()) return { ok: false, reason: "grant-store-corrupt" };
  }
  if (missing.length === 0) {
    if (bootstrap) {
      for (const sub of ["captures", "grants", "decisions"]) {
        const subPath = join(gDir, sub);
        const st = lstatSync(subPath, { throwIfNoEntry: false });
        if (st !== undefined && !st.isDirectory()) return { ok: false, reason: "grant-store-corrupt" };
        if (st === undefined) mkdirSync(subPath, { recursive: true, mode: 0o700 });
      }
    }
    return { ok: true };
  }
  if (missing.length < GRANT_HISTORIES.length) {
    const r =
      missing[0] === "revocations.jsonl"
        ? "revocation-history-missing"
        : missing[0] === "holds.jsonl"
          ? "holds-history-missing"
          : "consumed-messages-missing";
    return { ok: false, reason: missing.length === 1 ? r : "grant-history-missing" };
  }
  if (dirStat !== undefined) {
    for (const ent of readdirSync(gDir, { withFileTypes: true })) {
      if (ent.name === "lock") {
        if (!ent.isFile()) return { ok: false, reason: "grant-store-corrupt" };
      } else if (!(ent.name === "decisions" && ent.isDirectory() && isPreGrantDecisionDir(join(gDir, "decisions")))) {
        return { ok: false, reason: "grant-history-missing" };
      }
    }
  }
  if (!bootstrap) return { ok: true };
  mkdirSync(gDir, { recursive: true, mode: 0o700 });
  for (const sub of ["captures", "grants", "decisions"]) {
    mkdirSync(join(gDir, sub), { recursive: true, mode: 0o700 });
  }
  writeFileSync(join(gDir, "initialized"), "1\n", { flag: "wx", mode: 0o600 });
  for (const name of GRANT_HISTORIES) {
    writeFileSync(join(gDir, name), "", { flag: "wx", mode: 0o600 });
  }
  return { ok: true };
}

/** Append one JSONL record to an already-existing regular history file under lock (no O_CREAT, no symlinks). */
export function appendJsonlLocked(filePath: string, entry: unknown): void {
  const fd = openSync(filePath, constants.O_APPEND | constants.O_WRONLY | constants.O_NOFOLLOW, 0o600);
  try {
    writeFileSync(fd, JSON.stringify(entry) + "\n");
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}
