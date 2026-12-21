import { eligibility, forecast, type Point, type Reading, HOUR } from './evaluate.ts'

export type Row = Record<string, unknown>
export const object = (v: unknown): v is Row => !!v && typeof v === 'object' && !Array.isArray(v)
export const rows = (v: unknown) => (Array.isArray(v) ? v.filter(object) : [])
export const str = (v: unknown) => (typeof v === 'string' ? v.trim() : '')
export const numeric = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v) && v >= 0
export const iso = (ms: number) => new Date(ms).toISOString()
export const age = (now: number, at: string) =>
  Number.isFinite(Date.parse(at)) ? Math.floor((now - Date.parse(at)) / 1000) : null

export type Account = {
  id: string
  driver: string
  displayName: string
  sourceLabel: string
  plan: string
  checkedAt: string
  resetCredits: { availableCount: number | null; nextExpiresAt: string | null } | null
  windows: (Reading & { id: string; label: string; kind: string; remainingPercent: number | null })[]
}
export type Limits = {
  accounts: Account[]
  quotaSources: Row[]
  notices: string[]
  readAt: string | null
  status: 'ok' | 'unavailable'
}
export type Settings = {
  status: string
  sources: { key: string; kind: string; label: string; origin: string | null }[]
}

export function classify(limits: Limits, history: Point[], now: number, host: string) {
  const keys = limits.accounts.flatMap((a) => a.windows.map((w) => w.windowKey))
  const accounts = limits.accounts.map((a) => ({
    ...a,
    host,
    age_s: age(now, a.checkedAt),
    windows: a.windows.map((w) => {
      const ambiguous =
        !a.driver.trim() ||
        !a.id.trim() ||
        !w.id.trim() ||
        keys.indexOf(w.windowKey) !== keys.lastIndexOf(w.windowKey)
      const flags = eligibility(w, now, ambiguous)
      const end = Date.parse(w.resetsAt ?? '')
      const start = w.windowDurationMins ? end - w.windowDurationMins * 60_000 : NaN
      const since = Number.isFinite(new Date(start).getTime()) ? iso(start) : null
      return {
        ...w,
        ...flags,
        host,
        age_s: age(now, w.checkedAt),
        window_since: since,
        window_until: w.resetsAt,
        interval_status: since ? 'exact' : w.resetsAt ? 'end_only' : 'unknown',
        forecast: flags.forecast_eligible ? forecast(w, history, now) : null,
      }
    }),
  }))
  return { ...limits, accounts }
}

export function reconcile(settings: Settings, limits: Limits) {
  const missing = settings.sources
    .filter(
      (s) =>
        !limits.accounts.some((a) => a.id.split(':').includes(s.key) || (s.label && a.sourceLabel === s.label)) &&
        !limits.quotaSources.some(
          (q) => [q.id, q.key, q.sourceId, q.sourceKey].includes(s.key) || (s.label && q.label === s.label),
        ),
    )
    .map((s) => s.key)
  return { ...settings, missing }
}

const components = [
  'uncachedInputTokens',
  'cachedInputTokens',
  'cacheCreationTokens',
  'outputTokens',
  'reasoningTokens',
]
export function usage(data: Row | null, host: string, now: number, kind: 'cost' | 'tokens') {
  const buckets = rows(data?.buckets)
  const sources = rows(data?.sources).map((s) => ({
    provider: object(s.fingerprint) ? str(s.fingerprint.provider) : '',
    status: str(s.status),
    skippedFiles: s.skippedFiles,
    malformedRecords: s.malformedRecords,
  }))
  const names = new Set(
    [...buckets.map((b) => str(b.provider)), ...sources.map((s) => s.provider)].filter(Boolean),
  )
  const providers = [...names].map((provider) => {
    const group = buckets.filter((b) => b.provider === provider)
    const totals: Record<string, number> = {}
    let cost = 0,
      unpricedRecords = 0
    let partial = sources.some(
      (s) => s.provider === provider && (s.status !== 'ok' || s.skippedFiles || s.malformedRecords),
    )
    for (const b of group) {
      if (numeric(b.costUsd)) cost += b.costUsd
      else if (kind === 'cost') partial = true
      if (numeric(b.unpricedRecords)) unpricedRecords += b.unpricedRecords
      if (object(b.totals)) {
        for (const k of components) if (numeric(b.totals[k])) totals[k] = (totals[k] ?? 0) + b.totals[k]
      } else if (kind === 'tokens') partial = true
    }
    return {
      provider,
      status: !group.length
        ? sources.some((s) => s.provider === provider && s.status === 'ok')
          ? 'no_records'
          : 'unavailable'
        : partial || unpricedRecords
          ? 'partial'
          : 'ok',
      ...(kind === 'cost'
        ? { costUsd: group.some((b) => numeric(b.costUsd)) ? cost : null, unpricedRecords }
        : { totals }),
    }
  })
  const readAt = str(data?.readAt)
  return {
    status: !Array.isArray(data?.buckets)
      ? 'unavailable'
      : providers.some((p) => ['partial', 'unavailable'].includes(p.status))
        ? 'partial'
        : 'ok',
    host,
    source_kind: 't3',
    readAt: readAt || null,
    age_s: age(now, readAt),
    sinceDay: str(data?.sinceDay),
    untilDay: str(data?.untilDay),
    timeZone: 'UTC',
    coverage: sources,
    providers,
    ...(kind === 'cost' ? { basis: 'api-equivalent' } : {}),
  }
}

