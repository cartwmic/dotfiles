// The weekly-limit burn-rate check: `node --experimental-strip-types burn-check.ts [--always]`. It reads one JSON object on stdin (the steward's check input) and prints one JSON object
// on stdout (`{wake, text, result, error?}`), exit 0. A stdin that is not a check input, or a throw nobody expected, prints one sentence to stderr and exits 1: the steward fails the run with it.
//
// Each run reads the Weekly (all models) window of the chosen accounts from the limits hub, keeps one history line per account in <state>/burn-rate/history.jsonl (14 days), works out the burn (burn-rate.ts)
// and writes <state>/burn-rate/latest.json. Without `--always` it wakes only for a gap whose key it has not woken for yet (<state>/burn-rate/woke.json); with `--always` it wakes with the reading.
// The chosen accounts are the config key `burn_accounts`; unset means every Claude account the hub returns. A hub that cannot be read never wakes from stale numbers.
// <state> is $XDG_STATE_HOME/steward-checks (default ~/.local/state). Every call adds one line to $XDG_STATE_HOME/agent-ops/steward-checks.jsonl (steward-log.ts).
import { appendFileSync, existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { burnRate } from "./burn-rate.ts";
import type { AccountReading, BurnResult, HistoryLine } from "./burn-rate.ts";
import { burnText } from "./burn-text.ts";
import { parseCheckInput } from "./check-input.ts";
import type { CheckInput, CheckOutput, JsonValue } from "./check-input.ts";
import { migrateBurnState } from "./legacy-coordinator.ts";
import { createLimitsReader } from "./limits-hub.ts";
import type { AccountLimits, LimitsOutcome } from "./limits-hub.ts";
import { isMainModule } from "./main-module.ts";
import { opRead } from "./op-read.ts";
import { appendLog, stateHomeOf } from "./steward-log.ts";
import type { ConfigSource, HubStatus } from "./steward-log.ts";
import { loadBurnConfig } from "./token-burn-config.ts";

const KEEP_MS = 14 * 24 * 3_600_000;

export interface BurnPorts {
  now(): Date;
  /** One read of the limits hub (`createLimitsReader(...).read`). */
  read(): Promise<LimitsOutcome>;
  /** The folder the burn-rate state lives in (history.jsonl, woke.json, latest.json). */
  burnDir: string;
  /** The config key `burn_accounts`; undefined: every Claude account the hub returns. */
  accounts: readonly string[] | undefined;
  always: boolean;
}

/** Why a read of the hub gave no accounts, in words. */
function outcomeWhy(outcome: Exclude<LimitsOutcome, { kind: "read" }>): string {
  switch (outcome.kind) {
    case "no-key":
      return "could not read the hub key";
    case "refused":
      return `the hub refused the key (HTTP ${outcome.status})`;
    case "hub-failed":
      return `the hub could not be reached (${outcome.why})`;
  }
}

/** The status the log keeps for a hub read; a refused key is its own status, not "down". */
export function hubStatusOf(outcome: LimitsOutcome): HubStatus {
  switch (outcome.kind) {
    case "read":
      return "read";
    case "no-key":
      return "op-failed";
    case "refused":
      return "refused";
    case "hub-failed":
      return "down";
  }
}

/** The all-model Weekly reading of each chosen account, or the reason it has none. */
function readingsOf(names: readonly string[], accounts: readonly AccountLimits[]): AccountReading[] {
  return names.map((name): AccountReading => {
    // Two accounts can share a name across providers; a Claude one is taken first.
    const found = accounts.filter((a) => a.name === name).sort((a, b) => Number(b.provider === "claude") - Number(a.provider === "claude"))[0];
    if (found === undefined) return { name, failure: "not returned by the hub" };
    if (found.failure !== null) return { name, failure: found.failure };
    const weekly = found.windows.find((w) => w.label === "Weekly");
    return weekly === undefined ? { name, failure: "the reply has no Weekly window" } : { name, usedPercent: weekly.usedPercent, resetsAt: weekly.resetsAt };
  });
}

function readHistory(file: string): HistoryLine[] {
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

function writeJson(path: string, value: unknown): void {
  const temp = `${path}.tmp-${process.pid}`;
  writeFileSync(temp, `${JSON.stringify(value)}\n`);
  renameSync(temp, path);
}

/** Runs one check against the ports and returns what it prints, with the status of the hub read (for the log). */
export async function runBurnCheck(ports: BurnPorts): Promise<{ output: CheckOutput; hubStatus: HubStatus }> {
  const now = ports.now();
  mkdirSync(ports.burnDir, { recursive: true });
  const historyFile = join(ports.burnDir, "history.jsonl");

  const outcome = await ports.read();
  const hubWhy = outcome.kind === "read" ? undefined : outcomeWhy(outcome);
  const available = outcome.kind === "read" ? outcome.accounts : [];
  const names = ports.accounts ?? available.filter((a) => a.provider === "claude").map((a) => a.name);
  const readings = readingsOf(names, available);

  // History is what was kept before this run; this run's own readings are the current ones.
  const earlier = readHistory(historyFile);
  const result: BurnResult = burnRate({ now, accounts: names, readings, history: earlier });

  // Keep 14 days: rewrite only when a line has aged out (the new lines are appended, so two runs at the same minute cannot drop each other's).
  const fresh = earlier.filter((h) => now.getTime() - Date.parse(h.at) <= KEEP_MS);
  if (fresh.length !== earlier.length) writeFileSync(historyFile, fresh.map((h) => `${JSON.stringify(h)}\n`).join(""));
  // A hub that could not be read gave no reading to keep.
  if (hubWhy === undefined) {
    const lines = readings.map((r): HistoryLine => (r.failure !== undefined ? { at: now.toISOString(), account: r.name, failure: r.failure } : { at: now.toISOString(), account: r.name, usedPercent: r.usedPercent, resetsAt: r.resetsAt }));
    if (lines.length > 0) appendFileSync(historyFile, lines.map((l) => `${JSON.stringify(l)}\n`).join(""));
  }

  const wokeFile = join(ports.burnDir, "woke.json");
  let lastKey: string | null = null;
  try {
    lastKey = (JSON.parse(readFileSync(wokeFile, "utf8")) as { key?: string }).key ?? null;
  } catch {
    // no earlier wake
  }
  const newGap = result.key !== null && result.key !== lastKey;
  const wake = ports.always || newGap;
  if (result.key !== null && wake) writeJson(wokeFile, { key: result.key, at: now.toISOString() });

  const body = wake ? burnText(result, { mode: ports.always && !newGap ? "daily" : "gap" }) : "";
  const text = hubWhy !== undefined && wake ? `The limits hub could not be read: ${hubWhy}. There is no new reading, and nothing is projected from old numbers.\n\n${body}` : body;

  const full = { ...result, mode: ports.always ? "always" : "gap-only", woke: wake, hub: hubWhy === undefined ? "read" : hubWhy };
  writeJson(join(ports.burnDir, "latest.json"), full);
  return { output: { wake, text, result: full as unknown as JsonValue }, hubStatus: hubStatusOf(outcome) };
}

/** Reads stdin, runs the check, prints the output. Returns the exit code. */
export async function main(argv: readonly string[] = process.argv.slice(2), env: NodeJS.ProcessEnv = process.env, input?: string): Promise<number> {
  const started = Date.now();
  const home = env.HOME || homedir();
  const always = argv.includes("--always");
  let check: CheckInput | undefined;
  let source: ConfigSource = "missing";
  let hub: HubStatus = "unknown";
  let migrated: string[] = [];
  const log = (outcome: "wake" | "quiet" | "error"): void =>
    appendLog(env, home, {
      ts: new Date().toISOString(),
      run_id: check?.run.id ?? null,
      schedule: check?.schedule ?? null,
      check: "burn",
      mode: always ? "always" : "default",
      outcome,
      duration_ms: Date.now() - started,
      hub,
      config_source: source,
      ...(migrated.length > 0 ? { state_migrated: migrated } : {}),
    });
  try {
    const text = input ?? (await readStdin());
    try {
      check = parseCheckInput(text);
    } catch (error) {
      process.stderr.write(`burn check: ${error instanceof Error ? error.message : String(error)}\n`);
      log("error");
      return 1;
    }
    const loaded = loadBurnConfig(env, home);
    source = loaded.source;
    const config = loaded.config;
    if (loaded.error !== undefined || config === undefined || config.limits_hub_url === undefined || config.limits_hub_key === undefined) {
      hub = "not-configured";
      const error = loaded.error ?? "burn: limits_hub_url or limits_hub_key is not set in token-burn.json";
      process.stdout.write(`${JSON.stringify({ wake: false, text: "", result: { hub: "not configured" }, error } satisfies CheckOutput)}\n`);
      log("error");
      return 0;
    }
    const burnDir = join(stateHomeOf(env, home), "steward-checks", "burn-rate");
    migrated = migrateBurnState(env, home, burnDir); // FALLBACK-REMOVE
    const ref = config.limits_hub_key;
    const reader = createLimitsReader({ hubUrl: config.limits_hub_url, opRead: () => opRead(ref, env, home) });
    const { output, hubStatus } = await runBurnCheck({ now: () => new Date(), read: () => reader.read(), burnDir, accounts: config.burn_accounts, always });
    hub = hubStatus;
    process.stdout.write(`${JSON.stringify(output)}\n`);
    log(output.wake ? "wake" : "quiet");
    return 0;
  } catch (error) {
    process.stderr.write(`burn check: ${error instanceof Error ? error.message : String(error)}\n`);
    log("error");
    return 1;
  }
}

async function readStdin(): Promise<string> {
  const chunks: Buffer[] = [];
  for await (const chunk of process.stdin) chunks.push(chunk as Buffer);
  return Buffer.concat(chunks).toString("utf8");
}

if (isMainModule(import.meta.url)) void main().then((code) => { process.exitCode = code; });
