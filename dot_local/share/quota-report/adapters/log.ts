import { appendFileSync, mkdirSync } from 'node:fs'
import { join } from 'node:path'
import { object } from '../domain/report.ts'

export type Clean = <T>(value: T) => T
export function scrubber() {
  const secrets = new Set<string>()
  function learn(value: unknown) {
    if (typeof value === 'string' && value) secrets.add(value)
  }
  for (const [name, value] of Object.entries(process.env)) {
    if (value && value.length >= 6 && /(?:TOKEN|PASSWORD|API_KEY|SECRET|MANAGEMENT_KEY)$/i.test(name)) learn(value)
  }
  function cleanString(text: string) {
    for (const secret of secrets) text = text.replaceAll(secret, '[redacted]')
    return text
      .replace(/[\p{Cc}\p{Cf}]/gu, ' ')
      .replace(
        /["']?authorization["']?\s*:.*|["']?(?:managementKey|password|accessToken|apiKey)["']?\s*[:=]\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\S+)|bearer\s+\S+|op:\/\/\S+|\bsk-[\w.-]+/gi,
        '[redacted]',
      )
      .replace(/https?:\/\/[^\s/]*@[\w.:-]+/gi, '[redacted]')
  }
  function scrub(value: unknown): unknown {
    if (typeof value === 'string') return cleanString(value)
    if (Array.isArray(value)) return value.map(scrub)
    if (!object(value)) return value
    return Object.fromEntries(
      Object.entries(value)
        .filter(
          ([k]) =>
            !/^(?:managementKey|apiKey|token|accessToken|refreshToken|authorization|secret|password)$/i.test(k),
        )
        .map(([k, v]) => [cleanString(k), scrub(v)]),
    )
  }
  return { learn, clean: scrub as Clean }
}

export function append(ops: string, record: unknown, clean: Clean) {
  mkdirSync(ops, { recursive: true, mode: 0o700 })
  appendFileSync(join(ops, 'quota-report.jsonl'), JSON.stringify(clean(record)) + '\n', { mode: 0o600 })
}
