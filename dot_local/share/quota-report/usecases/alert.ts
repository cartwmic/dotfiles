import {
  HOUR,
  initial,
  observe,
  delivered,
  severity,
  levels,
  type Memory,
  type Point,
} from '../domain/evaluate.ts'
import { classify, type Limits, type Row } from '../domain/report.ts'

export type State = {
  history: Point[]
  alerted: { windows: Record<string, Memory>; notices: Record<string, Record<string, number>> }
}
export type Target = { id: string; error?: string }
type Ports = {
  targets: (provider: string) => Promise<Target[]>
  send: (id: string, message: string) => Promise<boolean>
  key: (value: string) => string
  save: () => void
}
export type Delivery = {
  key: string
  level: string
  recipient: string
  delivery_status: string
  delivery_error: string | null
  message: string
}
export async function sendOne(
  target: Target,
  key: string,
  level: string,
  message: string,
  send: Ports['send'],
): Promise<Delivery> {
  const ok = !target.error && (await send(target.id, message))
  return {
    key,
    level,
    recipient: target.id,
    message,
    delivery_status: ok ? 'delivered' : 'failed',
    delivery_error: ok ? null : (target.error ?? 'send_failed'),
  }
}

export function outcome(alerts: Delivery[]) {
  const failed = alerts.filter((a) => a.delivery_error).length
  if (!alerts.length) return 'quiet'
  if (failed === alerts.length) return 'delivery-failed'
  return failed ? 'partial-delivery' : 'alerted'
}

export async function alert(limits: Limits, state: State, now: number, host: string, warn: number, ports: Ports) {
  const snapshot = classify(limits, state.history, now, host)
  const alerts: Delivery[] = [],
    suppressions: Row[] = [],
    state_transitions: Row[] = []
  const { windows, notices } = state.alerted
  const tasks: {
    key: string
    driver: string
    level: string
    message: string
    suppressed: (id: string) => boolean
    success: (id: string) => void
  }[] = []
  for (const account of snapshot.accounts) {
    for (const w of account.windows) {
      const key = w.windowKey
      if (!w.alert_eligible) {
        suppressions.push({ key, reason: w.status })
        continue
      }
      const from = windows[key] ?? initial
      const { cycle, memory } = observe(from, w, now, warn)
      windows[key] = memory
      state_transitions.push({ key, from, to: memory, reason: 'observed' })
      if (!state.history.some((p) => p.account === key && p.at === w.checkedAt)) {
        state.history.push({ account: key, at: w.checkedAt, usedPercent: w.usedPercent, resetsAt: w.resetsAt })
      }
      const level = severity(w.usedPercent, w.forecast?.shortByHours ?? null, warn)
      if (!level) continue
      const name = levels[level]
      const timing = level === 2 ? ' Projected exhaustion ' + w.forecast!.runOutAt + '.' : ''
      const subject = [account.driver, account.plan || account.displayName, w.id].filter(Boolean).join(' ')
      const message =
        'Quota advisory · ' +
        subject +
        ' (' +
        key.slice(-6) +
        ') ' +
        name +
        ' at ' +
        w.usedPercent.toFixed(1) +
        '% used.' +
        timing +
        (w.resetsAt ? ' Reset ' + w.resetsAt + '.' : ' Reset unknown.') +
        ' Consider a handoff if needed.'
      tasks.push({
        key,
        driver: account.driver,
        level: name,
        message,
        suppressed: (id) => Object.hasOwn(cycle.recipients, id) && cycle.recipients[id] >= level,
        success: (id) => {
          windows[key] = delivered(windows[key], id, level, now)
        },
      })
    }
  }
  for (const notice of snapshot.notices) {
    const key = 'notice-' + ports.key(notice)
    const prefix = notice.split(/[ :·]/, 1)[0].toLowerCase()
    const driver =
      [...snapshot.accounts.map((a) => a.driver), 'claude', 'claudeAgent', 'codex', 'antigravity', 'cursor'].find(
        (name) => name && name.toLowerCase() === prefix,
      ) ?? ''
    const sent = (notices[key] ??= {})
    const code = notice.match(/HTTP\s+\d{3}/i)?.[0] ?? 'provider notice'
    tasks.push({
      key,
      driver,
      level: 'provider-notice',
      message:
        'Quota advisory · ' +
        (driver || 'T3') +
        ' ' +
        code +
        '.' +
        (driver ? '' : ' T3 did not name the provider, so no running agents were told.') +
        ' See quota-report status for details.',
      suppressed: (id) => Object.hasOwn(sent, id) && now - sent[id] < 6 * HOUR,
      success: (id) => {
        sent[id] = now
      },
    })
  }
  ports.save()
  for (const task of tasks) {
    for (const target of await ports.targets(task.driver)) {
      const { key, level, message } = task
      if (task.suppressed(target.id)) {
        suppressions.push({
          key,
          recipient: target.id,
          candidate_level: level,
          reason: level === 'provider-notice' ? 'cooldown' : 'already_delivered',
        })
        continue
      }
      const result = await sendOne(target, key, level, message, ports.send)
      alerts.push(result)
      if (!result.delivery_error) {
        task.success(target.id)
        ports.save()
      }
    }
  }
  return {
    ...snapshot,
    providers: [...new Set(snapshot.accounts.map((a) => a.driver))],
    alerts,
    suppressions,
    state_transitions,
    outcome: limits.status === 'unavailable' ? 'error' : outcome(alerts),
  }
}
