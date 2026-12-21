export const HOUR = 3_600_000
export const SAME_RESET_MS = 5 * 60_000
export const levels = ['quiet', 'threshold', 'runout', 'exhausted'] as const
export type Reading = {
  windowKey: string
  checkedAt: string
  resetsAt: string | null
  usedPercent: number
  windowDurationMins: number | null
}
export type Point = Pick<Reading, 'usedPercent' | 'resetsAt'> & { account: string; at: string }

export function eligibility(r: Reading, now: number, ambiguous = false) {
  const at = Date.parse(r.checkedAt)
  const reset = r.resetsAt === null ? null : Date.parse(r.resetsAt)
  const status = ambiguous
    ? 'ambiguous'
    : !Number.isFinite(at) ||
        at > now ||
        !Number.isFinite(r.usedPercent) ||
        r.usedPercent < 0 ||
        (reset !== null && !Number.isFinite(reset))
      ? 'unavailable'
      : now - at > 2 * HOUR
        ? 'stale'
        : reset !== null && reset <= now
          ? 'expired'
          : 'ok'
  return { status, forecast_eligible: status === 'ok' && reset !== null, alert_eligible: status === 'ok' }
}

function sameReset(a: number, b: number, now: number) {
  return Math.abs(a - b) < SAME_RESET_MS && now < Math.max(a, b)
}

export function forecast(r: Reading, history: Point[], now: number) {
  const empty = { rate: null, hoursLeft: null, runOutAt: null, shortByHours: null, forecast_basis: null }
  if (!eligibility(r, now).forecast_eligible || !r.resetsAt) return empty
  const at = Date.parse(r.checkedAt)
  const reset = Date.parse(r.resetsAt)
  let oldest: Point | undefined
  let later = r.usedPercent
  const recent = history
    .filter((p) => p.account === r.windowKey && Date.parse(p.at) < at && Date.parse(p.at) >= at - 6 * HOUR)
    .sort((a, b) => Date.parse(b.at) - Date.parse(a.at))
  for (const p of recent) {
    if (
      !p.resetsAt ||
      !sameReset(Date.parse(p.resetsAt), reset, now) ||
      !Number.isFinite(p.usedPercent) ||
      p.usedPercent > later + 1e-9
    )
      break
    oldest = p
    later = p.usedPercent
  }
  if (!oldest || at - Date.parse(oldest.at) < HOUR) return empty
  const rate = ((r.usedPercent - oldest.usedPercent) * HOUR) / (at - Date.parse(oldest.at))
  if (rate <= 0 || !Number.isFinite(rate)) return empty
  const hoursLeft = Math.max(0, 100 - r.usedPercent) / rate
  const end = at + hoursLeft * HOUR
  if (!Number.isFinite(new Date(end).getTime())) return empty
  return {
    rate,
    hoursLeft,
    runOutAt: new Date(end).toISOString(),
    shortByHours: end < reset ? (reset - end) / HOUR : null,
    forecast_basis: oldest,
  }
}

export function severity(used: number, shortByHours: number | null, warn: number) {
  return used >= 100 ? 3 : shortByHours !== null && shortByHours > 0 ? 2 : used >= warn ? 1 : 0
}

export type Cycle = {
  resetsAt: number | null
  priorHigh: number
  armed: boolean
  lastSeen: number
  maxAge: number
  highestLevel: number
  recipients: Record<string, number>
}
export type Memory = { lastKnownReset: Cycle | null; nullCycle: Cycle | null; lastDeliveredAt: number | null }
export const initial: Memory = { lastKnownReset: null, nullCycle: null, lastDeliveredAt: null }

// Observation is committed even if every delivery fails. Only a successful send earns suppression.
export function observe(prev: Memory, r: Reading, now: number, warn: number) {
  const used = r.usedPercent
  const reset = r.resetsAt ? Date.parse(r.resetsAt) : null
  const known = prev.lastKnownReset
  const unknown = prev.nullCycle
  const maxAge = r.windowDurationMins && r.windowDurationMins > 0 ? r.windowDurationMins * 60_000 : 24 * HOUR
  let carry: Cycle | null = null
  if (known && known.resetsAt !== null) {
    if (
      reset !== null
        ? sameReset(known.resetsAt, reset, now)
        : now < known.resetsAt && used >= known.priorHigh - 1e-9
    )
      carry = known
  } else if (
    unknown &&
    now - unknown.lastSeen <= Math.min(unknown.maxAge, maxAge) &&
    (reset === null || used >= unknown.priorHigh - 1e-9)
  ) {
    carry = unknown
  }
  const resetsAt = reset ?? carry?.resetsAt ?? null
  const rearm = resetsAt === null && used < warn - 5
  const cycle: Cycle = {
    resetsAt,
    lastSeen: now,
    maxAge,
    priorHigh: rearm ? used : Math.max(used, carry?.priorHigh ?? 0),
    armed: rearm || (carry?.armed ?? true),
    highestLevel: rearm ? 0 : (carry?.highestLevel ?? 0),
    recipients: rearm ? {} : { ...carry?.recipients },
  }
  const memory: Memory = {
    lastKnownReset: resetsAt === null ? null : cycle,
    nullCycle: resetsAt === null ? cycle : null,
    lastDeliveredAt: prev.lastDeliveredAt,
  }
  return { memory, cycle }
}

export function delivered(memory: Memory, recipient: string, level: number, now: number): Memory {
  const field = memory.lastKnownReset ? 'lastKnownReset' : 'nullCycle'
  const cycle = memory[field]!
  return {
    ...memory,
    lastDeliveredAt: now,
    [field]: {
      ...cycle,
      armed: false,
      highestLevel: Math.max(level, cycle.highestLevel),
      recipients: { ...cycle.recipients, [recipient]: level },
    },
  }
}
