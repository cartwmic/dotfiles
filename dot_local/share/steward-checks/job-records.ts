// One read-only connection. Only times and counts leave the local database.
import { DatabaseSync } from "node:sqlite";
import type { Turn } from "./job-pace.ts";
import { pool } from "./job-pace.ts";

export function standingThread(title: string) {
  return /^(?:Main|Coordinator|Homelab)$/i.test(title) || /^Homelab Lead:/i.test(title);
}

export function recentTurns(db: DatabaseSync, since: number, starts = new Map<string, string>()) {
  const meta = db.prepare(`SELECT json_extract(t.payload_json,'$.title') AS title, t.created_at, t.archived_at, t.deleted_at,
    json_extract(t.payload_json,'$.settledAt') AS settled,
    json_extract(t.payload_json,'$.createdBy') AS author,
    json_extract(t.payload_json,'$.lineage.parentThreadId') AS parent,
    (SELECT substr(json_extract(m.payload_json,'$.text'),1,256) FROM orchestration_v2_projection_messages m
     WHERE m.thread_id=t.thread_id AND m.role='user' ORDER BY m.created_at LIMIT 1) AS brief
    FROM orchestration_v2_projection_threads t WHERE t.thread_id=?`);
  const preceding = db.prepare(`SELECT provider_instance_id, json_extract(payload_json,'$.modelSelection.model') AS model
    FROM orchestration_v2_projection_runs WHERE thread_id=? AND requested_at<? AND json_extract(payload_json,'$.startedAt') IS NOT NULL
    ORDER BY requested_at DESC LIMIT 1`);
  const groups = new Map<string, Turn[]>();
  const metadata = new Map<string, ReturnType<typeof meta.get>>();
  // Match the executed-run index. A turn can begin before the first reading.
  const rows = db.prepare(`SELECT run_id,requested_at,thread_id,provider_instance_id,json_extract(payload_json,'$.modelSelection.model') AS model,
    json_extract(payload_json,'$.startedAt') AS started,completed_at FROM orchestration_v2_projection_runs
    WHERE rowid IN (
      SELECT rowid FROM orchestration_v2_projection_runs
      WHERE status <> 'queued' AND NOT (status = 'cancelled' AND json_extract(payload_json, '$.startedAt') IS NULL)
      AND (completed_at IS NULL OR completed_at >= ?)
    ) ORDER BY rowid`);
  for (const row of rows.iterate(new Date(since).toISOString())) {
    if (!row.started || (row.completed_at && Date.parse(String(row.completed_at)) < since)) continue;
    const id = String(row.thread_id);
    const key = pool(String(row.provider_instance_id), String(row.model));
    const turns = groups.get(key) ?? [];
    groups.set(key, turns);
    const first = !metadata.has(id);
    if (first) metadata.set(id, meta.get(id));
    const m = metadata.get(id);
    const brief = String(m?.brief).replace(/^Act as the test sub-agent for this task\.\n\n/, "");
    const lead = !m?.parent && (starts.get(id) === "lead" || (m?.author === "agent" && /^Seat: Lead\b/i.test(brief)));
    const player = starts.get(id) === "player" || (m?.author === "agent" && /^Seat: (?:Test |Fresh )?Player\b/i.test(brief));
    const finished = !!(m?.settled || m?.archived_at || m?.deleted_at || (player && row.completed_at));
    const created = Date.parse(String(m?.created_at));
    const prior = first && created < since && (lead || player) ? preceding.get(id, String(row.requested_at)) : undefined;
    turns.push({
      id,
      turnId: String(row.run_id),
      kind: lead ? "lead" : player ? "player" : "other",
      standing: standingThread(String(m?.title)),
      created,
      previousPool: prior ? pool(String(prior.provider_instance_id), String(prior.model)) : undefined,
      start: Date.parse(String(row.started)),
      end: row.completed_at ? Date.parse(String(row.completed_at)) : null,
      finished,
    });
  }
  // A switch changes the account, not the amount of work already done.
  const total = new Map<string, number>();
  const latest = new Map<string, number>();
  for (const turns of groups.values()) for (const t of turns) {
    total.set(t.id, (total.get(t.id) ?? 0) + ((t.end ?? t.start) - t.start));
    latest.set(t.id, Math.max(latest.get(t.id) ?? 0, t.start));
  }
  for (const turns of groups.values()) {
    const here = new Map<string, number>();
    for (const t of turns) here.set(t.id, (here.get(t.id) ?? 0) + ((t.end ?? t.start) - t.start));
    for (const t of turns) {
      t.priorMs = total.get(t.id)! - here.get(t.id)!;
      t.movedAway = t.start < latest.get(t.id)!;
    }
  }
  return groups;
}

