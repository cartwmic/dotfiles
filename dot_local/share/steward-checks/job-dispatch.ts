// Adapter shared by lead-next and the existing allowance scan. No worker or timer.
import { DatabaseSync } from "node:sqlite";
import { randomUUID } from "node:crypto";
import { existsSync, writeSync, unlinkSync, readFileSync, writeFileSync, renameSync } from "node:fs";
import { join } from "node:path";
import type { SeatModels, LeadRotationEntry } from "../agent-harness/seats/load-seat-models.ts";
import { loadSeatModels } from "../agent-harness/seats/load-seat-models.ts";
import { appendWorkflowRow, setThreadModel, t3Bin } from "../agent-harness/workflow_clients/ask-owner.ts";
import { runCommandResult } from "../agent-harness/workflow_clients/scheduled-runtime.ts";
import { account, choose, forecast, nextMove, pool, assessHandoff, measuredTurn, availableAccounts, fillEstimates, nextSlot } from "./job-pace.ts";
import { firstInput, recentTurns, repeats } from "./job-records.ts";
import type { Judged } from "./allowances.ts";
import type { HistoryLine } from "./burn-rate.ts";

type Move = NonNullable<ReturnType<typeof nextMove>> & { at: string };
type Start = { reported?: boolean; run: string; key: string; kind: string; at: string; item: string; cost: number; id: string };
interface State {
  move?: Move;
  stopped?: string;
  starts: Start[];
  next?: Record<string, number>;
  since: string;
}

