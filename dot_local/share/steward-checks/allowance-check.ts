import { execFile } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { fromHub, fromT3, judge, needsHub } from "./allowances.ts";
import type { Allowance, Expected, Marks } from "./allowances.ts";
import { hubStatusOf } from "./burn-check.ts";
import { keepHistory, readHistory } from "./history.ts";
import { createLimitsReader } from "./limits-hub.ts";
import { opRead } from "./op-read.ts";
import { stateHomeOf } from "./steward-log.ts";
import type { HubStatus } from "./steward-log.ts";
import { loadBurnConfig } from "./token-burn-config.ts";

const T3_TIMEOUT_MS = 20_000;

function readT3(bin: string): Promise<{ text: string; why: string }> {
  return new Promise((resolve) => {
    execFile(bin, ["usage", "limits"], { timeout: T3_TIMEOUT_MS, maxBuffer: 8 * 1024 * 1024, encoding: "utf8" }, (error, stdout) => {
      const why = !error ? "" : error.killed ? "timed out" : typeof error.code === "number" ? `exit ${error.code}` : "could not be started";
      resolve({ text: stdout, why });
    });
  });
}

async function readHub(env: NodeJS.ProcessEnv, home: string, now: number): Promise<{ status: HubStatus; allowances?: Allowance[] }> {
  const { config } = loadBurnConfig(env, home);
  const { limits_hub_url: hubUrl, limits_hub_key: ref } = config ?? {};
  if (hubUrl === undefined || ref === undefined) return { status: "not-configured" };
  const outcome = await createLimitsReader({ hubUrl, opRead: () => opRead(ref, env, home) }).read();
  return { status: hubStatusOf(outcome), ...(outcome.kind === "read" ? { allowances: fromHub(outcome.accounts, now) } : {}) };
}

function readExpected(file: string): { expected: Expected; expectedSince?: number; why?: string } {
  if (!existsSync(file)) return { expected: {} };
  try {
    const all = JSON.parse(readFileSync(file, "utf8")) as Expected;
    const good = Object.values(all).every((e) => !Number.isNaN(Date.parse(e.resetsAt)) && e.keep >= 0 && e.keep < 100);
    return good ? { expected: all, expectedSince: statSync(file).mtimeMs } : { expected: {}, why: "not understood" };
  } catch {
    return { expected: {}, why: "not understood" };
  }
}

const env = process.env;
const home = env.HOME || homedir();
const reviewing = process.argv[2] === "--review";
const input = (reviewing ? { now: Date.now(), marks: {} } : JSON.parse(readFileSync(0, "utf8"))) as
  { now: number; marks: Marks; test?: boolean };
const reply = await readT3(reviewing ? join(home, ".local/bin/t3") : process.argv[process.argv.indexOf("--t3") + 1]!);
const t3 = reply.why === "" ? fromT3(reply.text) : undefined;
const hub = needsHub(t3, input.now) ? await readHub(env, home, input.now) : undefined;

const dir = join(stateHomeOf(env, home), "steward-checks", "allowances");
mkdirSync(dir, { recursive: true });
const file = join(dir, "history.jsonl");
const history = readHistory(file);
const { expected, expectedSince, why: expectedWhy } = readExpected(join(dir, "expected.json"));
const { keep, ...result } = judge({ now: input.now, t3, hub: hub?.allowances, history, marks: input.marks, expected, expectedSince, test: input.test });
if (!reviewing) keepHistory(file, history, keep, new Date(input.now));
if (reviewing) {
  const { dispatch } = await import("./job-dispatch.ts");
  console.log(await dispatch(home, dir, result.allowances, [...history, ...keep], process.argv.slice(2), input.now));
} else {
  process.stdout.write(`${JSON.stringify({ t3: t3 ? "read" : reply.why || "reply not understood", hub: hub?.status ?? "not asked", ...(expectedWhy ? { expectedResets: expectedWhy } : {}), ...result })}\n`);
}
