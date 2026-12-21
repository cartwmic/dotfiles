import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  HOUR,
  delivered,
  eligibility,
  forecast,
  initial,
  observe,
  severity,
  type Reading,
  type Memory,
} from '../../dot_local/share/quota-report/domain/evaluate.ts'
import {
  classify,
  iso,
  systemOne,
  type Row,
  type Account,
} from '../../dot_local/share/quota-report/domain/report.ts'
import { printEstimate } from '../../dot_local/share/quota-report/cli.ts'
import { estimate } from '../../dot_local/share/quota-report/domain/estimate.ts'

const now = Date.parse('2026-03-01T10:00:00Z')
const noon = now + 2 * HOUR
function reading(usedPercent: number, reset: number | null = noon, at = now): Reading {
  return {
    windowKey: 'weekly',
    checkedAt: iso(at),
    usedPercent,
    resetsAt: reset === null ? null : iso(reset),
    windowDurationMins: 300,
  }
}
function projection(used: number, before: number, hours: number, reset: number = noon) {
  const r = reading(used, reset)
  return forecast(
    r,
    [{ account: 'weekly', at: iso(now - hours * HOUR), usedPercent: before, resetsAt: r.resetsAt }],
    now,
  )
}

test('advance warning depends on time to reset, history and rate', () => {
  for (const [used, before, hours, minutes, level] of [
    [85, 15, 1, 10, 1],
    [85, 15, 1, 15, 2],
    [50, 40, 1, 60, 0],
    [85, 15, 0.99, 60, 1],
    [85, 85, 1, 60, 1],
    [100, 10, 0, 10, 3],
    [85, 15, 6, 120, 2],
    [85, 15, 6.01, 120, 1],
  ])
    assert.equal(severity(used, projection(used, before, hours, now + minutes * 60000).shortByHours, 80), level)
  assert.equal(projection(10.00000001, 10, 1).runOutAt, null)
  assert.equal(projection(85, 15, 1).rate, 70)
  assert.equal(projection(85, 15, 1).hoursLeft, 15 / 70)
})

test('a decline, a different window or a reset breaks rate history', () => {
  const r = reading(80)
  const point = { account: 'weekly', at: iso(now - HOUR), usedPercent: 20, resetsAt: iso(noon) }
  for (const change of [
    { account: 'other' },
    { resetsAt: iso(noon + 300000) },
    { resetsAt: null },
    { usedPercent: 85 },
  ])
    assert.equal(forecast(r, [{ ...point, ...change }], now).runOutAt, null)
  assert.equal(forecast(r, [point, { ...point, at: iso(now - 60000), usedPercent: 10 }], now).rate, null)
})

test('stale, malformed and expired readings never forecast or warn', () => {
  for (const r of [
    reading(100, now),
    reading(100, noon, now - 2 * HOUR - 1),
    { ...reading(100), checkedAt: '' },
    { ...reading(100), resetsAt: 'invalid' },
    reading(NaN),
  ]) {
    const flags = eligibility(r, now)
    assert.equal(flags.alert_eligible, false)
    assert.equal(flags.forecast_eligible, false)
  }
  assert.equal(eligibility(reading(100, noon, now - 2 * HOUR), now).alert_eligible, true)
})

test('observable IDs must be nonempty and unique per window', () => {
  for (const [id, window, repeat] of [
    [' ', 'week', false],
    ['a', '', false],
    ['a', 'week', true],
  ] as const) {
    const a: Account = {
      id,
      driver: 'codex',
      displayName: '',
      checkedAt: iso(now),
      sourceLabel: '',
      plan: '',
      resetCredits: null,
      windows: [{ ...reading(100), id: window, label: 'Weekly', kind: 'weekly', remainingPercent: 0 }],
    }
    const report = classify(
      { accounts: repeat ? [a, a] : [a], status: 'ok', quotaSources: [], notices: [], readAt: null },
      [],
      now,
      'test',
    )
    const w = report.accounts[0].windows[0]
    assert.equal(w.status, 'ambiguous')
    assert.equal(w.forecast_eligible, false)
    assert.equal(w.alert_eligible, false)
  }
})

function sequence(...points: [number, number | null, number?, number?][]) {
  let memory: Memory = initial
  const sent: number[] = []
  for (const [used, reset, at = now, candidate = severity(used, null, 80)] of points) {
    const observation = observe(memory, reading(used, reset, at), at, 80)
    memory = observation.memory
    if (reset !== null) assert.equal(memory.nullCycle, null)
    if (candidate > observation.cycle.highestLevel) {
      memory = delivered(memory, 'recipient', candidate, at)
      sent.push(candidate)
    }
  }
  return sent
}

