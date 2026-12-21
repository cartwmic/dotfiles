import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import { promisify } from 'node:util'
import { numeric, object, rows, str, type Limits, type Row } from '../domain/report.ts'
import type { Clean } from './log.ts'

export function client(base: string, binary = 't3') {
  return async (args: string[]) => {
    const { stdout } = await promisify(execFile)(binary, [...args, '--base-dir', base], {
      encoding: 'utf8',
      timeout: 60_000,
      maxBuffer: 32 * 1024 * 1024,
    })
    return stdout
  }
}
export type Client = ReturnType<typeof client>
export const digest = (v: unknown) => createHash('sha256').update(JSON.stringify(v)).digest('hex').slice(0, 16)

export async function readUsage(
  t3: Client,
  kind: 'limits' | 'cost' | 'tokens',
  clean: Clean,
  day?: string,
): Promise<Row | null> {
  try {
    const raw = JSON.parse(await t3(['usage', kind, ...(day ? ['--since', day, '--until', day] : [])]))
    return object(raw) ? clean(raw) : null
  } catch {
    return null
  }
}

function sourceMetadata(source: Row): Row {
  // Keep quota counters and labels. Never pass through credentials, settings or raw URLs.
  return Object.fromEntries(
    Object.entries(source)
      .filter(
        ([key, v]) =>
          numeric(v) ||
          typeof v === 'boolean' ||
          ([
            'key',
            'id',
            'kind',
            'label',
            'provider',
            'driver',
            'sourceId',
            'sourceKey',
            'sourceLabel',
            'displayName',
            'status',
            'checkedAt',
            'resetsAt',
            'currency',
            'unit',
            'name',
          ].includes(key) &&
            typeof v === 'string'),
      )
      .filter(([k]) => !/secret|password|management|apiKey|accessToken/i.test(k)),
  )
}

export function normalize(raw: Row | null): Limits {
  const sources = object(raw?.quotaSources)
    ? Object.entries(raw.quotaSources).flatMap(([key, s]) => (object(s) ? [{ key, ...s } as Row] : []))
    : rows(raw?.quotaSources)
  const accounts = [
    ...rows(raw?.accounts),
    ...sources.flatMap((s) => [
      ...rows(s.accounts).map((a) => ({ sourceLabel: s.label, driver: s.driver || s.provider, ...a }) as Row),
      ...(object(s.limits) || Array.isArray(s.windows) ? [s] : []),
    ]),
  ].map((a) => {
    const limits = object(a.limits) ? a.limits : a
    const credits = limits.resetCredits
    const id = str(a.id) || (a.id == null ? str(a.key) : '')
    const driver = str(a.driver) || str(a.provider) || str(a.kind)
    const checkedAt = str(limits.checkedAt) || str(a.checkedAt)
    return {
      id,
      driver,
      checkedAt,
      displayName: str(a.displayName),
      plan: str(a.plan),
      sourceLabel: str(a.sourceLabel),
      resetCredits: object(credits)
        ? {
            availableCount: numeric(credits.availableCount) ? credits.availableCount : null,
            nextExpiresAt: str(credits.nextExpiresAt) || null,
          }
        : null,
      windows: rows(limits.windows).map((w) => ({
        windowKey: 'window-' + digest([driver, id, str(w.id)]),
        id: str(w.id),
        kind: str(w.kind),
        label: str(w.label),
        checkedAt: str(w.checkedAt) || checkedAt,
        resetsAt: w.resetsAt == null ? null : str(w.resetsAt),
        usedPercent: numeric(w.usedPercent) ? w.usedPercent : NaN,
        remainingPercent: numeric(w.remainingPercent) ? w.remainingPercent : null,
        windowDurationMins: numeric(w.windowDurationMins) ? w.windowDurationMins : null,
      })),
    }
  })
  const notices = Array.isArray(raw?.notices)
    ? raw.notices
        .map((n) =>
          object(n) ? [str(n.driver) || str(n.provider), str(n.message)].filter(Boolean).join(' · ') : str(n),
        )
        .filter(Boolean)
    : []
  return {
    accounts,
    quotaSources: sources.map(sourceMetadata),
    notices: [...new Set(notices)],
    status: Array.isArray(raw?.accounts) ? 'ok' : 'unavailable',
    readAt: str(raw?.readAt) || null,
  }
}
