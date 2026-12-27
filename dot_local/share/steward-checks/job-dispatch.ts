// Adapter shared by lead-next and the existing allowance scan. No worker or timer.
import { DatabaseSync } from "node:sqlite";
import { randomUUID } from "node:crypto";
import { existsSync, writeSync, unlinkSync, readFileSync, writeFileSync, renameSync } from "node:fs";
import { join } from "node:path";
import type { SeatModels, LeadRotationEntry } from "../agent-harness/seats/load-seat-models.ts";
import { loadSeatModels, reviewRule } from "../agent-harness/seats/load-seat-models.ts";
import { appendWorkflowRow, t3Bin } from "../agent-harness/workflow_clients/ask-owner.ts";
import { runCommandResult } from "../agent-harness/workflow_clients/scheduled-runtime.ts";
import { reviewBudgets, reviewPlan, reserveReviews, type Commitment, account, choose, forecast, pool, availableAccounts, fillEstimates, comparison } from "./job-pace.ts";
import { recentTurns } from "./job-records.ts";
import type { Judged } from "./allowances.ts";
import type { HistoryLine } from "./burn-rate.ts";

type Start = Commitment & {
  reviews?: string[];
  pending?: boolean;
  run: string;
  kind: string;
  item: string;
  id: string;
};
interface State {
  starts: Start[];
  panels?: Record<string, string[]>;
  since: string;
}

// Match build_rotation in lead-next for tables installed before lead_rotation.
export function rotation(seats: SeatModels, defaults: LeadRotationEntry[] = [], kind: "lead" | "player" = "lead"): LeadRotationEntry[] {
  const allowedModel = (r: LeadRotationEntry) => kind === "player" || r.instanceId !== "claudeAgent" || r.model.startsWith("claude-opus-");
  function effort(r: LeadRotationEntry) {
    if (kind !== "lead" || r.instanceId !== "antigravity" || r.model !== "gemini-4-neon") return r;
    return { ...r, label: "Gemini 4 Neon high (via Antigravity)",
      options: [...r.options.filter(o => o.id !== "thought_level"), { id: "thought_level", value: "high" }] };
  }
  if (seats.lead_rotation?.length) return seats.lead_rotation.filter(allowedModel).map(effort);
  const result: LeadRotationEntry[] = [];
  for (const r of [{ name: "lead", ...seats.lead }, ...seats.reviewers]) {
    if (!allowedModel(r)) continue;
    if (result.some(entry => pool(entry.instanceId, entry.model) === pool(r.instanceId, r.model))) continue;
    const lead = kind === "lead" ? defaults.find(d => d.instanceId === r.instanceId && d.model === r.model) : undefined;
    result.push(lead && r.instanceId === "antigravity" && r.model.startsWith("gemini-") ? { ...lead, name: r.name } : r);
  }
  for (const r of defaults) {
    if (r.instanceId === "antigravity" && !result.some(entry => pool(entry.instanceId, entry.model) === pool(r.instanceId, r.model))) result.push(r);
  }
  return result.map(effort);
}

type Status = Pick<LeadRotationEntry, "name" | "instanceId" | "model"> & { eligible: boolean; reason?: string };
export function modelStatus(r: LeadRotationEntry, statuses: Status[]) {
  return statuses.find(m => m.name === r.name && m.instanceId === r.instanceId && m.model === r.model);
}
export function eligibleModels(roster: LeadRotationEntry[], statuses: Status[]) {
  return roster.filter(r => modelStatus(r, statuses)?.eligible);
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
  return /^(?:The server refused the (?:arguments|request):|Model .+ (?:on provider .+ rejected options:|is not advertised by provider |needs provider )|Provider instance .+ is disabled for project |No running T3 Code server uses |Thread .+ (?:was not found|is no longer available)\b|Invalid arguments\b|Unknown option\b)/i.test(
    stderr.trim(),
  );
}

