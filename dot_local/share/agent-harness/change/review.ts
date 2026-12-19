import type { Intent } from "./intent.ts";
import type { Hunk } from "./units.ts";

export type Row = { key: string; hunks: string[]; reason: string; verdict: "pass" | "fail" };
export type Flag = { id: string; hunks: string[] };
export type Ruling = { id: string; ruling: "confirmed-new" | "duplicate" | "dismissed"; reason: string };

export function requiredRows(intent: Intent): string[] {
  return [
    ...intent.lines.map((_, i) => "intent-" + (i + 1)),
    ...intent.exclusions.map((_, i) => "exclusion-" + (i + 1)),
    "extras",
    ...Array.from({ length: 16 }, (_, i) => "principle-" + (i + 1)),
  ];
}

function family(model: string): string {
  const name = model?.toLowerCase().split("/").pop() ?? "";
  if (/^(gpt|o\d|codex)/.test(name)) return "openai";
  if (/^(claude|opus|sonnet|haiku)/.test(name)) return "anthropic";
  if (/^gemini/.test(name)) return "google";
  throw Error("Unknown model family. Record the full builder and reviewer model IDs.");
}

export function independent(builder: string, observed: string): boolean {
  return family(builder) !== family(observed);
}

// Antigravity reports the selected effort as a suffix on Gemini model IDs.
export function matchesExecution(model: string, executed: string): boolean {
  return !!executed && (model === executed ||
    (model.startsWith("gemini-") && model === executed.replace(/-(low|medium|high)$/, "")));
}

function consume(pending: Set<string>, key: string) {
  if (!pending.delete(key)) throw Error("Unknown or duplicate review row " + key);
}

function complete(pending: Set<string>, kind: string) {
  if (pending.size) throw Error("Missing " + kind + " " + [...pending].join(", "));
}

// Validate structure even for a failed review. A failing verdict is never
// treated as a missing ledger, and a cited extra always blocks sign-off.
export function validateLedger(intent: Intent, units: Hunk[], rows: Row[]): string[] {
  const pending = new Set(requiredRows(intent));
  const known = new Set(units.map(h => h.id));
  const uncovered = new Set(known);
  const failed: string[] = [];
  if (!Array.isArray(rows) || !known.size) throw Error("Expected ledger and hunks");
  for (const row of rows) {
    consume(pending, row.key);
    if (!Array.isArray(row.hunks) || typeof row.reason !== "string" || (!row.hunks.length && !row.reason.trim())) {
      throw Error("Cite a hunk or give a reason for " + row.key);
    }
    for (const id of row.hunks) {
      if (!known.has(id)) throw Error("Unknown hunk " + id);
      uncovered.delete(id);
    }
    if (!["pass", "fail"].includes(row.verdict)) throw Error("Missing verdict " + row.key);
    if (row.verdict === "fail" || (row.key === "extras" && row.hunks.length)) failed.push(row.key);
  }
  complete(pending, "row");
  complete(uncovered, "hunk");
  return failed;
}

export function validateRulings(flags: Flag[], rulings: Ruling[]): void {
  const pending = new Set(flags.map(flag => flag.id));
  for (const { id, ruling, reason } of rulings) {
    consume(pending, id);
    if (!["confirmed-new", "duplicate", "dismissed"].includes(ruling) || typeof reason !== "string" || !reason.trim()) {
      throw Error("Give a ruling and reason for " + id);
    }
  }
  complete(pending, "ruling");
}
