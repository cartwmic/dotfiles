// The watchdog's warning before an allowance runs out (docs/allowance-warning.md) and its ten-minute slot-open wake.
// Once an hour, on the owner's computer only, warnAllowances runs steward-checks/allowance-check.ts, sends warnings to Main and the Coordinator, and logs one row with every reading.
// On every ten-minute scan, wakeOnSlotOpen checks whether a lead thread just settled or a provider's allowance room flipped from none to positive; only on such an edge, and when `lead-next` is installed, it runs `lead-next --json` and sends one deduplicated Coordinator wake.
// Off switches: STEWARD_WATCHDOG_ALLOWANCES=0 and STEWARD_WATCHDOG_SLOT_WAKE=0 in watchdog.env, read at every scan.
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { readThreadId } from "./ask-owner.ts";
import { stewardHostname, isEnvSwitchOff } from "./schedule-approval.ts";
import { LOG_PATH, appendWorkflowLog, checkPath, lastLineOf, runCommandResult, runStewardCheck, stewardCheckPath } from "./scheduled-runtime.ts";
import { MAIN_THREAD_ID, deliverNotice, readAllowanceState, readJsonlRows, readSlotWakeState, runText, saveAllowanceState, saveSlotWakeState, watchdogPaths } from "./watchdog-scan.ts";

const HOUR_MS = 3_600_000;
const CHECK_TIMEOUT_MS = 120_000;
const SLOT_WAKE_LOOKBACK_MS = 12 * 60_000;
const ALLOWANCE_FRESH_MS = 2 * HOUR_MS;
const SHORT_WINDOW_FLOOR = 15;
const LOG_TAIL_BYTES = 2 * 1024 * 1024;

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

export interface LoggedAllowance {
  name?: string;
  key?: string;
  driver?: string;
  kind?: string;
  scope?: string;
  state?: string;
  left?: number;
  perHour?: number | null;
  mayUsePerHour?: number | null;
  headroomPerHour?: number | null;
  sessionLeft?: number | null;
  sessionResetsAt?: string | null;
  resetsAt?: string | null;
  ageMinutes?: number;
}

/** The newest non-test `action: "allowances"` row in `workflows.jsonl`, or undefined when absent or older than `maxAgeMs`. */
function latestAllowancesRow(now: number, maxAgeMs = ALLOWANCE_FRESH_MS): { utc: string; scanAt: number; allowances: LoggedAllowance[] } | undefined {
  if (!fs.existsSync(LOG_PATH)) return undefined;
  const rows = readJsonlRows(LOG_PATH, LOG_TAIL_BYTES);
  for (let i = rows.length - 1; i >= 0; i--) {
    const r = rows[i];
    if (r.action !== "allowances" || r.test || !Array.isArray(r.allowances)) continue;
    const stamp = typeof r.checkedAt === "string" ? r.checkedAt : typeof r.utc === "string" ? r.utc : "";
    const at = Date.parse(stamp);
    if (!Number.isFinite(at) || now - at > maxAgeMs) return undefined;
    return { utc: stamp, scanAt: at, allowances: r.allowances as LoggedAllowance[] };
  }
  return undefined;
}