export function pausedLeads(handoffs: Record<string, {lead?: string; handoff?: string}>) {
  const paused = new Set<string>(), running = new Set<string>();
  for (const row of Object.values(handoffs)) {
    const lead = row.lead || /^Given to:\s+(\S+)/.exec(row.handoff ?? "")?.[1];
    if (!lead) continue;
    const waiting = /^Waits for: (renewal:|room on |a (free )?place)/i.test(row.handoff ?? "");
    (waiting ? paused : running).add(lead);
  }
  for (const lead of running) paused.delete(lead);
  return paused;
}

export async function dispatch(home: string, dir: string, rows: Judged[], history: HistoryLine[], args: string[], now: number) {
  const dbFile = join(home, ".t3/userdata/statev2.sqlite");
  const lock = join(dir, "dispatch.lock");
  const file = join(dir, "dispatch.json");
  const utc = new Date(now).toISOString();
  const run = randomUUID();
  const log = jobLog(!!args.length, run, now);
  if (args[0] !== "--review" && existsSync(join(dir, "manual"))) return "Manual starts enabled";
  const defaults = join(home, ".local/share/agent-harness/seats/lead-defaults.json");
  const kind = args[0] === "--player" ? "player" : "lead";
  const seats = loadSeatModels();
  const roster = rotation(seats, existsSync(defaults) ? JSON.parse(readFileSync(defaults, "utf8")) : [], kind);
  // An OS lock releases on process death, including a watchdog timeout.
  const mutex = new DatabaseSync(lock);
  try {
    // A launch holds this lock through the board lookup and thread start.
    mutex.exec("PRAGMA busy_timeout = 90000; BEGIN EXCLUSIVE");
    const state: State = existsSync(file) ? JSON.parse(readFileSync(file, "utf8")) : { starts: [], since: utc };
    function save() {
      writeFileSync(file + ".tmp", JSON.stringify(state), { mode: 0o600 });
      renameSync(file + ".tmp", file);
    }
    const db = new DatabaseSync(dbFile, { readOnly: true });
    try {
      const ended = db.prepare(`SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id=? AND
        (archived_at IS NOT NULL OR deleted_at IS NOT NULL OR json_extract(payload_json,'$.settledAt') IS NOT NULL)`);
      const weekly = rows.filter((a) => a.kind === "weekly" && a.state !== "not known" && a.readingAt);
      if (args[0] === "--review" && (!weekly.length || !history.length)) {
        const reason = weekly.length ? "Wait for measured use" : "Wait for weekly allowance readings";
        log("review-wait", { reviewRun: args[1], reason });
        return JSON.stringify({ reason });
      }
      if (args.length && !weekly.length) {
        log("wait", { kind, item: args[1], reason: "weekly reading failed" });
        return "Wait. The weekly allowance reading failed. Try again after the next scan.";
      }
      if (!history.length) return "Wait for measured use";
      const first = history.reduce((min, h) => Math.min(min, Date.parse(h.at)), Infinity);
      state.starts = state.starts.filter((s) => !s.reported || Date.parse(s.at) >= first);
      const groups = recentTurns(db, first, new Map(state.starts.map((s) => [s.id, s.kind])));
      const handoffFile = join(dir, "../../agent-ops/watchdog-alerted.json");
      const plane = process.env.LEAD_NEXT_PLANE_BIN || join(home, ".local/bin/plane-item");
      const handoffs = existsSync(handoffFile) ? JSON.parse(readFileSync(handoffFile, "utf8")).handoffs ?? {} : {};
      let queue = "";
      const report = args[0] === "--forecast";
      if (args.length) {
        const requested = report ? args[1] : args[0] === "--review" ? undefined : args[1]?.split("-")[0];
        const projects = new Set<string>(["AGENT"]);
        if (requested) projects.add(requested);
        for (const key of Object.keys(handoffs)) projects.add(key.split("-")[0]!);
        for (const start of state.starts) {
          if (!start.reported && start.kind === "lead" && start.item && (!start.id || !ended.get(start.id)))
            projects.add(start.item.split("-")[0]!);
        }
        await Promise.all([...projects].map(async project => {
          if (!/^[A-Z][A-Z0-9]*$/.test(project)) throw Error("Supply a project key");
          const stateName = report && project === requested ? args[2]! : "Todo";
          const fresh = await runCommandResult(plane, ["list", project, "--state", stateName, "--json", "--leads"], {
            timeout: 90000, env: { ...process.env, LEAD_NEXT_JOB_KIND: "lead" },
          });
          if (fresh.code !== 0 || fresh.timedOut) throw Error("Cannot refresh lead assignments for " + project);
          if (project === requested) queue = fresh.stdout;
          for (const key of Object.keys(handoffs)) if (key.startsWith(project + "-")) delete handoffs[key];
          for (const row of JSON.parse(fresh.stdout)) if (row.group === "started") handoffs[row.key] = row;
        }));
      }
      const paused = pausedLeads(handoffs);
      for (const turns of groups.values()) for (const t of turns) if (t.end == null) paused.delete(t.id);
      for (const turns of groups.values()) for (const t of turns) t.paused = paused.has(t.id);
      const measured = weekly
        .map((a) => forecast(a, groups.get(account(a)) ?? [], history, now));
      fillEstimates(measured);
      const accounts = measured.filter((a) => groups.has(a.key) && roster.some((r) => pool(r.instanceId, r.model) === a.key));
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
            : !ended.get(s.id)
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
      const rule = reviewRule();
      const changesPerHour = Number(db.prepare(`SELECT count(DISTINCT
        json_array(json_extract(input_json,'$.repo'),json_extract(input_json,'$.pr'))) AS changes
        FROM workflow_runs WHERE workflow='review' AND started_at>=? AND started_at<=?`)
        .get(new Date(now - 48 * 3600000).toISOString(), utc)?.changes) / 48;
      const request = args[0] === "--review" && db.prepare(`SELECT json_extract(input_json,'$.notifyThreadId') AS lead,
        json_extract(input_json,'$.repo') AS repo, json_extract(input_json,'$.pr') AS pr
        FROM workflow_runs WHERE workflow='review' AND run_id=?`).get(args[1]!);
      const reviewers = measured.filter(m => seats.reviewers.some(r => r.instanceId === m.key));
      const panels = state.panels ??= {};
      const active = db.prepare(`SELECT 1 FROM workflow_runs WHERE workflow='review' AND run_id=?
        AND status NOT IN ('completed','failed','cancelled')`);
      for (const id of Object.keys(panels)) if (!active.get(id)) delete panels[id];
      const holds = Object.entries(panels).filter(([id]) => !request || id !== args[1]).map(([id, reviews]) => ({ id, reviews }));
      for (const s of state.starts) {
        if (s.reviews && !s.reported && !paused.has(s.id) && (!s.id || (!ended.get(s.id) && (!request || request.lead !== s.id))))
          holds.push({ id: "", reviews: s.reviews });
      }
      reserveReviews(measured, holds, id => db.prepare(`SELECT DISTINCT turn_id FROM workflow_steps
        WHERE run_id=? AND kind='agent' AND name LIKE 'review-%' AND turn_id IS NOT NULL`)
        .all(id).map(row => String(row.turn_id)));
      if (!args.length) save();
      if (args[0] === "--review") {
        if (!request) throw Error("No review workflow for this request");
        const lead = String(request.lead ?? "");
        const launch = state.starts.find(s => lead && s.id === lead);
        const author = db.prepare(`SELECT provider_instance_id AS driver,
          json_extract(payload_json,'$.modelSelection.model') AS model
          FROM orchestration_v2_projection_runs WHERE thread_id=? AND requested_at<=?
          AND json_extract(payload_json,'$.startedAt') IS NOT NULL ORDER BY requested_at DESC LIMIT 1`).get(lead, utc);
        const writer = launch?.key ?? (author && pool(String(author.driver), String(author.model))) ?? "";
        const prior = args.slice(2);
        const unread = prior.filter(key => seats.reviewers.some(r => r.instanceId === key) && !reviewers.some(m => m.key === key));
        const candidate = reviewPlan(reviewers, rule, writer, { prior, changesPerHour });
        const plan = unread.length && candidate?.accounts.some(key => !prior.includes(key)) ? null : candidate;
        const claude = weekly.find(a => account(a) === "claudeAgent");
        const detail = { rule, writer,
          reading: claude?.resetsAt ? { claude_left: claude.left, claude_at: claude.readingAt, claude_reset: claude.resetsAt } : undefined,
          forecast: launch?.reviews, repo: request.repo, pr: request.pr, reviewRun: args[1],
          ...(plan ?? { reason: unread.length ? "Wait for a fresh allowance reading for " + unread.join(", ") :
            "Wait for " + (rule === "three" ? "three" : "two") + " funded reviewer families",
            budgets: reviewBudgets(reviewers, writer, { changesPerHour }) }) };
        if (plan) {
          panels[args[1]!] = plan.accounts;
          if (launch) delete launch.reviews;
          save();
        }
        log(plan ? "reviewers" : "review-wait", detail);
        return JSON.stringify(detail);
      }
      // Spending outside the launch rotation still counts against the plan.
      const summary = measured.map((a) => {
        const started = [...a.jobs.values()].filter((j) => state.starts.some((s) => s.id === j.turn.id));
        const since = Date.parse(state.since);

        const outside = [...a.jobs.values()].filter((j) => j.first >= since && !state.starts.some((s) => s.id === j.turn.id));
        return {
          account: a.key,
          reading: a.at,
          paused: [...a.jobs.values()].filter(j => j.turn.paused && j.turn.end != null).map(j => j.turn.id),
          rate: a.rate,
          recent: a.recent,
          pending: a.pending,
          reviewHold: a.reviewHold,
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
      const available = availableAccounts(accounts, state.starts);
      const plans = new Map(available.map(a => [a, kind === "lead" && a.estimates.lead
        ? reviewPlan(reviewers, rule, a.key, { changesPerHour, leadCost: a.estimates.lead.cost }) : undefined]));
      const ready = available.filter(a => choose([a], kind, plans));
      for (const row of weekly) {
        const a = accounts.find(f => f.meter === row.key);
        const canStart = !!a && ready.includes(a);
        Object.assign(row, { jobReady: canStart, overPace: !!a && a.recent > a.rate });
        if (!a) continue;
        const costs = (type: "lead" | "player") => {
          const q = a.estimates[type];
          if (!q || !q.ms) return type + " cost unknown";
          const count = available.includes(a) ? a.capacity(type, { reviewers, rule, changesPerHour }) : 0;
          return count + " more " + type + (count === 1 ? "" : "s") + " at " + (q.cost * 3600000 / q.ms).toFixed(2) + " pts/h each";
        };
        Object.assign(row, {
          jobHeadroom: a.rate - a.recent,
          capacity: a.remaining.toFixed(2) + " usable points over " + a.hours.toFixed(2) + " h, " +
            a.recent.toFixed(2) + " of " + a.rate.toFixed(2) + " pts/h in use, " +
            costs("lead") + " or " + costs("player"),
        });
      }
      if (report) return JSON.stringify({ utc, allowances: rows, items: JSON.parse(queue) });
      if (args.length) {
        const [, item, path] = args as [string, string, string];
        const brief = readFileSync(path, "utf8").trim();
        if (!/^[A-Z][A-Z0-9]*-[0-9]+$/.test(item) || !brief) throw Error("Supply an item and a nonempty brief");
        const picker = process.env.WATCHDOG_LEAD_NEXT_BIN || join(home, ".local/share/blood/bin/lead-next");
        function wait(statuses: Status[] = []) {
          const reasons = roster.map((r) => {
            const key = pool(r.instanceId, r.model);
            const a = accounts.find((f) => f.key === key);
            const name = (roster.some(other => other !== r && other.name === r.name) ? r.name + " (" + r.model + ")" : r.name) + ": ";
            if (!a) return name + (weekly.some((w) => account(w) === key) ? "no usage history yet" : "weekly reading failed");
            if (!(a.expires > now)) return name + "waiting for a fresh reset time";
            if (a.recent >= a.rate) return name + "current use " + a.recent.toFixed(2) + " points/hour, budget " + a.rate.toFixed(2);
            if (!available.includes(a)) return name + "waiting for the previous start to clear its share of the budget";
            const quote = a.estimates[kind];
            if (!quote) return name + "no comparable jobs yet";
            if (plans.get(a) === null) return name + (rule === "three" ? "three" : "two") + " review families cannot fit this job";
            if (!ready.includes(a)) return name + "after allowing for current work, the weekly or five-hour budget cannot cover " + quote.cost.toFixed(2) + " more points";
            return name + (modelStatus(r, statuses)?.reason ?? "not eligible for this job");
          });
          log("wait", { item, kind, reasons });
          return "Wait in Todo. " + reasons.join(". ");
        }
        if (!ready.length) return wait();
        const allowances = rows.filter(row => ready.some(a => a.meter === row.key));
        const snapshot = join(dir, "dispatch-reading.jsonl");
        writeFileSync(snapshot, JSON.stringify({ action: "allowances", checkedAt: utc, allowances }) + "\n", { mode: 0o600 });
        const boardFile = join(dir, "dispatch-board.json");
        if (kind === "lead") writeFileSync(boardFile, queue, { mode: 0o600 });
        const board = await runCommandResult(picker, ["--json", "--project", item.split("-")[0]!], {
          timeout: 90000,
          env: { ...process.env, LEAD_NEXT_BOARD_FILE: kind === "lead" ? boardFile : "", LEAD_NEXT_WORKFLOWS_LOG: snapshot, LEAD_NEXT_JOB_KIND: kind },
        }).finally(() => {
          unlinkSync(snapshot);
          if (kind === "lead") unlinkSync(boardFile);
        });
        if (board.code) throw Error("lead-next could not read the board");
        const report = JSON.parse(board.stdout);
        const next = report.pick?.item;
        if (kind === "lead" && report.wake) {
          log("wait", { item, kind, resume: report.wake, running: report.running, paused: report.paused, finished: report.finished });
          return report.summary;
        }
        if (kind === "lead" && !next && report.waiting?.length) return wait(report.models);
        if (kind === "lead" && next?.key !== item) {
          log("wait", { item, kind, reason: "not next on board" });
          return "Wait in Todo. " + report.summary;
        }
        const allowed = eligibleModels(roster, report.models);
        const candidates = ready.filter((a) => allowed.some((r) => pool(r.instanceId, r.model) === a.key));
        const pick = choose(candidates, kind, plans);
        if (!pick) return wait(report.models);
        const selected = allowed.find((r) => pool(r.instanceId, r.model) === pick.key)!;
        const prior = state.starts.find(
          (s) => s.item === item && s.kind === kind && (!s.id ||
            (!ended.get(s.id) && ![...groups.values()].some((ts) => ts.some((t) => t.id === s.id && t.finished)))),
        );
        if (prior)
          return prior.id ? "Already started. Check " + prior.id : "Unconfirmed start. Check T3 for " + item + " before clearing its empty-id entry in " + file;
        const caller = process.env.T3CODE_THREAD_ID;
        if (!caller) throw Error("Start from the requesting T3 thread");
        const context = await runCommandResult(t3Bin(), ["thread", "show", caller, "--messages", "0", "--json"], { timeout: 30000 });
        if (context.code) throw Error("Cannot read the requesting thread");
        const project = JSON.parse(context.stdout).thread.projectId;
        const chosen = candidates.find((a) => a.key === pick.key)!;
        const reviewAccounts = plans.get(chosen)?.accounts;
        if (Date.now() >= chosen.expires || measured.some(m => reviewAccounts?.includes(m.key) && Date.now() >= m.expires)) {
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
          reviews: reviewAccounts,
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
          (kind === "lead" && next.hard ? " (hard-build)" : "") +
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
        if (kind === "lead") {
          for (const command of [["transition", item, "--state", "In Progress"], ["comment", item, "--text", "Given to: " + start.id]]) {
            const result = await runCommandResult(plane, command, { timeout: 30000 });
            if (result.code !== 0 || result.timedOut) {
              log("board-update-failed", { item, id: start.id, command: command[0] });
              return "Started " + start.id + ". Board update failed at " + command[0] + " for " + item + ". Record the assignment before starting more work.";
            }
          }
          log("board-updated", { item, id: start.id });
        }
        return "Started " + start.id;
      }
      return "Recorded job costs";
    } finally {
      db.close();
    }
  } finally {
    mutex.close();
  }
}
