import { classify, reconcile, systemOne, usage, type Row, type Limits, type Settings } from '../domain/report.ts'
import type { Point } from '../domain/evaluate.ts'

export function status(input: {
  host: string
  now: number
  history: Point[]
  limits: Limits
  settings: Settings
  cost: Row | null
  tokens: Row | null
  checks: Row[] | null
  overridden: boolean
}) {
  const { host, now, limits } = input
  const cost = usage(input.cost, host, now, 'cost')
  const tokens = usage(input.tokens, host, now, 'tokens')
  const quota = classify(limits, input.history, now, host)
  const settings = reconcile(input.settings, limits)
  const openrouter = systemOne(input.checks, now, host, input.overridden)
  const providers = [
    ...new Set(
      [
        ...quota.accounts.map((a) => a.driver),
        ...cost.providers.map((p) => p.provider),
        ...tokens.providers.map((p) => p.provider),
        'openrouter',
      ].map((p) => (p === 'claudeAgent' ? 'claude' : p)),
    ),
  ]
  return {
    ...quota,
    settings,
    cost,
    tokens,
    openrouter,
    providers,
    outcome:
      [limits, cost, tokens, settings, openrouter].every((s) => s.status === 'ok') && !settings.missing.length
        ? 'ok'
        : 'partial',
  }
}
