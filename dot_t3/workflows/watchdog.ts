import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { runCommand as runIntentCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, makeAskOwner, readThreadId } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { gateSendsOn, processOpenItems } from "../../.local/share/agent-harness/workflow_clients/stalled-items.ts";
import { scheduleApprovalNow, approvalSkipDetail, stewardHostname, readWatchdogEnv as watchdogEnvFile, isEnvSwitchOff as watchdogCheckOff } from "../../.local/share/agent-harness/workflow_clients/schedule-approval.ts";
import { LOG_PATH, appendWorkflowLog, checkPath, runCommandResult } from "../../.local/share/agent-harness/workflow_clients/scheduled-runtime.ts";
import type { Candidates, MergeFacts, MergeGap } from "../../.local/share/agent-harness/workflow_clients/watchdog-scan.ts";
import { candidateCountOf, dropUntold, markMergeGapTold, mergeGapDue, mergeGapLine, noteTold, readJsonlRows, scanCandidates as scanSystem, scanThreadsProof as scanProof, judgeQuiet, quietSteps, quietStepOf, watchdogNow, watchdogPaths as resolvePaths, deliverNotice, pendingAsks, trackGatesNow, scanOwnIncompleteApproval, summarizeCandidates, runTriage, runText, noticeCuts } from "../../.local/share/agent-harness/workflow_clients/watchdog-scan.ts";

const { workflow, step, every } = T3;
const SCAN_DETAIL_MAX = 4000;

const HOUR = 3_600_000;

// The action log is shared with other commands. Only a completed land or an approved owner override
// for this exact main commit covers it. A refused attempt or a matching PR head is not a receipt.
export function missingReceipts(commits: string[], rows: Record<string, unknown>[]): string[] {
  const covered = new Set(rows.filter(r =>
    (r.action === "land" && r.outcome === "merged") ||
    (r.action === "owner-override" && r.outcome === "approved")
  ).map(r => r.merge_sha));
  return commits.filter(sha => !covered.has(sha));
}

// Enable WATCHDOG_MAIN_MERGE_AUDIT=1 on the host writing land receipts once land ships.
// First activation pins the tip unless an explicit boundary requests history. A saved tip always wins.
export function auditRange(tip: string, previous?: string, since = ""): string[] {
  if (previous) return [`${previous}..${tip}`];
  if (!since) return [];
  if (/^[0-9a-f]{7,40}$/i.test(since)) return [`${since}..${tip}`];
  const at = Date.parse(since);
  if (!/^\d{4}-\d{2}-\d{2}(?:T|$)/.test(since) || !Number.isFinite(at)) throw Error("Expected a commit SHA or ISO date");
  return [`--since=@${Math.ceil(at / 1000)}`, tip];
}

async function scanMainMerges(now: number, state: Record<string, string>): Promise<string[]> {
  const config = watchdogEnvFile();
  if ((process.env.WATCHDOG_MAIN_MERGE_AUDIT ?? config.WATCHDOG_MAIN_MERGE_AUDIT) !== "1") return [];
  if (state.tip && now - Number(state.checkedAt) < HOUR) return [];
  const repo = process.env.STEWARD_CHEZMOI_REPO || path.join(os.homedir(), ".local/share/chezmoi");
  const start = Date.now();
  try {
    const git = (...args: string[]) => runText("git", ["-C", repo, ...args], { timeout: 60_000 });
    await git("fetch", "--quiet", "origin", "main");
    const tip = (await git("rev-parse", "origin/main")).trim();
    const since = (process.env.WATCHDOG_MAIN_MERGE_AUDIT_SINCE ?? config.WATCHDOG_MAIN_MERGE_AUDIT_SINCE ?? "").trim();
    const range = auditRange(tip, state.tip, since);
    const commits = range.length ? (await git("rev-list", "--first-parent", ...range)).trim().split("\n").filter(Boolean) : [];
    const file = path.join(path.dirname(LOG_PATH), "../coordinator/actions.jsonl");
    const rows = commits.length ? readJsonlRows(file) : [];
    const missing = missingReceipts(commits, rows);
    appendWorkflowLog("watchdog-hourly", missing.length ? "unmatched" : "ok", missing.join(" "), {
      action: "main-merge-audit", tip, baseline: state.tip || since || tip, checked: commits.length, missing, duration_ms: Date.now() - start,
    });
    state.checkedAt = String(now);
    state.tip = tip;
    delete state.auditError;
    return missing.map(sha => `main commit ${sha} has no land or owner override record`);
  } catch {
    appendWorkflowLog("watchdog-hourly", "unavailable", "cannot read main or actions.jsonl", {
      action: "main-merge-audit", duration_ms: Date.now() - start,
    });
    if (state.auditError) return [];
    state.auditError = "unavailable";
    return ["main merge audit cannot read main or actions.jsonl"];
  }
}

