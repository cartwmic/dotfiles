import { createHash } from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { runCommand as runIntentCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, makeAskOwner, readThreadId } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { gateSendsOn, processOpenItems } from "../../.local/share/agent-harness/workflow_clients/stalled-items.ts";
import { scheduleApprovalNow, approvalSkipDetail, stewardHostname, readWatchdogEnv as watchdogEnvFile, isEnvSwitchOff as watchdogCheckOff } from "../../.local/share/agent-harness/workflow_clients/schedule-approval.ts";
import { LOG_PATH, appendWorkflowLog, checkPath, runCommandResult } from "../../.local/share/agent-harness/workflow_clients/scheduled-runtime.ts";
import type { Candidates } from "../../.local/share/agent-harness/workflow_clients/watchdog-scan.ts";
import { candidateCountOf, readJsonlRows, scanCandidates as scanSystem, scanThreadsProof as scanProof, judgeQuiet, quietSteps, quietStepOf, watchdogNow, watchdogPaths as resolvePaths, deliverNotice, pendingAsks, trackGatesNow, scanOwnIncompleteApproval, summarizeCandidates, runTriage, runText, noticeCuts } from "../../.local/share/agent-harness/workflow_clients/watchdog-scan.ts";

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
  return scanSystem(now, watchdogPaths(), scanMain);
}

// A card's own missing receipt is diagnostic. Other missing receipts, failed sends
// and even below-threshold agent-check errors rule out a timeout-only scan.
export function onlyLedgerTimeouts(c: Candidates): boolean {
  return c.sourceErrors >= 1 && c.details.length === c.sourceErrors &&
    c.details.every(line => /^source-error thread-read ledger:.+: thread show timed out$/.test(line)) &&
    !c.agentCheckErrors && !c.mainAlerts && !c.notifyFailures &&
    c.readbackFailures === c.cardReadbackFailures && c.cardNoticeFailures <= c.cardReadbackFailures &&
    candidateCountOf(c) === c.sourceErrors;
}

