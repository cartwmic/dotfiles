import { randomUUID } from 'node:crypto'
import { homedir, hostname } from 'node:os'
import { join } from 'node:path'
import { parseArgs } from 'node:util'
import { alert, outcome, sendOne } from './usecases/alert.ts'
import { status } from './usecases/status.ts'
import { estimateRun } from './usecases/estimate_run.ts'
import { append, scrubber } from './adapters/log.ts'
import { client, digest, normalize, readUsage } from './adapters/t3_usage.ts'
import { instanceDrivers, settings, threshold } from './adapters/t3_settings.ts'
import { coordinator, notifier, validThread } from './adapters/t3_notify.ts'
import { readRows } from './adapters/local_logs.ts'
import { history, withState } from './adapters/state.ts'
import { simulate } from './adapters/fixture.ts'
import { iso, type Row } from './domain/report.ts'

const usage =
  'quota-report status | alert [--simulate FILE | --test-alert THREAD] | estimate --workflow NAME [--stage NAME] [--json] [--base-dir DIR]'
const start = Date.now()
const host = hostname()
const stateHome = process.env.XDG_STATE_HOME || join(homedir(), '.local/state')
const config = process.env.XDG_CONFIG_HOME || join(homedir(), '.config')
const ops = join(stateHome, 'agent-ops')
const dir = join(stateHome, 'quota-report')
const guard = scrubber()
const invocation_id = process.env.INVOCATION_ID || null
const args = process.argv.slice(2)
let action = 'invalid',
  mode = 'live'
let step = 'arguments'

const dollars = (value: number | null) => (value === null ? 'unknown' : '$' + value.toFixed(6))

function printStatus(r: ReturnType<typeof status>) {
  const lines = ['Quota on ' + host + ' · T3 ' + r.status + ' · read ' + (r.readAt ?? 'unknown')]
  for (const a of r.accounts) {
    lines.push(
      a.driver +
        ' ' +
        (a.displayName || a.plan) +
        ' · checked ' +
        (a.checkedAt || 'unknown') +
        (a.resetCredits
          ? ' · reset credits ' +
            a.resetCredits.availableCount +
            ' (next expiry ' +
            (a.resetCredits.nextExpiresAt ?? 'unknown') +
            ')'
          : ''),
    )
    if (!a.windows.length) lines.push('  No windows reported')
    for (const w of a.windows) {
      lines.push(
        '  ' +
          w.id +
          ' ' +
          w.label +
          ' · ' +
          (Number.isFinite(w.usedPercent) ? w.usedPercent.toFixed(2) + '% used' : 'usage unknown') +
          ' · ' +
          (w.remainingPercent == null ? 'remaining unknown' : w.remainingPercent + '% left') +
          ' · reset ' +
          (w.resetsAt ?? 'unknown') +
          ' · ' +
          w.status +
          (w.forecast?.runOutAt ? ' · projected exhaustion ' + w.forecast.runOutAt : ''),
      )
    }
  }
  for (const source of r.quotaSources) lines.push('Quota source ' + JSON.stringify(source))
  for (const notice of r.notices) lines.push('Notice · ' + notice)
  lines.push(
    'Settings ' +
      r.settings.status +
      ' · ' +
      r.settings.sources.length +
      ' configured · ' +
      r.quotaSources.length +
      ' quota sources',
  )
  for (const key of r.settings.missing) lines.push('Missing configured source ' + key)
  for (const [label, report] of [
    ['API-equivalent cost', r.cost],
    ['Tokens', r.tokens],
  ] as const) {
    lines.push(
      label +
        ' · ' +
        report.status +
        ' · ' +
        report.sinceDay +
        ' to ' +
        report.untilDay +
        ' UTC · read ' +
        (report.readAt ?? 'unknown'),
    )
    for (const p of report.providers)
      lines.push(
        '  ' +
          p.provider +
          ' · ' +
          p.status +
          ' · ' +
          ('costUsd' in p
            ? dollars(p.costUsd) + ' · ' + p.unpricedRecords + ' unpriced'
            : JSON.stringify(p.totals)),
      )
  }
  const o = r.openrouter
  lines.push(
    'OpenRouter · systemone_only · ' +
      o.status +
      ' · ' +
      o.window_since +
      ' to ' +
      o.window_until +
      ('row_count' in o
        ? ' · $' +
          o.recorded_cost_usd.toFixed(6) +
          ' recorded · ' +
          o.row_count +
          ' rows · ' +
          o.skipped_rows +
          ' skipped · ' +
          o.unknown_attempt_rows +
          ' unknown attempts · last event ' +
          o.last_event_at
        : ' · ' + o.unavailable_reason),
  )
  return lines.join('\n')
}

export function printEstimate(r: ReturnType<typeof estimateRun>) {
  const { workflow, stage } = r.estimate_selector
  const count = (n: number | null) => (n === null ? 'unknown' : String(Number(n.toFixed(2))))
  const lines = [
    [workflow, stage].filter(Boolean).join(' / ') +
      ' on ' +
      r.source_host +
      ' · ' +
      r.sample_size +
      ' eligible samples',
  ]
  if (r.estimate) {
    lines.push(
      r.sample_window_since +
        ' to ' +
        r.sample_window_until +
        ' · newest ' +
        r.newest_sample_age_s +
        ' seconds ago',
    )
    for (const [name, metrics] of Object.entries(r.estimate)) {
      lines.push(
        name + ' · ' + dollars(metrics.cost_usd) + ' · ' + dollars(metrics.cost_total_usd) + ' including advisor',
        '  Tokens · input ' +
          count(metrics.input_tokens) +
          ' · output ' +
          count(metrics.output_tokens) +
          ' · cache read ' +
          count(metrics.cache_read_tokens) +
          ' · writes (5m / 1h) ' +
          count(metrics.cache_write_5m_tokens) +
          ' / ' +
          count(metrics.cache_write_1h_tokens),
      )
    }
  } else lines.push('No estimate · ' + r.null_reason)
  lines.push(
    'Excluded · ' + JSON.stringify(r.excluded_counts),
    'Coverage · ' + r.coverage.join(', '),
    'Non-Claude ' +
      r.provider_not_claude +
      ' · unknown seat nulls ' +
      r.unknown_seat_null_rows +
      ' · Claude null rate ' +
      r.claude_seat_null_rate_status,
  )
  return lines.join('\n')
}

