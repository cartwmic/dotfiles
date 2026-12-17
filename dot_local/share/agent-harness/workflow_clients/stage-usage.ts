// Per-thread stage usage reading and folding via `session-cost thread <id> --json`. Personal profile only.
// Uses only `export function` and `export interface` so tests/t3-workflows/ts_loader.js loads it directly.
import * as os from "node:os";
import * as path from "node:path";

/** One agent stage's usage as the run keeps it (and journals it): every number is null when the reader could not say, with `usage_reason` naming why. Null is never shown as 0. */
export interface StageUsage {
  input_tokens: number | null;
  output_tokens: number | null;
  cache_read_tokens: number | null;
  cache_write_5m_tokens: number | null;
  cache_write_1h_tokens: number | null;
  cost_usd: number | null;
  advisor_cost_usd: number | null;
  cost_total_usd: number | null;
  usage_reason: string | null;
  incomplete: boolean;
}

export interface UsageRunner {
  (bin: string, args: string[], opts: { timeout: number }): Promise<{ code: number | null; stdout: string; stderr: string; timedOut?: boolean }>;
}

const USAGE_NUMBER_KEYS = ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens", "cost_usd", "advisor_cost_usd", "cost_total_usd"] as const;
const finiteOrNull = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const threadUsageBin = () => process.env.CHANGE_THREAD_USAGE_BIN || path.join(os.homedir(), ".local/bin/session-cost");
const threadUsageTimeoutMs = () => {
  const n = Number(process.env.CHANGE_THREAD_USAGE_TIMEOUT_MS);
  return Number.isFinite(n) && n > 0 ? n : 30_000;
};

/** What `session-cost thread <id> --json` gave: its JSON, or why there is none (`no-thread`, `timeout`, `reader-missing`, `reader-failed`, `reader-bad-json`). Never throws. */
export function readThreadUsage(run: UsageRunner, threadId: string | undefined): Promise<{ json?: Record<string, unknown>; reason?: string; reader_ms: number }> {
  return (async () => {
    if (!threadId) return { reason: "no-thread", reader_ms: 0 };
    const started = Date.now();
    const done = (x: { json?: Record<string, unknown>; reason?: string }) => ({ ...x, reader_ms: Date.now() - started });
    try {
      const res = await run(threadUsageBin(), ["thread", threadId, "--json"], { timeout: threadUsageTimeoutMs() });
      if (res.timedOut) return done({ reason: "timeout" });
      if (res.code === null) return done({ reason: "reader-missing" });
      if (res.code !== 0) return done({ reason: "reader-failed" });
      try {
        const j = JSON.parse(res.stdout) as unknown;
        if (j && typeof j === "object" && !Array.isArray(j)) return done({ json: j as Record<string, unknown> });
      } catch {
        // not JSON
      }
      return done({ reason: "reader-bad-json" });
    } catch {
      return done({ reason: "reader-failed" });
    }
  })();
}

/** The stage's usage from what the reader gave. `compact` is what the run keeps and journals; `row` is the whole `usage` row of workflows.jsonl. */
export function stageUsageFrom(read: { json?: Record<string, unknown>; reason?: string; reader_ms: number }): { compact: StageUsage; row: Record<string, unknown> } {
  const j = read.json;
  const advisor = (j?.advisor ?? null) as Record<string, unknown> | null;
  const numbers = j && j.usage !== null
    ? [j.input_tokens, j.output_tokens, j.cache_read_tokens, j.cache_write_5m_tokens, j.cache_write_1h_tokens, j.cost_usd, advisor?.cost_usd, j.cost_total_usd].map(finiteOrNull)
    : null;
  let reason: string | null = null;
  if (!j) reason = read.reason ?? "reader-failed";
  else if (j.usage === null) reason = typeof j.reason === "string" ? j.reason : "reader-bad-json";
  else if (!numbers || numbers.some((n) => n === null)) reason = "reader-bad-json";
  const ok = reason === null && numbers !== null;
  const compact = { usage_reason: reason, incomplete: ok && j?.incomplete === true } as StageUsage;
  USAGE_NUMBER_KEYS.forEach((k, i) => {
    compact[k] = ok ? (numbers as number[])[i] : null;
  });
  const row: Record<string, unknown> = {
    ...compact,
    requests: ok ? finiteOrNull(j?.requests) : null,
    models: ok ? (j?.models ?? null) : null,
    by_rate: ok ? (j?.by_rate ?? null) : null,
    advisor: ok ? advisor : null,
    child_threads: ok ? finiteOrNull(j?.child_threads) : null,
    skipped: j && Array.isArray(j.skipped) ? j.skipped : [],
    last_write_age_s: ok ? finiteOrNull(j?.last_write_age_s) : null,
    reader_ms: read.reader_ms,
  };
  return { compact, row };
}

/** Reads `session-cost thread <id> --json` and converts it into `{ compact, row }`. Never throws. */
export function readStageUsage(run: UsageRunner, threadId: string | undefined): Promise<{ compact: StageUsage; row: Record<string, unknown> }> {
  return readThreadUsage(run, threadId).then(stageUsageFrom);
}

/** The run's total: a plain fold over the stages. A null stage adds nothing to the sums and is counted in `stages_null` and named in `null_reasons`; an incomplete stage adds its numbers and is counted in `stages_incomplete`. */
export function foldUsage(stages: StageUsage[]): Record<string, unknown> {
  const sum = (k: (typeof USAGE_NUMBER_KEYS)[number]) => Math.round(stages.reduce((a, s) => a + (s[k] ?? 0), 0) * 1e6) / 1e6;
  const nullReasons: Record<string, number> = {};
  for (const s of stages) if (s.cost_total_usd === null) nullReasons[s.usage_reason ?? "unknown"] = (nullReasons[s.usage_reason ?? "unknown"] ?? 0) + 1;
  return {
    stages: stages.length,
    stages_null: stages.filter((s) => s.cost_total_usd === null).length,
    stages_incomplete: stages.filter((s) => s.incomplete).length,
    null_reasons: nullReasons,
    ...Object.fromEntries(USAGE_NUMBER_KEYS.map((k) => [k, sum(k)])),
  };
}
