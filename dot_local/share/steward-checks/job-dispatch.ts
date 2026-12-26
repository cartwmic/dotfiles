// Adapter shared by lead-next and the existing allowance scan. No worker or timer.
import { DatabaseSync } from "node:sqlite";
import { randomUUID } from "node:crypto";
import { existsSync, writeSync, unlinkSync, readFileSync, writeFileSync, renameSync } from "node:fs";
import { join } from "node:path";
import type { SeatModels, LeadRotationEntry } from "../agent-harness/seats/load-seat-models.ts";
import { loadSeatModels } from "../agent-harness/seats/load-seat-models.ts";
import { appendWorkflowRow, setThreadModel, t3Bin } from "../agent-harness/workflow_clients/ask-owner.ts";
import { runCommandResult } from "../agent-harness/workflow_clients/scheduled-runtime.ts";
import { type Commitment, type Move, nextMove, measuredTurn, assessHandoff, account, choose, forecast, pool, availableAccounts, fillEstimates, comparison } from "./job-pace.ts";
import { firstInput, repeats, recentTurns, linkedChanges, reviewCost } from "./job-records.ts";
import type { Judged } from "./allowances.ts";
import type { HistoryLine } from "./burn-rate.ts";

type Start = Commitment & {
  totals?: Record<string, { through: number; points: number; partial: boolean }>;
  pending?: boolean;
  reported?: boolean;
  run: string;
  kind: string;
  item: string;
  id: string;
};
type Handoff = Move & Commitment & {
  ready?: boolean;
  confirmed?: boolean;
  input?: { uncached: number; cached: number };
};
interface State {
  stopped?: string;
  handoffs?: Handoff[];
  starts: Start[];
  since: string;
}

// Match build_rotation in lead-next for tables installed before lead_rotation.
export function rotation(seats: SeatModels, defaults: LeadRotationEntry[] = []): LeadRotationEntry[] {
  if (seats.lead_rotation?.length) return seats.lead_rotation;
  const result: LeadRotationEntry[] = [];
  for (const r of [{ name: "lead", ...seats.lead }, ...seats.reviewers]) {
    const opus = r.model.includes("opus");
    const same = result.filter(entry => pool(entry.instanceId, entry.model) === pool(r.instanceId, r.model));
    if (same.length && (!opus || same.some(entry => entry.tags?.includes("hard-build")))) continue;
    result.push({ ...r, tags: opus ? ["hard-build"] : [] });
  }
  for (const r of defaults) {
    if (r.instanceId === "antigravity" && !result.some(entry => pool(entry.instanceId, entry.model) === pool(r.instanceId, r.model))) result.push(r);
  }
  return result;
}

type Status = Pick<LeadRotationEntry, "name" | "instanceId" | "model"> & { eligible: boolean };
export function eligibleModels(roster: LeadRotationEntry[], statuses: Status[], hard: boolean) {
  return roster.filter(r =>
    (!hard || r.tags?.includes("hard-build")) &&
    statuses.some(m => m.eligible && m.name === r.name && m.instanceId === r.instanceId && m.model === r.model)
  );
}

export function jobLog(starting: boolean, run: string, now: number) {
  return (outcome: string, details: Record<string, unknown>) =>
    appendWorkflowRow({
      workflow: starting ? "lead-next" : "watchdog-hourly",
      run,
      action: "job-pace",
      outcome,
      durationMs: Date.now() - now,
      ...details,
    });
}

export function announce(start: Start, label: string, samples: number, log: ReturnType<typeof jobLog>, fd = 1) {
  log("estimate", { ...start, samples });
  writeSync(fd, label + " estimated " + start.cost.toFixed(2) + " weekly points" + (samples ? "" : " using a fallback estimate") + ".\n");
}

// Only a definite refusal releases the reservation. Timeouts and signals
// can follow an accepted request, even when the CLI reports an error.
export function refused({ code, timedOut, stderr }: { code: number; timedOut: boolean; stderr: string }) {
  if (timedOut || code <= 0 || code >= 128) return false;
  return /^(?:The current session is still running background agents or commands|The server refused the (?:arguments|request):|Model .+ (?:on provider .+ rejected options:|is not advertised by provider |needs provider )|Provider instance .+ is disabled for project |No running T3 Code server uses |Thread .+ (?:was not found|is no longer available)\b|Invalid arguments\b|Unknown option\b)/i.test(
    stderr.trim(),
  );
}