export function alertFingerprint(deterministic: string, details: string[], failureIds: string[] = []): string {
  const evidence = [deterministic, [...details].sort()];
  if (failureIds.length) evidence.push([...failureIds].sort());
  return createHash("sha256").update(JSON.stringify(evidence)).digest("hex");
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

// Validate the whole list before accepting a match, including entries after it.
export function matchOpenAlerts(questions: unknown, fingerprint: string) {
  if (!Array.isArray(questions)) throw Error("expected an array of open questions");
  let matchedRunId: string | undefined;
  const legacy: { runId: string; title: string }[] = [];
  for (const q of questions) {
    if (!isRecord(q) || typeof q.name !== "string") throw Error("expected a question with a string name");
    if (q.name !== "watchdog-alert") continue;
    if (typeof q.runId !== "string" || !q.runId.trim()) throw Error("watchdog-alert requires a non-empty runId");
    if (!isRecord(q.request)) throw Error("watchdog-alert requires a request object");
    const { data, title } = q.request;
    if (data !== undefined && !isRecord(data)) throw Error("watchdog-alert data must be an object");
    const key = data?.fingerprint;
    if (key !== undefined && typeof key !== "string") throw Error("watchdog-alert fingerprint must be a string");
    if (!key) {
      if (typeof title !== "string") throw Error("expected a legacy watchdog-alert title");
      legacy.push({ runId: q.runId, title });
    } else if (key === fingerprint) {
      matchedRunId ??= q.runId;
    }
  }
  return { matchedRunId, legacy };
}

function lookupFailure(source: string, err: unknown): void {
  // JSON parser messages can quote private question text.
  const reason = err instanceof SyntaxError ? "SyntaxError: malformed JSON" : String(err);
  appendWorkflowLog("watchdog-hourly", "dedup-unavailable", `${source}: ${reason.slice(0, 200)}`);
}

// T3 lists only unanswered questions. A failed lookup must never hide an alert.
async function alertWaiting(fingerprint: string, deterministic: string): Promise<string | undefined> {
  const { t3Bin, t3QuestionsFile } = watchdogPaths();
  try {
    const text = t3QuestionsFile ? fs.readFileSync(t3QuestionsFile, "utf8")
      : await runText(t3Bin, ["workflow", "questions", "--json"], { timeout: 5_000 });
    const { matchedRunId, legacy } = matchOpenAlerts(JSON.parse(text), fingerprint);
    if (matchedRunId) return matchedRunId;

    // A matching title can be truncated and its triage can differ. Check the full saved scan.
    for (const { runId, title } of legacy) {
      const prefix = title.match(/^(?:NOT NOTIFIED: )?Watchdog (?:\[[^\]]+\]|\(triage unavailable\)): /)?.[0];
      let reason = "title mismatch";
      if (prefix && title === (prefix + deterministic).slice(0, 280)) {
        try {
          const shown = await runText(t3Bin, ["workflow", "show", runId, "--json"], { timeout: 5_000 });
          const skip = legacySkipReason(JSON.parse(shown), fingerprint);
          if (!skip) return runId;
          reason = skip;
        } catch (err) {
          lookupFailure(`cannot read run ${runId}`, err);
          return undefined;
        }
      }
      appendWorkflowLog("watchdog-hourly", "dedup-legacy-skip", reason, { legacyRunId: runId });
    }
  } catch (err) {
    lookupFailure("cannot read open questions", err);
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
          const own = watchdogApproval.reason === "approval-incomplete" ? scanOwnIncompleteApproval() : undefined;
          if (own && candidateCountOf(own) > 0) {
            return { enabled: true, errorsLastHour: 0, workflowFailures: 0, crashedRuns: 0, notifyFailures: 0, traceErrors: 0, planeSyncFailures: 0, planeSyncStale: 0, linksExpiring: 0, missedWakes: 0, incompleteApprovals: own.incompleteApprovals, candidateCount: candidateCountOf(own), details: own.details.join("\n") };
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
          livenessSources: found.livenessSources,
          livenessItems: found.livenessItems,
          sourceStatus: found.sourceStatus,
          livenessFlagged: found.livenessFlagged,
          readbackFailures: found.readbackFailures,
          cardReadbackFailures: found.cardReadbackFailures,
          cardNoticeFailures: found.cardNoticeFailures,
          noticeCut: noticeCuts(),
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
          incompleteApprovals: found.incompleteApprovals,
          stalledThreads: found.stalledThreads,
          threadCheckFailures: found.threadCheckFailures,
          threadCheckStreak: found.threadCheckStreak,
          orphanSubagents: found.orphanSubagents,
          stewardFaults: found.stewardFaults,
          ...measures,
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
          incompleteApprovals: found.incompleteApprovals,
          stalledThreads: found.stalledThreads,
          threadCheckFailures: found.threadCheckFailures,
          orphanSubagents: found.orphanSubagents,
          stewardFaults: found.stewardFaults,
          ...measures,
          candidateCount,
          details: found.details.join("\n"),
          failureIds: found.failureIds ?? [],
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
      livenessSources: check.livenessSources ?? 0,
      livenessItems: check.livenessItems ?? 0,
      livenessFlagged: check.livenessFlagged ?? 0,
      readbackFailures: check.readbackFailures ?? 0,
      cardReadbackFailures: check.cardReadbackFailures ?? 0,
      cardNoticeFailures: check.cardNoticeFailures ?? 0,
      sourceStatus: check.sourceStatus ?? "ledger=not-read",
      details: check.details ? check.details.split("\n") : [],
    };
    // Recheck the actual signals at the notification boundary. A stale journal total or
    // a standing (already delivered) flag must never trigger triage, an info card or its wake.
    const deterministic = summarizeCandidates(found);
    const actionable = check.candidateCount > 0 && deterministic !== "";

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

    const noHardSignals = !found.mainAlerts && !found.notifyFailures &&
      !found.sourceErrors && !found.livenessFlagged && !found.readbackFailures;
    if (triage.ok && triage.severity === "info" && triage.action === "ack" &&
        (noHardSignals || onlyLedgerTimeouts(found))) {
      yield* step(
        "log-info-stop",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          appendWorkflowLog("watchdog-hourly", "info-logged", deterministic, {
            candidateCount: check.candidateCount,
            workflowFailures: check.workflowFailures,
            crashedRuns: check.crashedRuns,
            notifyFailures: check.notifyFailures,
            triageSeverity: triage.severity,
            triageAction: triage.action,
          });
          return { ok: true };
        }),
      );
      return { outcome: "info-logged", errorsLastHour: check.errorsLastHour, candidateCount: check.candidateCount, triage: "ok" };
    }

    // Both delivery paths use the scan's evidence. Triage only supplies severity and a suggested action.
    const title = triage.ok
      ? `Watchdog [${triage.severity}, suggests ${triage.action}]: ${deterministic}`
      : `Watchdog (triage unavailable): ${deterministic}`;
    // Equal counts can describe different faults. Keep the full evidence out of the card.
    const fingerprint = alertFingerprint(deterministic, found.details, check.failureIds);
    const thread = yield* watchdogHelpers.resolveThread();
    const watchdogOwner = { run: "watchdog-hourly", threadId: thread.threadId, threadSource: thread.source };
    // The Coordinator notice for this card goes through deliverNotice, the one notice path (Trust 2.2a, row A3). The card itself opens with notify: false, so there is one send and no second notice.
    // The notice holds the literal "watchdog-alert" and the full title. If it fails, the card title says NOT NOTIFIED, as the card did before.
    const coordinatorId = readThreadId().threadId;
    // Journal the lookup with the notice so a resumed run cannot mistake its own card for a duplicate.
    const cardNotice = yield* step(
      "notify-coordinator-card",
      { returns: Schema.Struct({ ok: Schema.Boolean, matchedRunId: Schema.optionalKey(Schema.String) }) },
      Effect.gen(function* () {
        const matchedRunId = yield* Effect.promise(() => alertWaiting(fingerprint, deterministic));
        if (matchedRunId) {
          appendWorkflowLog("watchdog-hourly", "deduped", title, { fingerprint, matchedRunId });
          return { ok: true, matchedRunId };
        }
        const sent = yield* Effect.promise(() => deliverNotice("watchdog-alert", coordinatorId, `"watchdog-alert" card: ${title}`));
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
        title: ((cardNotified ? "" : "NOT NOTIFIED: ") + title).slice(0, 280),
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

// Only a readable waiting run with the same scan can stand in for a new alert.
export function legacySkipReason(shown: unknown, fingerprint: string): string | undefined {
  if (!isRecord(shown)) throw Error("expected a workflow response");
  const { run, steps } = shown;
  if (!isRecord(run)) throw Error("expected a run object");
  if (typeof run.workflow !== "string" || !run.workflow.trim() ||
      typeof run.status !== "string" || !run.status.trim()) throw Error("expected non-blank workflow and status");
  if (!Array.isArray(steps)) throw Error("expected an array of steps");
  if (run.workflow !== "watchdog-hourly") return "different workflow";
  if (run.status !== "waiting") return "run no longer waiting";
  const saved: unknown = steps.find(s => s?.name === "scan-recent-logs")?.result;
  if (!isRecord(saved) || typeof saved.details !== "string") throw Error("missing scan details");
  const { failureIds = [] } = saved;
  if (!Array.isArray(failureIds) || failureIds.some(id => typeof id !== "string" || !id.trim())) {
    throw Error("invalid scan failureIds");
  }
  // Older journals can omit optional counts. A present but invalid count makes the scan unreadable.
  const count = (key: string, fallback?: number): number => {
    const value = saved[key] === undefined ? fallback : saved[key];
    if (typeof value !== "number" || !Number.isInteger(value) || value < 0) throw Error(`invalid scan count: ${key}`);
    return value;
  };
  // These journal totals are not themselves signals.
  count("candidateCount");
  count("noticeCut", 0);
  const found: Candidates = {
    agentCheckErrors: count("errorsLastHour"),
    workflowFailures: count("workflowFailures"),
    crashedRuns: count("crashedRuns"),
    notifyFailures: count("notifyFailures"),
    traceErrors: count("traceErrors"),
    planeSyncFailures: count("planeSyncFailures"),
    planeSyncStale: count("planeSyncStale"),
    linksExpiring: count("linksExpiring"),
    missedWakes: count("missedWakes"),
    incompleteApprovals: count("incompleteApprovals"),
    mainAlerts: count("mainAlerts", 0),
    stalledThreads: count("stalledThreads", 0),
    threadCheckFailures: count("threadCheckFailures", 0),
    orphanSubagents: count("orphanSubagents", 0),
    stewardFaults: count("stewardFaults", 0),
    sourceErrors: count("sourceErrors", 0),
    livenessSources: count("livenessSources", 0),
    livenessItems: count("livenessItems", 0),
    livenessFlagged: count("livenessFlagged", 0),
    readbackFailures: count("readbackFailures", 0),
    cardReadbackFailures: count("cardReadbackFailures", 0),
    cardNoticeFailures: count("cardNoticeFailures", 0),
    details: saved.details ? saved.details.split("\n") : [],
    threadCheckStreak: 0, threadsInfo: "", stewardsInfo: "", sourceStatus: "",
    quietInfo: "", quietThreads: 0, quietToJudge: 0, quietItems: [], quietLeft: [],
  };
  if (saved.failureIds === undefined && found.workflowFailures > 0) {
    throw Error("ambiguous-legacy-scan: legacy workflow failure scan lacks failureIds");
  }
  if (failureIds.length !== found.workflowFailures) throw Error("invalid scan failureIds count");
  if (alertFingerprint(summarizeCandidates(found), found.details, failureIds) !== fingerprint) return "different scan";
}
