// Reads the weekly and monthly allowances T3 shows and says which need a warning: `node --experimental-strip-types allowance-check.ts --t3 <t3 command>`.
// The watchdog runs it every ten minutes (workflow_clients/allowance-warning.ts). A separate --automatic pass delivers a marked brief. The ordinary check gets the marks on stdin (`{now, marks, test?}`) and prints
// `{t3, hub, allowances, notices, marks, paceChanges, ended}` as one JSON line. The rules are in allowances.ts.
// The readings are kept in $XDG_STATE_HOME/steward-checks/allowances/history.jsonl (default ~/.local/state), without account names. Beside it, expected.json may name a reset that comes earlier than the account shows (docs/allowance-warning.md).
import { execFile } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, renameSync, statSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { announcedReset, codexReset, fromHub, fromT3, judge, needsHub, refillSince, validAnnouncement } from "./allowances.ts";
import type { Announcement, Allowance, Expected, Marks } from "./allowances.ts";
import { hubStatusOf } from "./burn-check.ts";
import { keepHistory, readHistory } from "./history.ts";
import { createLimitsReader } from "./limits-hub.ts";
import { opRead } from "./op-read.ts";
import { stateHomeOf } from "./steward-log.ts";
import type { HubStatus } from "./steward-log.ts";
import { loadBurnConfig } from "./token-burn-config.ts";

const T3_TIMEOUT_MS = 20_000;

/** What T3 printed, or why there is nothing. The reason holds none of T3's own words: they can name an account. */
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

/** The expected resets. A file that cannot be understood is said on the log row and changes nothing else. */
function readExpected(file: string): { expected: Expected; expectedSince?: number; why?: string } {
  if (!existsSync(file)) return { expected: {} };
  try {
    const raw = JSON.parse(readFileSync(file, "utf8"));
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return { expected: {}, why: "not understood" };
    const expected: Expected = {};
    let bad = false;
    for (const [provider, entry] of Object.entries(raw as Record<string, unknown>)) {
      const e = entry as { resetsAt?: unknown; keep?: unknown } | null;
      const resetsAt = e?.resetsAt;
      const keep = e?.keep;
      let valid = false;
      try {
        if (typeof resetsAt === "string" && /^\d{4}-\d{2}-\d{2}T/.test(resetsAt) && Number.isFinite(Date.parse(resetsAt)) &&
            typeof keep === "number" && Number.isFinite(keep) && keep >= 0 && keep < 100) {
          const day = resetsAt.slice(0, 10);
          const d = new Date(day + "T00:00:00Z");
          valid = Number.isFinite(d.getTime()) && d.toISOString().slice(0, 10) === day;
        }
      } catch {
        valid = false;
      }
      if (valid) expected[provider] = { resetsAt: resetsAt as string, keep: keep as number };
      else bad = true;
    }
    return {
      expected,
      ...(Object.keys(expected).length ? { expectedSince: statSync(file).mtimeMs } : {}),
      ...(bad ? { why: "not understood" } : {}),
    };
  } catch {
    return { expected: {}, why: "not understood" };
  }
}

async function readSite(url: string, parse: typeof announcedReset, now: number) {
  try {
    const response = await fetch(url, {
      redirect: "error", credentials: "omit", signal: AbortSignal.timeout(5_000),
    });
    if (!response.ok) return { status: "unavailable" };
    const feed = await response.json();
    const post = parse(feed, now);
    return { status: post ? "read" : "no new deadline", post };
  } catch (error) {
    return { status: error instanceof SyntaxError ? "invalid reply" : "unavailable" };
  }
}

