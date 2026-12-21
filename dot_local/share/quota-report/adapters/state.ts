import { execFileSync } from 'node:child_process'
import { openSync, closeSync, mkdirSync, readFileSync, writeFileSync, renameSync } from 'node:fs'
import { join } from 'node:path'
import { HOUR, type Point } from '../domain/evaluate.ts'
import type { State } from '../usecases/alert.ts'
import type { Clean } from './log.ts'

function read(file: string) {
  try {
    return readFileSync(file, 'utf8')
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code === 'ENOENT') return ''
    throw e
  }
}

export function history(dir: string, now: number): Point[] {
  return read(join(dir, 'history.jsonl'))
    .split('\n')
    .filter(Boolean)
    .map((line) => JSON.parse(line))
    .filter((p) => Date.parse(p.at) >= now - 14 * 24 * HOUR)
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
    const alerted = JSON.parse(read(file) || '{"windows":{},"notices":{}}')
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
      atomic(file, JSON.stringify(clean(state.alerted)) + '\n')
    })
  } finally {
    closeSync(fd)
  }
}
