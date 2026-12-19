// The change action log. See ACTIONLOG-CONTRACT.md.
import { closeSync, mkdirSync, openSync, writeSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";

export type ActionRecord = {
  ts: string;
  action: string;
  outcome: string;
  change_id: string;
  duration_ms: number;
  [field: string]: unknown;
};

export function formatAction(record: unknown): string {
  const line = JSON.stringify(record, (key, value) => {
    if (typeof value === "number" && !Number.isFinite(value)) throw new TypeError("expected a finite number");
    if (Number.isInteger(value) && !Number.isSafeInteger(value)) throw new TypeError("expected a safe integer");
    if (["undefined", "function", "symbol"].includes(typeof value)) throw new TypeError("expected a JSON value");
    if (/[\ud800-\udfff]/u.test(key) || (typeof value === "string" && /[\ud800-\udfff]/u.test(value))) {
      throw new TypeError("expected a Unicode string");
    }
    return value;
  }) + "\n";
  const row = JSON.parse(line);
  if (!row || typeof row !== "object" || Array.isArray(row)) throw new TypeError("expected an action object");
  for (const key of ["action", "outcome", "change_id"]) {
    const value = row[key];
    if (typeof value !== "string" || !/[^\p{White_Space}\u001c-\u001f]/u.test(value)) throw new TypeError(`expected nonblank ${key}`);
  }
  const { ts, duration_ms } = row;
  if (typeof ts !== "string" || !/^(?!0000)\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)$/.test(ts)
      || !Number.isFinite(Date.parse(ts)) || new Date(ts).toISOString().slice(0, 19) !== ts.slice(0, 19)) {
    throw new TypeError("expected UTC ts");
  }
  if (typeof duration_ms !== "number" || !Number.isFinite(duration_ms) || duration_ms < 0) {
    throw new TypeError("expected finite nonnegative duration_ms");
  }
  return line;
}

export function validateAction(record: unknown): asserts record is ActionRecord {
  formatAction(record);
}

export function appendAction(record: ActionRecord, path?: string): void {
  const line = Buffer.from(formatAction(record));
  const state = process.env.XDG_STATE_HOME || join(homedir(), ".local/state");
  const target = path ?? join(state, "coordinator/actions.jsonl");
  mkdirSync(dirname(target), { recursive: true, mode: 0o700 });
  const fd = openSync(target, "a", 0o600);
  try {
    if (writeSync(fd, line) !== line.length) throw new Error("short action log write");
  } finally {
    closeSync(fd);
  }
}