test('a stale unknown reset cannot suppress the next session, even at higher usage', () => {
  const later = now + 15 * 24 * HOUR
  assert.deepEqual(sequence([85, null], [90, later + HOUR, later]), [1, 1])
  assert.deepEqual(sequence([95, null], [85, later + HOUR, later]), [1, 1])
  assert.deepEqual(sequence([85, null], [90, now + 7 * HOUR, now + 5 * HOUR + 1]), [1, 1])
  const unknown = { ...reading(85, null), windowDurationMins: null }
  const prev = delivered(observe(initial, unknown, now, 80).memory, 'a', 1, now)
  assert.equal(observe(prev, { ...unknown, resetsAt: iso(later) }, now + 24 * HOUR + 1, 80).cycle.highestLevel, 0)
})

test('re-arm uses a strict five percentage point drop', () => {
  for (const used of [75, 75.5, 74.9])
    assert.deepEqual(sequence([85, null], [used, null], [85, null]), used < 75 ? [1, 1] : [1])
  assert.deepEqual(sequence([85, null], [100, null], [100, null], [70, null], [85, null]), [1, 3, 1])
})

test('known reset remembers runout while a missing reset still permits escalation', () => {
  assert.deepEqual(sequence([85, noon, now, 2], [90, null], [100, null]), [2, 3])
  assert.deepEqual(sequence([85, noon, now, 2], [90, noon]), [2])
  assert.deepEqual(sequence([100, noon], [85, null, noon + HOUR]), [3, 1])
  assert.deepEqual(sequence([85, noon], [5, null], [85, null]), [1, 1])
})

test('unknown cycle clears on transition and a new high is observed without delivery', () => {
  assert.deepEqual(sequence([85, null], [85, noon], [85, null, noon + 1]), [1, 1])
  assert.deepEqual(sequence([100, null], [85, noon], [85, null, noon + 1]), [3, 1, 1])
  assert.deepEqual(sequence([85, null], [95, null], [90, noon]), [1, 1])
  const m = observe(initial, reading(95), now, 80).memory
  assert.equal(m.lastDeliveredAt, null)
  assert.equal(m.lastKnownReset?.priorHigh, 95)
  assert.equal(m.lastKnownReset?.highestLevel, 0)
})

test('reset jitter across 12:05 still suppresses at 12:05', () => {
  assert.deepEqual(sequence([85, noon + 299000], [90, noon + 301000, noon + 300000]), [1])
  assert.deepEqual(sequence([85, noon], [90, noon + 300000]), [1, 1])
})

const companion = { utc: iso(now), attempts: 0, input_tokens: 0, output_tokens: 0, cost_usd: 0, outcome: 'allow' }
const paid = { ...companion, attempts: 1, cost_usd: 1 }
test('paid batches preserve positive cost even at zero tokens and companions are not skips', () => {
  const report = systemOne([paid, companion], now, 'desktop', true)
  assert.ok('row_count' in report)
  assert.equal(report.skipped_rows, 0)
  assert.equal(report.recorded_cost_usd, 1)
  assert.equal(report.summed_attempts, 1)
  assert.equal(report.attempted_zero_token_rows, 0)
  assert.ok(report.coverage.includes('producer_host_unverified_when_overridden'))
})

test('zero costs and zero token attempts are distinct from skipped and absent rows', () => {
  const zero = { ...paid, cost_usd: 0 }
  const r = systemOne(
    [zero, { ...zero, output_tokens: 2 }, { ...companion, outcome: 'skipped-mode' }],
    now,
    'desktop',
    false,
  )
  assert.ok('row_count' in r)
  assert.deepEqual([r.skipped_rows, r.attempted_zero_cost_rows, r.attempted_zero_token_rows], [1, 2, 1])
  for (const log of [
    [],
    [{ ...companion, outcome: 'skipped-other' }],
    [{ ...paid, utc: iso(now - 8 * 24 * HOUR) }],
  ]) {
    const z = systemOne(log, now, 'desktop', false)
    assert.ok('row_count' in z)
    assert.equal(z.status, 'ok')
    assert.equal(z.zero_attempt_only, true)
    assert.equal(z.recorded_cost_usd, 0)
  }
  for (const invalid of [null, [{}], [{ ...paid, cost_usd: null }]])
    assert.equal(systemOne(invalid, now, 'desktop', false).status, 'unavailable')
})

