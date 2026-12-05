// The steward checks' own log: one JSON line per check call in $XDG_STATE_HOME/agent-ops/steward-checks.jsonl (default ~/.local/state). It never holds a key, a token or an op:// reference.
import { appendFileSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";

export type HubStatus = "read" | "down" | "refused" | "op-failed" | "not-configured" | "unknown";
export type ConfigSource = "host" | "seeded" | "coordinator-fallback" | "missing";

export interface LogRow {
  ts: string;
  run_id: number | null;
  schedule: string | null;
  check: string;
  mode: "always" | "default";
  outcome: "wake" | "quiet" | "error";
  duration_ms: number;
  hub: HubStatus;
  config_source: ConfigSource;
  /** Burn-rate files copied from the old coordinator state folder on this call (see legacy-coordinator.ts); left out when none were. */
  state_migrated?: string[];
}

export const stateHomeOf = (env: NodeJS.ProcessEnv, home: string): string => env.XDG_STATE_HOME || join(home, ".local/state");

export function logPathOf(env: NodeJS.ProcessEnv, home: string): string {
  return join(stateHomeOf(env, home), "agent-ops", "steward-checks.jsonl");
}

/** Appends one row. A log that cannot be written never fails the check: the reason goes to stderr. */
export function appendLog(env: NodeJS.ProcessEnv, home: string, row: LogRow): void {
  const file = logPathOf(env, home);
  try {
    mkdirSync(dirname(file), { recursive: true });
    appendFileSync(file, `${JSON.stringify(row)}\n`);
  } catch (error) {
    process.stderr.write(`steward-checks: could not write the log: ${error instanceof Error ? error.message : String(error)}\n`);
  }
}
