// The kept readings of a check: one JSON line per reading in a history.jsonl, 14 days of it.
import { appendFileSync, existsSync, readFileSync, writeFileSync } from "node:fs";
import type { HistoryLine } from "./burn-rate.ts";

const KEEP_MS = 14 * 24 * 3_600_000;

export function readHistory(file: string): HistoryLine[] {
  if (!existsSync(file)) return [];
  const lines: HistoryLine[] = [];
  for (const raw of readFileSync(file, "utf8").split("\n")) {
    if (raw.trim() === "") continue;
    try {
      const line = JSON.parse(raw) as Partial<HistoryLine>;
      if (typeof line.at === "string" && typeof line.account === "string" && !Number.isNaN(Date.parse(line.at))) lines.push(line as HistoryLine);
    } catch {
      // a damaged line is dropped
    }
  }
  return lines;
}

/** Adds `lines` to the file that held `earlier`. It is rewritten only when a line has aged out (the new lines are appended, so two runs at the same minute cannot drop each other's). */
export function keepHistory(file: string, earlier: readonly HistoryLine[], lines: readonly HistoryLine[], now: Date): void {
  const text = (some: readonly HistoryLine[]): string => some.map((l) => `${JSON.stringify(l)}\n`).join("");
  const fresh = earlier.filter((h) => now.getTime() - Date.parse(h.at) <= KEEP_MS);
  if (fresh.length !== earlier.length) writeFileSync(file, text(fresh));
  if (lines.length > 0) appendFileSync(file, text(lines));
}
