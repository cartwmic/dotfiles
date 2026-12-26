// Adapter shared by lead-next and the existing allowance scan. No worker or timer.
import { DatabaseSync } from "node:sqlite";
import { existsSync, readFileSync, writeFileSync, renameSync } from "node:fs";
import { join } from "node:path";
import { loadSeatModels } from "../agent-harness/seats/load-seat-models.ts";
import { appendWorkflowRow, setThreadModel, t3Bin } from "../agent-harness/workflow_clients/ask-owner.ts";
import { runCommandResult } from "../agent-harness/workflow_clients/scheduled-runtime.ts";
import { account, choose, forecast, nextMove, pool } from "./job-pace.ts";
import { firstInput, recentTurns, repeats } from "./job-records.ts";
import type { Judged } from "./allowances.ts";
import type { HistoryLine } from "./burn-rate.ts";

type Move = NonNullable<ReturnType<typeof nextMove>> & { at: string };
type Start = { key: string; kind: string; at: string; item: string; cost: number; id: string };
interface State {
  move?: Move;
  stopped?: string;
  starts: Start[];
  since: string;
}

export async function dispatch(home: string, dir: string, rows: Judged[], history: HistoryLine[], args: string[], now: number) {
  const roster = loadSeatModels().lead_rotation;
  if (!roster) throw Error("Set lead_rotation in seat-models.json before dispatch");
  const dbFile = process.env.LEAD_NEXT_T3_DB || join(home, ".t3/userdata/statev2.sqlite");
  const lock = join(dir, "dispatch.lock");
  const file = join(dir, "dispatch.json");
  const utc = new Date(now).toISOString();
  const log = (outcome: string, details: Record<string, unknown>) =>
    appendWorkflowRow({ workflow: "watchdog-hourly", action: "job-pace", outcome, ...details });
  if (existsSync(join(dir, "manual"))) return "Manual starts enabled";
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
      const accounts = rows
        .filter((a) => a.kind === "weekly" && a.state !== "not known" && a.readingAt && roster.some((r) => pool(r.instanceId, r.model) === account(a)))
        .map((a) => forecast(a, groups.get(account(a)) ?? [], history, now));
      const summary = accounts.map((a) => {
        const started = [...a.jobs.values()].filter((j) => state.starts.some((s) => s.id === j.turn.id));
        const outside = [...a.jobs.values()].filter((j) => j.first >= Date.parse(state.since) && !state.starts.some((s) => s.id === j.turn.id));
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
      log("measured", { accounts: summary });
      const available = accounts.filter(
        (a) => !state.starts.some((s) => s.key === a.key && Date.parse(s.at) >= a.at) && !(state.move?.to === a.key && Date.parse(state.move.at) >= a.at),
      );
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
        const result = await runCommandResult(picker, ["--json", "--project", item.split("-")[0]!], { timeout: 90000 });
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
          return "Wait. No measured job fits both limits.";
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
        const start = { key: pick.key, kind, at: new Date().toISOString(), item, cost: pick.quote.cost, id: "" };
        state.starts.push(start);
        save();
        log("estimate", { ...start, samples: pick.quote.count });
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
        log("started", { item, kind, account: pick.key, points: start.cost });
        return selected.label + " estimated " + start.cost.toFixed(2) + " points. Started " + start.id;
      }
      save();
      if (state.stopped) return "Moves disabled";
      if (state.move) {
        const move = state.move;
        const src = accounts.find((a) => a.key === move.from),
          dest = accounts.find((a) => a.key === move.to);
        const turn = dest?.jobs.get(move.id)?.turn;
        if (!turn && src?.jobs.get(move.id)?.turn.finished && dest && Math.min(src.at, dest.at) > Date.parse(move.at)) {
          delete state.move;
          save();
          log("unused-move", { from: move.from, to: move.to });
          return "Lead finished without another turn";
        }
        if (!src || !dest || !turn?.end || turn.start < Date.parse(move.at) || Math.min(src.at, dest.at) <= turn.end)
          return "Awaiting a completed turn and new readings on both accounts";
        const input = await firstInput(home, db, move.id, Date.parse(move.at));
        const repeated = repeats(db, move.id, move.at);
        const ms = turn.end - turn.start;
        const saved = Math.min(move.saved, ms * src.price);
        const spent = ms * dest.price;
        const reloaded = input ? Math.min(input.uncached, move.history) : null;
        const loss = reloaded === null ? null : Math.min(spent, (move.reload * reloaded) / move.history + repeated.fraction * spent);
        log("handoff", { from: move.from, to: move.to, history: move.history, reloaded, ...input, ...repeated, saved, spent, loss });
        if (loss === null || !Number.isFinite(loss) || !spent || !saved) state.stopped = "Moves stopped: no cache reading for the last handoff";
        else if (loss * src.rate >= saved * dest.rate) state.stopped = "Moves stopped: reloading history and repeating work cost at least the estimated relief";
        delete state.move;
        save();
        return state.stopped ?? "Move measured";
      }
      const move = nextMove(available);
      if (!move) return "No move";
      const target = roster.find((r) => pool(r.instanceId, r.model) === move.to)!;
      const thread = (await t3(["show", move.id, "--messages", "0"])).thread;
      if (
        thread.activeRunId ||
        thread.pendingRequestCount ||
        thread.settled ||
        thread.archived ||
        thread.openPullRequestCount ||
        pool(thread.providerInstanceId, thread.model) !== move.from
      )
        return "Lead no longer available";
      state.move = { ...move, at: new Date().toISOString() };
      save();
      log("move-estimate", { from: move.from, to: move.to, points: move.cost, reload: move.reload });
      const changed = await setThreadModel(runCommandResult, move.id, target);
      if (!changed.ok) throw Error("Move unconfirmed. Check the thread before another move.");
      log("moved", { from: move.from, to: move.to, saved: move.saved, reload: move.reload });
      return "Moved one lead from " + move.from + " to " + move.to;
    } finally {
      db.close();
    }
  } finally {
    mutex.close();
  }
}
