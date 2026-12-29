import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { runCommand as runIntentCommand } from "../../.local/share/agent-harness/agent_check/intent-check.ts";
import { appendWorkflowRow, phoneNoticeBin, readThreadId } from "../../.local/share/agent-harness/workflow_clients/ask-owner.ts";
import { gateSendsOn, processOpenItems } from "../../.local/share/agent-harness/workflow_clients/stalled-items.ts";
import { scheduleApprovalNow, approvalSkipDetail, stewardHostname, readWatchdogEnv as watchdogEnvFile, isEnvSwitchOff as watchdogCheckOff } from "../../.local/share/agent-harness/workflow_clients/schedule-approval.ts";
import { LOG_PATH, appendWorkflowLog, checkPath, lastLineOf, runCommandResult } from "../../.local/share/agent-harness/workflow_clients/scheduled-runtime.ts";
import type { DecisionRow, MergeFacts, MergeGap } from "../../.local/share/agent-harness/workflow_clients/watchdog-scan.ts";
import { candidateCountOf, mergeGapDue, mergeGapLine, readJsonlRows, scanCandidates as scanSystem, scanThreadsProof as scanProof, remindLeads, tellCirclesLeads, deliverInstallWakes, watchdogNow, watchdogPaths as resolvePaths, deliverNotice, pendingAsks, tellCoordinator, trackGatesNow, scanOwnIncompleteApproval, runText } from "../../.local/share/agent-harness/workflow_clients/watchdog-scan.ts";
import { warnAllowances, wakeOnSlotOpen, tickPaceCheck } from "../../.local/share/agent-harness/workflow_clients/allowance-warning.ts";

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

export function mainFault(output: string, result?: { stderr?: string; code?: number | null; timedOut?: boolean }): string {
  const line = output.split("\n").find(l => /^dotfiles: (GREEN|RED|UNTESTED|ERROR)\b/.test(l));
  if (line?.startsWith("dotfiles: RED")) return line;
  if (line && !line.startsWith("dotfiles: ERROR")) return "";
  const detail = line
    ? line.replace(/^dotfiles: ERROR\s*/, "").trim()
    : result?.timedOut
      ? "ci-main-status timed out"
      : lastLineOf(result?.stderr ?? "") || lastLineOf(output) || (result?.code != null ? `ci-main-status exited ${result.code}` : "");
  return detail ? `cannot read dotfiles main status: ${detail}` : "cannot read dotfiles main status";
}
// What is told about that fault: under the first line of a red main stand the failed commits and what to do about them.
const mainReport = (output: string, fault: string): string => (fault.startsWith("dotfiles: RED") ? output.slice(output.indexOf(fault)).trimEnd() : fault);

