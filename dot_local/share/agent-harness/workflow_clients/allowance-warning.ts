import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { readThreadId } from "./ask-owner.ts";
import { stewardHostname, isEnvSwitchOff } from "./schedule-approval.ts";
import { appendWorkflowLog, checkPath, lastLineOf, runCommandResult, runStewardCheck, stewardCheckPath } from "./scheduled-runtime.ts";
import { MAIN_THREAD_ID, deliverNotice, readAllowanceState, saveAllowanceState, watchdogPaths } from "./watchdog-scan.ts";

const CHECK_TIMEOUT_MS = 120_000;

async function warnAllowances(now: number, test = false): Promise<string> {
  const script = stewardCheckPath("allowance-check.ts");
  if (stewardHostname() !== "omarchy" || !fs.existsSync(script)) return "not here";
  const row = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowLog("watchdog-hourly", outcome, detail, { action: "allowances", ...(test ? { test } : {}), ...extra });
    return outcome;
  };
  try {
    const state = readAllowanceState();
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
    return row(outcome, "", { ...reading, checkedAt: new Date(now).toISOString(), warnings: notices.map((n: { text: string }) => n.text) });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

async function tickPaceCheck(now: number): Promise<string> {
  const bin = process.env.WATCHDOG_PACE_CHECK_BIN || path.join(os.homedir(), ".local/share/blood/bin/pace-check");
  if (stewardHostname() !== "omarchy" || !fs.existsSync(bin)) return "not here";
  const row = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowLog("watchdog-hourly", outcome, detail, { action: "pace-check", ...extra });
    return outcome;
  };
  try {
    if (isEnvSwitchOff("STEWARD_WATCHDOG_ALLOWANCES")) return row("off", "STEWARD_WATCHDOG_ALLOWANCES=0");
    const env = { ...process.env, PATH: checkPath(), PACE_CHECK_NOW: new Date(now).toISOString() };
    const res = await runCommandResult(bin, ["tick", "--json"], { timeout: 60_000, env });
    if (res.code !== 0) return row("unavailable", res.timedOut ? "pace-check timed out" : `pace-check exited ${res.code}: ${lastLineOf(res.stderr)}`);
    const parsed = JSON.parse(lastLineOf(res.stdout)) ?? {};
    if (parsed.off) return row("off", "pace-check.off");
    const lines: string[] = [];
    for (const alert of Array.isArray(parsed.top_only_alerts) ? parsed.top_only_alerts : []) lines.push(String(alert));
    for (const offer of Array.isArray(parsed.room_offers) ? parsed.room_offers : []) lines.push(String(offer));
    if (Array.isArray(parsed.unranked) && parsed.unranked.length > 0) {
      const items = parsed.unranked.map((u: { thread?: string; plan?: string; title?: string }) => `${u.thread} (${u.plan}): ${u.title}`);
      lines.push(`Pace check: unranked open lead(s) passing until ranked — ${items.join("; ")}`);
    }
    const coord = readThreadId().threadId;
    let unsent = 0;
    for (const line of lines) {
      const sent = await deliverNotice("pace-check", coord, line, { items: ["pace-check"] });
      if (!sent.ok) unsent += 1;
    }
    const released = Array.isArray(parsed.released) ? parsed.released : [];
    const held = Array.isArray(parsed.held) ? parsed.held : [];
    const outcome = unsent > 0 ? "not-sent" : lines.length > 0 ? "told" : released.length > 0 ? "released" : "ok";
    return row(outcome, "", { released, held, notices: lines.length });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

export { warnAllowances, tickPaceCheck };
