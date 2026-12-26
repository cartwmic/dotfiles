// One read-only connection. Only times and counts leave the local database.
import { DatabaseSync } from "node:sqlite";
import type { Turn } from "./job-pace.ts";
import { pool } from "./job-pace.ts";

export function recentTurns(db: DatabaseSync, since: number, starts = new Map<string, string>()) {
  const meta = db.prepare(`SELECT t.created_at, t.archived_at, t.deleted_at,
    json_extract(t.payload_json,'$.settledAt') AS settled,
    json_extract(t.payload_json,'$.createdBy') AS author,
    json_extract(t.payload_json,'$.lineage.parentThreadId') AS parent,
    json_extract(t.payload_json,'$.providerInstanceId') AS driver,
    json_extract(t.payload_json,'$.modelSelection.model') AS model,
    json_array_length(t.payload_json,'$.pullRequests') AS prs,
    json_extract(p.payload_json,'$.contextUsage.usedTokens') AS tokens,
    (SELECT substr(json_extract(m.payload_json,'$.text'),1,256) FROM orchestration_v2_projection_messages m
     WHERE m.thread_id=t.thread_id AND m.role='user' ORDER BY m.created_at LIMIT 1) AS brief
    FROM orchestration_v2_projection_threads t LEFT JOIN orchestration_v2_projection_provider_threads p
    ON p.provider_thread_id=t.active_provider_thread_id WHERE t.thread_id=?`);
  const preceding = db.prepare(`SELECT provider_instance_id, json_extract(payload_json,'$.modelSelection.model') AS model
    FROM orchestration_v2_projection_runs WHERE thread_id=? AND requested_at<? AND json_extract(payload_json,'$.startedAt') IS NOT NULL
    ORDER BY requested_at DESC LIMIT 1`);
  const groups = new Map<string, Turn[]>();
  const metadata = new Map<string, ReturnType<typeof meta.get>>();
  // Match the executed-run index. A turn can begin before the first reading.
  const rows = db.prepare(`SELECT requested_at,thread_id,provider_instance_id,json_extract(payload_json,'$.modelSelection.model') AS model,
    json_extract(payload_json,'$.startedAt') AS started,completed_at,status FROM orchestration_v2_projection_runs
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
      kind: lead ? "lead" : player ? "player" : "other",
      created,
      previousPool: prior ? pool(String(prior.provider_instance_id), String(prior.model)) : undefined,
      start: Date.parse(String(row.started)),
      end: row.completed_at ? Date.parse(String(row.completed_at)) : null,
      finished,
      history: Number(m?.tokens) || null,
      movable: lead && !finished && !m?.prs && row.status === "completed" &&
        !/hard-build/i.test(brief) && pool(String(m?.driver), String(m?.model)) === key,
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

// Only count repeated invocations. Never put commands, prompts or output into the action log.
export function repeats(db: DatabaseSync, id: string, moved: string) {
  const rows = db.prepare(`SELECT json_extract(payload_json,'$.input') AS cmd, updated_at FROM orchestration_v2_projection_turn_items
    WHERE thread_id=? AND type='command_execution' AND status='completed' ORDER BY ordinal`);
  return repeatShare(rows.iterate(id), moved);
}

export function repeatShare(rows: Iterable<{ cmd?: unknown; updated_at?: unknown }>, moved: string) {
  const before = new Set<string>();
  let work = 0,
    reviews = 0,
    commands = 0,
    previous = 0,
    duplicates = 0;
  for (const row of rows) {
    if (!row.cmd) continue;
    // Providers record either the command or the login shell invocation.
    // Strip the transport only. Never execute or expand the recorded input.
    const text = String(row.cmd).trim();
    const shell = text.match(/^(?:\/[^ ]*\/)?(?:zsh|bash|sh) -[lc]*c (.*)$/s);
    const body = (shell?.[1] ?? text).replace(/^(['"])(.*)\1$/s, "$2").replaceAll("'\\''", "'");
    const review = body.match(/(?:^|\s|[;&|])(?:\S*\/)?change\s+review\s+(\d+)\b/);
    const cmd = review ? "change review " + review[1] : body;
    if (String(row.updated_at) < moved) {
      previous++;
      if (before.has(cmd)) duplicates++;
      before.add(cmd);
    } else {
      commands++;
      if (!before.has(cmd)) continue;
      if (review) reviews++;
      else work++;
    }
  }
  // The same lead's normal repeats before it changed accounts are the control.
  const baseline = previous ? duplicates / previous : 0;
  return { work, reviews, baseline, fraction: commands ? Math.max(0, (work + reviews) / commands - baseline) : 0 };
}

// The first request after a switch is the one that pays for reloading history.
// Never treat a missing provider sample as a free handoff.
export async function firstInput(home: string, db: DatabaseSync, id: string, since: number) {
  const { createReadStream, existsSync } = await import("node:fs");
  const { createInterface } = await import("node:readline");
  const root = home + "/.t3/userdata/";
  const ref = db
    .prepare(
      `SELECT provider_instance_id AS driver,json_extract(payload_json,'$.nativeThreadRef.nativeId') AS native
    FROM orchestration_v2_projection_provider_threads WHERE thread_id=? ORDER BY updated_at DESC LIMIT 1`,
    )
    .get(id);
  if (ref?.driver === "antigravity" && ref.native) {
    const file = root + "usage-antigravity-cache-v1.json";
    if (!existsSync(file)) return;
    let tail = "";
    // Read just the matching conversation's first usage tuple, in bounded chunks.
    for await (const chunk of createReadStream(file, { encoding: "utf8" })) {
      const text = tail + chunk;
      const pos = text.indexOf("/" + ref.native + '.db":');
      if (pos >= 0) {
        const row = text.slice(pos).split("]}", 1)[0]!.match(/"c":\[\[(\d+),\d+,\d+,(\d+),(\d+),/);
        if (row && Number(row[1]) >= since) return { uncached: Number(row[2]), cached: Number(row[3]) };
        if (row || text.indexOf("]}", pos) >= 0) return;
      }
      tail = text.slice(-4096);
    }
    return;
  }
  const base = root + "logs/provider/events." + id.replace(/[^a-z0-9._-]/gi, "-") + ".log";
  const files = [base];
  for (let n = 1; existsSync(base + "." + n); n++) files.unshift(base + "." + n);
  for (const file of files) {
    if (!existsSync(file)) continue;
    const sample = await readUsage(file);
    if (sample) return sample;
  }

  async function readUsage(file: string) {
    const input = createReadStream(file);
    try {
      for await (const line of createInterface({ input })) {
        if (!(Date.parse(line.slice(1, 25)) >= since) || !line.includes("okens")) continue;
        let data;
        try {
          data = JSON.parse(line.slice(line.indexOf("{"))).event?.payload;
        } catch {
          continue;
        }
        const last = data?.params?.tokenUsage?.last;
        if (last?.inputTokens > 0 && last.cachedInputTokens >= 0 && last.cachedInputTokens <= last.inputTokens) return { uncached: last.inputTokens - last.cachedInputTokens, cached: last.cachedInputTokens };
        const usage = data?.message?.usage;
        if (usage?.input_tokens != null)
          return { uncached: usage.input_tokens + (usage.cache_creation_input_tokens ?? 0), cached: usage.cache_read_input_tokens ?? 0 };
      }
    } finally {
      input.destroy();
    }
  }
}