const stage = {
  workflow: 'change',
  stage: 'build',
  utc: iso(now - HOUR),
  thread: 'one',
  t3_run: 'run',
  outcome: 'usage',
  cost_usd: 1,
  cost_total_usd: 1.5,
  advisor_cost_usd: 0.5,
  advisor: { input_tokens: 3, output_tokens: 1, cost_usd: 0.5 },
  input_tokens: 2,
  output_tokens: 3,
  cache_read_tokens: 4,
  cache_write_5m_tokens: 5,
  cache_write_1h_tokens: 6,
  incomplete: false,
}
const total = { ...stage, advisor: undefined, outcome: 'total', stages: 1, stages_null: 0, stages_incomplete: 0 }
const calc = (rows: Row[], name?: string) => estimate(rows, 'change', name, 'test', now)

test('only unique complete totals joined to distinct thread IDs with matching sums qualify', () => {
  const report = calc([stage, { ...total, cost_total_usd: 1.5000005 }])
  assert.equal(report.sample_size, 1)
  assert.equal(report.newest_sample_age_s, 3600)
  assert.equal(report.estimate?.median.advisor?.input_tokens, 3)
  assert.ok(report.coverage.includes('potential_thread_overlap'))
  for (const change of [
    { stages_null: undefined },
    { stages_incomplete: 1 },
    { stages: 2 },
    { cost_usd: 1.0000011 },
    { input_tokens: 3 },
    { cache_write_5m_tokens: NaN },
    { t3_run: 'missing' },
    { advisor_cost_usd: Infinity },
  ])
    assert.equal(calc([stage, { ...total, ...change }]).estimate, null)
  for (const change of [
    { incomplete: undefined },
    { incomplete: true },
    { usage_reason: 'no-file' },
    { thread: '' },
    { output_tokens: null },
  ])
    assert.equal(calc([{ ...stage, ...change }, total]).estimate, null)
  assert.equal(calc([stage, total, total]).excluded_counts.duplicate_total, 2)
  assert.equal(calc([stage, stage, { ...total, stages: 2 }]).excluded_counts.invalid_or_duplicate_thread, 1)
})

test('stage samples can lack a total and report separate costs and token distributions', () => {
  const r = calc(
    [stage, { ...stage, cost_usd: 3, cost_total_usd: 3.5 }, { ...stage, incomplete: undefined }],
    'build',
  )
  assert.equal(r.sample_size, 2)
  assert.equal(r.run_has_total_count, 0)
  assert.equal(r.estimate?.median.cost_usd, 2)
  assert.equal(r.estimate?.p75.cost_total_usd, 3)
  assert.equal(r.estimate?.p90.cost_usd, 2.8)
  assert.equal(r.estimate?.median.cache_write_1h_tokens, 6)
  assert.equal(calc([], 'build').estimate, null)
})

test('Claude reader repair excludes non-Claude and unknown-seat nulls from its denominator', () => {
  const claude = { ...stage, provider: 'claude' }
  const missing = { ...stage, cost_usd: null, usage_reason: 'no-thread' }
  const group = [{ ...missing, provider: 'claude' }, missing, { ...missing, usage_reason: 'provider-not-claude' }]
  for (const n of [8, 9]) {
    const r = calc([...Array(n).fill(claude), ...group], 'build')
    assert.equal(r.provider_not_claude, 1)
    assert.equal(r.unknown_seat_null_rows, 1)
    assert.equal(r.claude_seat_null_rate_status, 'unknown_denominator')
    assert.equal(r.coverage.includes('claude_null_rate_over_10pct_fix_reader'), n === 8)
  }
})

test('plain text estimates show unknown costs and format dollar amounts including zero', () => {
  const report = calc([stage], 'build')
  assert.ok(report.estimate)
  report.estimate.median.cost_usd = null
  report.estimate.p75.cost_total_usd = null
  report.estimate.p90.cost_usd = 0
  const text = printEstimate(report)
  assert.ok(text.includes('median · unknown · $1.500000 including advisor'))
  assert.ok(text.includes('p75 · $1.000000 · unknown including advisor'))
  assert.ok(text.includes('p90 · $0.000000 · $1.500000 including advisor'))
  assert.doesNotMatch(text, /undefined/)
})
