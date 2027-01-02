// Adapter shared by lead-next and the existing allowance scan. No worker or timer.
import { DatabaseSync } from "node:sqlite";
import { createHash, randomUUID } from "node:crypto";
import { existsSync, writeSync, unlinkSync, readFileSync, writeFileSync, renameSync } from "node:fs";
import { join } from "node:path";
import type { SeatModels, LeadRotationEntry } from "../agent-harness/seats/load-seat-models.ts";
import { loadSeatModels, reviewRule } from "../agent-harness/seats/load-seat-models.ts";
import { appendWorkflowRow, t3Bin } from "../agent-harness/workflow_clients/ask-owner.ts";
import { runCommandResult } from "../agent-harness/workflow_clients/scheduled-runtime.ts";
import { awaitingReading, reviewBudgets, reviewPlan, reserveReviews, type Commitment, account, choose, forecast, pool, availableAccounts, fillEstimates, comparison } from "./job-pace.ts";
import { linkedChild, recentTurns } from "./job-records.ts";
import type { Judged } from "./allowances.ts";
import type { HistoryLine } from "./burn-rate.ts";

type Start = Commitment & {
  reviews?: string[];
  link?: {
    parent: string;
    environmentId: string;
    projectId: string;
    briefHash: string;
    call?: object;
    notified?: boolean;
    sentAt?: number;
    reading: number;
    admission?: { top: boolean; expires: number; revision: number };
  };
  pending?: boolean;
  caller?: string;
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

function launchInstructions(start: Start) {
  const { item, run, link } = start;
  const { parent: caller, environmentId, call } = link!;
  return [
    "Use the same request with delegate_task from the original chat only. Check for an existing child before retrying and update the board.",
    `If the reply is lost, match Launch request: ${run} in ${caller} to one child on ${environmentId}. Only that chat may retry the saved request on the same host.`,
    "Read that child on that host with t3_thread_read. Verify its opening request and job. Stop on conflicting records. If the outcome stays unclear, check it manually. Do not start another copy.",
    `Only if both records rule out an accepted or in-flight start may the pinned Coordinator run agent-host-sync clear-lead ${item} ${run}. An empty lookup is insufficient. If uncertain, leave it pending.`,
    `Read plane-item show ${item} before and after each write. If still open and unassigned, move it to In Progress. Stop on a conflicting assignment.`,
    `Add only missing comments: Given to: <confirmed child> and, after completion, Result ${run}: <child and verified final result>. If a write loses its reply, reread before doing anything else.`,
    "Read the plan meter again before the next start.",
    JSON.stringify(call),
  ].join("\n");
}

async function hostActivity(sync: string, remote: Start[], first: number) {
  const spans = new Map<string, { start: number; end: number }[]>();
  if (!remote.length) return spans;
  const host = remote[0]!.link!.environmentId;
  const result = await runCommandResult(sync, ["lead-activity", host, new Date(first).toISOString()], { timeout: 20000 });
  if (!result.code && !result.timedOut && remote.every(s => s.link!.environmentId === host)) {
    for (const [provider, model, start, end] of JSON.parse(result.stdout)) {
      const key = pool(provider, model);
      if (!spans.has(key)) spans.set(key, []);
      spans.get(key)!.push({ start: Date.parse(start), end: end ? Date.parse(end) : Infinity });
    }
  } else {
    for (const s of remote) {
      if (!spans.has(s.key)) spans.set(s.key, []);
      spans.get(s.key)!.push({ start: s.link!.sentAt ?? Date.parse(s.at), end: Infinity });
    }
  }
  return spans;
}

export function ticketKey(raw: string | undefined) {
  const match = raw?.match(/^([a-zA-Z][a-zA-Z0-9]*)-0*([0-9]+)$/);
  return match ? match[1]!.toUpperCase() + "-" + match[2] : undefined;
}

export function launchBrief(brief: string, item: string, kind: "lead" | "player", model: string, hard: boolean) {
  const [header, ...rest] = brief.split(/\r?\n\r?\n/);
  const body = header!.replace(/^Seat: (?:Lead|(?:Test |Fresh )?Player)\b/i, "").split(/\r?\n/)
    .filter(line => !line.startsWith("Job: ") && !(line.startsWith("Board item: ") &&
      ticketKey(line.slice(12).trim().replace(/ \(hard-build\)$/, "")) === item));
  return [
    "Seat: " + (kind === "lead" ? "Lead" : "Test Player") + " — " + model,
    "Job: " + item,
    "Board item: " + item + (hard ? " (hard-build)" : ""),
    "",
    [body.join("\n"), ...rest].join("\n\n").trimStart(),
  ].join("\n");
}

export async function dispatch(home: string, dir: string, rows: Judged[], history: HistoryLine[], args: string[], now: number) {
  const dbFile = join(home, ".t3/userdata/statev2.sqlite");
  const lock = join(dir, "dispatch.lock");
  const file = join(dir, "dispatch.json");
  const utc = new Date(now).toISOString();
  const run = (args[0] === "--start" ? "lead-next-" : "") + randomUUID();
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
      const sync = join(home, ".local/bin/agent-host-sync");
      const boardBin = process.env.LEAD_NEXT_PLANE_BIN || join(home, ".local/bin/plane-item");
      async function assign(item: string, id: string) {
        const moved = await runCommandResult(boardBin, ["transition", item, "--state", "In Progress", "--group", "started"], { timeout: 30000 });
        const noted = await runCommandResult(boardBin, ["comment", item, "--text", "Given to: " + id], { timeout: 30000 });
        const errors = [];
        if (moved.code) errors.push("transition failed (exit " + moved.code + "): " + (moved.stderr || moved.stdout).trim());
        if (noted.code) errors.push("comment failed (exit " + noted.code + "): " + (noted.stderr || noted.stdout).trim());
        return errors.join("; ") || undefined;
      }
      const brief = args[0] === "--start" || args[0] === "--player" ? readFileSync(args[2]!, "utf8").trim() : "";
      const briefHash = createHash("sha256").update(brief).digest("hex");
      const caller = process.env.T3CODE_THREAD_ID;
      const pin = join(home, ".local/state/agent-ops/coordinator-thread-id");
      const coordinator = existsSync(pin) ? readFileSync(pin, "utf8").trim() : "";
      const localOnly = join(dir, "local-only");
      let retry: Start | undefined;
      for (const s of state.starts) {
        const link = s.link;
        if (!link) continue;
        if (!s.id) {
          const child = linkedChild(db, link.parent, link.environmentId, s.run);
          if (child) {
            s.id = child;
            s.at = new Date().toISOString();
            s.reported = true;
            delete link.call;
            delete link.admission;
            save();
            log("started", { item: s.item, id: child, startRun: s.run, environmentId: link.environmentId, account: s.key });
          } else if (!args.length && !link.notified && coordinator) {
            const notice = await runCommandResult(sync, ["lead-notice", coordinator, s.item, s.run, link.environmentId], { timeout: 35000 });
            link.notified = notice.code === 0;
            save();
            log("unconfirmed", { item: s.item, startRun: s.run, received: link.notified });
          }
        }
        if (args[0] !== "--start" || ticketKey(args[1]) !== ticketKey(s.item)) continue;
        if (s.id) {
          if (link.briefHash === briefHash) return "Already started on agent-host. Check " + s.id + ". Do not start another copy.";
          continue;
        }
        if (!caller || caller !== coordinator || caller !== link.parent || link.briefHash !== briefHash ||
            !link.call || existsSync(localOnly)) {
          log("retry-refused", { item: s.item, startRun: s.run, sameCaller: caller === link.parent,
            sameBrief: link.briefHash === briefHash, localOnly: existsSync(localOnly) });
          return "Wait. The Coordinator must check the existing request " + s.run + ". Do not start another copy.";
        }
        retry = s;
      }
      const remote = state.starts.filter(s => s.link);
      const spans = await hostActivity(sync, remote, first);
      const measured = weekly.map(a => forecast(a, groups.get(account(a)) ?? [], history, now, spans.get(account(a))));
      const checking = retry?.run ?? (args[0] === "--funds" ? args[1] : undefined);
      const waiting = awaitingReading(remote.filter(r => r.run !== checking), measured);
      const paceBin = process.env.PACE_CHECK_BIN || join(home, ".local/share/blood/bin/pace-check");
      async function readStops() {
        try {
          const listed = await runCommandResult(paceBin, ["list", "--json"], { timeout: 10000 });
          if (listed.code || listed.timedOut) return null;
          const parsed = JSON.parse(listed.stdout);
          if (!Array.isArray(parsed?.stopped_plans) || typeof parsed.off !== "boolean") return null;
          const stopped = new Set<string>();
          for (const stop of parsed.stopped_plans) {
            if (typeof stop?.plan !== "string" || !stop.plan.trim()) return null;
            stopped.add(stop.plan);
          }
          const over = new Set<string>();
          if (!parsed.off) {
            for (const p of parsed.paces) if (p.over_pace && p.plan) over.add(p.plan);
          }
          return { stopped, over, revision: parsed.revision, confirmed: parsed.agent_host === "confirmed" && parsed.revision === parsed.confirmed_revision };
        } catch { return null; }
      }
      function waitForStops(reason = "Wait. Cannot verify stops.") {
        log(args[0] === "--review" ? "review-wait" : "wait", { kind, item: args[1], reason });
        return args[0] === "--review" ? JSON.stringify({ reason }) : reason;
      }
      const status = await readStops();
      if (!status && args.length) return waitForStops();
      const stoppedPlans = status?.stopped ?? new Set(measured.map(m => m.key));
      const overPacePlans = status?.over ?? new Set<string>();
      fillEstimates(measured);
      const accounts = measured.filter((a) => groups.has(a.key) && roster.some((r) => pool(r.instanceId, r.model) === a.key));
      const activity = [...groups].map(([key, turns]) => ({ key, turns }));
      // A launch sees a temporary reading. Only the scan that keeps that
      // reading can advance the account totals and settle a job.
      for (const s of args.length ? [] : state.starts) {
        if (s.link || s.reported || !s.id) continue;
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
      const reviewers = measured.filter(m => !waiting.has(m.key) && !stoppedPlans.has(m.key) && seats.reviewers.some(r => r.instanceId === m.key));
      const panels = state.panels ??= {};
      const active = db.prepare(`SELECT 1 FROM workflow_runs WHERE workflow IN ('review','vouch') AND run_id=?
        AND status NOT IN ('completed','failed','cancelled')`);
      for (const id of Object.keys(panels)) if (!active.get(id)) delete panels[id];
      const holds = Object.entries(panels).filter(([id]) => !request || id !== args[1]).map(([id, reviews]) => ({ id, reviews }));
      for (const s of state.starts) {
        if (s.reviews && !s.reported && (!s.id || (!ended.get(s.id) && (!request || request.lead !== s.id))))
          holds.push({ id: "", reviews: s.reviews });
      }
      reserveReviews(measured, holds, id => db.prepare(`SELECT DISTINCT turn_id FROM workflow_steps
        WHERE run_id=? AND kind='agent' AND (name LIKE 'review-%' OR name LIKE 'retry-%') AND turn_id IS NOT NULL`)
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
        const prior: string[] = [];
        const excluded = new Set(stoppedPlans);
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
          const latest = await readStops();
          if (!latest) return waitForStops();
          if (plan.accounts.some(key => latest.stopped.has(key))) return waitForStops("Wait. A reviewer plan stopped during selection.");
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
          sharedPoints: a.sharedPoints,
        };
      });
      log("measured", { accounts: summary, periods: comparison(activity, Date.parse(state.since), first, now) });
      const available = availableAccounts(accounts, state.starts.filter(s => !s.link));
      const usable = accounts.filter(a => a.usable);
      const plans = new Map(usable.map(a => [a, kind === "lead" && a.estimates.lead
        ? reviewPlan(reviewers, rule, a.key, { changesPerHour, leadCost: a.estimates.lead.cost, overPacePlans }) : undefined]));
      const isTopStart = kind === "lead" && args.includes("--top");
      const canStart = (key: string) => !waiting.has(key) && !stoppedPlans.has(key) && (isTopStart || !overPacePlans.has(key));
      // Reprice the saved request using the same current weekly and session
      // budgets as a new lead. Only its own ambiguous send may be repeated.
      if (retry || args[0] === "--funds") {
        const s = retry ?? remote.find(r => r.run === args[1]);
        const link = s?.link;
        const offer = link?.admission;
        const a = accounts.find(m => m.key === s?.key);
        if (!s || s.id || !link?.call || !offer || !a?.usable || !a.estimates.lead ||
            !status?.confirmed || stoppedPlans.has(a.key) || (!offer.top && overPacePlans.has(a.key)) ||
            waiting.has(a.key))
          return waitForStops("Wait. Check the saved request and plan reading.");
        const cost = Math.max(s.cost, a.estimates.lead.cost);
        const panel = reviewPlan(reviewers, rule, a.key, { changesPerHour, leadCost: cost, overPacePlans });
        if (!panel || !(a.reviewBudget(cost).spare >= 0))
          return waitForStops("Wait. The saved request no longer fits the allowance.");
        const expires = Math.min(a.expires, ...measured.filter(m => panel.accounts.includes(m.key)).map(m => m.expires));
        if (!(Date.now() < expires)) return waitForStops("Wait for a fresh reading after renewal");
        if (!retry) return JSON.stringify({ digest: createHash("sha256").update(readFileSync(file)).digest("hex"),
          reading: a.at, expires, revision: status.revision, plans: [a.key, ...panel.accounts] });
        const notice = link.notified ? "" : "Unconfirmed start. Check the original chat and host before retrying.\n";
        link.notified = true;
        save();
        log("retry", { item: s.item, startRun: s.run, environmentId: link.environmentId, notice: !!notice });
        return notice + launchInstructions(s);
      }
      const ready = available.filter(a => canStart(a.key) && choose([a], kind, plans));
      const launchable = usable.filter(a => {
        const quote = a.estimates[kind];
        return canStart(a.key) && quote != null && a.reviewBudget(quote.cost).spare >= 0 && (kind !== "lead" || plans.get(a) !== null);
      });
      for (const row of weekly) {
        const a = accounts.find(f => f.key === account(row));
        Object.assign(row, { jobReady: !!a && launchable.includes(a), overPace: overPacePlans.has(account(row)) || (!!a && a.recent > a.rate) });
      }
      if (args.length) {
        const [, rawItem, , ...rest] = args;
        const item = ticketKey(rawItem);
        let top = false;
        for (let i = 0; i < rest.length; i++) {
          if (rest[i] === "--top") {
            top = isTopStart;
          } else {
            throw Error("Unknown option: " + rest[i]);
          }
        }
        if (!item || !brief) throw Error("Supply an item and a nonempty brief");
        const picker = process.env.WATCHDOG_LEAD_NEXT_BIN || join(home, ".local/share/blood/bin/lead-next");
        function wait(statuses: Status[] = []) {
          const reasons = roster.map((r) => {
            const key = pool(r.instanceId, r.model);
            const a = accounts.find((f) => f.key === key);
            const name = (roster.some(other => other !== r && other.name === r.name) ? r.name + " (" + r.model + ")" : r.name) + ": ";
            if (waiting.has(key)) return name + "waiting for a newer plan reading";
            if (stoppedPlans.has(key)) return name + "stopped";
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
          log("wait", { item, kind, reasons });
          return "Wait in Todo. " + reasons.join(". ");
        }
        if (!launchable.length) return wait();
        const allowances = rows.filter(row => launchable.some(a => a.key === account(row)));
        const snapshot = join(dir, "dispatch-reading.jsonl");
        writeFileSync(snapshot, JSON.stringify({ action: "allowances", checkedAt: utc, allowances }) + "\n", { mode: 0o600 });
        const board = await runCommandResult(picker, ["--json", "--project", item.split("-")[0]!], {
          timeout: 90000,
          env: { ...process.env, LEAD_NEXT_WORKFLOWS_LOG: snapshot, LEAD_NEXT_JOB_KIND: kind },
        }).finally(() => unlinkSync(snapshot));
        if (board.code) throw Error("lead-next could not read the board");
        const report = JSON.parse(board.stdout);
        const next = report.pick?.item;
        // The place in the order comes from the priority in Plane. `plane-order` keeps it current after the start.
        const row = ticketKey(next?.key) === item ? next : report.waiting?.find((w: { key?: string }) => ticketKey(w.key) === item);
        let priority = row?.priority;
        if (kind === "player" && !row) {
          // The job of a test player is usually under way, so it is not among the waiting ones.
          const read = await runCommandResult(process.env.LEAD_NEXT_PLANE_BIN || join(home, ".local/bin/plane-item"), ["priority", item], { timeout: 30000 });
          try { priority = JSON.parse(read.stdout).priority; } catch { log("rank-unknown", { item, kind, exit: read.code }); }
        }
        const rank = 10 * (["urgent", "high", "medium", "low"].indexOf(priority) + 1 || 5);
        if (kind === "lead" && report.wake) {
          log("wait", { item, kind, resume: report.wake, running: report.running, paused: report.paused, finished: report.finished });
          return report.summary;
        }
        if (kind === "lead" && !next && report.waiting?.length) return wait(report.models);
        if (kind === "lead" && ticketKey(next?.key) !== item) {
          log("wait", { item, kind, reason: "not next on board" });
          return "Wait in Todo. " + report.summary;
        }
        if (kind === "player") {
          const ownerWaits = report.ownerWaits ?? report.owner_waits;
          const hasOwnerWait = Array.isArray(ownerWaits) && ownerWaits.some((w: unknown) => {
            return ticketKey(String(w).trim().split(" ", 1)[0]) === item;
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
              return ticketKey(m?.[0]) === item;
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
        const allowed = eligibleModels(roster, report.models);
        const readyCandidates = ready.filter((a) => allowed.some((r) => pool(r.instanceId, r.model) === a.key));
        const launchCandidates = launchable.filter((a) => allowed.some((r) => pool(r.instanceId, r.model) === a.key));
        const fallback = [...launchCandidates].sort((a, b) => (b.rate - b.recent) - (a.rate - a.recent))[0];
        const pick = choose(readyCandidates, kind, plans) ?? (fallback ? { key: fallback.key, quote: fallback.estimates[kind]!, spare: fallback.rate - fallback.recent } : undefined);
        if (!pick) return wait(report.models);
        const selected = allowed.find((r) => pool(r.instanceId, r.model) === pick.key)!;
        const prior = state.starts.find(
          (s) => s.kind === kind && !s.link && ticketKey(s.item) === item && (!s.id ||
            (!ended.get(s.id) && ![...groups.values()].some((ts) => ts.some((t) => t.id === s.id && t.finished)))),
        );
        if (prior) {
          if (prior.id) {
            const repair = await runCommandResult(paceBin, ["mark", prior.id, "--rank", String(rank), ...(top ? ["--top"] : [])], { timeout: 15000 });
            if (repair.code) throw Error(`Already started ${prior.id} but failed to record rank: pace-check mark failed (exit ${repair.code}): ${repair.stderr.trim()}`);
            return "Already started. Check " + prior.id;
          }
          return "Unconfirmed start. Check T3 for " + item + " before clearing its empty-id entry in " + file;
        }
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
        const start: Start = {
          caller,
          run,
          key: pick.key,
          resetsAt: chosen.resetsAt,
          kind,
          at: new Date().toISOString(),
          item: item!,
          cost: pick.quote.cost,
          reviews: reviewAccounts,
          id: "",
        };
        if (kind === "lead" && (existsSync(sync) || existsSync(join(home, ".config/agent-harness/agent-host-follow")))) {
          const pending = state.starts.filter(s => !s.reported);
          const request = {
            caller, item, run, projectId: project, provider: selected.instanceId, model: selected.model, plans: [pick.key, ...(reviewAccounts ?? [])], revision: status?.revision,
            localOnly: existsSync(localOnly) || caller !== coordinator,
            pretendFull: process.env.LEAD_NEXT_FULL_ONCE === item,
            local: pending.filter(s => !s.link && (!s.id || ![...groups.values()].some(ts => ts.some(t => t.id === s.id)))).length,
            remote: pending.filter(s => s.link && !s.id).length,
          };
          const probe = await runCommandResult(sync, ["placement", JSON.stringify(request)], { timeout: 60000 });
          if (probe.code || probe.timedOut) return waitForStops("Wait. Cannot check memory.");
          const route = JSON.parse(probe.stdout);
          log("placement", { item, pretendFull: request.pretendFull, local: request.local, remote: request.remote, localOnly: request.localOnly, ...route });
          if (route.destination === "agent-host" && !request.localOnly
              && typeof route.environmentId === "string" && route.environmentId
              && typeof route.projectId === "string" && route.projectId
              && status?.confirmed && Number.isSafeInteger(status.revision)) {
            start.link = { briefHash, reading: chosen.at, parent: caller, environmentId: route.environmentId, projectId: route.projectId, admission: { ...request, top, expires: Math.min(chosen.expires, ...measured.filter(m => reviewAccounts?.includes(m.key)).map(m => m.expires)) } };
          } else if (route.destination !== "local") return waitForStops("Wait. " + (route.wait || "No confirmed destination."));
        }
        const modelArgs = [
          "--provider",
          selected.instanceId,
          "--model",
          selected.model,
          ...selected.options.flatMap((o) => ["--option", o.id + "=" + o.value]),
        ];
        const text = launchBrief(brief, item, kind, selected.label, kind === "lead" && next.hard);
        // Save pending item rank BEFORE starting the thread so turn 1 is already ranked and
        // a rank-save failure stops before launching any worker (nothing running is ever cut).
        const preMark = start.link
          ? await runCommandResult(sync, ["lead-rank", start.link.environmentId, item!, String(rank), String(top)], { timeout: 30000 })
          : await runCommandResult(paceBin, ["mark", `item:${item}`, "--rank", String(rank), ...(top ? ["--top"] : [])], { timeout: 15000 });
        if (preMark.code) log("rank-failed", { item, startRun: run, environmentId: start.link?.environmentId, code: preMark.code });
        if (preMark.code) throw Error(`Failed to record pre-launch rank for ${item}: pace-check mark failed (exit ${preMark.code}): ${preMark.stderr.trim()}`);
        const latest = await readStops();
        if (!latest) return waitForStops();
        if (latest.stopped.has(pick.key) || reviewAccounts?.some(key => latest.stopped.has(key)))
          return waitForStops("Wait. A plan stopped during lookup.");
        if (start.link && ((!top && latest.over.has(pick.key)) || !latest.confirmed || latest.revision !== status?.revision || existsSync(localOnly)
            || Date.now() >= chosen.expires || measured.some(m => reviewAccounts?.includes(m.key) && Date.now() >= m.expires)))
          return waitForStops("Wait. Admission changed during host lookup.");
        announce(start, selected.label, pick.quote.count, log);
        // Save before sending. A lost reply must not cause a duplicate start.
        const before = db.prepare("SELECT coalesce(max(rowid),0) AS last FROM orchestration_v2_projection_messages").get()!.last;
        state.starts.push(start);
        if (start.link) {
          const target = { environmentId: start.link.environmentId, projectId: start.link.projectId,
            providerInstanceId: selected.instanceId, model: selected.model,
            options: Object.fromEntries(selected.options.map(o => [o.id, o.value])) };
          const task = text.replace("\nJob: " + item + "\n", "\nJob: " + item + "\nLaunch request: " + run + "\n");
          delete start.reviews;
          start.link.call = { clientRequestId: run, target, task, mode: "async" };
          save();
          log("reserved", { item, environmentId: target.environmentId, projectId: target.projectId });
          return launchInstructions(start);
        }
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
        let rankWarning: string | undefined;
        const markArgs = ["mark", start.id, "--rank", String(rank), ...(top ? ["--top"] : []), "--clear-item", item];
        const marked = await runCommandResult(paceBin, markArgs, { timeout: 15000 });
        if (marked.code) rankWarning = `pace-check mark failed (exit ${marked.code}): ${marked.stderr.trim()}`;
        const planeWarning = kind === "lead" ? await assign(item!, start.id) : undefined;
        log("started", { id: start.id, item, kind, account: pick.key, points: start.cost, reviewPlan: plans.get(chosen), rank, top, ...(rankWarning ? { rankWarning } : {}), ...(planeWarning ? { planeWarning } : {}) });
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
  } finally {
    mutex.close();
  }
}
