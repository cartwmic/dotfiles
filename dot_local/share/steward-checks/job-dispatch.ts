// Adapter shared by lead-next and the existing allowance scan. No worker or timer.
import { DatabaseSync } from "node:sqlite";
import { randomUUID } from "node:crypto";
import { readdirSync, existsSync, writeSync, unlinkSync, readFileSync, writeFileSync, renameSync } from "node:fs";
import { join } from "node:path";
import type { SeatModels, LeadRotationEntry } from "../agent-harness/seats/load-seat-models.ts";
import { loadSeatModels, reviewRule } from "../agent-harness/seats/load-seat-models.ts";
import { appendWorkflowRow, readThreadId, t3Bin } from "../agent-harness/workflow_clients/ask-owner.ts";
import { runCommandResult } from "../agent-harness/workflow_clients/scheduled-runtime.ts";
import { reviewBudgets, reviewPlan, reserveReviews, type Commitment, account, choose, forecast, pool, availableAccounts, fillEstimates, comparison } from "./job-pace.ts";
import { recentTurns } from "./job-records.ts";
import type { Judged } from "./allowances.ts";
import type { HistoryLine } from "./burn-rate.ts";

type Mark = { id: string; brief: string; rank: number; resume: string };
type Start = Commitment & {
  mark?: string;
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
  if (seats.lead_rotation?.length) return seats.lead_rotation.filter(allowedModel);
  const result: LeadRotationEntry[] = [];
  for (const r of [{ name: "lead", ...seats.lead }, ...seats.reviewers]) {
    if (!allowedModel(r)) continue;
    if (result.some(entry => pool(entry.instanceId, entry.model) === pool(r.instanceId, r.model))) continue;
    result.push(r);
  }
  for (const r of defaults) {
    if (r.instanceId === "antigravity" && !result.some(entry => pool(entry.instanceId, entry.model) === pool(r.instanceId, r.model))) result.push(r);
  }
  return result;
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

export async function dispatch(home: string, dir: string, rows: Judged[], history: HistoryLine[], args: string[], now: number, refresh?: () => Promise<Judged[]>) {
  const automatic = !!refresh;
  const dbFile = join(home, ".t3/userdata/statev2.sqlite");
  const lock = join(dir, "dispatch.lock");
  const file = join(dir, "dispatch.json");
  const utc = new Date(now).toISOString();
  const run = randomUUID();
  const log = jobLog(automatic || !!args.length, run, now);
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
      const measured = weekly
        .map((a) => forecast(a, groups.get(account(a)) ?? [], history, now));
      const paceBin = process.env.PACE_CHECK_BIN || join(home, ".local/share/blood/bin/pace-check");
      type Rank = { thread: string; rank: number; top: boolean };
      async function readPace() {
        const listed = await runCommandResult(paceBin, ["list", "--json"], { timeout: 10000 });
        if (listed.code) throw Error("Could not read current ranks and pace");
        const parsed = JSON.parse(listed.stdout) as { ranks: Rank[]; off?: boolean; paces?: { plan: string; over_pace: boolean }[] };
        if (automatic && !Array.isArray(parsed.ranks)) throw Error("Could not read current ranks");
        const over = new Set((parsed.off ? [] : parsed.paces ?? []).filter(p => p.over_pace).map(p => p.plan));
        return { ranks: parsed.ranks ?? [], over };
      }
      const pace = existsSync(paceBin) ? await readPace().catch(error => {
        if (automatic) throw error;
        return undefined;
      }) : undefined;
      const overPacePlans = pace?.over ?? new Set<string>();
      fillEstimates(measured);
      const accounts = measured.filter((a) => groups.has(a.key) && roster.some((r) => pool(r.instanceId, r.model) === a.key));
      const activity = [...groups].map(([key, turns]) => ({ key, turns }));
      // A launch sees a temporary reading. Only the scan that keeps that
      // reading can advance the account totals and settle a job.
      for (const s of automatic || args.length ? [] : state.starts) {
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
        CASE WHEN workflow='vouch' THEN json_extract(input_json,'$.file')
          ELSE json_array(json_extract(input_json,'$.repo'),json_extract(input_json,'$.pr')) END) AS changes
        FROM workflow_runs WHERE workflow IN ('review','vouch') AND started_at>=? AND started_at<=?`)
        .get(new Date(now - 48 * 3600000).toISOString(), utc)?.changes) / 48;
      // Only a code review can spend the lead's reservation for that change.
      const request = args[0] === "--review" && db.prepare(`SELECT workflow,
        CASE WHEN workflow='review' THEN json_extract(input_json,'$.notifyThreadId') END AS lead,
        json_extract(input_json,'$.repo') AS repo, json_extract(input_json,'$.pr') AS pr
        FROM workflow_runs WHERE workflow IN ('review','vouch') AND run_id=?`).get(args[1]!);
      const reviewers = measured.filter(m => seats.reviewers.some(r => r.instanceId === m.key));
      const panels = state.panels ??= {};
      const active = db.prepare(`SELECT 1 FROM workflow_runs WHERE workflow IN ('review','vouch') AND run_id=?
        AND status NOT IN ('completed','failed','cancelled')`);
      for (const id of Object.keys(panels)) if (!active.get(id)) delete panels[id];
      const holds: { id: string; reviews: string[]; lead?: string }[] = Object.entries(panels).filter(([id]) => id !== args[1]).map(([id, reviews]) => ({ id, reviews }));
      for (const s of state.starts) {
        if (s.reviews && !s.reported && (!s.id || (!ended.get(s.id) && (!request || request.lead !== s.id))))
          holds.push({ id: "", reviews: s.reviews, lead: s.id });
      }
      const reserve = (resume = "") => reserveReviews(measured, resume ? holds.filter(h => h.lead !== resume) : holds, id => db.prepare(`SELECT DISTINCT turn_id FROM workflow_steps
        WHERE run_id=? AND kind='agent' AND (name LIKE 'review-%' OR name LIKE 'retry-%') AND turn_id IS NOT NULL`)
        .all(id).map(row => String(row.turn_id)));
      reserve();
      if (!args.length && !automatic) save();
      if (args[0] === "--review") {
        if (!request) throw Error("No review workflow for this request");
        const lead = String(request.lead ?? "");
        const launch = state.starts.find(s => lead && s.id === lead);
        const author = db.prepare(`SELECT provider_instance_id AS driver,
          json_extract(payload_json,'$.modelSelection.model') AS model
          FROM orchestration_v2_projection_runs WHERE thread_id=? AND requested_at<=?
          AND json_extract(payload_json,'$.startedAt') IS NOT NULL ORDER BY requested_at DESC LIMIT 1`).get(lead, utc);
        const writer = launch?.key ?? (author && pool(String(author.driver), String(author.model))) ?? "";
        const prior: string[] = [];
        const excluded = new Set<string>();
        for (let i = 2; i < args.length; i++) {
          if (args[i] === "--exclude" && i + 1 < args.length) {
            excluded.add(args[++i]!);
          } else {
            prior.push(args[i]!);
          }
        }
        const eligibleReviewers = excluded.size ? reviewers.filter(m => !excluded.has(m.key)) : reviewers;
        const unread = prior.filter(key => !excluded.has(key) && seats.reviewers.some(r => r.instanceId === key) && !eligibleReviewers.some(m => m.key === key));
        const candidate = reviewPlan(eligibleReviewers, rule, writer, { prior, changesPerHour, overPacePlans });
        const plan = unread.length && candidate?.accounts.some(key => !prior.includes(key)) ? null : candidate;
        const claude = weekly.find(a => account(a) === "claudeAgent");
        const detail = { rule, writer, prior, ...(excluded.size ? { excluded: [...excluded] } : {}),
          reading: claude?.resetsAt ? { claude_left: claude.left, claude_at: claude.readingAt, claude_reset: claude.resetsAt } : undefined,
          forecast: launch?.reviews, workflow: request.workflow, repo: request.repo, pr: request.pr, reviewRun: args[1],
          ...(plan ?? { reason: unread.length ? "Wait for a fresh allowance reading for " + unread.join(", ") :
            "Wait for " + (rule === "three" ? "three" : "two") + " funded reviewer families",
            budgets: reviewBudgets(eligibleReviewers, writer, { changesPerHour, overPacePlans }) }) };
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
      const usable = accounts.filter(a => a.usable);
      const isTopStart = args.includes("--top");
      function price(resume?: string) {
        if (resume !== undefined) reserve(resume);
        const plans = new Map(usable.map(a => [a, kind === "lead" && a.estimates.lead
          ? reviewPlan(reviewers, rule, a.key, { changesPerHour, leadCost: a.estimates.lead.cost, overPacePlans }) : undefined]));
        const ready = available.filter(a => (isTopStart || !overPacePlans.has(a.key)) && choose([a], kind, plans));
        const launchable = usable.filter(a => {
          const quote = a.estimates[kind];
          return (isTopStart || !overPacePlans.has(a.key)) && quote != null && a.reviewBudget(quote.cost).spare >= 0 && (kind !== "lead" || plans.get(a) !== null);
        });
        return { plans, ready, launchable };
      }
      let { plans, ready, launchable } = price();
      for (const row of weekly) {
        const a = accounts.find(f => f.key === account(row));
        Object.assign(row, { jobReady: !!a && launchable.includes(a), overPace: overPacePlans.has(account(row)) || (!!a && a.recent > a.rate) });
      }
      const folder = join(dir, "ready");
      const keys = automatic && existsSync(folder) ? readdirSync(folder).filter(k => /^AGENT-[0-9]+$/.test(k)) : [];
      if (args.length || keys.length) {
        let [, item, path, ...rest] = args;
        const marks = new Map<string, Mark>();
        for (const key of keys) marks.set(key, JSON.parse(readFileSync(join(folder, key), "utf8")));
        const current = (key: string) => {
          const path = join(folder, key);
          return existsSync(path) && JSON.parse(readFileSync(path, "utf8")).id === marks.get(key)?.id;
        };
        let rank: number | null = null;
        let top = false;
        for (let i = 0; i < rest.length; i++) {
          if (rest[i] === "--rank") {
            const rawRank = rest[++i];
            if (!rawRank || !/^[1-9][0-9]*$/.test(rawRank)) throw Error("Supply a positive integer after --rank");
            rank = Number(rawRank);
          } else if (rest[i] === "--top") {
            top = true;
          } else {
            throw Error("Unknown option: " + rest[i]);
          }
        }
        if (!automatic && rank == null) throw Error("Supply --rank N when starting a lead or player");
        if (!existsSync(paceBin)) throw Error("pace-check binary missing at " + paceBin);
        let brief = automatic ? "" : readFileSync(path!, "utf8").trim();
        if (!automatic && (!/^[A-Z][A-Z0-9]*-[0-9]+$/.test(item!) || !brief)) throw Error("Supply an item and a nonempty brief");
        const picker = process.env.WATCHDOG_LEAD_NEXT_BIN || join(home, ".local/share/blood/bin/lead-next");
        function wait(statuses: Status[] = []) {
          const reasons = roster.map((r) => {
            const key = pool(r.instanceId, r.model);
            const a = accounts.find((f) => f.key === key);
            const name = (roster.some(other => other !== r && other.name === r.name) ? r.name + " (" + r.model + ")" : r.name) + ": ";
            if (!a) return name + (weekly.some((w) => account(w) === key) ? "no usage history yet" : "weekly reading failed");
            if (!(a.expires > now)) return name + "waiting for a fresh reset time";
            if (!a.usable) return name + "allowance exhausted";
            if (!isTopStart && overPacePlans.has(key)) return name + "over pace per pace-check";
            const quote = a.estimates[kind];
            if (!quote) return name + "no comparable jobs yet";
            if (plans.get(a) === null) return name + (rule === "three" ? "three" : "two") + " review families cannot fit this job";
            if (a.reviewBudget(quote.cost).spare < 0) return name + "after allowing for current work, the weekly or five-hour budget cannot cover " + quote.cost.toFixed(2) + " more points";
            return name + (modelStatus(r, statuses)?.reason ?? "not eligible for this job");
          });
          log("wait", { item, kind, reasons, ...(automatic ? { items: keys } : {}) });
          return "Wait in Todo. " + reasons.join(". ");
        }
        // The board orders candidates before we know whose reservation can be reused.
        const candidates = automatic ? usable : launchable;
        if (!candidates.length) return wait();
        const allowances = rows.filter(row => candidates.some(a => a.key === account(row)))
          .map(row => automatic ? { ...row, jobReady: true } : row);
        const snapshot = join(dir, "dispatch-reading.jsonl");
        async function inspectBoard() {
          writeFileSync(snapshot, JSON.stringify({ action: "allowances", checkedAt: utc, allowances }) + "\n", { mode: 0o600 });
          const board = await runCommandResult(picker, ["--json", "--project", automatic ? "AGENT" : item!.split("-")[0]!], {
            timeout: 90000,
            env: { ...process.env, LEAD_NEXT_WORKFLOWS_LOG: snapshot, LEAD_NEXT_JOB_KIND: kind, LEAD_NEXT_MARKED: automatic ? "1" : "0" },
          }).finally(() => unlinkSync(snapshot));
          if (board.code) throw Error("lead-next could not read the board");
          return JSON.parse(board.stdout);
        }
        const report = await inspectBoard();
        const allowed = eligibleModels(roster, report.models);
        const activeStart = (key: string) => state.starts.find(
          s => s.item === key && s.kind === kind && (!s.id || (!ended.get(s.id) &&
            ![...groups.values()].some(ts => ts.some(t => t.id === s.id && t.finished)))));
        async function resting(id: string) {
          const result = await runCommandResult(t3Bin(), ["thread", "show", id, "--messages", "0", "--json"], { timeout: 15000 });
          if (result.code) return;
          const t = JSON.parse(result.stdout).thread;
          if (t.threadId !== id || !["completed", "idle"].includes(t.status) || t.pendingRequestCount !== 0 || t.activeRunId ||
              t.archived || t.settled || t.snoozed || t.parentThreadId || t.pendingBackgroundTasks?.length || t.blockedOnThreadWait || t.pendingQuestionRequestIds?.length) return;
          const { threadsWithJobs, WILL_WAKE_SQL, LEAD_WAIT_MS } = await import("../agent-harness/workflow_clients/watchdog-scan.ts");
          if ((await threadsWithJobs()).has(id)) return;
          const free = db.prepare(`SELECT 1 FROM orchestration_v2_projection_threads t
            WHERE t.thread_id=? AND t.archived_at IS NULL AND t.deleted_at IS NULL
              AND (SELECT json_extract(payload_json,'$.text') FROM orchestration_v2_projection_messages
                   WHERE thread_id=t.thread_id AND role='user' ORDER BY created_at LIMIT 1) LIKE 'Seat: Lead%'
              AND NOT ${WILL_WAKE_SQL(new Date().toISOString(), new Date(Date.now() - LEAD_WAIT_MS).toISOString())}`).get(id);
          if (free) return pool(t.providerInstanceId, t.model);
        }
        let next = report.pick?.item;
        let resume = "";
        let target = "";
        if (automatic) {
          const skip = (item: string, reason: string) => log("wait", { item, mark: marks.get(item)?.id, reason });
          for (const key of keys) if (!report.waiting?.some((c: { key: string }) => c.key === key)) skip(key, "not eligible on board");
          for (const candidate of report.waiting ?? []) {
            const key = candidate.key;
            const mark = marks.get(key);
            const pending = state.starts.find(s => !s.id && s.item === key);
            if (pending) {
              log("wait", { item: key, mark: pending.mark, attempt: pending.run, reason: "unconfirmed delivery: check T3 before retrying" });
              continue;
            }
            if (!mark || !current(key) || state.starts.some(s => s.mark === mark.id)) {
              skip(key, "missing, replaced or already attempted brief");
              continue;
            }
            const active = activeStart(key);
            if (active && active.id !== mark.resume) {
              skip(key, "already started");
              continue;
            }
            ({ plans, ready, launchable } = price(mark.resume));
            if (!launchable.some(a => allowed.some(r => pool(r.instanceId, r.model) === a.key))) {
              skip(key, "no room after review reservations");
              continue;
            }
            if (mark.resume) {
              const account = await resting(mark.resume);
              if (!account || !launchable.some(a => a.key === account) || !allowed.some(r => pool(r.instanceId, r.model) === account)) {
                skip(key, account ? "no room for assigned lead" : "assigned lead is not resting");
                continue;
              }
              target = account;
            }
            item = key;
            next = candidate;
            ({ brief, rank, resume } = mark);
            break;
          }
          if (!item || !brief || !rank) return wait(report.models);
        }
        if (kind === "lead" && report.wake) {
          log("wait", { item, kind, resume: report.wake, running: report.running, paused: report.paused, finished: report.finished });
          return report.summary;
        }
        if (kind === "lead" && !next && report.waiting?.length) return wait(report.models);
        if (kind === "lead" && next?.key !== item) {
          log("wait", { item, kind, reason: "not next on board" });
          return "Wait in Todo. " + report.summary;
        }
        if (kind === "player") {
          const itemUpper = item!.toUpperCase();
          const ownerWaits = report.ownerWaits ?? report.owner_waits;
          const hasOwnerWait = Array.isArray(ownerWaits) && ownerWaits.some((w: unknown) => {
            const s = String(w).trim().toUpperCase();
            return s === itemUpper || s.startsWith(itemUpper + " ");
          });
          let hasOpenCard = false;
          if (!hasOwnerWait) {
            const openItemsBin = process.env.LEAD_NEXT_OPEN_ITEMS_BIN || join(home, ".local/bin/open-items");
            const oi = await runCommandResult(openItemsBin, ["--json"], { timeout: 30000 });
            if (oi.code) throw Error(`Cannot check open cards for ${item}: open-items failed (exit ${oi.code})`);
            const oiRows: Array<{ kind?: string; item?: string; folded_cards?: Array<{ item?: string }> }> = JSON.parse(oi.stdout || "[]");
            const matchesItem = (raw: unknown) => {
              const text = String(raw ?? "").trim().toUpperCase();
              if (!text) return false;
              const m = text.match(/\b[A-Z][A-Z0-9]*-[0-9]+\b/);
              return (m ? m[0] : text) === itemUpper;
            };
            hasOpenCard = oiRows.some((r) =>
              (r.kind === "card" && matchesItem(r.item)) ||
              (Array.isArray(r.folded_cards) && r.folded_cards.some((fc) => matchesItem(fc.item))),
            );
          }
          if (hasOwnerWait || hasOpenCard) {
            log("wait", { item, kind, reason: "waiting for owner answer" });
            return `Wait: ${item} is waiting for an owner answer.`;
          }
        }
        const readyCandidates = ready.filter((a) => (!target || a.key === target) && allowed.some((r) => pool(r.instanceId, r.model) === a.key));
        const launchCandidates = launchable.filter((a) => (!target || a.key === target) && allowed.some((r) => pool(r.instanceId, r.model) === a.key));
        const fallback = [...launchCandidates].sort((a, b) => (b.rate - b.recent) - (a.rate - a.recent))[0];
        const pick = choose(readyCandidates, kind, plans) ?? (fallback ? { key: fallback.key, quote: fallback.estimates[kind]!, spare: fallback.rate - fallback.recent } : undefined);
        if (!pick) return wait(report.models);
        const selected = allowed.find((r) => pool(r.instanceId, r.model) === pick.key)!;
        const prior = !resume && activeStart(item!);
        if (prior) {
          if (prior.id) {
            const repair = await runCommandResult(paceBin, ["mark", prior.id, "--rank", String(rank), ...(top ? ["--top"] : [])], { timeout: 15000 });
            if (repair.code) throw Error(`Already started ${prior.id} but failed to record rank: pace-check mark failed (exit ${repair.code}): ${repair.stderr.trim()}`);
            return "Already started. Check " + prior.id;
          }
          return "Unconfirmed start. Check T3 for " + item + " before clearing its empty-id entry in " + file;
        }
        const caller = automatic ? readThreadId().threadId : process.env.T3CODE_THREAD_ID;
        if (!caller) throw Error("Start from the requesting T3 thread");
        const context = await runCommandResult(t3Bin(), ["thread", "show", caller, "--messages", "0", "--json"], { timeout: 30000 });
        if (context.code) throw Error("Cannot read the requesting thread");
        const project = JSON.parse(context.stdout).thread.projectId;
        const chosen = launchCandidates.find((a) => a.key === pick.key)!;
        const reviewAccounts = plans.get(chosen)?.accounts;
        if (Date.now() >= chosen.expires || measured.some(m => reviewAccounts?.includes(m.key) && Date.now() >= m.expires)) {
          log("wait", { kind, item, reason: "renewal during lookup" });
          return "Wait for a fresh reading after renewal";
        }
        const previous = resume ? state.starts.find(s => s.id === resume) : undefined;
        const start = {
          totals: previous?.totals,
          run,
          mark: marks.get(item!)?.id,
          key: pick.key,
          resetsAt: chosen.resetsAt,
          kind,
          at: new Date().toISOString(),
          item,
          cost: pick.quote.cost,
          reviews: reviewAccounts,
          id: "",
        };
        announce(start, selected.label, pick.quote.count, log, automatic ? 2 : 1);
        const modelArgs = [
          "--provider",
          selected.instanceId,
          "--model",
          selected.model,
          ...selected.options.flatMap((o) => ["--option", o.id + "=" + o.value]),
        ];
        const body = brief.replace(/^Seat: (?:Lead|(?:Test |Fresh )?Player)\b/i, "").trimStart();
        const text = resume ? brief :
          "Seat: " +
          (kind === "lead" ? "Lead" : "Test Player") +
          " — " +
          selected.label +
          "\nBoard item: " +
          item +
          (kind === "lead" && next.hard ? " (hard-build)" : "") +
          "\n" +
          body;
        // Save pending item rank BEFORE starting the thread so turn 1 is already ranked and
        // a rank-save failure stops before launching any worker (nothing running is ever cut).
        const fresh = automatic ? await inspectBoard() : undefined;
        const rankKey = `item:${item}`;
        const oldRank = pace?.ranks.find(r => r.thread === (resume || rankKey));
        const sameRank = (ranks: Rank[]) => JSON.stringify(ranks.find(r => r.thread === (resume || rankKey))) === JSON.stringify(oldRank);
        async function undoRank() {
          if (resume) return;
          const assigned = (await readPace()).ranks.find(r => r.thread === rankKey);
          if (assigned && (assigned.rank !== rank || assigned.top !== top)) return;
          const args = oldRank ? ["mark", rankKey, "--rank", String(oldRank.rank), ...(oldRank.top ? ["--top"] : [])] : ["unmark", rankKey];
          const restored = await runCommandResult(paceBin, args, { timeout: 15000 });
          if (restored.code) throw Error("Could not restore rank for " + item);
        }
        if (!resume) {
          const preMark = await runCommandResult(paceBin, ["mark", rankKey, "--rank", String(rank), ...(top ? ["--top"] : [])], { timeout: 15000 });
          if (preMark.code) throw Error(`Failed to record pre-launch rank for ${item}: pace-check mark failed (exit ${preMark.code}): ${preMark.stderr.trim()}`);
        }
        if (refresh) {
          let confirmed = false;
          try {
            const recipientChanged = resume && await resting(resume) !== target;
            const latest = await refresh();
            const currentPace = await readPace();
            const changed = weekly.some(a => {
              if (account(a) !== pick.key && !reviewAccounts?.includes(account(a))) return false;
              const b = latest.find(b => b.key === a.key);
              return !b || b.state === "not known" || b.left !== a.left || b.resetsAt !== a.resetsAt ||
                b.sessionLeft !== a.sessionLeft || b.sessionResetsAt !== a.sessionResetsAt ||
                b.perHour !== a.perHour || b.mayUsePerHour !== a.mayUsePerHour;
            });
            if (changed || (resume && !sameRank(currentPace.ranks)) || currentPace.over.has(pick.key) || reviewAccounts?.some(key => currentPace.over.has(key)) ||
                JSON.stringify(fresh.waiting) !== JSON.stringify(report.waiting) ||
                !modelStatus(selected, fresh.models)?.eligible || recipientChanged ||
                !current(item!) || existsSync(join(dir, "manual")) || Date.now() >= chosen.expires ||
                measured.some(m => reviewAccounts?.includes(m.key) && Date.now() >= m.expires)) {
              log("wait", { item, mark: start.mark, reason: "ready brief or eligibility changed" });
              return "Wait for the next scan";
            }
            confirmed = true;
          } finally {
            if (!confirmed) await undoRank();
          }
        }
        // Save before sending. A lost reply must not cause a duplicate start.
        const before = db.prepare("SELECT coalesce(max(rowid),0) AS last FROM orchestration_v2_projection_messages").get()!.last;
        if (previous) state.starts.splice(state.starts.indexOf(previous), 1);
        state.starts.push(start);
        save();
        function unconfirmed(): never {
          log("unconfirmed", { item, mark: start.mark, resume, reason: "check T3 before retrying" });
          throw Error(`${item}: Start unconfirmed. Check T3 before retrying.`);
        }
        const command = resume ? ["thread", "send", resume, "-", "--json"] : ["thread", "start", project, "-", ...modelArgs, "--json"];
        const result = await runCommandResult(t3Bin(), command, { timeout: 30000, input: text }).catch(unconfirmed);
        if (result.code) {
          // An accepted start can outlive the CLI. Check what T3 recorded
          // during this request before releasing any reservation.
          const accepted = db
            .prepare(
              `SELECT thread_id FROM orchestration_v2_projection_messages
            WHERE rowid>? AND role='user' AND json_extract(payload_json,'$.text')=? AND (?='' OR thread_id=?) LIMIT 1`,
            )
            .get(before, text, resume, resume);
          if (accepted) start.id = String(accepted.thread_id);
          else if (refused(result)) {
            state.starts.pop();
            if (previous) state.starts.push(previous);
            save();
            if (automatic) await undoRank();
            log("refused", { item, kind, account: pick.key });
            throw Error("T3 refused the start. The reservation was released.");
          } else unconfirmed();
        } else {
          try {
            const reply = JSON.parse(result.stdout);
            start.id = resume || (reply.threadId ?? reply.thread?.threadId ?? reply.id ?? "");
          } catch { unconfirmed(); }
        }
        // The launch itself can cross renewal. Space jobs from confirmation.
        start.at = new Date().toISOString();
        save();
        if (!start.id) unconfirmed();
        if (automatic && current(item!)) unlinkSync(join(folder, item!));
        let rankWarning: string | undefined;
        const markArgs = ["mark", start.id, "--rank", String(rank), ...(top ? ["--top"] : []), "--clear-item", item!];
        if (!resume || sameRank((await readPace()).ranks)) {
          const marked = await runCommandResult(paceBin, markArgs, { timeout: 15000 });
          if (marked.code) rankWarning = `pace-check mark failed (exit ${marked.code}): ${marked.stderr.trim()}`;
        }
        let planeWarning: string | undefined;
        if (kind === "lead") {
          const planeBin = process.env.LEAD_NEXT_PLANE_BIN || join(home, ".local/bin/plane-item");
          const moved = await runCommandResult(planeBin, ["transition", item!, "--state", "In Progress", "--group", "started"], { timeout: 30000 });
          const noted = await runCommandResult(planeBin, ["comment", item!, "--text", `Given to: ${start.id}`], { timeout: 30000 });
          const planeErrors: string[] = [];
          if (moved.code) planeErrors.push(`transition failed (exit ${moved.code}): ${(moved.stderr || moved.stdout).trim()}`);
          if (noted.code) planeErrors.push(`comment failed (exit ${noted.code}): ${(noted.stderr || noted.stdout).trim()}`);
          if (planeErrors.length) planeWarning = planeErrors.join("; ");
        }
        log(resume ? "resumed" : "started", { mark: start.mark, id: start.id, item, kind, account: pick.key, points: start.cost, reviewPlan: plans.get(chosen), rank, top, ...(rankWarning ? { rankWarning } : {}), ...(planeWarning ? { planeWarning } : {}) });
        if (rankWarning || planeWarning) {
          const details = [rankWarning && `rank: ${rankWarning}`, planeWarning && `plane: ${planeWarning}`].filter(Boolean).join("; ");
          throw Error(`Started ${start.id} (pre-launch rank saved for ${item}) but follow-up failed: ${details}`);
        }
        return "Started " + start.id;
      }
      return "Recorded job costs";
    } finally {
      db.close();
    }
  } catch (error) {
    if (automatic) {
      const reason = (error as Error).message.split("\n")[0]!.slice(0, 220);
      log("failed", { reason });
      throw Error(`${run}: ${reason}`);
    }
    throw error;
  } finally {
    mutex.close();
  }
}