export function mainFault(output: string): string {
  const line = output.split("\n").find(l => /^dotfiles: (GREEN|RED|UNTESTED|ERROR)\b/.test(l));
  if (!line || line.startsWith("dotfiles: ERROR")) return "cannot read dotfiles main status";
  return line.startsWith("dotfiles: RED") ? line.slice(0, 240) : "";
}

async function scanMain(now: number, state: Record<string, string>): Promise<string[]> {
  const fresh: string[] = [];
  // One host checks CI. The pod has no owner credentials or checkout.
  const bin = path.join(os.homedir(), ".local/bin/ci-main-status");
  if (stewardHostname() === "omarchy" && fs.existsSync(bin)) {
    const result = await runCommandResult(bin, ["dotfiles"], { timeout: 60_000, env: { ...process.env, PATH: checkPath() } });
    const fault = mainFault(result.stdout);
    if (fault && fault !== state.fault) fresh.push(fault);
    state.fault = fault;
  }
  return fresh.concat(await scanMainMerges(now, state));
}

// How many pull requests are open and not drafts, and when one last merged into main.
const MERGE_FACTS_QUERY = `query{repository(owner:"cartwmic",name:"dotfiles"){
  open:pullRequests(states:OPEN,first:100){nodes{isDraft}}
  merged:pullRequests(states:MERGED,baseRefName:"main",first:20,orderBy:{field:UPDATED_AT,direction:DESC}){nodes{mergedAt}}}}`;
const MERGE_FACTS_JQ = "{open:([.data.repository.open.nodes[]|select(.isDraft|not)]|length),lastMerge:([.data.repository.merged.nodes[].mergedAt]|max)}";

async function scanMergeGap(now: number, told?: string): Promise<MergeGap | undefined> {
  if (stewardHostname() !== "omarchy") return undefined; // one host has the owner's GitHub login
  const gh = async (...args: string[]) => {
    const result = await runCommandResult("gh", ["api", ...args], { timeout: 30_000, env: { ...process.env, PATH: checkPath() } });
    if (result.code !== 0) throw Error(result.stderr.trim().split("\n")[0] || `gh exited ${result.code}`);
    return result.stdout.trim();
  };
  try {
    const facts = JSON.parse(await gh("graphql", "-f", `query=${MERGE_FACTS_QUERY}`, "--jq", MERGE_FACTS_JQ)) as MergeFacts;
    if (!Number.isFinite(Date.parse(facts.lastMerge))) throw Error("GitHub names no merge into main");
    if (!mergeGapDue(facts, now, told)) return undefined;
    const testRun = await gh("repos/cartwmic/dotfiles/actions/runs?per_page=1", "--jq", ".workflow_runs[0].created_at");
    const actions = readJsonlRows(path.join(path.dirname(LOG_PATH), "../coordinator/actions.jsonl"), 4 * 1024 * 1024);
    const tries = actions.filter(row => row.repo === "cartwmic/dotfiles" && (row.action === "review" || row.action === "land")).map(row => String(row.ts));
    const lastTry = [testRun, ...tries].filter(at => Number.isFinite(Date.parse(at))).sort().at(-1) ?? facts.lastMerge;
    return { line: mergeGapLine(facts, now, lastTry), lastMerge: facts.lastMerge };
  } catch (err) {
    // GitHub that cannot be read is already told by the check of main. The next scan tries again.
    appendWorkflowLog("watchdog-hourly", "unavailable", String((err as Error).message ?? err), { action: "merge-gap" });
    return undefined;
  }
}

function watchdogPaths() {
  return resolvePaths(
    path.join(os.homedir(), ".local/share/coordinator/pane-bin/ledger"),
    path.join(os.homedir(), ".local/share/coordinator-workspace/STATE.md"),
  );
}

function scanThreadsProof(proof: { t3Db: string; alertedPath: string }, now = watchdogNow()) {
  return scanProof(proof, now, watchdogPaths());
}

function scanCandidates(now: number) {
  return scanSystem(now, watchdogPaths(), scanMain, scanMergeGap);
}

export function onlyLedgerTimeouts(c: Candidates): boolean {
  return c.sourceErrors >= 1 && (c.ledgerTimeouts ?? 0) === c.sourceErrors &&
    !c.agentCheckErrors && !c.mainAlerts && !c.notifyFailures &&
    c.readbackFailures === c.cardReadbackFailures && c.cardNoticeFailures <= c.cardReadbackFailures &&
    candidateCountOf(c) === c.sourceErrors;
}

export function alertFingerprint(deterministic: string, details: string[], failureIds: string[] = []): string {
  const evidence = [deterministic, [...details].sort()];
  if (failureIds.length) evidence.push([...failureIds].sort());
  return createHash("sha256").update(JSON.stringify(evidence)).digest("hex");
}

