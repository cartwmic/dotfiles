// The watchdog's warning when an allowance is used too fast or too slowly, or runs out (docs/allowance-warning.md) and its ten-minute slot-open wake.
// On every ten-minute scan, on the owner's computer only, warnAllowances runs steward-checks/allowance-check.ts, sends its messages to the threads they name (Main and the Coordinator when they name none), and logs one row with every reading.
// On every ten-minute scan, wakeOnSlotOpen checks whether a lead thread (`Seat: Lead%`) just settled or a model's weekly headroom flipped from non-positive to positive; if so, and `lead-next` is installed, it sends one deduplicated Coordinator wake.
// Off switches: STEWARD_WATCHDOG_ALLOWANCES=0 and STEWARD_WATCHDOG_SLOT_WAKE=0 in watchdog.env, read at every scan.
import * as crypto from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { collectNotices, collectUpdate, readThreadId } from "./ask-owner.ts";
import { stewardHostname, isEnvSwitchOff } from "./schedule-approval.ts";
import { appendWorkflowLog, checkPath, lastLineOf, runCommandResult, runStewardCheck, stewardCheckPath } from "./scheduled-runtime.ts";
import { MAIN_THREAD_ID, deliverNotice, readAllowanceState, readSlotWakeState, runText, saveAllowanceState, saveSlotWakeState, watchdogPaths } from "./watchdog-scan.ts";

const HOUR_MS = 3_600_000;
const CHECK_TIMEOUT_MS = 120_000;
const SLOT_WAKE_LOOKBACK_MS = 12 * 60_000;