async function scanMain(now: number, state: Record<string, string>): Promise<string[]> {
  const fresh: string[] = [];
  // One host checks CI. The pod has no owner credentials or checkout.
  const bin = path.join(os.homedir(), ".local/bin/ci-main-status");
  if (stewardHostname() === "omarchy" && fs.existsSync(bin)) {
    const result = await runCommandResult(bin, ["dotfiles"], { timeout: 60_000, env: { ...process.env, PATH: checkPath() } });
    const fault = mainFault(result.stdout, result);
    if (fault && fault !== state.fault) fresh.push(mainReport(result.stdout, fault));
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
  return resolvePaths(path.join(os.homedir(), ".local/share/coordinator-workspace/STATE.md"));
}

function scanThreadsProof(proof: { t3Db: string; alertedPath: string }, now = watchdogNow()) {
  return scanProof(proof, now, watchdogPaths());
}

function scanCandidates(now: number, cards?: DecisionRow[]) {
  return scanSystem(now, watchdogPaths(), scanMain, scanMergeGap, cards);
}

// Crash-aware watchdog (every 10 minutes). It tells the Coordinator what it finds and never asks. The scan is always logged before anything is sent.
export { runText as runCommand, scanCandidates, scanThreadsProof, processOpenItems };
workflow(
  "watchdog-hourly",
  {
    version: 1,
    // `allowanceTest`: send one allowance message marked as a test, and do nothing else (docs/allowance-warning.md).
    payload: Schema.Struct({ proof: Schema.optionalKey(Schema.Struct({ t3Db: Schema.String, alertedPath: Schema.String })), allowanceTest: Schema.optionalKey(Schema.Boolean) }),
    returns: Schema.Struct({ outcome: Schema.String, errorsLastHour: Schema.Number, candidateCount: Schema.Number }),
    triggers: [every("10 minutes")],
  },
  Effect.fn(function* (payload: { proof?: { t3Db: string; alertedPath: string }; allowanceTest?: boolean }) {
    if (payload?.allowanceTest) {
      const test = yield* step(
        "test-allowance-warning",
        { returns: Schema.Struct({ outcome: Schema.String }) },
        Effect.gen(function* () {
          return { outcome: yield* Effect.promise(() => warnAllowances(watchdogNow(), true)) };
        }),
      );
      return { outcome: `allowance-test:${test.outcome}`, errorsLastHour: 0, candidateCount: 0 };
    }
    const check = yield* step(
      "scan-recent-logs",
      {
        returns: Schema.Struct({
          enabled: Schema.Boolean,
          errorsLastHour: Schema.Number,
          candidateCount: Schema.Number,
          details: Schema.String,
          // The lines the Coordinator is told. Optional, so a run journaled before them still replays.
          main: Schema.optionalKey(Schema.Array(Schema.String)),
          stuck: Schema.optionalKey(Schema.Array(Schema.String)),
          mergeGap: Schema.optionalKey(Schema.Struct({ line: Schema.String, lastMerge: Schema.String })),
          // The leads that get a reminder. Optional, so a run journaled before it still replays.
          leadsToRemind: Schema.optionalKey(Schema.Array(Schema.Struct({ threadId: Schema.String, stop: Schema.String, minutes: Schema.Number }))),
          circlesToTell: Schema.optionalKey(Schema.Array(Schema.Struct({ threadId: Schema.String, line: Schema.String }))),
          // Whether dotfiles-apply has registered install waiters for the watchdog to check/deliver. Optional, so older runs replay.
          hasInstallWaiters: Schema.optionalKey(Schema.Boolean),
          proof: Schema.optionalKey(Schema.Boolean),
          // Added with gate tracking (B1): optional, so a run journaled before it replays with `gates` undefined, which callers read as { ran: false }.
          gates: Schema.optionalKey(Schema.Struct({ ran: Schema.Boolean, ok: Schema.Boolean, trackedAt: Schema.String, waitingThreads: Schema.Array(Schema.String) })),
        }),
      },
      Effect.gen(function* () {
        const watchdogApproval = scheduleApprovalNow("watchdog-hourly");
        if (!watchdogApproval.ok) {
          appendWorkflowLog("watchdog-hourly", "skipped-disabled", approvalSkipDetail(watchdogApproval.reason, stewardHostname()));
          // An incomplete approval of the watchdog itself is alerted (once), because no other workflow watches it.
          const own = watchdogApproval.reason === "approval-incomplete" ? yield* Effect.promise(scanOwnIncompleteApproval) : undefined;
          if (own && candidateCountOf(own) > 0) {
            return { enabled: true, errorsLastHour: 0, candidateCount: candidateCountOf(own), details: [...own.main, ...own.details].join("\n"), main: own.main, stuck: own.stuck };
          }
          return { enabled: false, errorsLastHour: 0, candidateCount: 0, details: "" };
        }
        if (payload?.proof) {
          const proofFound = yield* Effect.promise(() => scanThreadsProof(payload.proof!));
          const proofCount = candidateCountOf(proofFound);
          appendWorkflowLog("watchdog-hourly", "proof", proofFound.details.join("; "), { action: "watchdog-scan-proof", threads: proofFound.threadsInfo, stalledThreads: proofFound.stalledThreads, threadCheckFailures: proofFound.threadCheckFailures, threadCheckStreak: proofFound.threadCheckStreak, orphanSubagents: proofFound.orphanSubagents, candidateCount: proofCount  }, SCAN_DETAIL_MAX);
          return { enabled: true, errorsLastHour: 0, candidateCount: proofCount, details: proofFound.details.join("\n"), proof: true };
        }
        // Gate tracking (B1) runs after the proof return above, so a proof run never touches the real open-items.json.
        const notices = path.join(os.homedir(), ".local/share/agent-harness/workflow_clients/notice_delivery.py");
        if (fs.existsSync(notices)) {
          const result = yield* Effect.promise(() => runCommandResult("python3", ["-IB", notices, "tick"], { timeout: 60_000, env: { ...process.env, PATH: checkPath() } }));
          if (result.code !== 0) appendWorkflowLog("watchdog-hourly", "notice-retry", "Check chat delivery and hourly usage", { action: "notice-check" });
        }
        const { gates: gatesTracked, decisions } = yield* Effect.promise(() => trackGatesNow());
        const found = yield* Effect.promise(() => scanCandidates(watchdogNow(), decisions));
        const candidateCount = candidateCountOf(found);
        const details = [...found.main.map((fault) => fault.split("\n")[0]), ...found.details];
        // Logged here, inside the scan, so a run that later pauses has still left its record.
        appendWorkflowLog("watchdog-hourly", candidateCount > 0 ? "candidates" : "quiet", details.join("; "), {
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
          mistakesPageStale: found.mistakesPageStale,
          churnAlerts: found.churnAlerts,
          incompleteApprovals: found.incompleteApprovals,
          stalledThreads: found.stalledThreads,
          threadCheckFailures: found.threadCheckFailures,
          threadCheckStreak: found.threadCheckStreak,
          orphanSubagents: found.orphanSubagents,
          stewardFaults: found.stewardFaults,
          ...(found.memoryLimitHits !== undefined ? { memoryLimitHits: found.memoryLimitHits, memoryLimitStreak: found.memoryLimitStreak } : {}),
          ...(found.memoryEnded !== undefined ? { memoryEnded: found.memoryEnded } : {}),
          mainAlerts: found.main.length,
          sourceErrors: found.sourceErrors,
          ongoingSourceErrors: found.ongoingSourceErrors ?? 0,
          carriedOver: found.carriedOver ?? 0,
          mergeGap: found.mergeGap,
          relayUnreadable: found.relayUnreadable,
          threads: found.threadsInfo,
          stewards: found.stewardsInfo,
          leadsToRemind: found.leadsToRemind.length,
          candidateCount,
        }, SCAN_DETAIL_MAX);
        yield* Effect.promise(() => warnAllowances(watchdogNow()));
        yield* Effect.promise(() => wakeOnSlotOpen(watchdogNow()));
        yield* Effect.promise(() => tickPaceCheck(watchdogNow()));
        return {
          enabled: true,
          errorsLastHour: found.agentCheckErrors,
          candidateCount,
          details: details.join("\n"),
          main: found.main,
          stuck: found.stuck,
          ...(found.mergeGap ? { mergeGap: found.mergeGap } : {}),
          leadsToRemind: found.leadsToRemind,
          ...(found.circlesToTell.length ? { circlesToTell: found.circlesToTell } : {}),
          ...(found.hasInstallWaiters ? { hasInstallWaiters: true } : {}),
          gates: gatesTracked,
        };
      }),
    );

    if (!check.enabled) {
      return { outcome: "skipped-disabled", errorsLastHour: 0, candidateCount: 0 };
    }

    // A proof run (see scanThreadsProof) ends here: nothing is told, and the real alerted file does not change.
    if (check.proof) return { outcome: "proof", errorsLastHour: 0, candidateCount: check.candidateCount };

    if (check.hasInstallWaiters) {
      yield* step(
        "deliver-install-wakes",
        { returns: Schema.Struct({ ok: Schema.Boolean }) },
        Effect.gen(function* () {
          return { ok: yield* Effect.promise(() => deliverInstallWakes()) };
        }),
      );
    }

    const leads = check.leadsToRemind ?? [];
    if (leads.length > 0) {
      yield* step(
        "remind-leads",
        { returns: Schema.Struct({ sent: Schema.Number }) },
        Effect.gen(function* () {
          return { sent: yield* Effect.promise(() => remindLeads(watchdogNow(), leads)) };
        }),
      );
    }

    const circles = check.circlesToTell ?? [];
    if (circles.length > 0) {
      yield* step(
        "tell-circles-leads",
        { returns: Schema.Struct({ sent: Schema.Number }) },
        Effect.gen(function* () {
          return { sent: yield* Effect.promise(() => tellCirclesLeads(circles)) };
        }),
      );
    }

    // Open items (S1): paused runs are told to their owner, and to the Coordinator as they get older, here, outside the candidate count. Only a complete scan reaches this step (the incomplete-approval
    // branch above leaves `gates` out). processOpenItems never throws; a failure is a row and a result, so this step cannot pause the watchdog.
    if (check.gates !== undefined) {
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
      // Run phone-notice check on each ten-minute scan (no-op when off or unconfigured on this host).
      if (fs.existsSync(phoneNoticeBin())) {
        yield* step(
          "check-phone-notice",
          { returns: Schema.Struct({ ok: Schema.Boolean }) },
          Effect.gen(function* () {
            const res = yield* Effect.promise(() =>
              runIntentCommand(phoneNoticeBin(), ["check", "--json"], { timeout: 60_000 }),
            );
            return { ok: res.code === 0 };
          }),
        );
      }
    }

    // Everything found that needs somebody goes to the Coordinator as one message. The gap between merges is one more line in it, and no fault.
    const main = [...(check.main ?? [])];
    const stuck = [...(check.stuck ?? [])];
    const gap = check.mergeGap;
    const sent = main.length === 0 && stuck.length === 0 && !gap ? undefined : yield* step(
      "flag-stuck-work",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        return { ok: yield* Effect.promise(() => tellCoordinator(main, stuck, gap)) };
      }),
    );
    // Not sent: the lines are still in the state file and go out at the next scan. The outcome does not end in "-failed", so the watchdog does not count its own row as a failure.
    const outcome = sent ? (sent.ok ? "told" : "notice-unsent") : check.candidateCount > 0 ? "info-logged" : "healthy";
    yield* step(
      "log-end",
      { returns: Schema.Struct({ ok: Schema.Boolean }) },
      Effect.gen(function* () {
        appendWorkflowLog("watchdog-hourly", outcome, check.details.split("\n").join("; "), { candidateCount: check.candidateCount });
        return { ok: true };
      }),
    );
    return { outcome, errorsLastHour: check.errorsLastHour, candidateCount: check.candidateCount };
  }),
);