async function execute(): Promise<{ result: Row; text: string }> {
  const { values: v, positionals } = parseArgs({
    args,
    allowPositionals: true,
    options: {
      json: { type: 'boolean' },
      simulate: { type: 'string' },
      'test-alert': { type: 'string' },
      workflow: { type: 'string' },
      stage: { type: 'string' },
      'base-dir': { type: 'string' },
    },
  })
  if (positionals.length !== 1 || !['alert', 'estimate', 'status'].includes(positionals[0])) throw Error()
  action = positionals[0]
  const test = v['test-alert']
  const selector = /^[A-Za-z0-9._:@/-]{1,120}$/
  if (
    ((v.simulate !== undefined || test !== undefined) && action !== 'alert') ||
    ((v.workflow !== undefined || v.stage !== undefined) && action !== 'estimate') ||
    (v.simulate !== undefined && test !== undefined) ||
    (test !== undefined && !validThread(test)) ||
    v.simulate === '' ||
    v['base-dir'] === ''
  )
    throw Error()
  if (action === 'estimate') {
    if (!selector.test(v.workflow ?? '') || (v.stage !== undefined && !selector.test(v.stage))) throw Error()
    step = 'workflow_history'
    const report = estimateRun(v.workflow!, v.stage, host, start, (name) =>
      readRows(join(ops, 'workflows.jsonl'), name),
    )
    return {
      result: { ...report, outcome: report.null_reason === 'log_unavailable' ? 'error' : 'ok' },
      text: printEstimate(report),
    }
  }
  if (v.simulate) {
    mode = step = 'simulate'
    const result = await simulate(v.simulate, host, guard.clean)
    const text = result.steps
      .map(
        (s) => s.now + ' · ' + s.outcome + ' · ' + s.alerts.length + ' deliveries ' + (s.alerts[0]?.message ?? ''),
      )
      .join('\n')
    return { result, text }
  }
  const base = v['base-dir'] || process.env.T3CODE_HOME || join(homedir(), '.t3')
  const t3 = client(base)
  step = 'settings'
  const meta = settings(base, guard)
  if (test) {
    mode = step = 'test-alert'
    const notify = notifier(t3, base, '', guard.clean)
    const alerts = [
      await sendOne({ id: test }, 'test', 'test-alert', 'Test quota advisory. No action needed.', notify.send),
    ]
    return { result: { alerts, outcome: outcome(alerts) }, text: 'Test alert ' + alerts[0].delivery_status }
  }
  step = 't3_usage'
  const limits = readUsage(t3, 'limits', guard.clean)
  if (action === 'status') {
    const day = iso(start).slice(0, 10)
    const [raw, cost, tokens] = await Promise.all([
      limits,
      readUsage(t3, 'cost', guard.clean, day),
      readUsage(t3, 'tokens', guard.clean, day),
    ])
    step = 'local_logs'
    const override = process.env.AGENT_OPS_LOG
    const checks = readRows(override || join(ops, 'agent-check.jsonl'))
    const now = Date.now()
    const report = status({
      host,
      now,
      limits: normalize(raw),
      cost,
      tokens,
      settings: meta,
      history: history(dir, now),
      checks,
      overridden: !!override,
    })
    return { result: report, text: printStatus(report) }
  }
  const snapshot = normalize(await limits)
  step = 'threshold'
  const warn = threshold(config)
  const notify = notifier(t3, base, coordinator(ops), guard.clean, instanceDrivers(base))
  const now = Date.now()
  step = 'alert_state'
  const result = await withState(dir, now, guard.clean, (state, save) =>
    alert(snapshot, state, now, host, warn, { ...notify, key: digest, save }),
  )
  return {
    result,
    text:
      result.outcome +
      ' · ' +
      result.alerts.length +
      ' deliveries · ' +
      result.suppressions.length +
      ' suppressed',
  }
}

if (import.meta.main) {
  let result: Row, text: string
  try {
    ;({ result, text } = await execute())
  } catch {
    result = { outcome: 'error', error: step }
    text = step === 'arguments' ? usage : 'Quota report failed during ' + step
  }
  const record = guard.clean({
    run_id: randomUUID(),
    utc: iso(start),
    host,
    action,
    mode,
    trigger:
      mode !== 'live'
        ? mode
        : action === 'alert' && invocation_id && !process.env.T3CODE_THREAD_ID
          ? 'systemd-timer'
          : 'manual',
    invocation_id,
    duration_ms: Date.now() - start,
    providers: [],
    alerts: [],
    suppressions: [],
    state_transitions: [],
    ...result,
  })
  try {
    append(ops, record, guard.clean)
  } catch {
    console.error('Could not append quota report action log')
    process.exitCode = 1
  }
  if (['delivery-failed', 'partial-delivery', 'error'].includes(String(result.outcome)))
    process.exitCode = step === 'arguments' ? 2 : 1
  console.log(args.includes('--json') ? JSON.stringify(record) : guard.clean(text.split('\n')).join('\n'))
}