export function stuckNotice(lines: string[]): string {
  return ["Watchdog: this looks stuck. Nothing was changed; this only flags it.", ...lines.map((l) => `- ${l}`)].join("\n");
}

// As many whole lines as fit a card title, and how many were left out.
export function firstLines(lines: string[], room = 160): string {
  let text = "";
  for (const [i, line] of lines.entries()) {
    const next = text === "" ? line.slice(0, room) : `${text}; ${line}`;
    if (next.length > room) return `${text}; and ${lines.length - i} more`;
    text = next;
  }
  return text;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

// Only static validation messages are safe to log. Never include question values.
class OpenAlertsValidationError extends Error {}

// Validate the whole list before accepting a match, including entries after it.
export function matchOpenAlerts(questions: unknown, fingerprint: string) {
  if (!Array.isArray(questions)) throw new OpenAlertsValidationError("expected an array of open questions");
  let matchedRunId: string | undefined;
  const untaggedRunIds: string[] = [];
  for (const q of questions) {
    if (!isRecord(q) || typeof q.name !== "string") throw new OpenAlertsValidationError("expected a question with a string name");
    if (q.name !== "watchdog-alert") continue;
    if (typeof q.runId !== "string" || !q.runId.trim()) throw new OpenAlertsValidationError("watchdog-alert requires a non-empty runId");
    if (!isRecord(q.request)) throw new OpenAlertsValidationError("watchdog-alert requires a request object");
    const { data } = q.request;
    if (data !== undefined && !isRecord(data)) throw new OpenAlertsValidationError("watchdog-alert data must be an object");
    const key = data?.fingerprint;
    if (key === undefined) {
      untaggedRunIds.push(q.runId);
    } else if (typeof key !== "string" || !key.trim()) {
      throw new OpenAlertsValidationError("watchdog-alert fingerprint must be a non-empty string");
    } else if (key === fingerprint) {
      matchedRunId ??= q.runId;
    }
  }
  return { matchedRunId, untaggedRunIds };
}

// T3 lists only unanswered questions. A failed lookup must never hide an alert.
async function alertWaiting(fingerprint: string): Promise<string | undefined> {
  const { t3Bin, t3QuestionsFile } = watchdogPaths();
  try {
    const text = t3QuestionsFile ? fs.readFileSync(t3QuestionsFile, "utf8")
      : await runText(t3Bin, ["workflow", "questions", "--json"], { timeout: 5_000 });
    const { matchedRunId, untaggedRunIds } = matchOpenAlerts(JSON.parse(text), fingerprint);
    for (const untaggedRunId of untaggedRunIds) {
      appendWorkflowLog("watchdog-hourly", "dedup-skip-untagged", "missing alert fingerprint", { untaggedRunId });
    }
    return matchedRunId;
  } catch (err) {
    // Parser messages can quote question text and execFile errors can include private stderr.
    let reason = "lookup failed";
    if (err instanceof OpenAlertsValidationError) reason = err.message;
    else if (isRecord(err)) {
      if (err.name === "SyntaxError") reason = "SyntaxError: malformed JSON";
      else if (err.killed === true) reason = "timed out";
      else if (typeof err.code === "number") reason = `exit ${err.code}`;
      else if (typeof err.code === "string") reason = err.code;
      else if (typeof err.signal === "string") reason = `signal ${err.signal}`;
    }
    appendWorkflowLog("watchdog-hourly", "dedup-unavailable", `cannot read open questions: ${reason}`);
  }
}

// Crash-aware watchdog (every 10 minutes). Zero model calls when the deterministic scan finds nothing; the scan is always logged before anything can pause the run.
const watchdogHelpers = makeAskOwner(T3, { Effect, Schema, runCommand: runIntentCommand }, { workflow: "watchdog-hourly" });
export { runText as runCommand, scanCandidates, scanThreadsProof, judgeQuiet, quietSteps, quietStepOf, processOpenItems };
workflow(
  "watchdog-hourly",
  {
    version: 1,
    payload: Schema.Struct({ proof: Schema.optionalKey(Schema.Struct({ t3Db: Schema.String, alertedPath: Schema.String })) }),
    returns: Schema.Struct({ outcome: Schema.String, errorsLastHour: Schema.Number, candidateCount: Schema.Number, triage: Schema.String }),
    triggers: [every("10 minutes")],
  },
  Effect.fn(function* (payload: { proof?: { t3Db: string; alertedPath: string } }) {
    const check = yield* step(
      "scan-recent-logs",
      {
        returns: Schema.Struct({
          enabled: Schema.Boolean,
          errorsLastHour: Schema.Number,
          workflowFailures: Schema.Number,
          crashedRuns: Schema.Number,
          notifyFailures: Schema.Number,
          traceErrors: Schema.Number,
          planeSyncFailures: Schema.Number,
          planeSyncStale: Schema.Number,
          linksExpiring: Schema.Number,
          missedWakes: Schema.Number,
          incompleteApprovals: Schema.Number,
          candidateCount: Schema.Number,
          details: Schema.String,
          failureIds: Schema.optionalKey(Schema.Array(Schema.String)),
          // The stuck-work lines. A run journaled before this field keeps the rule it started with (see oldRunCard).
          stuck: Schema.optionalKey(Schema.Array(Schema.String)),
          lostNotices: Schema.optionalKey(Schema.Array(Schema.String)),
          carriedOver: Schema.optionalKey(Schema.Number),
          mergeGap: Schema.optionalKey(Schema.Struct({ line: Schema.String, lastMerge: Schema.String })),
          // Set when the scan came from scanOwnIncompleteApproval.
          ownApproval: Schema.optionalKey(Schema.Boolean),
          churnAlerts: Schema.optionalKey(Schema.Number),
          // Added with the thread and steward checks; optional so a run journaled before them still replays.
          mainAlerts: Schema.optionalKey(Schema.Number),
          stalledThreads: Schema.optionalKey(Schema.Number),
          threadCheckFailures: Schema.optionalKey(Schema.Number),
          orphanSubagents: Schema.optionalKey(Schema.Number),
          stewardFaults: Schema.optionalKey(Schema.Number),
          // Added with the quiet-thread check: ids only (never message text), optional so a run journaled before it still replays.
          quietItems: Schema.optionalKey(Schema.Array(Schema.Struct({ threadId: Schema.String, msgId: Schema.String, step: Schema.Number, quietMinutes: Schema.Number }))),
          proof: Schema.optionalKey(Schema.Boolean),
          // Hard signals are optional so a run journaled before them still replays.
          sourceErrors: Schema.optionalKey(Schema.Number),
          ongoingSourceErrors: Schema.optionalKey(Schema.Number),
          ledgerTimeouts: Schema.optionalKey(Schema.Number),
          livenessSources: Schema.optionalKey(Schema.Number),
          sourceStatus: Schema.optionalKey(Schema.String),
          livenessItems: Schema.optionalKey(Schema.Number),
          livenessFlagged: Schema.optionalKey(Schema.Number),
          readbackFailures: Schema.optionalKey(Schema.Number),
          // Added with the delivery records: the card's own notice failures, and the notices cut to the cap. Optional, so a run journaled before them still replays.
          cardReadbackFailures: Schema.optionalKey(Schema.Number),
          cardNoticeFailures: Schema.optionalKey(Schema.Number),
          noticeCut: Schema.optionalKey(Schema.Number),
          // Added with gate tracking (B1): optional, so a run journaled before it replays with `gates` undefined, which callers read as { ran: false }.
          gates: Schema.optionalKey(Schema.Struct({ ran: Schema.Boolean, ok: Schema.Boolean, trackedAt: Schema.String, waitingThreads: Schema.Array(Schema.String) })),
        }),
      },
      Effect.gen(function* () {
        const watchdogApproval = scheduleApprovalNow("watchdog-hourly");
        if (!watchdogApproval.ok) {
          appendWorkflowLog("watchdog-hourly", "skipped-disabled", approvalSkipDetail(watchdogApproval.reason, stewardHostname()));
          // An incomplete approval of the watchdog itself is alerted (once), because no other workflow watches it.
          const own = watchdogApproval.reason === "approval-incomplete" ? yield* Effect.promise(() => scanOwnIncompleteApproval()) : undefined;
          if (own && candidateCountOf(own) > 0) {
            return { enabled: true, errorsLastHour: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: own.incompleteApprovals, candidateCount: candidateCountOf(own), readbackFailures: own.readbackFailures, details: own.details.join("\n"), mainAlerts: own.mainAlerts, stuck: own.stuck, lostNotices: own.lostNotices, carriedOver: own.carriedOver ?? 0, ownApproval: true };
          }
          return { enabled: false, errorsLastHour: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: 0, candidateCount: 0, details: "" };
        }
        if (payload?.proof) {
          const proofFound = yield* Effect.promise(() => scanThreadsProof(payload.proof!));
          const proofCount = candidateCountOf(proofFound);
          appendWorkflowLog("watchdog-hourly", "proof", proofFound.details.join("; "), { action: "watchdog-scan-proof", threads: proofFound.threadsInfo, stalledThreads: proofFound.stalledThreads, threadCheckFailures: proofFound.threadCheckFailures, threadCheckStreak: proofFound.threadCheckStreak, orphanSubagents: proofFound.orphanSubagents, quiet: proofFound.quietInfo, quietThreads: proofFound.quietThreads, quietToJudge: proofFound.quietToJudge, candidateCount: proofCount  }, SCAN_DETAIL_MAX);
          return { enabled: true, errorsLastHour: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: 0, candidateCount: proofCount, details: proofFound.details.join("\n"), stalledThreads: proofFound.stalledThreads, threadCheckFailures: proofFound.threadCheckFailures, orphanSubagents: proofFound.orphanSubagents, stewardFaults: 0, quietItems: proofFound.quietItems, proof: true };
        }
        // Gate tracking (B1) runs after the proof return above, so a proof run never touches the real open-items.json.
        const gatesTracked = yield* Effect.promise(() => trackGatesNow());
        const found = yield* Effect.promise(() => scanCandidates(watchdogNow()));
        const candidateCount = candidateCountOf(found);
        // The hard-signal and standing counts. The same values go on the scan row and in the return, so the two cannot drift.
        const measures = {
          mainAlerts: found.mainAlerts,
          sourceErrors: found.sourceErrors,
          ongoingSourceErrors: found.ongoingSourceErrors ?? 0,
          ledgerTimeouts: found.ledgerTimeouts ?? 0,
          livenessSources: found.livenessSources,
          livenessItems: found.livenessItems,
          sourceStatus: found.sourceStatus,
          livenessFlagged: found.livenessFlagged,
          readbackFailures: found.readbackFailures,
          cardReadbackFailures: found.cardReadbackFailures,
          cardNoticeFailures: found.cardNoticeFailures,
          noticeCut: noticeCuts(),
          carriedOver: found.carriedOver ?? 0,
          ...(found.mergeGap ? { mergeGap: found.mergeGap } : {}),
        };
        // Logged here, inside the scan, so a run that later pauses or waits on a question has still left its record. With no candidates the row never says quiet after a failure:
        // a failed read-back gives receipt-unconfirmed (it wins when both counts are set, as in the return below), and a failed send gives notice-unsent. Both totals stay on the row.
        const quietOutcome = found.readbackFailures > 0 ? "receipt-unconfirmed" : found.notifyFailures > 0 ? "notice-unsent" : "quiet";
        appendWorkflowLog("watchdog-hourly", candidateCount > 0 ? "candidates" : quietOutcome, found.details.join("; "), {
          action: "watchdog-scan",
          agentCheckErrors: found.agentCheckErrors,
          workflowFailures: found.workflowFailures,
          crashedRuns: found.crashedRuns,
          notifyFailures: found.notifyFailures,
          traceErrors: found.traceErrors,
          planeSyncFailures: found.planeSyncFailures,
          planeSyncStale: found.planeSyncStale,
          linksExpiring: found.linksExpiring,
          missedWakes: found.missedWakes,
          churnAlerts: found.churnAlerts,
          incompleteApprovals: found.incompleteApprovals,
          stalledThreads: found.stalledThreads,
          threadCheckFailures: found.threadCheckFailures,
          threadCheckStreak: found.threadCheckStreak,
          orphanSubagents: found.orphanSubagents,
          stewardFaults: found.stewardFaults,
          ...measures,
          relayUnreadable: found.relayUnreadable,
          threads: found.threadsInfo,
          stewards: found.stewardsInfo,
          quiet: found.quietInfo || "ok",
          quietThreads: found.quietThreads,
          quietToJudge: found.quietToJudge,
          candidateCount,
        }, SCAN_DETAIL_MAX);
        return {
          enabled: true,
          errorsLastHour: found.agentCheckErrors,
          workflowFailures: found.workflowFailures,
          crashedRuns: found.crashedRuns,
          notifyFailures: found.notifyFailures,
          traceErrors: found.traceErrors,
          planeSyncFailures: found.planeSyncFailures,
          planeSyncStale: found.planeSyncStale,
          linksExpiring: found.linksExpiring,
          missedWakes: found.missedWakes,
          churnAlerts: found.churnAlerts,
          incompleteApprovals: found.incompleteApprovals,
          stalledThreads: found.stalledThreads,
          threadCheckFailures: found.threadCheckFailures,
          orphanSubagents: found.orphanSubagents,
          stewardFaults: found.stewardFaults,
          ...measures,
          candidateCount,
          details: found.details.join("\n"),
          failureIds: found.failureIds ?? [],
          stuck: found.stuck,
          lostNotices: found.lostNotices,
          quietItems: found.quietItems,
          gates: gatesTracked,
        };
      }),
    );

    if (!check.enabled) {
      return { outcome: "skipped-disabled", errorsLastHour: 0, candidateCount: 0, triage: "skipped" };
    }

    // The quiet-thread judge: after the scan and before every early return, so it runs on ticks with no hard fault and is not held up by an owner card. It runs only when the scan found threads new to judge,
    // so a healthy tick makes no model call. judgeQuiet never rejects: a failure is a row and the threads are tried again next tick.
    const quietItems = check.quietItems ?? [];
    if (quietItems.length > 0) {
      const watchdogPathsNow = watchdogPaths();
      yield* step(
        "judge-quiet-threads",
        { returns: Schema.Struct({ judged: Schema.Number, handoffs: Schema.Number, errors: Schema.Number, notice: Schema.String }) },
        Effect.gen(function* () {
          return yield* Effect.promise(() =>
            judgeQuiet(watchdogNow(), quietItems.map((i) => ({ threadId: i.threadId, msgId: i.msgId, step: i.step, quietMinutes: i.quietMinutes })), {
              t3Db: payload?.proof ? payload.proof.t3Db : watchdogPathsNow.t3Db,
              alertedPath: payload?.proof ? payload.proof.alertedPath : watchdogPathsNow.alertedPath,
              proof: payload?.proof !== undefined,
            }),
          );
        }),
      );
    }

    // A proof run (see scanThreadsProof) ends here: no triage, no question, and no change to the real alerted file.
    if (check.proof) return { outcome: "proof", errorsLastHour: 0, candidateCount: check.candidateCount, triage: "skipped" };

    // Open items (S1): paused runs are told to their owner, laddered, and carded at 12 h here, outside the candidate count. Only a complete scan reaches this step (the incomplete-approval
    // branch above leaves `quietItems` out). processOpenItems never throws; a failure is a row and a result, so this step cannot pause the watchdog.
    if (check.quietItems !== undefined) {
      const p = watchdogPaths();
      yield* step(
        "process-open-items",
        { returns: Schema.Struct({ ok: Schema.Boolean, detail: Schema.String, tracked: Schema.Number, sent: Schema.Number, carded: Schema.Number, cleared: Schema.Number }) },
        Effect.gen(function* () {
          return yield* Effect.promise(() =>
            processOpenItems(watchdogNow(), {
              runCmd: runIntentCommand,
              sendToThread: (threadId: string, message: string) => deliverNotice("open-items", threadId, message),
              readThreadId: () => readThreadId(),
              appendWorkflowRow,
              logPath: LOG_PATH,
              openItemsPath: p.openItemsPath,
              t3Bin: p.t3Bin,
              t3PausedListFile: p.t3PausedListFile,
              t3QuestionsFile: p.t3QuestionsFile,
              pendingAsks,
              openDisabled: watchdogCheckOff("STEWARD_WATCHDOG_OPEN"),
              gatesOn: gateSendsOn(process.env.STEWARD_WATCHDOG_GATES, watchdogEnvFile().STEWARD_WATCHDOG_GATES),
            }),
          );
        }),
      );
    }

    const found: Candidates = {
      mainAlerts: check.mainAlerts ?? 0,
      agentCheckErrors: check.errorsLastHour,
      workflowFailures: check.workflowFailures,
      crashedRuns: check.crashedRuns,
      notifyFailures: check.notifyFailures,
      traceErrors: check.traceErrors,
      planeSyncFailures: check.planeSyncFailures,
      planeSyncStale: check.planeSyncStale,
      linksExpiring: check.linksExpiring,
      missedWakes: check.missedWakes,
      churnAlerts: check.churnAlerts ?? 0,
      incompleteApprovals: check.incompleteApprovals,
      stalledThreads: check.stalledThreads ?? 0,
      threadCheckFailures: check.threadCheckFailures ?? 0,
      threadCheckStreak: 0,
      orphanSubagents: check.orphanSubagents ?? 0,
      stewardFaults: check.stewardFaults ?? 0,
      threadsInfo: "",
      stewardsInfo: "",
      quietInfo: "",
      quietThreads: 0,
      quietToJudge: 0,
      quietItems: [],
      quietLeft: [],
      // The hard-signal counts come from the scan step's own return (Trust 2.2a); spelled out so the Candidates type is complete.
      sourceErrors: check.sourceErrors ?? 0,
      ongoingSourceErrors: check.ongoingSourceErrors ?? 0,
      ledgerTimeouts: check.ledgerTimeouts ?? 0,
      livenessSources: check.livenessSources ?? 0,
      livenessItems: check.livenessItems ?? 0,
      livenessFlagged: check.livenessFlagged ?? 0,
      readbackFailures: check.readbackFailures ?? 0,
      cardReadbackFailures: check.cardReadbackFailures ?? 0,
      cardNoticeFailures: check.cardNoticeFailures ?? 0,
      sourceStatus: check.sourceStatus ?? "ledger=not-read",
      details: check.details ? check.details.split("\n") : [],
      stuck: [...(check.stuck ?? [])],
      lostNotices: [...(check.lostNotices ?? [])],
      carriedOver: check.carriedOver ?? 0,
    };
    // Recheck the actual signals at the notification boundary. A stale journal total or
    // a standing (already delivered) flag must never trigger triage, an info card or its wake.
    const deterministic = summarizeCandidates(found);
    const actionable = check.candidateCount > 0 && deterministic !== "";

    // The gap between merges is one more line in the stuck-work message, and never a reason for one of the steps below: no model call and no card.
    const flagStuck = () => step(
      "flag-stuck-work",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        const gap = check.mergeGap;
        const lines = gap ? [...found.stuck, gap.line] : found.stuck;
        const sent = yield* Effect.promise(() => deliverNotice("stuck-work", coordinatorId, stuckNotice(lines), 1, {
          items: found.stuck,
          once: gap ? { line: gap.line, rest: found.stuck.length ? stuckNotice(found.stuck) : "" } : undefined,
          subject: check.ownApproval ? "approval" : undefined,
          told: (saved) => {
            dropUntold(saved, { stuck: found.stuck });
            if (gap) markMergeGapTold(saved, gap);
          },
        }));
        return { ok: sent.ok === true };
      }),
    );
    const coordinatorId = readThreadId().threadId;
    if (!actionable && check.mergeGap) yield* flagStuck();

    // Only a card's own read-back failed (it is not a candidate, so it opens no card about itself). That is still no healthy tick: the row says so, and nothing is triaged or carded.
    // The outcome does not end in "-failed", so the watchdog does not count its own row as a workflow failure.
    if (!actionable && (check.readbackFailures ?? 0) > 0) {
      yield* step(
        "log-receipt-unconfirmed",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog("watchdog-hourly", "receipt-unconfirmed", `card notice not read back: ${check.cardReadbackFailures ?? 0}`, {
            action: "watchdog-readback",
            readbackFailures: check.readbackFailures,
            cardReadbackFailures: check.cardReadbackFailures ?? 0,
          });
          return { ok: true };
        }),
      );
      return { outcome: "receipt-unconfirmed", errorsLastHour: check.errorsLastHour, candidateCount: 0, triage: "skipped" };
    }

    // A failed send with no other candidate (the Main escalation, say) is logged and returned as notice-unsent, never healthy. No card, no triage, no model call: nothing is carded for a send that failed.
    // The outcome does not end in "-failed", so no run-end notice is sent and the failure is not re-counted on the next scan.
    if (!actionable && (check.notifyFailures ?? 0) > 0) {
      yield* step(
        "log-notice-unsent",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog("watchdog-hourly", "notice-unsent", `notices not sent: ${check.notifyFailures}`, { action: "watchdog-delivery", notifyFailures: check.notifyFailures });
          return { ok: true };
        }),
      );
      return { outcome: "notice-unsent", errorsLastHour: check.errorsLastHour, candidateCount: 0, triage: "skipped" };
    }

    if (!actionable) {
      yield* step(
        "log-healthy",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog("watchdog-hourly", "healthy", `errors=${check.errorsLastHour}`);
          return { ok: true };
        }),
      );
      return { outcome: "healthy", errorsLastHour: check.errorsLastHour, candidateCount: 0, triage: "skipped" };
    }

    const triage = yield* step(
      "semantic-triage",
      { returns: Schema.Struct({ ok: Schema.Boolean, severity: Schema.String, summary: Schema.String, action: Schema.String, detail: Schema.String }) },
      Effect.gen(function* () {
        return yield* Effect.promise(() => runTriage(found));
      }),
    );

    let flagged = true;
    if (found.stuck.length > 0 || check.mergeGap) flagged = (yield* flagStuck()).ok;

    // The owner gets a card only for main: a merge with no record, a red main, or a main that cannot be read. Everything else is a log row, with the triage verdict on it.
    // Stuck work the Coordinator was not told about still opens the card, so it is not lost.
    const untold = [...found.lostNotices, ...(flagged ? [] : found.stuck)];
    // A run journaled before `stuck` was scanned under the older rule, and its card may be open already: only an "info, acknowledge" verdict on soft signals opened none.
    const soft = !found.mainAlerts && !found.notifyFailures && !found.sourceErrors && !found.livenessFlagged && !found.readbackFailures;
    const oldRunCard = check.stuck === undefined && !(triage.ok && triage.severity === "info" && triage.action === "ack" && (soft || onlyLedgerTimeouts(found)));
    const carded = found.mainAlerts > 0 || untold.length > 0 || oldRunCard;
    if (!carded) {
      yield* step(
        "log-info-stop",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog("watchdog-hourly", "info-logged", deterministic, {
            candidateCount: check.candidateCount,
            workflowFailures: check.workflowFailures,
            crashedRuns: check.crashedRuns,
            notifyFailures: check.notifyFailures,
            stuck: found.stuck.length,
            triageOk: triage.ok,
            ...(triage.ok ? { triageSeverity: triage.severity, triageAction: triage.action } : { triageError: triage.detail }),
          });
          return { ok: true };
        }),
      );
      return { outcome: "info-logged", errorsLastHour: check.errorsLastHour, candidateCount: check.candidateCount, triage: triage.ok ? "ok" : "failed" };
    }

    // Both delivery paths use the scan's evidence. Triage only supplies severity and a suggested action.
    // The title is cut to fit the card, so what the owner must act on comes first: the fault on main, then the stopped work.
    const verdict = triage.ok ? `Watchdog [${triage.severity}, suggests ${triage.action}]: ` : "Watchdog (triage unavailable): ";
    const titleOf = (fault: string, lines: number) => {
      const named = untold.length > 0 ? `the Coordinator was not told: ${firstLines(untold, lines)}` : "";
      return verdict + (found.mainAlerts > 0 ? [fault, named] : [named, fault]).filter((part) => part !== "").join(". ");
    };
    const title = titleOf(deterministic, 160);
    // Many faults on main would push the stopped work off the card, so there each gets a share of the room.
    const cardTitle = found.mainAlerts > 0 && untold.length > 0 && title.length > 260
      ? titleOf(deterministic.length > 90 ? `${deterministic.slice(0, 89)}…` : deterministic, 80)
      : title;
    // Equal counts can describe different faults. Keep the full evidence out of the card.
    const fingerprint = alertFingerprint(deterministic, found.details, check.failureIds);
    const thread = yield* watchdogHelpers.resolveThread();
    const watchdogOwner = { run: "watchdog-hourly", threadId: thread.threadId, threadSource: thread.source };
    // The Coordinator notice for this card goes through deliverNotice, the one notice path (Trust 2.2a, row A3). The card itself opens with notify: false, so there is one send and no second notice.
    // The notice holds the literal "watchdog-alert" and the full title. If it fails, the card title says NOT NOTIFIED, as the card did before.
    // Journal the lookup with the notice so a resumed run cannot mistake its own card for a duplicate.
    const lines = { main: found.details.slice(0, found.mainAlerts), stuck: found.stuck, lostNotices: found.lostNotices };
    const cardNotice = yield* step(
      "notify-coordinator-card",
      { returns: Schema.Struct({ ok: Schema.Boolean, matchedRunId: Schema.optionalKey(Schema.String) }) },
      Effect.gen(function* () {
        const matchedRunId = yield* Effect.promise(() => alertWaiting(fingerprint));
        if (matchedRunId) {
          appendWorkflowLog("watchdog-hourly", "deduped", title, { fingerprint, matchedRunId });
          noteTold(lines);
          return { ok: true, matchedRunId };
        }
        const sent = yield* Effect.promise(() => deliverNotice("watchdog-alert", coordinatorId, `"watchdog-alert" card: ${title}`));
        noteTold(lines); // the scan is journaled, so this run opens the card even after a stop
        return { ok: sent.ok === true };
      }),
    );
    if (cardNotice.matchedRunId) {
      return { outcome: "deduped", errorsLastHour: check.errorsLastHour, candidateCount: check.candidateCount, triage: triage.ok ? "ok" : "failed" };
    }
    const cardNotified = cardNotice.ok;
    const choiceOpt = yield* watchdogHelpers.askOwner(
      "watchdog-alert",
      {
        title: ((cardNotified ? "" : "NOT NOTIFIED: ") + cardTitle).slice(0, 280),
        timeout: "4 hours",
        data: { fingerprint },
        notify: false,
        choices: [
          { value: "ack", description: "Acknowledge" },
          { value: "investigate", description: "Needs follow-up", requireReason: true },
          { value: "disable-all", description: "Disable all checks (`agent-check mode all off`)" },
        ],
      },
      watchdogOwner,
    );
    const choice = Option.isSome(choiceOpt) ? choiceOpt.value.choice : "timeout";
    const outcome = choice === "timeout" ? "alert-timeout" : `alerted:${choice}`;
    yield* step(
      "handle-watchdog-choice",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        let disableDetail = "";
        let disableOk = true;
        if (choice === "disable-all") {
          const { agentCheckBin } = watchdogPaths();
          // The promise never rejects (Effect.promise turns a rejection into a defect): the failure comes back as a message.
          const failure = yield* Effect.promise(async () => {
            try {
              if (!fs.existsSync(agentCheckBin)) throw new Error(`${agentCheckBin} not found`);
              await runText(agentCheckBin, ["mode", "all", "off"], { timeout: 5_000 });
              return "";
            } catch (err) {
              return String((err as Error).message ?? err).split("\n")[0] || "failed";
            }
          });
          if (failure) {
            disableOk = false;
            disableDetail = ` disable-all failed: ${failure}`;
          }
        }
        appendWorkflowLog("watchdog-hourly", outcome, `${deterministic}${disableDetail}`, {
          candidateCount: check.candidateCount,
          triageOk: triage.ok,
          ...(triage.ok ? { triageSeverity: triage.severity, triageAction: triage.action } : { triageError: triage.detail }),
          ...(choice === "disable-all" ? { disableOk } : {}),
        });
        return { ok: true };
      }),
    );
    return { outcome, errorsLastHour: check.errorsLastHour, candidateCount: check.candidateCount, triage: triage.ok ? "ok" : "failed" };
  }),
);
