// The watchdog's warning before an allowance runs out (docs/allowance-warning.md). Once an hour, on the owner's computer only, it runs steward-checks/allowance-check.ts, which reads the numbers and decides.
// This part sends what the check asks for to Main and the Coordinator, remembers what was sent, and logs one row with every reading. Whatever goes wrong is on that row and never reaches the rest of the watchdog.
// Off: STEWARD_WATCHDOG_ALLOWANCES=0 in watchdog.env, read at every scan.
import * as fs from "node:fs";
import { readThreadId } from "./ask-owner.ts";
import { stewardHostname, isEnvSwitchOff } from "./schedule-approval.ts";
import { appendWorkflowLog, lastLineOf, runStewardCheck, stewardCheckPath } from "./scheduled-runtime.ts";
import { MAIN_THREAD_ID, deliverNotice, readAllowanceState, saveAllowanceState, watchdogPaths } from "./watchdog-scan.ts";
import type { AllowancePartial } from "./watchdog-scan.ts";

const HOUR_MS = 3_600_000;
const CHECK_TIMEOUT_MS = 120_000;
const SAME_RESET_MS = 5 * 60_000;
const RESET_FALL = 1;

function sameReset(a: string, b: string): boolean {
  const [x, y] = [Date.parse(a), Date.parse(b)];
  return !Number.isNaN(x) && !Number.isNaN(y) && Math.abs(x - y) < SAME_RESET_MS;
}

function livePartials(raw: Record<string, AllowancePartial> | undefined, marks: Record<string, unknown>, now: number): Record<string, AllowancePartial> {
  const out: Record<string, AllowancePartial> = {};
  for (const [key, entry] of Object.entries(raw ?? {})) {
    const mark = marks[key] as { stage?: string } | undefined;
    if (entry && Array.isArray(entry.targets) && Date.parse(entry.resetsAt) > now && mark?.stage !== entry.stage) out[key] = entry;
  }
  return out;
}

// `test` sends one message marked as a test, whatever the hour and the numbers. It remembers nothing, so it hides no real warning.
async function warnAllowances(now: number, test = false): Promise<string> {
  const script = stewardCheckPath("allowance-check.ts");
  if (stewardHostname() !== "omarchy" || !fs.existsSync(script)) return "not here";
  const row = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowLog("watchdog-hourly", outcome, detail, { action: "allowances", ...(test ? { test } : {}), ...extra });
    return outcome;
  };
  try {
    const state = readAllowanceState();
    if (!test && now - state.checkedAt < HOUR_MS) return "not due";
    if (!test) saveAllowanceState({ ...state, checkedAt: now });
    if (isEnvSwitchOff("STEWARD_WATCHDOG_ALLOWANCES")) return row("off", "STEWARD_WATCHDOG_ALLOWANCES=0");
    const run = await runStewardCheck(script, ["--t3", watchdogPaths("").t3Bin], { timeout: CHECK_TIMEOUT_MS, input: JSON.stringify({ now, marks: state.marks, test }) });
    if (run.code !== 0) return row("unavailable", run.timedOut ? "the check timed out" : `the check exited ${run.code}: ${lastLineOf(run.stderr)}`);
    const { notices, marks, ...reading } = JSON.parse(lastLineOf(run.stdout));
    const partial = livePartials(state.partial, marks, now);
    if (!test) saveAllowanceState({ checkedAt: now, marks, ...(Object.keys(partial).length ? { partial } : {}) });
    const targets = test ? [MAIN_THREAD_ID] : [...new Set([MAIN_THREAD_ID, readThreadId().threadId])];
    let unsent = 0;
    for (const notice of notices) {
      const prior = test ? undefined : partial[notice.key];
      const reusable = prior && prior.stage === notice.mark.stage && sameReset(prior.resetsAt, notice.mark.resetsAt) && notice.mark.usedPercent >= prior.usedPercent - RESET_FALL;
      const done = new Set<string>(reusable ? prior.targets : []);
      for (const dest of targets) {
        if (done.has(dest)) continue;
        const sent = await deliverNotice("allowance", dest, notice.text, {
          items: [notice.name],
          // A send that failed is tried again in an hour, without re-sending to a thread that already got it.
          told: (saved) => {
            if (test || !saved.allowances) return;
            done.add(dest);
            if (targets.every((t) => done.has(t))) {
              saved.allowances.marks[notice.key] = notice.mark;
              if (saved.allowances.partial) {
                delete saved.allowances.partial[notice.key];
                if (!Object.keys(saved.allowances.partial).length) delete saved.allowances.partial;
              }
            } else {
              saved.allowances.partial = { ...saved.allowances.partial, [notice.key]: { stage: notice.mark.stage, resetsAt: notice.mark.resetsAt, usedPercent: notice.mark.usedPercent, targets: [...done] } };
            }
          },
        });
        if (!sent.ok) unsent += 1;
      }
    }
    const outcome = unsent > 0 ? "not-sent" : notices.length > 0 ? "warned" : reading.allowances.some((a: { state: string }) => a.state !== "not known") ? "ok" : "unavailable";
    return row(outcome, "", { ...reading, warnings: notices.map((n: { text: string }) => n.text) });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

export { warnAllowances };