/** Whether each provider driver in `allowances` currently has usable room (fresh, un-reset, positive headroom, >0% left, and 5h window >= 15% or reset). */
function driverRoomFromRow(allowances: readonly LoggedAllowance[], scanAt: number, now: number): Record<string, boolean> {
  const room: Record<string, boolean> = {};
  for (const a of allowances) {
    if (!a || typeof a.driver !== "string" || !a.driver) continue;
    if (a.kind !== "weekly" || (a.scope ?? "") !== "") continue;
    const resetAt = typeof a.resetsAt === "string" ? Date.parse(a.resetsAt) : NaN;
    const weeklyReset = Number.isFinite(resetAt) && resetAt <= now;
    const preAgeMs = typeof a.ageMinutes === "number" && Number.isFinite(a.ageMinutes) ? Math.max(0, a.ageMinutes) * 60_000 : 0;
    const fresh = now - (scanAt - preAgeMs) <= ALLOWANCE_FRESH_MS;
    const sessionReset = typeof a.sessionResetsAt === "string" && Date.parse(a.sessionResetsAt) <= now;
    const shortOk = sessionReset || typeof a.sessionLeft !== "number" || a.sessionLeft >= SHORT_WINDOW_FLOOR;
    const score = typeof a.headroomPerHour === "number" ? a.headroomPerHour : typeof a.mayUsePerHour === "number" ? a.mayUsePerHour : -1;
    const hasRoom = !weeklyReset && fresh && a.state !== "not known" && typeof a.left === "number" && a.left > 0 && shortOk && score > 0;
    room[a.driver] = (room[a.driver] ?? false) || hasRoom;
  }
  return room;
}

const SETTLED_LEADS_SQL = `
SELECT t.thread_id, json_extract(t.payload_json, '$.settledAt') AS settled_at
FROM orchestration_v2_projection_threads t
WHERE t.deleted_at IS NULL AND t.archived_at IS NULL
  AND json_valid(t.payload_json)
  AND json_extract(t.payload_json, '$.createdBy') = 'agent'
  AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL
  AND json_extract(t.payload_json, '$.settledAt') IS NOT NULL
ORDER BY julianday(json_extract(t.payload_json, '$.settledAt')) DESC
LIMIT 20;
`;

function stewardThreadIds(): Set<string> {
  const ids = new Set<string>();
  const file = process.env.STEWARD_THREADS_PATH || path.join(path.dirname(LOG_PATH), "steward-threads.json");
  try {
    const raw = JSON.parse(fs.readFileSync(file, "utf8"));
    if (raw && typeof raw === "object" && !Array.isArray(raw)) {
      for (const v of Object.values(raw)) if (typeof v === "string" && v) ids.add(v);
    }
  } catch {
    // missing or unreadable registry leaves only the coordinator excluded
  }
  return ids;
}

async function newestSettledLead(t3Db: string, sqlite: string, coordId: string): Promise<string> {
  if (!fs.existsSync(t3Db)) return "";
  try {
    const out = await runText(sqlite, ["-readonly", "-json", t3Db, SETTLED_LEADS_SQL], { timeout: 10_000 });
    const rows = JSON.parse(out.trim() || "[]");
    if (!Array.isArray(rows)) return "";
    const stewards = stewardThreadIds();
    for (const r of rows) {
      const tid = typeof r?.thread_id === "string" ? r.thread_id : "";
      const at = typeof r?.settled_at === "string" ? r.settled_at : "";
      if (!tid || !at || tid === coordId || stewards.has(tid) || !Number.isFinite(Date.parse(at))) continue;
      return at;
    }
  } catch {
    // a missing or busy database is reported by scanThreads; never fail the watchdog here
  }
  return "";
}

function resolveLeadNextBin(): string {
  const explicit = process.env.WATCHDOG_LEAD_NEXT_BIN;
  if (explicit) return explicit;
  const bloodBin = path.join(os.homedir(), ".local/share/blood/bin/lead-next");
  if (fs.existsSync(bloodBin)) return bloodBin;
  return path.join(os.homedir(), ".local/bin/lead-next");
}

interface LeadNextResult {
  pick: {
    item: { key: string; title: string; waitingSince?: string };
    model: { name: string; label: string; instanceId?: string; model?: string };
  } | null;
}