export function systemOne(log: Row[] | null, now: number, host: string, overridden: boolean) {
  const since = now - 7 * 24 * HOUR
  const coverage = ['systemone_only', 'default_log_subset_excludes_utility_and_pi']
  if (overridden) coverage.push('producer_host_unverified_when_overridden')
  const meta = {
    host,
    coverage,
    source_kind: 'local-log',
    as_of: iso(now),
    window_since: iso(since),
    window_until: iso(now),
    pricing_provenance: 'unknown_may_include_fallback',
  }
  const unavailable = {
    ...meta,
    status: 'unavailable',
    recorded_cost_usd: null,
    unavailable_reason: 'missing, unreadable or corrupt log',
  }
  if (!log) return unavailable
  let latest = -Infinity,
    recorded_cost_usd = 0,
    total_tokens = 0,
    summed_attempts = 0
  let row_count = 0,
    skipped_rows = 0,
    over_limit_rows = 0,
    zero_token_rows = 0
  let unknown_attempt_rows = 0,
    attempted_zero_cost_rows = 0,
    attempted_zero_token_rows = 0
  for (const r of log) {
    const at = Date.parse(str(r.utc))
    if (!Number.isFinite(at)) return unavailable
    if (at > now) continue
    latest = Math.max(latest, at)
    if (at < since) continue
    if (
      !numeric(r.cost_usd) ||
      !numeric(r.input_tokens) ||
      !numeric(r.output_tokens) ||
      (r.attempts !== undefined && !numeric(r.attempts)) ||
      !str(r.outcome)
    )
      return unavailable
    row_count++
    const tokens = r.input_tokens + r.output_tokens
    if (str(r.outcome).startsWith('skipped-')) skipped_rows++
    if (r.outcome === 'over-limit') over_limit_rows++
    if (!tokens) zero_token_rows++
    if (numeric(r.attempts) && r.attempts > 0 && r.cost_usd === 0) {
      attempted_zero_cost_rows++
      if (!tokens) attempted_zero_token_rows++
    }
    total_tokens += tokens
    recorded_cost_usd += r.cost_usd
    if (numeric(r.attempts)) summed_attempts += r.attempts
    else unknown_attempt_rows++
  }
  if (attempted_zero_cost_rows) coverage.push('attempted_calls_with_zero_recorded_cost')
  if (!recorded_cost_usd) coverage.push('zero_in_window_recorded_sum')
  return {
    ...meta,
    status: 'ok',
    row_count,
    skipped_rows,
    over_limit_rows,
    summed_attempts,
    zero_token_rows,
    attempted_zero_cost_rows,
    attempted_zero_token_rows,
    unknown_attempt_rows,
    zero_attempt_only: summed_attempts === 0 && !unknown_attempt_rows,
    total_tokens,
    recorded_cost_usd,
    last_event_at: Number.isFinite(latest) ? iso(latest) : null,
    last_event_age_s: Number.isFinite(latest) ? Math.floor((now - latest) / 1000) : null,
  }
}
