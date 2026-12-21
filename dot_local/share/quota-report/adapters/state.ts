import { execFileSync } from 'node:child_process'
import { openSync, closeSync, mkdirSync, readFileSync, writeFileSync, renameSync } from 'node:fs'
import { join } from 'node:path'
import { HOUR, type Point } from '../domain/evaluate.ts'
import { numeric, object } from '../domain/report.ts'
import type { State } from '../usecases/alert.ts'
import type { Clean } from './log.ts'

const retention = 14 * 24 * HOUR

function read(file: string) {
  try {
    return readFileSync(file, 'utf8')
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code === 'ENOENT') return undefined
    throw e
  }
}

export function history(dir: string, now: number): Point[] {
  const points: Point[] = []
  for (const line of (read(join(dir, 'history.jsonl')) ?? '').split('\n')) {
    if (!line) continue
    let point: unknown
    try {
      point = JSON.parse(line)
    } catch {
      continue
    }
    if (!object(point)) continue
    const { account, at, resetsAt, usedPercent } = point
    if (typeof at !== 'string') continue
    const time = Date.parse(at)
    if (
      typeof account === 'string' &&
      account.trim() &&
      time >= now - retention &&
      time <= now &&
      (resetsAt === null || (typeof resetsAt === 'string' && Number.isFinite(Date.parse(resetsAt)))) &&
      numeric(usedPercent)
    )
      points.push({ account, at, resetsAt, usedPercent })
  }
  return points
}

function atomic(file: string, data: string) {
  const temp = file + '.tmp-' + process.pid
  writeFileSync(temp, data, { mode: 0o600 })
  renameSync(temp, file)
}

export async function withState<T>(
  dir: string,
  now: number,
  clean: Clean,
  run: (state: State, save: () => void) => Promise<T>,
): Promise<T> {
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  const fd = openSync(join(dir, 'lock'), 'a', 0o600)
  try {
    // Linux flock locks the shared open file description until our descriptor closes.
    execFileSync('flock', ['-n', '3'], { stdio: ['ignore', 'ignore', 'ignore', fd] })
    const file = join(dir, 'alerted.json')
    const alerted = JSON.parse(read(file) ?? '{"windows":{},"notices":{}}')
    if (!object(alerted.windows) || !object(alerted.notices)) throw Error('invalid alert state')
    const state: State = { history: history(dir, now), alerted }
    let savedHistory = false
    return await run(state, () => {
      if (!savedHistory) {
        atomic(
          join(dir, 'history.jsonl'),
          clean(state.history)
            .map((p) => JSON.stringify(p) + '\n')
            .join(''),
        )
        savedHistory = true
      }
      // Tasks hold references to empty recipient maps until the first successful send.
      const notices = Object.fromEntries(
        Object.entries(state.alerted.notices).filter(([, sent]) =>
          Object.values(sent).some((at) => at >= now - retention),
        ),
      )
      atomic(file, JSON.stringify(clean({ ...state.alerted, notices })) + '\n')
    })
  } finally {
    closeSync(fd)
  }
}
