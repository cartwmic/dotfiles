// The watchdog's warning before an allowance runs out (docs/allowance-warning.md). Once an hour, on the owner's computer only, it runs steward-checks/allowance-check.ts, which reads the numbers and decides.
// This part sends what the check asks for to Main and the Coordinator, remembers what was sent (and any threads still pending), and logs one row with every reading. Whatever goes wrong is on that row and never reaches the rest of the watchdog.
// Off: STEWARD_WATCHDOG_ALLOWANCES=0 in watchdog.env, read at every scan.
import * as fs from "node:fs";
import { readThreadId } from "./ask-owner.ts";
import { stewardHostname, isEnvSwitchOff } from "./schedule-approval.ts";
import { appendWorkflowLog, lastLineOf, runStewardCheck, stewardCheckPath } from "./scheduled-runtime.ts";
import { MAIN_THREAD_ID, deliverNotice, readAllowanceState, saveAllowanceState, watchdogPaths } from "./watchdog-scan.ts";

const HOUR_MS = 3_600_000;
const CHECK_TIMEOUT_MS = 120_000;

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
    if (!test) saveAllowanceState({ checkedAt: now, marks });
    const coord = readThreadId().threadId;
    const resolveRole = (role: string): string => (role === "main" ? MAIN_THREAD_ID : role === "coordinator" ? coord : role);
    const allRoles = test ? ["main"] : coord === MAIN_THREAD_ID ? ["main"] : ["main", "coordinator"];
    let unsent = 0;
    for (const notice of notices) {
      const roles: string[] = test ? ["main"] : (Array.isArray(notice.targets) && notice.targets.length ? [...new Set(notice.targets)] : allRoles);
      const remaining = new Set<string>(roles);
      const markFor = () => (remaining.size === 0 ? notice.mark : { ...notice.mark, pending: [...remaining], pendingText: notice.text, pendingName: notice.name });
      for (const role of roles) {
        const dest = resolveRole(role);
        const sent = await deliverNotice("allowance", dest, notice.text, {
          items: [notice.name],
          // Save progress as each role receives the notice; any missed role stays in `mark.pending` for the next hour.
          told: (saved) => {
            if (test || !saved.allowances) return;
            remaining.delete(role);
            saved.allowances.marks[notice.key] = markFor();
          },
        });
        if (!sent.ok) unsent += 1;
      }
      if (!test && remaining.size > 0) {
        const latest = readAllowanceState();
        saveAllowanceState({ ...latest, marks: { ...latest.marks, [notice.key]: markFor() } });
      }
    }
    const outcome = unsent > 0 ? "not-sent" : notices.length > 0 ? "warned" : reading.allowances.some((a: { state: string }) => a.state !== "not known") ? "ok" : "unavailable";
    return row(outcome, "", { ...reading, warnings: notices.map((n: { text: string }) => n.text) });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

export { warnAllowances };
