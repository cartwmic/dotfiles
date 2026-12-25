// The watchdog's warning before an allowance runs out (docs/allowance-warning.md) and its ten-minute slot-open wake.
// Once an hour, on the owner's computer only, warnAllowances runs steward-checks/allowance-check.ts, sends warnings to Main and the Coordinator, and logs one row with every reading.
// On every ten-minute scan, wakeOnSlotOpen checks whether a lead thread just settled or a fresh hourly allowance scan arrived; if so, and `lead-next` is installed, it calls `lead-next --json` and sends one deduplicated Coordinator wake.
// Off switches: STEWARD_WATCHDOG_ALLOWANCES=0 and STEWARD_WATCHDOG_SLOT_WAKE=0 in watchdog.env, read at every scan.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { readThreadId } from "./ask-owner.ts";
import { stewardHostname, isEnvSwitchOff } from "./schedule-approval.ts";
import { appendWorkflowLog, checkPath, lastLineOf, runCommandResult, runStewardCheck, stewardCheckPath } from "./scheduled-runtime.ts";
import { MAIN_THREAD_ID, deliverNotice, readAllowanceState, readSlotWakeState, runText, saveAllowanceState, saveSlotWakeState, watchdogPaths } from "./watchdog-scan.ts";

const HOUR_MS = 3_600_000;
const CHECK_TIMEOUT_MS = 120_000;
const SLOT_WAKE_LOOKBACK_MS = 12 * 60_000;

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
    return row(outcome, "", { ...reading, checkedAt: new Date(now).toISOString(), warnings: notices.map((n: { text: string }) => n.text) });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

const NEWEST_SETTLED_SQL = `SELECT json_extract(payload_json, '$.settledAt') AS settled_at FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL AND archived_at IS NULL AND json_valid(payload_json) AND json_extract(payload_json, '$.createdBy') = 'agent' AND json_extract(payload_json, '$.lineage.parentThreadId') IS NULL AND json_extract(payload_json, '$.settledAt') IS NOT NULL ORDER BY julianday(json_extract(payload_json, '$.settledAt')) DESC LIMIT 1;`;

// Ten-minute slot-open wake (AGENT-647): detects only that a lead settled or a fresh hourly allowance scan arrived, then delegates all ranking/scoring to `lead-next --json`.
async function wakeOnSlotOpen(now: number): Promise<string> {
  const bin = process.env.WATCHDOG_LEAD_NEXT_BIN || path.join(os.homedir(), ".local/share/blood/bin/lead-next");
  if (stewardHostname() !== "omarchy" || !fs.existsSync(bin)) return "not here";
  const row = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowLog("watchdog-hourly", outcome, detail, { action: "slot-open", ...extra });
    return outcome;
  };
  try {
    if (isEnvSwitchOff("STEWARD_WATCHDOG_SLOT_WAKE")) return row("off", "STEWARD_WATCHDOG_SLOT_WAKE=0");
    const state = readSlotWakeState();
    const { t3Db, sqliteBin } = watchdogPaths("");
    let newestSettled = "";
    if (fs.existsSync(t3Db)) {
      try {
        const rows = JSON.parse((await runText(sqliteBin, ["-readonly", "-json", t3Db, NEWEST_SETTLED_SQL], { timeout: 10_000 })).trim() || "[]");
        if (Array.isArray(rows) && typeof rows[0]?.settled_at === "string" && Number.isFinite(Date.parse(rows[0].settled_at))) newestSettled = rows[0].settled_at;
      } catch { /* scanThreads reports DB errors */ }
    }
    const settledTrigger = newestSettled !== "" && Date.parse(newestSettled) > Date.parse(state.lastSettledAt || new Date(now - SLOT_WAKE_LOOKBACK_MS).toISOString());
    const allowanceAt = readAllowanceState().checkedAt;
    const allowanceTrigger = allowanceAt > (state.lastAllowanceAt || now - SLOT_WAKE_LOOKBACK_MS);
    const nextSettled = newestSettled || state.lastSettledAt;
    const nextAllowanceAt = Math.max(allowanceAt, state.lastAllowanceAt);
    if (!settledTrigger && !allowanceTrigger) {
      if (nextSettled !== state.lastSettledAt || nextAllowanceAt !== state.lastAllowanceAt) saveSlotWakeState({ ...state, lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt });
      return "quiet";
    }
    const trigger = [settledTrigger ? "lead-settled" : "", allowanceTrigger ? "allowance-scan" : ""].filter(Boolean).join("+");
    const res = await runCommandResult(bin, ["--json"], { timeout: 60_000, env: { ...process.env, PATH: checkPath() } });
    if (res.code !== 0) return row("unavailable", res.timedOut ? "lead-next timed out" : `lead-next exited ${res.code}: ${lastLineOf(res.stderr)}`, { trigger });
    const pick = JSON.parse(res.stdout.trim())?.pick ?? null;
    if (!pick?.item?.key || !pick?.model?.name) {
      saveSlotWakeState({ lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastPickKey: "" });
      return row("quiet", "edge fired, no ready pick", { trigger });
    }
    const pickKey = `${pick.item.key}|${pick.model.name}|${settledTrigger ? nextSettled : state.lastSettledAt}`;
    if (state.lastPickKey === pickKey) {
      saveSlotWakeState({ lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastPickKey: pickKey });
      return row("quiet", "already woke for this pick", { trigger, pick_item: pick.item.key, pick_model: pick.model.name });
    }
    const coord = readThreadId().threadId;
    const message = `Slot open (${trigger}): next ready item is ${pick.item.key} (${pick.item.title}) on ${pick.model.label} (${pick.model.name}). Run \`lead-next\` to review and launch.`;
    const sent = await deliverNotice("slot-open", coord, message, {
      items: [pick.item.key],
      told: (saved) => { saved.slotWake = { lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastPickKey: pickKey }; },
    });
    return row(sent.ok ? "told" : "not-sent", sent.ok ? "" : sent.detail, { trigger, pick_item: pick.item.key, pick_model: pick.model.name });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

export { warnAllowances, wakeOnSlotOpen };
