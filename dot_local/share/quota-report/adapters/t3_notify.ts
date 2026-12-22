import { execFileSync } from 'node:child_process'
import { existsSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { rows, str } from '../domain/report.ts'
import type { Client } from './t3_usage.ts'
import type { Target } from '../usecases/alert.ts'
import type { Clean } from './log.ts'

const MAIN = 'a6ef7baf-c273-4a3e-91f8-535cef4d7aaf'
// Delegated thread IDs contain percent-encoded nested command IDs.
export const validThread = (s: string) => /^[A-Za-z0-9._:](?:[A-Za-z0-9._:-]|%[0-9a-fA-F]{2})*$/.test(s)
const coordinatorId = (s: string) => /^[A-Za-z0-9._:-]{1,200}$/.test(s)
export function coordinator(ops: string) {
  const env = str(process.env.AGENT_COORDINATOR_THREAD_ID)
  if (coordinatorId(env)) return env
  try {
    const id = readFileSync(join(ops, 'coordinator-thread-id'), 'utf8').trim()
    if (coordinatorId(id)) return id
  } catch {
    /* Report a missing recipient alongside other deliveries. */
  }
  return ''
}

const provider = (name: string) => (name === 'claude' ? 'claudeAgent' : name)

// The CLI lists only one project and can time out on large projects. Query the
// indexed active runs across all projects. A pending request must never be
// answered by an advisory. Fall back to the current project without a local DB.
async function discover(t3: Client, base: string) {
  const db = join(base, 'userdata/statev2.sqlite')
  if (!existsSync(db)) {
    const result = JSON.parse(await t3(['thread', 'list', '--json']))
    if (!Array.isArray(result)) throw Error()
    return rows(result)
  }
  // CROSS JOIN keeps active threads first so SQLite looks up (thread_id, status).
  // A running-only predicate cannot use T3's partial recovery index on its own.
  const sql = `SELECT t.thread_id AS threadId, r.status,
    coalesce(r.provider_instance_id, r.provider) AS providerInstanceId,
    json_extract(t.payload_json,'$.createdBy') AS createdBy, 0 AS waitingForInput
    FROM orchestration_v2_projection_threads t
    CROSS JOIN orchestration_v2_projection_runs r USING(thread_id)
    WHERE r.status='running' AND t.archived_at IS NULL AND t.deleted_at IS NULL
    UNION ALL
    SELECT thread_id, 'waiting', NULL, NULL, 1
    FROM orchestration_v2_projection_runtime_requests WHERE status='pending'`
  const raw = execFileSync('sqlite3', ['-readonly', '-json', db, sql], {
    encoding: 'utf8',
    timeout: 10000,
    stdio: 'pipe',
  })
  return rows(JSON.parse(raw.trim() || '[]'))
}

// Without the thread lookup, ask T3 about one standing thread, so it still hears
// the warning unless it has a pending request.
async function standing(t3: Client, id: string): Promise<Target> {
  try {
    const { thread } = JSON.parse(await t3(['thread', 'show', id, '--messages', '1', '--json']))
    if (thread.pendingRequestCount === 0) return { id }
    return { id, error: thread.pendingRequestCount > 0 ? 'waiting_for_input' : 'discovery_failed' }
  } catch {
    return { id, error: 'discovery_failed' }
  }
}

export function notifier(
  t3: Client,
  base: string,
  coord: string,
  clean: Clean,
  drivers: Record<string, string> = {},
) {
  const driverOf = (name: string) => provider(drivers[name] ?? name)
  let listing: ReturnType<typeof discover> | undefined
  return {
    async targets(driver: string) {
      listing ??= discover(t3, base)
      const ids = new Set([coord, MAIN].filter(Boolean))
      const errors: Target[] = []
      if (!coord) errors.push({ id: 'Coordinator', error: 'missing_coordinator' })
      try {
        const threads = await listing
        const pending = new Set(threads.filter((t) => t.waitingForInput).map((t) => str(t.threadId)))
        for (const t of threads) {
          const id = str(t.threadId)
          if (
            driver &&
            t.status === 'running' &&
            t.createdBy !== 'user' &&
            !t.settled &&
            !pending.has(id) &&
            driverOf(str(t.providerInstanceId)) === provider(driver) &&
            validThread(id)
          )
            ids.add(id)
        }
        return [
          ...errors,
          ...[...ids].map((id) => (pending.has(id) ? { id, error: 'waiting_for_input' } : { id })),
        ]
      } catch {
        if (driver) errors.push({ id: 'Agents', error: 'discovery_failed' })
        return [...errors, ...(await Promise.all([...ids].map((id) => standing(t3, id))))]
      }
    },
    async send(id: string, message: string) {
      if (!validThread(id) || clean(id) !== id) return false
      try {
        await t3(['thread', 'send', id, clean(message)])
        return true
      } catch {
        return false
      }
    },
  }
}
