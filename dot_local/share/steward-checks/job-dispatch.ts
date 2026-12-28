import { DatabaseSync } from "node:sqlite";
import { randomUUID } from "node:crypto";
import { existsSync, readFileSync, writeFileSync, renameSync } from "node:fs";
import { join } from "node:path";
import { loadSeatModels, reviewRule } from "../agent-harness/seats/load-seat-models.ts";
import { appendWorkflowRow } from "../agent-harness/workflow_clients/ask-owner.ts";
import { reviewBudgets, reviewPlan, reserveReviews, account, forecast, pool } from "./job-pace.ts";
import { recentTurns } from "./job-records.ts";
import type { Judged } from "./allowances.ts";
import type { HistoryLine } from "./burn-rate.ts";

interface State {
  panels?: Record<string, string[]>;
}

export function jobLog(run: string, now: number) {
  return (outcome: string, details: Record<string, unknown>) =>
    appendWorkflowRow({
      workflow: "review-picker",
      run,
      action: "job-pace",
      outcome,
      durationMs: Date.now() - now,
      ...details,
    });
}

export async function dispatch(home: string, dir: string, rows: Judged[], history: HistoryLine[], args: string[], now: number) {
  if (args[0] !== "--review") throw Error("Only --review is supported; lead pacing is handled by pace-check");
  const dbFile = join(home, ".t3/userdata/statev2.sqlite");
  const lock = join(dir, "dispatch.lock");
  const file = join(dir, "dispatch.json");
  const utc = new Date(now).toISOString();
  const run = randomUUID();
  const log = jobLog(run, now);
  const seats = loadSeatModels();
  const mutex = new DatabaseSync(lock);
  try {
    mutex.exec("PRAGMA busy_timeout = 90000; BEGIN EXCLUSIVE");
    const state: State = existsSync(file) ? JSON.parse(readFileSync(file, "utf8")) : {};
    function save() {
      writeFileSync(file + ".tmp", JSON.stringify(state), { mode: 0o600 });
      renameSync(file + ".tmp", file);
    }
    const db = new DatabaseSync(dbFile, { readOnly: true });
    try {
      const weekly = rows.filter((a) => a.kind === "weekly" && a.state !== "not known" && a.readingAt);
      if (!weekly.length || !history.length) {
        const reason = weekly.length ? "Wait for measured use" : "Wait for weekly allowance readings";
        log("review-wait", { reviewRun: args[1], reason });
        return JSON.stringify({ reason });
      }
      const first = history.reduce((min, h) => Math.min(min, Date.parse(h.at)), Infinity);
      const groups = recentTurns(db, first, new Map());
      const measured = weekly.map((a) => forecast(a, groups.get(account(a)) ?? [], history, now));
      const rule = reviewRule();
      const changesPerHour = Number(db.prepare(`SELECT count(DISTINCT
        json_array(json_extract(input_json,'$.repo'),json_extract(input_json,'$.pr'))) AS changes
        FROM workflow_runs WHERE workflow='review' AND started_at>=? AND started_at<=?`)
        .get(new Date(now - 48 * 3600000).toISOString(), utc)?.changes) / 48;
      const request = db.prepare(`SELECT json_extract(input_json,'$.notifyThreadId') AS lead,
        json_extract(input_json,'$.repo') AS repo, json_extract(input_json,'$.pr') AS pr
        FROM workflow_runs WHERE workflow='review' AND run_id=?`).get(args[1]!);
      if (!request) throw Error("No review workflow for this request");
      const reviewers = measured.filter(m => seats.reviewers.some(r => r.instanceId === m.key));
      const panels = state.panels ??= {};
      const active = db.prepare(`SELECT 1 FROM workflow_runs WHERE workflow='review' AND run_id=?
        AND status NOT IN ('completed','failed','cancelled')`);
      for (const id of Object.keys(panels)) if (!active.get(id)) delete panels[id];
      const holds = Object.entries(panels).filter(([id]) => id !== args[1]).map(([id, reviews]) => ({ id, reviews }));
      reserveReviews(measured, holds, id => db.prepare(`SELECT DISTINCT turn_id FROM workflow_steps
        WHERE run_id=? AND kind='agent' AND name LIKE 'review-%' AND turn_id IS NOT NULL`)
        .all(id).map(row => String(row.turn_id)));
      const lead = String(request.lead ?? "");
      const author = db.prepare(`SELECT provider_instance_id AS driver,
        json_extract(payload_json,'$.modelSelection.model') AS model
        FROM orchestration_v2_projection_runs WHERE thread_id=? AND requested_at<=?
        AND json_extract(payload_json,'$.startedAt') IS NOT NULL ORDER BY requested_at DESC LIMIT 1`).get(lead, utc);
      const writer = (author && pool(String(author.driver), String(author.model))) ?? "";
      const prior = args.slice(2);
      const unread = prior.filter(key => seats.reviewers.some(r => r.instanceId === key) && !reviewers.some(m => m.key === key));
      const candidate = reviewPlan(reviewers, rule, writer, { prior, changesPerHour });
      const plan = unread.length && candidate?.accounts.some(key => !prior.includes(key)) ? null : candidate;
      const claude = weekly.find(a => account(a) === "claudeAgent");
      const detail = {
        rule,
        writer,
        prior,
        reading: claude?.resetsAt ? { claude_left: claude.left, claude_at: claude.readingAt, claude_reset: claude.resetsAt } : undefined,
        repo: request.repo,
        pr: request.pr,
        reviewRun: args[1],
        ...(plan ?? {
          reason: unread.length
            ? "Wait for a fresh allowance reading for " + unread.join(", ")
            : "Wait for " + (rule === "three" ? "three" : "two") + " funded reviewer families",
          budgets: reviewBudgets(reviewers, writer, { changesPerHour }),
        }),
      };
      if (plan) {
        panels[args[1]!] = plan.accounts;
        save();
      }
      log(plan ? "reviewers" : "review-wait", detail);
      return JSON.stringify(detail);
    } finally {
      db.close();
    }
  } finally {
    mutex.close();
  }
}