// Match build_rotation in lead-next for tables installed before lead_rotation.
export function rotation(seats: SeatModels): LeadRotationEntry[] {
  if (seats.lead_rotation?.length) return seats.lead_rotation;
  const lead = { name: "lead", ...seats.lead };
  const result: LeadRotationEntry[] = [lead];
  if (!lead.model.includes("opus")) {
    const opus = seats.reviewers.find((r) => r.model.includes("opus"));
    if (opus) result.push(opus);
  }
  for (const r of seats.reviewers) if (!result.some((entry) => entry.instanceId === r.instanceId)) result.push(r);
  return result.map((r) => (r.model.includes("opus") ? { ...r, tags: ["hard-build"] } : r));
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
  writeSync(
    fd,
    label + " estimated " + start.cost.toFixed(2) + " weekly points" + (samples ? "" : " using " + start.kind + " time from another account") + ".\n",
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
  const roster = rotation(loadSeatModels());
  // An OS lock releases on process death, including a watchdog timeout.
  const mutex = new DatabaseSync(lock);
  try {
    mutex.exec("BEGIN EXCLUSIVE");
    const state: State = existsSync(file) ? JSON.parse(readFileSync(file, "utf8")) : { starts: [], since: utc };
    function save() {
      writeFileSync(file + ".tmp", JSON.stringify(state), { mode: 0o600 });
      renameSync(file + ".tmp", file);
    }
    const db = new DatabaseSync(dbFile, { readOnly: true });
    try {
      if (!history.length) return "Wait for measured use";
      const groups = recentTurns(db, Date.parse(history[0]!.at), new Map(state.starts.map((s) => [s.id, s.kind])));
      state.starts = state.starts.filter((s) => s.at >= history[0]!.at || [...groups.values()].some((ts) => ts.some((t) => t.id === s.id && !t.finished)));
      const measured = rows
        .filter((a) => a.kind === "weekly" && a.state !== "not known" && a.readingAt && groups.has(account(a)))
        .map((a) => forecast(a, groups.get(account(a)) ?? [], history, now));
      fillEstimates(measured);
      const accounts = measured.filter((a) => roster.some((r) => pool(r.instanceId, r.model) === a.key));
      for (const s of state.starts) {
        const a = accounts.find((a) => a.key === s.key);
        const job = a?.jobs.get(s.id);
        if (a && job?.turn.finished && job.turn.end && a.reflectedAt > job.turn.end && !s.reported) {
          log("finished", { startRun: s.run, id: s.id, kind: s.kind, account: s.key, estimate: s.cost, points: job.points });
          s.reported = true;
        }
      }
      const summary = accounts.map((a) => {
        const started = [...a.jobs.values()].filter((j) => state.starts.some((s) => s.id === j.turn.id));
        const since = Date.parse(state.since);
        const previous = [...a.jobs.values()].filter((j) => j.first < since && j.first >= since - 7 * 24 * 3600000);
        const outside = [...a.jobs.values()].filter((j) => j.first >= since && !state.starts.some((s) => s.id === j.turn.id));
        return {
          account: a.key,
          reading: a.at,
          rate: a.rate,
          recent: a.recent,
          pending: a.pending,
          next: state.next?.[a.key],
          estimates: a.estimates,
          started: started.length,
          startedPoints: started.reduce((n, j) => n + j.points, 0),
          priorStarts: previous.length,
          priorPoints: previous.reduce((n, j) => n + j.points, 0),
          outside: outside.length,
          outsidePoints: outside.reduce((n, j) => n + j.points, 0),
          otherPoints: a.other,
          unlabelled: outside.filter((j) => j.turn.kind === "other").length,
          measured: a.measured,
        };
      });
      log("measured", { accounts: summary });
      const available = availableAccounts(accounts, state.starts, state.move, state.next);
      const t3 = async (argv: string[], input?: string) => {
        const res = await runCommandResult(t3Bin(), ["thread", ...argv, "--json"], { timeout: 30000, input });
        if (res.code) throw Error("T3 thread " + argv[0] + " failed, check the thread before retrying");
        return JSON.parse(res.stdout);
      };
      if (args.length) {
        const [flag, item, path] = args as [string, string, string];
        const kind = flag === "--player" ? "player" : "lead";
        const brief = readFileSync(path, "utf8").trim();
        if (!/^[A-Z][A-Z0-9]*-[0-9]+$/.test(item) || !brief) throw Error("Supply an item and a nonempty brief");
        const picker = process.env.WATCHDOG_LEAD_NEXT_BIN || join(home, ".local/share/blood/bin/lead-next");
        // Give the board picker this scan, even between watchdog writes.
        const snapshot = join(dir, "dispatch-reading.jsonl");
        writeFileSync(snapshot, JSON.stringify({ action: "allowances", checkedAt: utc, allowances: rows }) + "\n", { mode: 0o600 });
        const result = await runCommandResult(picker, ["--json", "--project", item.split("-")[0]!], {
          timeout: 90000,
          env: { ...process.env, LEAD_NEXT_WORKFLOWS_LOG: snapshot },
        }).finally(() => unlinkSync(snapshot));
        if (result.code) throw Error("lead-next could not read the board");
        const report = JSON.parse(result.stdout);
        if (kind === "lead" && report.pick?.item.key !== item) {
          log("wait", { item, kind, reason: "not next on board" });
          return "Wait in Todo. " + report.summary;
        }
        const allowed = roster.filter(
          (r) =>
            (!report.pick?.item.hard || kind === "player" || r.tags?.includes("hard-build")) &&
            report.models.some((m: { name: string; eligible: boolean }) => m.name === r.name && m.eligible),
        );
        const candidates = available.filter((a) => allowed.some((r) => pool(r.instanceId, r.model) === a.key));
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
        const project = (await t3(["show", caller, "--messages", "0"])).thread.projectId;
        const start = { run, key: pick.key, kind, at: new Date().toISOString(), item, cost: pick.quote.cost, id: "" };
        state.starts.push(start);
        (state.next ??= {})[pick.key] = nextSlot(
          candidates.find((a) => a.key === pick.key)!,
          start.cost,
          Date.parse(start.at),
        );
        save();
        announce(start, selected.label, pick.quote.count, log);
        const modelArgs = [
          "--provider",
          selected.instanceId,
          "--model",
          selected.model,
          ...selected.options.flatMap((o) => ["--option", o.id + "=" + o.value]),
        ];
        const body = brief.replace(/^Seat: (?:Lead|(?:Test |Fresh )?Player)\b[^\n]*\n?/i, "");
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
        const reply = await t3(["start", project, "-", ...modelArgs], text);
        start.id = reply.threadId ?? reply.thread?.threadId ?? reply.id ?? "";
        if (!start.id) throw Error("Start unconfirmed. Check T3 before retrying.");
        save();
        log("started", { id: start.id, item, kind, account: pick.key, points: start.cost });
        return "Started " + start.id;
      }
      save();
      if (state.stopped) {
        if (!existsSync(join(dir, "resume-moves"))) return existsSync(join(dir, "stop-delivered")) ? "Moves disabled" : state.stopped;
        unlinkSync(join(dir, "resume-moves"));
        delete state.stopped;
        save();
        log("resumed", {});
      }
      if (state.move) {
        const move = state.move;
        const src = accounts.find((a) => a.key === move.from),
          dest = accounts.find((a) => a.key === move.to);
        const turn = dest?.turns.find((t) => t.id === move.id && t.start >= Date.parse(move.at));
        if (!turn && src?.jobs.get(move.id)?.turn.finished && dest && Math.min(src.at, dest.at) > Date.parse(move.at)) {
          delete state.move;
          save();
          log("unused-move", { id: move.id, from: move.from, to: move.to });
          return "Lead finished without another turn";
        }
        const ms = src && dest && measuredTurn(move, src, dest);
        if (!src || !dest || !ms) return "Awaiting a completed turn and new readings on both accounts";
        const input = await firstInput(home, db, move.id, Date.parse(move.at));
        const repeated = repeats(db, move.id, move.at);
        const result = assessHandoff(move, src, dest, ms, input?.uncached, repeated.fraction);
        log("handoff", { id: move.id, from: move.from, to: move.to, history: move.history, ...input, ...repeated, ...result });
        if (result.stopped) {
          state.stopped = result.stopped;
          for (const name of ["stop-delivered", "resume-moves"]) if (existsSync(join(dir, name))) unlinkSync(join(dir, name));
        }
        delete state.move;
        save();
        return state.stopped ?? "Move measured";
      }
      const move = nextMove(accounts, available);
      if (!move) return "No move";
      const target = roster.find((r) => pool(r.instanceId, r.model) === move.to)!;
      const thread = (await t3(["show", move.id, "--messages", "0"])).thread;
      if (
        thread.activeRunId ||
        thread.pendingRequestCount ||
        thread.settled ||
        thread.archived ||
        thread.linkedPullRequest ||
        pool(thread.providerInstanceId, thread.model) !== move.from
      )
        return "Lead no longer available";
      state.move = { ...move, at: new Date().toISOString() };
      (state.next ??= {})[move.to] = nextSlot(
        available.find((a) => a.key === move.to)!,
        move.cost,
        Date.parse(state.move.at),
      );
      save();
      log("move-estimate", { id: move.id, from: move.from, to: move.to, points: move.cost, reload: move.reload });
      const changed = await setThreadModel(runCommandResult, move.id, target);
      if (!changed.ok) throw Error("Move unconfirmed. Check the thread before another move.");
      log("moved", { id: move.id, from: move.from, to: move.to, saved: move.saved, reload: move.reload });
      return "Moved one lead from " + move.from + " to " + move.to;
    } finally {
      db.close();
    }
  } finally {
    mutex.close();
  }
}
