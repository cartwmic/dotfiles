import { age, numeric, object, str, type Row } from './report.ts'

const tokens = [
  'input_tokens',
  'output_tokens',
  'cache_read_tokens',
  'cache_write_5m_tokens',
  'cache_write_1h_tokens',
] as const
const costs = ['cost_usd', 'cost_total_usd', 'advisor_cost_usd'] as const
const metrics = [...tokens, ...costs] as const
const advisorFields = ['input_tokens', 'output_tokens', 'cost_usd']
const sum = (group: Row[], key: string) => group.reduce((s, r) => s + Number(r[key]), 0)
const valid = (row: Row) =>
  Number.isFinite(Date.parse(str(row.utc))) &&
  tokens.every((k) => Number.isSafeInteger(row[k])) &&
  metrics.every((k) => numeric(row[k]) || (k === 'advisor_cost_usd' && row[k] == null && row.advisor == null)) &&
  (row.advisor == null || (object(row.advisor) && advisorFields.every((k) => numeric((row.advisor as Row)[k]))))

function stageError(row: Row) {
  if (row.usage_reason != null)
    return row.usage_reason === 'provider-not-claude' ? 'provider-not-claude' : 'usage_null'
  if (row.incomplete !== false) return 'incomplete_or_unknown'
  return valid(row) ? null : 'invalid_fields'
}

function runError(total: Row, group: Row[]) {
  if (total.stages_null !== 0 || total.stages_incomplete !== 0) return 'total_flags'
  if (!group.length) return 'unmatched_total'
  if (group.length !== total.stages) return 'stage_count'
  const threads = group.map((r) => str(r.thread))
  if (threads.includes('') || new Set(threads).size !== threads.length) return 'invalid_or_duplicate_thread'
  for (const stage of group) {
    const reason = stageError(stage)
    if (reason) return reason
  }
  if (!valid(total)) return 'invalid_fields'
  for (const k of metrics) {
    if (k === 'advisor_cost_usd') {
      if (total[k] == null && group.every((s) => s[k] == null)) continue
      if (!numeric(total[k]) || group.some((s) => !numeric(s[k]))) return 'invalid_fields'
    }
    const delta = Math.abs(sum(group, k) - Number(total[k]))
    if (!Number.isFinite(delta) || delta > (k.endsWith('_tokens') ? 0 : 1e-6)) return 'sum_mismatch'
  }
  return null
}

function quantile(group: Row[], field: string, p: number) {
  const values = group
    .map((r) => r[field])
    .filter(numeric)
    .sort((a, b) => a - b)
  if (values.length !== group.length) return null
  const i = (values.length - 1) * p
  const lo = values[Math.floor(i)]
  return lo + (values[Math.ceil(i)] - lo) * (i - Math.floor(i))
}

function summary(samples: Row[], p: number) {
  const advisor = samples.map((r) => r.advisor).filter(object)
  return {
    ...(Object.fromEntries(metrics.map((k) => [k, quantile(samples, k, p)])) as Record<
      (typeof metrics)[number],
      number | null
    >),
    advisor:
      advisor.length === samples.length
        ? Object.fromEntries(advisorFields.map((k) => [k, quantile(advisor, k, p)]))
        : null,
  }
}

export function eligibleSamples(rows: Row[], stage?: string) {
  const totals = rows.filter((r) => r.outcome === 'total')
  const usage = rows.filter((r) => r.outcome === 'usage' && (!stage || r.stage === stage))
  const byRun = Map.groupBy(usage, (r) => str(r.t3_run))
  const completed = Map.groupBy(totals, (r) => str(r.t3_run))
  const samples: Row[] = []
  const excluded_counts: Record<string, number> = {}
  function exclude(reason: string) {
    excluded_counts[reason] = (excluded_counts[reason] ?? 0) + 1
  }
  for (const row of stage ? usage : totals) {
    if (stage) {
      const reason = stageError(row)
      if (reason) exclude(reason)
      else samples.push(row)
      continue
    }
    const id = str(row.t3_run)
    if (!id) {
      exclude('missing_run')
      continue
    }
    if (completed.get(id)!.length !== 1) {
      exclude('duplicate_total')
      continue
    }
    const group = byRun.get(id) ?? []
    const reason = runError(row, group)
    if (reason) {
      exclude(reason)
      continue
    }
    const advisors = group.map((r) => r.advisor).filter(object)
    samples.push({
      ...row,
      advisor:
        advisors.length === group.length
          ? Object.fromEntries(advisorFields.map((k) => [k, sum(advisors, k)]))
          : null,
    })
  }
  const run_has_total_count = samples.filter((r) => str(r.t3_run) && completed.has(str(r.t3_run))).length
  return { samples, excluded_counts, usage, run_has_total_count }
}

export function diagnostics(rows: Row[]) {
  let provider_not_claude = 0,
    unknown_seat_null_rows = 0,
    claude_null_rows = 0,
    claude_total_rows = 0
  for (const row of rows) {
    if (row.usage_reason === 'provider-not-claude') {
      provider_not_claude++
      continue
    }
    const missing = row.usage_reason != null || row.cost_usd == null
    const confirmed =
      [row.provider, row.driver, row.seat].some((x) => x === 'claude' || x === 'claudeAgent') ||
      (Array.isArray(row.models) && row.models.some((m) => str(m).startsWith('claude-')))
    if (confirmed) {
      claude_total_rows++
      if (missing) claude_null_rows++
    } else if (missing) unknown_seat_null_rows++
  }
  const rate = claude_total_rows ? claude_null_rows / claude_total_rows : null
  return {
    provider_not_claude,
    unknown_seat_null_rows,
    claude_total_rows,
    claude_null_rows,
    claude_seat_null_rate: rate,
    claude_seat_null_rate_status: unknown_seat_null_rows || !claude_total_rows ? 'unknown_denominator' : 'known',
  }
}

export function estimate(
  rows: Row[] | null,
  workflow: string,
  stage: string | undefined,
  host: string,
  now: number,
) {
  const { samples, excluded_counts, usage, run_has_total_count } = eligibleSamples(
    (rows ?? []).filter((r) => r.workflow === workflow),
    stage,
  )
  const diagnostic = diagnostics(usage)
  const coverage = ['local_workflow_history']
  if (!stage) coverage.push('potential_thread_overlap')
  if ((diagnostic.claude_seat_null_rate ?? 0) > 0.1) coverage.push('claude_null_rate_over_10pct_fix_reader')
  const times = samples.map((s) => str(s.utc)).sort((a, b) => Date.parse(a) - Date.parse(b))
  const latest = times.at(-1) ?? null
  return {
    estimate_selector: { workflow, stage: stage ?? null },
    source_host: host,
    coverage,
    ...diagnostic,
    sample_size: samples.length,
    excluded_counts,
    run_has_total_count,
    sample_window_since: times[0] ?? null,
    sample_window_until: latest,
    newest_sample_at: latest,
    newest_sample_age_s: latest ? age(now, latest) : null,
    null_reason: !rows ? 'log_unavailable' : !samples.length ? 'no_eligible_samples' : null,
    estimate: samples.length
      ? { median: summary(samples, 0.5), p75: summary(samples, 0.75), p90: summary(samples, 0.9) }
      : null,
  }
}
