import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { object, str, type Settings } from '../domain/report.ts'
import type { scrubber } from './log.ts'

function origin(value: unknown) {
  try {
    const url = new URL(str(value))
    return ['https:', 'http:'].includes(url.protocol) ? url.origin : null
  } catch {
    return null
  }
}

function readSettings(base: string) {
  return JSON.parse(readFileSync(join(base, 'userdata/settings.json'), 'utf8'))
}

export function instanceDrivers(base: string): Record<string, string> {
  try {
    const instances = readSettings(base).providerInstances
    if (!object(instances)) return {}
    return Object.fromEntries(
      Object.entries(instances).flatMap(([id, instance]) =>
        object(instance) && typeof instance.driver === 'string' ? [[id, instance.driver]] : [],
      ),
    )
  } catch {
    return {}
  }
}

export function settings(base: string, guard: ReturnType<typeof scrubber>): Settings {
  try {
    const raw = readSettings(base).usageLimitSources ?? {}
    if (!object(raw) && !Array.isArray(raw)) throw Error()
    const sources = Object.entries(raw).map(([key, s]) => {
      if (!object(s)) throw Error()
      for (const [name, value] of Object.entries(s)) {
        if (/key|token|password|secret|authorization/i.test(name) && name !== 'key') guard.learn(value)
      }
      return {
        key: Array.isArray(raw) ? str(s.key) || str(s.id) : key,
        kind: str(s.kind),
        label: str(s.label),
        origin: origin(s.url),
      }
    })
    return guard.clean({ status: 'ok', sources })
  } catch {
    return { status: 'unavailable', sources: [] }
  }
}

export function threshold(config: string) {
  try {
    const { warnUsedPercent } = JSON.parse(readFileSync(join(config, 'agent-harness/quota-report.json'), 'utf8'))
    if (Number.isFinite(warnUsedPercent) && warnUsedPercent > 0 && warnUsedPercent <= 100) return warnUsedPercent
    throw Error('invalid threshold')
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code === 'ENOENT') return 80
    throw Error('invalid threshold')
  }
}