// Ten-minute slot-open / headroom-return edge wake (AGENT-647).
// Expects `lead-next --json` to print `{ pick: { item: { key, title }, model: { name, label } } | null }`.
// No-op when `lead-next` is not installed yet or on hosts other than omarchy.
async function wakeOnSlotOpen(now: number): Promise<string> {
  const bin = resolveLeadNextBin();
  if (stewardHostname() !== "omarchy" || !fs.existsSync(bin)) return "not here";
  const row = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowLog("watchdog-hourly", outcome, detail, { action: "slot-open", ...extra });
    return outcome;
  };
  try {
    if (isEnvSwitchOff("STEWARD_WATCHDOG_SLOT_WAKE")) return row("off", "STEWARD_WATCHDOG_SLOT_WAKE=0");
    const state = readSlotWakeState();
    const coord = readThreadId().threadId;
    const paths = watchdogPaths("");
    const newestSettled = await newestSettledLead(paths.t3Db, paths.sqliteBin, coord);
    const sinceSettled = state.lastSettledAt || new Date(now - SLOT_WAKE_LOOKBACK_MS).toISOString();
    const settledTrigger = newestSettled !== "" && Date.parse(newestSettled) > Date.parse(sinceSettled);

    const latest = latestAllowancesRow(now);
    const currentRoom = latest ? driverRoomFromRow(latest.allowances, latest.scanAt, now) : state.lastModelRoom;
    const roomDrivers = Object.entries(currentRoom)
      .filter(([driver, hasRoom]) => hasRoom && state.lastModelRoom[driver] === false)
      .map(([driver]) => driver)
      .sort();
    const roomTrigger = roomDrivers.length > 0;

    if (!settledTrigger && !roomTrigger) {
      const nextSettled = newestSettled || state.lastSettledAt;
      if (nextSettled !== state.lastSettledAt || JSON.stringify(currentRoom) !== JSON.stringify(state.lastModelRoom)) {
        saveSlotWakeState({ ...state, lastSettledAt: nextSettled, lastModelRoom: currentRoom });
      }
      return "quiet";
    }

    const trigger = [settledTrigger ? "lead-settled" : "", roomTrigger ? `room-returned:${roomDrivers.join(",")}` : ""].filter(Boolean).join("+");
    const res = await runCommandResult(bin, ["--json"], { timeout: 60_000, env: { ...process.env, PATH: checkPath() } });
    if (res.code !== 0) {
      return row("unavailable", res.timedOut ? "lead-next timed out" : `lead-next exited ${res.code}: ${lastLineOf(res.stderr)}`, { trigger });
    }
    const parsed = JSON.parse(res.stdout.trim()) as LeadNextResult;
    const pick = parsed?.pick ?? null;
    const nextSettled = newestSettled || state.lastSettledAt;
    if (!pick || !pick.item?.key || !pick.model?.name) {
      saveSlotWakeState({ lastSettledAt: nextSettled, lastModelRoom: currentRoom, lastPickKey: "" });
      return row("quiet", "edge fired, no ready pick", { trigger });
    }
    const pickKey = `${pick.item.key}|${pick.model.name}|${nextSettled}|${roomDrivers.join(",")}`;
    if (state.lastPickKey === pickKey) {
      saveSlotWakeState({ lastSettledAt: nextSettled, lastModelRoom: currentRoom, lastPickKey: pickKey });
      return row("quiet", "already woke for this pick", { trigger, pick_item: pick.item.key, pick_model: pick.model.name });
    }
    const message = `Slot open (${trigger}): next ready item is ${pick.item.key} (${pick.item.title}) on ${pick.model.label} (${pick.model.name}). Run \`lead-next\` to review and launch.`;
    const sent = await deliverNotice("slot-open", coord, message, {
      items: [pick.item.key],
      told: (saved) => {
        saved.slotWake = { lastSettledAt: nextSettled, lastModelRoom: currentRoom, lastPickKey: pickKey };
      },
    });
    const outcome = sent.ok ? "told" : "not-sent";
    return row(outcome, sent.ok ? "" : sent.detail, { trigger, pick_item: pick.item.key, pick_model: pick.model.name });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

export { warnAllowances, wakeOnSlotOpen, latestAllowancesRow, driverRoomFromRow };