export function linkedReceipt(db: DatabaseSync, parent: string, environment: string, request: string, groups: Map<string, Turn[]>) {
  const rows = db.prepare(`SELECT json_extract(payload_json,'$.remoteChild.threadId') AS child,
    json_extract(payload_json,'$.remoteChild.runId') AS run,
    json_extract(payload_json,'$.startedAt') AS started,
    json_extract(payload_json,'$.providerInstanceId') AS provider,
    coalesce(json_extract(payload_json,'$.executedModel'),json_extract(payload_json,'$.modelSelection.model')) AS model,
    instr(json_extract(payload_json,'$.prompt'),?) AS matched,
    json_extract(payload_json,'$.status') AS status, json_extract(payload_json,'$.completedAt') AS completed,
    json_extract(payload_json,'$.remoteChild.stoppedThere') AS stopped,
    instr(char(10) || json_extract(payload_json,'$.result'),char(10) || 'Linked question ') AS question
    FROM orchestration_v2_projection_subagents WHERE thread_id=? AND origin='app_owned'
    AND json_extract(payload_json,'$.remoteChild.environmentId')=?
    ORDER BY json_extract(payload_json,'$.startedAt'),rowid`).all("\nLaunch request: " + request + "\n", parent, environment);
  const receipt = receiptStatus(rows);
  if (!receipt) return;
  const unclear = includeLinkedTurns(groups, rows, receipt);
  return { ...receipt, unclear };
}

export function receiptStatus(rows: Record<string, unknown>[]) {
  const matches = rows.filter(row => row.matched);
  if (matches.length !== 1 || typeof matches[0]!.child !== "string" || !matches[0]!.child) return;
  const child = matches[0]!.child;
  const last = rows.findLast(row => row.child === child)!;
  const ended = (last.status === "completed" && !last.question) || (last.status === "cancelled" && last.stopped === 1);
  if (!ended && ["failed", "interrupted", "cancelled"].includes(String(last.status)) && typeof last.run === "string")
    return { child, finishedAt: Infinity, uncertain: last.run };
  return { child, finishedAt: ended && typeof last.completed === "string" ? Date.parse(last.completed) : Infinity };
}

export function includeLinkedTurns(groups: Map<string, Turn[]>, rows: Record<string, unknown>[], receipt: {child: string; finishedAt: number}) {
  let unclear: string | undefined;
  const seen = new Set([...groups.values()].flatMap(turns => turns.map(t => t.turnId)));
  for (const r of rows) {
    if (r.child !== receipt.child) continue;
    if (typeof r.run !== "string" || !r.run) { unclear = "missing run"; continue; }
    if (seen.has(r.run)) continue;
    const start = Date.parse(String(r.started));
    const end = r.completed ? Date.parse(String(r.completed)) : null;
    if (typeof r.provider !== "string" || !r.provider.trim() || typeof r.model !== "string" || !r.model.trim()) {
      unclear = "missing provider or model for " + r.run;
      continue;
    }
    if (!Number.isFinite(start) || (end !== null && !(end >= start)) ||
        (end === null && ["completed", "failed", "interrupted", "cancelled"].includes(String(r.status)))) {
      unclear = "missing or invalid timing for " + r.run;
      continue;
    }
    const key = pool(String(r.provider), String(r.model));
    const turns = groups.get(key) ?? [];
    turns.push({ id: receipt.child, turnId: r.run, kind: "lead", start, end, finished: Number.isFinite(receipt.finishedAt) });
    groups.set(key, turns);
    seen.add(r.run);
  }
  return unclear;
}