export async function dispatch(home: string, dir: string, rows: Judged[], history: HistoryLine[], args: string[], now: number) {
  const dbFile = join(home, ".t3/userdata/statev2.sqlite");
  const lock = join(dir, "dispatch.lock");
  const file = join(dir, "dispatch.json");
  const utc = new Date(now).toISOString();
  const run = randomUUID();
  const log = jobLog(!!args.length, run, now);
  if (existsSync(join(dir, "manual"))) return "Manual starts enabled";
  const defaults = join(home, ".local/share/agent-harness/seats/lead-defaults.json");
  const roster = rotation(loadSeatModels(), existsSync(defaults) ? JSON.parse(readFileSync(defaults, "utf8")) : []);
  // An OS lock releases on process death, including a watchdog timeout.
  const mutex = new DatabaseSync(lock);
  try {
    try {
      mutex.exec("BEGIN EXCLUSIVE");
    } catch (error) {
      // SQLITE_BUSY means another start or scan still owns the reservation.
      if ((error as { errcode?: number }).errcode !== 5) throw error;
      if (args.length) log("wait", { item: args[1], reason: "dispatcher busy" });
      return "Wait. Another start or allowance check is in progress. Try again when it finishes.";
    }
    const state: State = existsSync(file) ? JSON.parse(readFileSync(file, "utf8")) : { starts: [], since: utc };
    function save() {
      writeFileSync(file + ".tmp", JSON.stringify(state), { mode: 0o600 });
      renameSync(file + ".tmp", file);
    }
    const db = new DatabaseSync(dbFile, { readOnly: true });
    try {
      if (!history.length) return "Wait for measured use";
      const first = history.reduce((min, h) => Math.min(min, Date.parse(h.at)), Infinity);
      state.starts = state.starts.filter((s) => !s.reported || Date.parse(s.at) >= first);
      const groups = recentTurns(db, first, new Map(state.starts.map((s) => [s.id, s.kind])));
      const measured = rows
        .filter((a) => a.kind === "weekly" && a.state !== "not known" && a.readingAt && groups.has(account(a)))
        .map((a) => forecast(a, groups.get(account(a)) ?? [], history, now));
      fillEstimates(measured);
      const accounts = measured.filter((a) => roster.some((r) => pool(r.instanceId, r.model) === a.key));
      const activity = [...groups].map(([key, turns]) => ({ key, turns }));
      // A launch sees a temporary reading. Only the scan that keeps that
      // reading can advance the account totals and settle a job.
      for (const s of args.length ? [] : state.starts) {
        if (s.reported || !s.id) continue;
        // Save each observed charge once, before its reading ages out.
        const totals = (s.totals ??= {});
        const used = activity.filter((a) => a.turns.some((t) => t.id === s.id));
        let final = true;
        for (const { key } of used) {
          const a = measured.find((m) => m.key === key);
          const job = a?.jobs.get(s.id);
          if (!a || !job) {
            final = false;
            continue;
          }
          const total = (totals[key] ??= { through: 0, points: 0, partial: false });
          for (const charge of job.charges) if (charge.at > total.through) total.points += charge.points;
          total.through = Math.max(total.through, a.reflectedAt);
          total.partial ||= job.partial;
          if (!job.turn.end || a.reflectedAt < job.turn.end) final = false;
        }
        if (
          used.length
            ? used.some((a) => a.turns.some((t) => t.id === s.id && !t.finished))
            : !db
                .prepare(
                  `SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id=? AND
              (archived_at IS NOT NULL OR deleted_at IS NOT NULL OR json_extract(payload_json,'$.settledAt') IS NOT NULL)`,
                )
                .get(s.id)
        )
          continue;
        const parts = Object.entries(totals).map(([key, value]) => ({ key, ...value }));
        const partial = Date.parse(s.at) < first || !parts.length || parts.some((p) => p.partial);
        if (final || !s.pending)
          log(final ? (partial ? "partial" : "finished") : "awaiting-meter", {
            startRun: s.run,
            id: s.id,
            kind: s.kind,
            account: s.key,
            estimate: s.cost,
            parts,
          });
        s.pending = true;
        s.reported = final;
      }
      if (!args.length) save();
      // Spending outside the launch rotation still counts against the plan.
      const summary = measured.map((a) => {
        const started = [...a.jobs.values()].filter((j) => state.starts.some((s) => s.id === j.turn.id));
        const since = Date.parse(state.since);

        const outside = [...a.jobs.values()].filter((j) => j.first >= since && !state.starts.some((s) => s.id === j.turn.id));
        return {
          account: a.key,
          reading: a.at,
          rate: a.rate,
          recent: a.recent,
          pending: a.pending,
          estimates: a.estimates,
          started: started.length,
          startedPoints: started.reduce((n, j) => n + j.points, 0),
          outside: outside.length,
          outsidePoints: outside.reduce((n, j) => n + j.points, 0),
          otherPoints: a.other,
          unlabelled: outside.filter((j) => j.turn.kind === "other").length,
          measured: a.measured,
        };
      });
      log("measured", { accounts: summary, periods: comparison(activity, Date.parse(state.since), first, now) });
      const available = availableAccounts(accounts, [...state.starts, ...(state.handoffs ?? [])]);
      if (args.length) {
        const [flag, item, path] = args as [string, string, string];
        const kind = flag === "--player" ? "player" : "lead";
        const brief = readFileSync(path, "utf8").trim();
        if (!/^[A-Z][A-Z0-9]*-[0-9]+$/.test(item) || !brief) throw Error("Supply an item and a nonempty brief");
        const picker = process.env.WATCHDOG_LEAD_NEXT_BIN || join(home, ".local/share/blood/bin/lead-next");
        // Rank the board with only accounts that can pay for this job.
        // Otherwise a hard build can hide a runnable ordinary job.
        const ready = available.filter(a => choose([a], kind));
        const allowances = rows.filter(row => ready.some(a => a.key === account(row)));
        const snapshot = join(dir, "dispatch-reading.jsonl");
        writeFileSync(snapshot, JSON.stringify({ action: "allowances", checkedAt: utc, allowances }) + "\n", { mode: 0o600 });
        const board = await runCommandResult(picker, ["--json", "--project", item.split("-")[0]!], {
          timeout: 90000,
          env: { ...process.env, LEAD_NEXT_WORKFLOWS_LOG: snapshot },
        }).finally(() => unlinkSync(snapshot));
        if (board.code) throw Error("lead-next could not read the board");
        const report = JSON.parse(board.stdout);
        if (kind === "lead" && report.pick?.item.key !== item) {
          log("wait", { item, kind, reason: "not next on board" });
          return "Wait in Todo. " + report.summary;
        }
        const allowed = eligibleModels(roster, report.models, kind === "lead" && report.pick?.item.hard);
        const candidates = ready.filter((a) => allowed.some((r) => pool(r.instanceId, r.model) === a.key));
        const pick = choose(candidates, kind);
        if (!pick) {
          log("wait", { item, kind });
          const quotes = accounts.flatMap((a) => (a.estimates[kind] ? [a.key + " " + a.estimates[kind]!.cost.toFixed(2)] : []));
          return "Wait. No measured job fits both limits. " + (quotes.length ? "Estimated weekly points: " + quotes.join(", ") : "No comparable jobs yet.");
        }
        const selected = allowed.find((r) => pool(r.instanceId, r.model) === pick.key)!;
        const prior = state.starts.find(
          (s) => s.item === item && s.kind === kind && (!s.id || ![...groups.values()].some((ts) => ts.some((t) => t.id === s.id && t.finished))),
        );
        if (prior)
          return prior.id ? "Already started. Check " + prior.id : "Unconfirmed start. Check T3 for " + item + " before clearing its empty-id entry in " + file;
        const caller = process.env.T3CODE_THREAD_ID;
        if (!caller) throw Error("Start from the requesting T3 thread");
        const context = await runCommandResult(t3Bin(), ["thread", "show", caller, "--messages", "0", "--json"], { timeout: 30000 });
        if (context.code) throw Error("Cannot read the requesting thread");
        const project = JSON.parse(context.stdout).thread.projectId;
        const chosen = candidates.find((a) => a.key === pick.key)!;
        if (Date.now() >= chosen.expires) {
          log("wait", { kind, item, reason: "renewal during lookup" });
          return "Wait for a fresh reading after renewal";
        }
        const start = {
          run,
          key: pick.key,
          resetsAt: chosen.resetsAt,
          kind,
          at: new Date().toISOString(),
          item,
          cost: pick.quote.cost,
          id: "",
        };
        announce(start, selected.label, pick.quote.count, log);
        const modelArgs = [
          "--provider",
          selected.instanceId,
          "--model",
          selected.model,
          ...selected.options.flatMap((o) => ["--option", o.id + "=" + o.value]),
        ];
        const body = brief.replace(/^Seat: (?:Lead|(?:Test |Fresh )?Player)\b/i, "").trimStart();
        const text =
          "Seat: " +
          (kind === "lead" ? "Lead" : "Test Player") +
          " — " +
          selected.label +
          "\nBoard item: " +
          item +
          (kind === "lead" && report.pick.item.hard ? " (hard-build)" : "") +
          "\n" +
          body;
        // Save before sending. A lost reply must not cause a duplicate start.
        const before = db.prepare("SELECT coalesce(max(rowid),0) AS last FROM orchestration_v2_projection_messages").get()!.last;
        state.starts.push(start);
        save();
        const result = await runCommandResult(t3Bin(), ["thread", "start", project, "-", ...modelArgs, "--json"], { timeout: 30000, input: text });
        if (result.code) {
          // An accepted start can outlive the CLI. Check what T3 recorded
          // during this request before releasing any reservation.
          const accepted = db
            .prepare(
              `SELECT thread_id FROM orchestration_v2_projection_messages
            WHERE rowid>? AND role='user' AND json_extract(payload_json,'$.text')=? LIMIT 1`,
            )
            .get(before, text);
          if (accepted) start.id = String(accepted.thread_id);
          else if (refused(result)) {
            state.starts.pop();
            save();
            log("refused", { item, kind, account: pick.key });
            throw Error("T3 refused the start. The reservation was released.");
          } else throw Error("Start unconfirmed. Check T3 before retrying.");
        } else {
          const reply = JSON.parse(result.stdout);
          start.id = reply.threadId ?? reply.thread?.threadId ?? reply.id ?? "";
        }
        // The launch itself can cross renewal. Space jobs from confirmation.
        start.at = new Date().toISOString();
        save();
        if (!start.id) throw Error("Start unconfirmed. Check T3 before retrying.");
        log("started", { id: start.id, item, kind, account: pick.key, points: start.cost });
        return "Started " + start.id;
      }
      const receipt = join(dir, "stop-delivered");
      const resume = join(dir, "resume-moves");
      if (state.stopped) {
        if (!existsSync(resume)) return existsSync(receipt) ? "Moves disabled" : state.stopped;
        unlinkSync(resume);
        if (existsSync(receipt)) unlinkSync(receipt);
        delete state.stopped;
        save();
        log("resumed", {});
        return "Moves resumed";
      }
      const handoffs = (state.handoffs ??= []);
      function stop(reason: string) {
        for (const path of [receipt, resume]) if (existsSync(path)) unlinkSync(path);
        state.stopped = reason;
        save();
        return reason;
      }
      async function show(id: string) {
        const result = await runCommandResult(t3Bin(), ["thread", "show", id, "--messages", "0", "--json"], { timeout: 30000 });
        return result.code ? undefined : JSON.parse(result.stdout).thread;
      }
      // Keep watching each lead through settlement. A later pending switch
      // must not hide an earlier loss, even if its first turn hasn't begun.
      let waiting = false;
      let measuredNow = false;
      let requestedUsage = false;
      for (const move of [...handoffs]) {
        const src = measured.find(a => a.key === move.from);
        const dest = measured.find(a => a.key === move.to);
        const since = Date.parse(move.at);
        const forget = () => handoffs.splice(handoffs.indexOf(move), 1);
        if (since < first) {
          forget();
          return stop("Moves stopped: the handoff outlasted the available readings");
        }
        // Only fresh account readings gate the next switch. Cost records
        // stay open independently until usage, cache and settlement arrive.
        if (!move.ready) {
          if (!src || !dest || Math.min(src.at, dest.at) <= since) {
            waiting = true;
            continue;
          }
          move.ready = true;
          save();
        }
        if (!src || !dest) continue;
        const received = dest.turns.filter(t => t.id === move.id && t.start >= since);
        if (!received.length && src.jobs.get(move.id)?.turn.finished) {
          forget();
          save();
          log("unused-move", { id: move.id });
          continue;
        }
        if (!received.length && !move.confirmed) {
          const current = await show(move.id);
          if (!current) continue;
          if (pool(current.providerInstanceId, current.model) !== move.to) {
            forget();
            save();
            log("move-not-applied", { id: move.id });
            continue;
          }
          move.confirmed = true;
          save();
        }
        const firstEnd = received[0]?.end;
        if (!firstEnd) continue;
        if (!move.input) {
          const input = await firstInput(home, db, move.id, received[0]!.start, firstEnd);
          if (input === "pending") {
            // Limits alone do not update Google's conversation usage file.
            // Request one token scan and look for the actual tuple next time.
            if (!requestedUsage) {
              requestedUsage = true;
              const day = new Date(received[0]!.start).toISOString().slice(0, 10);
              await runCommandResult(t3Bin(), ["usage", "tokens", "--since", day], {timeout: 30000});
            }
            continue;
          }
          move.input = input;
          if (input) {
            save();
            measuredNow = true;
            log("receiving-turn", { id: move.id, from: move.from, to: move.to, ...input });
          }
        }
        const ms = measuredTurn(move, src, dest);
        if (!ms) continue;
        const review = reviewCost(measured, linkedChanges(db, move.id), since);
        if (!review) continue;
        const repeated = repeats(db, move.id, move.at);
        const result = assessHandoff(move, src, dest, ms, move.input?.uncached, repeated.fraction, review.reviewHours);
        if (!result) continue;
        log("handoff", { id: move.id, from: move.from, to: move.to, history: move.history, ms, ...move.input, ...repeated, ...review, ...result });
        forget();
        if (result.stopped) return stop(result.stopped);
        save();
        measuredNow = true;
      }
      if (waiting) return "Awaiting fresh readings on both accounts";
      for (const move of handoffs) for (const a of accounts) {
        const job = a.jobs.get(move.id);
        if (job) job.turn.movable = false;
      }
      let move = nextMove(accounts, available);
      while (move) {
        const thread = await show(move.id);
        if (thread && !thread.activeRunId && !thread.pendingRequestCount && !thread.parentThreadId &&
            !thread.settled && !thread.archived && !thread.deleted && !thread.snoozed &&
            !(thread.openPullRequestCount ?? thread.linkedPullRequest) &&
            !(thread.pendingBackgroundTasks?.length ?? thread.pendingBackgroundTasks) &&
            pool(thread.providerInstanceId, thread.model) === move.from) break;
        for (const a of accounts) {
          const job = a.jobs.get(move.id);
          if (job) job.turn.movable = false;
        }
        move = nextMove(accounts, available);
      }
      if (!move) return measuredNow ? "Receiving turn measured" : "Recorded job costs";
      const { from, to } = move;
      if (accounts.some(a => (a.key === from || a.key === to) && Date.now() >= a.expires))
        return "Wait for a fresh reading after renewal";
      const target = roster.find(r => pool(r.instanceId, r.model) === to)!;
      const at = new Date().toISOString();
      const transfer: Handoff = { ...move, at, key: move.to, resetsAt: available.find(a => a.key === to)?.resetsAt };
      log("move-estimate", { id: move.id, from: move.from, to: move.to, points: move.cost, reload: move.reload });
      handoffs.push(transfer);
      save();
      let rejected = false;
      const changed = await setThreadModel(async (bin, args, opts) => {
        const result = await runCommandResult(bin, args, opts);
        rejected = refused(result);
        return result;
      }, move.id, target);
      if (!changed.ok) {
        if (!rejected) return "Move unconfirmed. Check the thread before another move.";
        handoffs.pop();
        save();
        log("move-refused", { id: move.id });
        return "Move refused";
      }
      transfer.confirmed = true;
      save();
      log("moved", { id: move.id, from: move.from, to: move.to, saved: move.saved, reload: move.reload });
      return "Moved one lead from " + move.from + " to " + move.to;
    } finally {
      db.close();
    }
  } finally {
    mutex.close();
  }
}