// `test` sends one message marked as a test, whatever the numbers. It remembers nothing, so it hides no real warning.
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
    const run = await runStewardCheck(script, ["--t3", watchdogPaths("").t3Bin], { timeout: CHECK_TIMEOUT_MS, input: JSON.stringify({ now, marks: state.marks, test, balance: !test }) });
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
        const isBackIn = notice.mark?.side === "in" && (role === "coordinator" || role === "main") &&
            reading.paceChanges?.some((c: { name: string; to: string; reset?: boolean }) =>
              c.name === notice.name && c.to === "in" && !c.reset);
        const isTooSlow = notice.mark?.side === "low" && role === "coordinator";
        if (!test && (isBackIn || isTooSlow) &&
            collectNotices() && await collectUpdate(runCommandResult, role, notice.text)) {
          remaining.delete(role);
          const latest = readAllowanceState();
          saveAllowanceState({ ...latest, marks: { ...latest.marks, [notice.key]: markFor() } });
          continue;
        }
        const sent = await deliverNotice("allowance", dest, notice.text, {
          items: [notice.name],
          // Save progress as each role receives the notice; any missed role stays in `mark.pending` for the next scan.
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

const NEWEST_SETTLED_SQL = `SELECT json_extract(t.payload_json, '$.settledAt') AS settled_at
FROM orchestration_v2_projection_threads t
WHERE t.deleted_at IS NULL AND t.archived_at IS NULL AND json_valid(t.payload_json)
  AND json_extract(t.payload_json, '$.createdBy') = 'agent'
  AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL
  AND json_extract(t.payload_json, '$.settledAt') IS NOT NULL
  AND (SELECT json_extract(m.payload_json, '$.text') FROM orchestration_v2_projection_messages m WHERE m.thread_id = t.thread_id AND m.role = 'user' ORDER BY m.created_at LIMIT 1) LIKE 'Seat: Lead%'
ORDER BY julianday(json_extract(t.payload_json, '$.settledAt')) DESC LIMIT 1;`;

// Ten-minute slot-open wake (AGENT-647): detects a settled lead thread (`Seat: Lead%`) or a model's weekly headroom flipping non-positive -> positive on an hourly look (using `lead-next --json`'s own `models` list; zero room math here).
async function wakeOnSlotOpen(now: number): Promise<string> {
  const bin = process.env.WATCHDOG_LEAD_NEXT_BIN || path.join(os.homedir(), ".local/share/blood/bin/lead-next");
  if (stewardHostname() !== "omarchy" || !fs.existsSync(bin)) return "not here";
  const row = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowLog("watchdog-hourly", outcome, detail, { action: "slot-open", ...(settleQueryErr ? { settle_query_error: settleQueryErr } : {}), ...extra });
    return outcome;
  };
  let settleQueryErr = "";
  try {
    if (isEnvSwitchOff("STEWARD_WATCHDOG_SLOT_WAKE")) return row("off", "STEWARD_WATCHDOG_SLOT_WAKE=0");
    const state = readSlotWakeState();
    const { t3Db, sqliteBin } = watchdogPaths("");
    let newestSettled = "";
    if (fs.existsSync(t3Db)) {
      try {
        const rows = JSON.parse((await runText(sqliteBin, ["-readonly", "-json", t3Db, NEWEST_SETTLED_SQL], { timeout: 10_000 })).trim() || "[]");
        if (Array.isArray(rows) && typeof rows[0]?.settled_at === "string" && Number.isFinite(Date.parse(rows[0].settled_at))) newestSettled = rows[0].settled_at;
      } catch (err) {
        settleQueryErr = lastLineOf(String((err as Error).message ?? err));
      }
    }
    const settledTrigger = newestSettled !== "" && Date.parse(newestSettled) > Date.parse(state.lastSettledAt || new Date(now - SLOT_WAKE_LOOKBACK_MS).toISOString());
    const allowanceAt = readAllowanceState().checkedAt;
    // The headroom is looked at once an hour, though it is read every ten minutes: near zero it can change sign with every reading.
    const scanTrigger = state.lastAllowanceAt ? allowanceAt - state.lastAllowanceAt >= HOUR_MS : allowanceAt > now - SLOT_WAKE_LOOKBACK_MS;
    const nextSettled = newestSettled || state.lastSettledAt;
    const nextAllowanceAt = scanTrigger ? allowanceAt : state.lastAllowanceAt;
    if (!settledTrigger && !scanTrigger && !state.pendingTrigger) {
      if (nextSettled !== state.lastSettledAt || nextAllowanceAt !== state.lastAllowanceAt) saveSlotWakeState({ ...state, lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt });
      return settleQueryErr ? row("unavailable", `settled-lead query failed: ${settleQueryErr}`) : "quiet";
    }
    const started = Date.now();
    const runActionId = crypto.randomUUID();
    const res = await runCommandResult(bin, ["--json"], { timeout: 60_000, env: { ...process.env, PATH: checkPath(), LEAD_NEXT_ACTION_ID: runActionId } });
    const leadNextMs = Date.now() - started;
    if (res.code !== 0) return row("unavailable", res.timedOut ? "lead-next timed out" : `lead-next exited ${res.code}: ${lastLineOf(res.stderr)}`, { lead_next_ms: leadNextMs, lead_next_action_id: runActionId });
    const parsed = JSON.parse(res.stdout.trim()) ?? {};
    const actionId = typeof parsed.actionId === "string" && parsed.actionId ? parsed.actionId : runActionId;
    const nextRoom: Record<string, boolean> = { ...state.lastModelRoom };
    const byProvider = new Map<string, boolean>();
    if (Array.isArray(parsed.models)) {
      for (const m of parsed.models) {
        const provider = typeof m?.instanceId === "string" && m.instanceId ? (m.instanceId === "antigravity" && /^(claude|gpt)-/.test(m.model) ? m.instanceId + "/Claude and GPT" : m.instanceId) : "";
        if (!provider || typeof m?.headroomPerHour !== "number" || !Number.isFinite(m.headroomPerHour)) continue;
        byProvider.set(provider, (byProvider.get(provider) ?? false) || m.headroomPerHour > 0);
      }
    }
    const gained: string[] = [];
    for (const [provider, positive] of byProvider) {
      if (positive && state.lastModelRoom[provider] === false) gained.push(provider);
      nextRoom[provider] = positive;
    }
    gained.sort();
    const roomTrigger = gained.length > 0;
    const freshTrigger = [settledTrigger ? "lead-settled" : "", roomTrigger ? `room-returned:${gained.join(",")}` : ""].filter(Boolean).join("+");
    const resume = typeof parsed.wake === "string" ? parsed.wake : "";
    const trigger = freshTrigger || state.pendingTrigger || (resume ? "resume-ready" : "");
    if (!trigger) {
      const lastPickKey = state.lastPickKey.startsWith("resume|") ? "" : state.lastPickKey;
      saveSlotWakeState({ ...state, lastPickKey, lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastModelRoom: nextRoom });
      return row("quiet", "scan checked, no model gained weekly room", { lead_next_ms: leadNextMs, lead_next_action_id: actionId });
    }
    const pick = resume ? { item: { key: resume }, model: { name: parsed.wake_model || "resume" } } : parsed.pick;
    if (!pick?.item?.key || !pick?.model?.name) {
      const waitingCount = Array.isArray(parsed.waiting) ? parsed.waiting.length : 0;
      const keepPending = waitingCount > 0 || parsed.paused?.length ? trigger : "";
      saveSlotWakeState({ lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastModelRoom: nextRoom, lastPickKey: "", pendingTrigger: keepPending });
      return row("quiet", keepPending ? "edge fired, no ready pick (kept pending)" : "edge fired, no waiting items", { trigger, lead_next_ms: leadNextMs, lead_next_action_id: actionId });
    }
    const wakeCause = settledTrigger ? `settled:${nextSettled}` : roomTrigger ? `room:${nextAllowanceAt}:${gained.join(",")}` : `pending:${nextAllowanceAt}:${state.pendingTrigger}`;
    const pickKey = resume ? `resume|${resume}|${parsed.wake_id || pick.model.name}` : `${pick.item.key}|${pick.model.name}|${wakeCause}`;
    if (state.lastPickKey === pickKey) {
      saveSlotWakeState({ lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastModelRoom: nextRoom, lastPickKey: pickKey, pendingTrigger: "" });
      return row("quiet", "already woke for this pick", { trigger, pick_item: pick.item.key, pick_model: pick.model.name, lead_next_ms: leadNextMs, lead_next_action_id: actionId });
    }
    const coord = readThreadId().threadId;
    const message = resume
      ? `Resume ${resume} before starting new work.${parsed.wake_model ? " Room on " + parsed.wake_model + "." : ""} ${parsed.wake_model ? "Check the latest allowance before resuming." : "Check the lead and choose the account manually."}`
      : `Slot open (${trigger}): next ready item is ${pick.item.key} (${pick.item.title}) on ${pick.model.label} (${pick.model.name}). Run \`lead-next\` to review and launch.`;
    const saveSlot = () => {
      saveSlotWakeState({ lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastModelRoom: nextRoom, lastPickKey: pickKey, pendingTrigger: "" });
    };
    if (collectNotices() && await collectUpdate(runCommandResult, "coordinator", message, "slot-open")) {
      saveSlot();
      return row("told", "queued", { trigger, pick_item: pick.item.key, pick_model: pick.model.name, lead_next_ms: leadNextMs, lead_next_action_id: actionId });
    }
    const sent = await deliverNotice("slot-open", coord, message, {
      items: [pick.item.key, `lead-next:${actionId}`],
      told: (saved) => { saved.slotWake = { lastSettledAt: nextSettled, lastAllowanceAt: nextAllowanceAt, lastModelRoom: nextRoom, lastPickKey: pickKey, pendingTrigger: "" }; },
    });
    return row(sent.ok ? "told" : "not-sent", sent.ok ? "" : sent.detail, { trigger, pick_item: pick.item.key, pick_model: pick.model.name, lead_next_ms: leadNextMs, lead_next_action_id: actionId });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

// Ten-minute turn-start pace-check tick (AGENT-713): releases eligible held chats (or flushes remaining held chats while pace-check.off is present),
// delivers Coordinator notices (top-only over-pace alerts, unranked leads, room offers), and acknowledges ONLY delivered notices so failed sends retry.
async function tickPaceCheck(now: number): Promise<string> {
  const bin = process.env.WATCHDOG_PACE_CHECK_BIN || path.join(os.homedir(), ".local/share/blood/bin/pace-check");
  if (stewardHostname() !== "omarchy" || !fs.existsSync(bin)) return "not here";
  const row = (outcome: string, detail: string, extra: Record<string, unknown> = {}) => {
    appendWorkflowLog("watchdog-hourly", outcome, detail, { action: "pace-check", ...extra });
    return outcome;
  };
  try {
    if (isEnvSwitchOff("STEWARD_WATCHDOG_ALLOWANCES")) return row("off", "STEWARD_WATCHDOG_ALLOWANCES=0");
    const res = await runCommandResult(bin, ["tick", "--json"], { timeout: 60_000, env: { ...process.env, PATH: checkPath() } });
    if (res.code !== 0) return row("unavailable", res.timedOut ? "pace-check tick timed out" : `pace-check exited ${res.code}: ${lastLineOf(res.stderr)}`);
    const report = JSON.parse(lastLineOf(res.stdout)) as {
      released?: string[];
      held?: string[];
      top_only_alerts?: string[];
      room_offers?: string[];
      unranked?: { thread: string; title: string; plan: string }[];
      unranked_threads?: string[];
      top_only_plans?: string[];
      room_offer_plans?: string[];
      flush_errors?: number;
    };
    const released = Array.isArray(report.released) ? report.released : [];
    const held = Array.isArray(report.held) ? report.held : [];
    const topAlerts = Array.isArray(report.top_only_alerts) ? report.top_only_alerts : [];
    const roomOffers = Array.isArray(report.room_offers) ? report.room_offers : [];
    const unranked = Array.isArray(report.unranked) ? report.unranked : [];
    const coord = readThreadId().threadId;
    let unsent = 0;
    const ackUnranked: string[] = [];
    const ackTopPlans: string[] = [];
    const ackRoomPlans: string[] = [];

    for (let i = 0; i < topAlerts.length; i++) {
      const sent = await deliverNotice("pace-check", coord, topAlerts[i]!, { items: ["pace-check-top-only"] });
      if (sent.ok) {
        const p = report.top_only_plans?.[i];
        if (p) ackTopPlans.push(p);
      } else unsent += 1;
    }
    if (unranked.length > 0) {
      const lines = unranked.map((u) => `- ${u.thread} (${u.plan}): ${u.title} — run \`pace-check mark ${u.thread} --rank N\``);
      const text = `Unranked lead(s) passed pace-check:\n${lines.join("\n")}`;
      const ok = (collectNotices() && await collectUpdate(runCommandResult, "coordinator", text))
        || (await deliverNotice("pace-check", coord, text, { items: unranked.map((u) => u.thread) })).ok;
      if (ok) {
        for (const u of unranked) ackUnranked.push(u.thread);
      } else unsent += 1;
    }
    if (roomOffers.length > 0) {
      const text = roomOffers.join("\n");
      const ok = (collectNotices() && await collectUpdate(runCommandResult, "coordinator", text, "pace-check-room"))
        || (await deliverNotice("pace-check", coord, text, { items: ["pace-check-room"] })).ok;
      if (ok) {
        for (const p of report.room_offer_plans ?? []) if (p) ackRoomPlans.push(p);
      } else unsent += 1;
    }
    if (ackUnranked.length || ackTopPlans.length || ackRoomPlans.length) {
      await runCommandResult(bin, ["ack-notices"], {
        timeout: 15_000,
        input: JSON.stringify({ unranked: ackUnranked, top_only_plans: ackTopPlans, room_offer_plans: ackRoomPlans }),
        env: { ...process.env, PATH: checkPath() },
      });
    }
    const flushErrors = typeof report.flush_errors === "number" ? report.flush_errors : 0;
    const outcome = unsent > 0 || flushErrors > 0 ? "not-sent" : (topAlerts.length + unranked.length + roomOffers.length) > 0 ? "told" : released.length > 0 ? "released" : "ok";
    return row(outcome, "", { released, heldCount: held.length, topAlerts: topAlerts.length, unrankedCount: unranked.length, roomOffers: roomOffers.length, flushErrors, checkedAt: new Date(now).toISOString() });
  } catch (err) {
    return row("unavailable", String((err as Error).message ?? err).split("\n")[0]);
  }
}

export { warnAllowances, wakeOnSlotOpen, tickPaceCheck };