async function readAnnouncement(dir: string, now: number, refresh: boolean) {
  const file = join(dir, "announced.json");
  let saved: Announcement | undefined;
  if (existsSync(file)) {
    try {
      const a = JSON.parse(readFileSync(file, "utf8"));
      if (validAnnouncement(a, now)) saved = a;
    } catch { /* A broken cache does not block a new reading. */ }
  }
  if (!refresh) return { saved, status: "cached" };
  const [beacon, resets] = await Promise.all([
    readSite(process.env.RESET_BEACON_URL ?? "https://resetbeacon.com/api/history", announcedReset, now),
    readSite(process.env.CODEX_RESETS_URL ?? "https://codex-resets.com/api/resets", codexReset, now),
  ]);
  const sources = { beacon: beacon.status, resets: resets.status };
  const useSecond = resets.post && (!beacon.post || resets.post.announcedAt > beacon.post.announcedAt);
  const post = useSecond ? resets.post : beacon.post;
  if (!post) return { saved, sources, status: "no new deadline" };
  if (saved && saved.announcedAt >= post.announcedAt) return { saved, sources, status: "cached" };
  const source = useSecond ? "codex-resets" : "resetbeacon";
  try {
    const tmp = file + "." + process.pid;
    writeFileSync(tmp, JSON.stringify({ ...post, sinceMs: refillSince(post) }) + "\n", { mode: 0o600 });
    renameSync(tmp, file);
    return { saved: post, sources, source, status: "read" };
  } catch {
    return { saved, sources, source, status: "cannot save" };
  }
}

const env = process.env;
const home = env.HOME || homedir();
const automatic = process.argv[2] === "--automatic";
const starting = automatic || ["--start","--player","--review"].includes(process.argv[2] ?? "");
const input = (starting ? { now: Date.now(), marks: {} } : JSON.parse(readFileSync(0,"utf8"))) as
  { now: number; marks: Marks; test?: boolean; balance?: boolean };
const reply = await readT3(starting ? join(home, ".local/bin/t3") : process.argv[process.argv.indexOf("--t3") + 1]!);
const t3 = reply.why === "" ? fromT3(reply.text) : undefined;
const hub = needsHub(t3, input.now) ? await readHub(env, home, input.now) : undefined;

const dir = join(stateHomeOf(env, home), "steward-checks", "allowances");
mkdirSync(dir, { recursive: true });
const file = join(dir, "history.jsonl");
const history = readHistory(file);
const announcement = await readAnnouncement(dir, input.now, !!input.balance && !input.test);
const { expected, expectedSince, why: expectedWhy } = readExpected(join(dir, "expected.json"));
const { keep, ...result } = judge({ now: input.now, t3, hub: hub?.allowances, history, marks: input.marks, expected, expectedSince, announcement: announcement.saved, test: input.test });
if (!starting) keepHistory(file, history, keep, new Date(input.now));
let balance: string | undefined;
if (starting || (input.balance && !input.test && existsSync(join(home, ".t3/userdata/statev2.sqlite")))) {
  try {
    const {dispatch} = await import("./job-dispatch.ts");
    async function refresh() {
      const latest = await readT3(join(home, ".local/bin/t3"));
      const now = Date.now();
      const t3 = latest.why === "" ? fromT3(latest.text) : undefined;
      const hub = needsHub(t3, now) ? await readHub(env, home, now) : undefined;
      return judge({ now, t3, hub: hub?.allowances, history: readHistory(file), marks: {},
        ...readExpected(join(dir, "expected.json")), announcement: announcement.saved }).allowances;
    }
    balance = await dispatch(home, dir, result.allowances, [...history,...keep], starting && !automatic ? process.argv.slice(2) : [], input.now, automatic ? refresh : undefined);
  } catch (err) {
    if (automatic) {
      console.error((err as Error).message);
      process.exit(1);
    }
    if (starting) throw err;
    balance = "Balance unavailable: " + (err as Error).message.slice(0,160);
  }
}
if (starting) console.log(balance);
else process.stdout.write(`${JSON.stringify({ announcement, t3: t3 ? "read" : reply.why || "reply not understood", hub: hub?.status ?? "not asked", ...(expectedWhy ? { expectedResets: expectedWhy } : {}), ...result, balance })}\n`);
