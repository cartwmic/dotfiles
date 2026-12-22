// Direct tests of the alert flow and the adapters. cli_journey.test.ts covers the same code through the real command.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { appendFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { HOUR } from '../../dot_local/share/quota-report/domain/evaluate.ts'
import { iso, type Limits, type Row } from '../../dot_local/share/quota-report/domain/report.ts'
import { alert, outcome, type State, type Target } from '../../dot_local/share/quota-report/usecases/alert.ts'
import { status } from '../../dot_local/share/quota-report/usecases/status.ts'
import { scrubber } from '../../dot_local/share/quota-report/adapters/log.ts'
import { normalize, readUsage } from '../../dot_local/share/quota-report/adapters/t3_usage.ts'
import { notifier } from '../../dot_local/share/quota-report/adapters/t3_notify.ts'
import { readRows } from '../../dot_local/share/quota-report/adapters/local_logs.ts'
import { withState } from '../../dot_local/share/quota-report/adapters/state.ts'

const now = Date.parse('2026-03-01T10:00:00Z')
const same = <T>(value: T) => value
function scratch(t: { after: (fn: () => void) => void }) {
  const dir = mkdtempSync(join(tmpdir(), 'quota-report-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  return dir
}

function limits(usedPercent: number, at = now, notices: string[] = []): Limits {
  const window = { id: 'week', usedPercent, checkedAt: iso(at), resetsAt: iso(now + 48 * HOUR) }
  return normalize({ accounts: [{ id: 'a1', driver: 'codex', limits: { windows: [window] } }], notices })
}
function world(targets: Target[] = [{ id: 'lead' }, { id: 'main' }]) {
  const state: State = { history: [], alerted: { windows: {}, notices: {} } }
  const events: string[] = []
  const asked: string[] = []
  const down = new Set<string>()
  const run = (input: Limits, at = now) => {
    events.length = 0
    return alert(input, state, at, 'desk', 80, {
      targets: async (driver) => (asked.push(driver), targets),
      send: async (id) => (events.push('send ' + id), !down.has(id)),
      key: same,
      save: () => void events.push('save'),
    })
  }
  return { state, events, asked, down, run }
}

test('an alert saves what it saw first, then retries only the recipient that failed', async () => {
  const { state, events, down, run } = world()
  down.add('main')
  const first = await run(limits(85))
  assert.deepEqual(events, ['save', 'send lead', 'save', 'send main'])
  assert.equal(first.outcome, 'partial-delivery')
  assert.equal(state.history.length, 1)

  down.clear()
  const second = await run(limits(85))
  assert.deepEqual(events, ['save', 'send main', 'save'])
  assert.equal(second.outcome, 'alerted')
  assert.deepEqual(
    second.suppressions.map((s) => [s.recipient, s.reason]),
    [['lead', 'already_delivered']],
  )
  assert.equal(state.history.length, 1, 'the same reading is stored once')
  assert.equal((await run(limits(85))).outcome, 'quiet')
})

test('a worse level is sent again to a recipient that already had the milder one', async () => {
  const { run } = world([{ id: 'lead' }])
  assert.deepEqual((await run(limits(85))).alerts.map((a) => a.level), ['threshold'])
  const later = now + HOUR / 2
  assert.deepEqual((await run(limits(100, later), later)).alerts.map((a) => a.level), ['exhausted'])
})

test('quiet, stale and unavailable readings send nothing, and only the last is an error', async () => {
  const { events, run } = world()
  assert.equal((await run(limits(10))).outcome, 'quiet')
  const stale = await run(limits(99, now - 3 * HOUR))
  assert.deepEqual([stale.outcome, stale.suppressions[0].reason], ['quiet', 'stale'])
  assert.equal((await run(normalize(null))).outcome, 'error')
  assert.deepEqual(events, ['save'])
})

test('a target with an error is reported and never sent to', async () => {
  const { events, run } = world([{ id: 'busy', error: 'waiting_for_input' }])
  const result = await run(limits(85))
  assert.deepEqual(events, ['save'])
  assert.equal(result.outcome, 'delivery-failed')
  assert.equal(result.alerts[0].delivery_error, 'waiting_for_input')
})

test('a provider notice goes to that provider once per six hours', async () => {
  const { asked, run } = world([{ id: 'lead' }])
  const refused = (at: number) => limits(10, at, ['claude · HTTP 429 slow down'])
  const first = await run(refused(now))
  assert.deepEqual(asked, ['claude'])
  assert.match(first.alerts[0].message, /claude HTTP 429\./)
  assert.doesNotMatch(first.alerts[0].message, /slow down/)
  const before = now + 6 * HOUR - 1
  assert.equal((await run(refused(before), before)).suppressions[0].reason, 'cooldown')
  const after = now + 6 * HOUR
  assert.equal((await run(refused(after), after)).outcome, 'alerted')
})

test('a notice that names no provider reaches only the standing threads and says no agents were told', async () => {
  const { state } = world()
  const sends: string[][] = []
  const t3 = async (args: string[]) => {
    if (args[1] === 'list')
      return JSON.stringify([{ threadId: 'agent', status: 'running', createdBy: 'agent', providerInstanceId: 'codex' }])
    sends.push(args.slice(2))
    return ''
  }
  const notices = ['Hub · account: The provider refused the request (HTTP 429).', 'codex · HTTP 403']
  const { targets, send } = notifier(t3, '/nonexistent/quota-report', 'coord', same)
  await alert(limits(10, now, notices), state, now, 'desk', 80, { targets, send, key: same, save: () => {} })
  const got = (code: string) => sends.filter(([, message]) => message.includes(code))
  const untold = /did not name the provider, so no running agents were told/
  assert.deepEqual([got('429').length, got('429')[0][0]], [2, 'coord'])
  assert.ok(got('429').every(([id, message]) => id !== 'agent' && untold.test(message)))
  assert.deepEqual([got('403').length, got('403')[2][0]], [3, 'agent'])
  assert.ok(got('403').every(([, message]) => !untold.test(message)))
})

test('the outcome tells full, partial and failed delivery apart', () => {
  const sent = (delivery_error: string | null) =>
    ({ key: 'k', level: 'l', recipient: 'r', message: 'm', delivery_status: '', delivery_error })
  assert.equal(outcome([]), 'quiet')
  assert.equal(outcome([sent(null)]), 'alerted')
  assert.equal(outcome([sent(null), sent('send_failed')]), 'partial-delivery')
  assert.equal(outcome([sent('send_failed')]), 'delivery-failed')
})

test('the scrubber drops secret fields and rewrites secrets inside text at any depth', () => {
  const { learn, clean } = scrubber()
  learn('hunter-two')
  const out = clean({
    managementKey: 'gone',
    keep: 7,
    list: [{ note: 'key hunter-two, op://vault/item, sk-abc.def', password: 'gone' }],
    url: 'see https://user:pw@host.test/path',
    header: 'Authorization: Basic Zm9v',
    odd: 'a\u0007b\u200bc',
  })
  assert.deepEqual(out, {
    keep: 7,
    list: [{ note: 'key [redacted], [redacted] [redacted]' }],
    url: 'see [redacted]/path',
    header: '[redacted]',
    odd: 'a b c',
  })
})

test('T3 readings become accounts, and a quota source keeps its counters but not its credentials', () => {
  const out = normalize({
    accounts: [{ id: 'a1', driver: 'codex', limits: { checkedAt: iso(now), windows: [{ id: 'w', usedPercent: 'x' }] } }],
    quotaSources: {
      hub: { label: 'Hub', provider: 'claude', used: 3, apiKey: 'k', managementKey: 'm', baseUrl: 'u', windows: [{ id: 'd', usedPercent: 40 }] },
    },
    notices: ['same', 'same', { driver: 'codex', message: 'HTTP 403' }, ''],
  })
  assert.equal(out.status, 'ok')
  assert.deepEqual(out.accounts.map((a) => [a.id, a.driver]), [['a1', 'codex'], ['hub', 'claude']])
  assert.ok(Number.isNaN(out.accounts[0].windows[0].usedPercent), 'an unreadable percentage is not zero')
  assert.equal(out.accounts[0].windows[0].checkedAt, iso(now))
  assert.equal(out.accounts[1].windows[0].usedPercent, 40)
  assert.deepEqual(out.quotaSources, [{ key: 'hub', label: 'Hub', provider: 'claude', used: 3 }])
  assert.deepEqual(out.notices, ['same', 'codex · HTTP 403'])
  assert.equal(normalize(null).status, 'unavailable')
})

test('a usage read asks for one day and turns any failure into null', async () => {
  const calls: string[][] = []
  const reply = (text: string) => async (args: string[]) => (calls.push(args), text)
  assert.deepEqual(await readUsage(reply('{"buckets":[]}'), 'cost', same, '2026-03-01'), { buckets: [] })
  assert.deepEqual(calls[0], ['usage', 'cost', '--since', '2026-03-01', '--until', '2026-03-01'])
  assert.equal(await readUsage(reply('[]'), 'limits', same), null)
  assert.equal(await readUsage(reply('not json'), 'limits', same), null)
  assert.equal(await readUsage(() => Promise.reject(Error('down')), 'limits', same), null)
})

test('status is ok only when every source answered', () => {
  const buckets = { buckets: [], sources: [], readAt: iso(now) }
  const read = (change: Row) =>
    status({
      host: 'desk',
      now,
      history: [],
      limits: limits(10),
      settings: { status: 'ok', sources: [] },
      cost: buckets,
      tokens: buckets,
      checks: [],
      overridden: false,
      ...change,
    }).outcome
  assert.equal(read({}), 'ok')
  assert.equal(read({ limits: normalize(null) }), 'partial')
  assert.equal(read({ cost: null }), 'partial')
  assert.equal(read({ settings: { status: 'ok', sources: [{ key: 'hub', kind: '', label: '', origin: null }] } }), 'partial')
})

test('alerts reach running agents on the warned provider and nobody who is waiting or was started by the owner', async () => {
  const thread = (threadId: string, change: Row = {}) => ({ threadId, status: 'running', createdBy: 'agent', providerInstanceId: 'seat', ...change })
  const sends: string[][] = []
  const t3 = async (args: string[]) => {
    if (args[1] === 'send') {
      sends.push(args)
      return ''
    }
    return JSON.stringify([
      thread('yes'),
      thread('other', { providerInstanceId: 'codex' }),
      thread('typed', { createdBy: 'user' }),
      thread('done', { status: 'completed' }),
      thread('asks', { waitingForInput: true }),
      thread('bad id'),
    ])
  }
  const base = '/nonexistent/quota-report'
  const { targets, send } = notifier(t3, base, 'coord', same, { seat: 'claude' })
  const ids = (await targets('claudeAgent')).map((t) => t.id)
  assert.deepEqual([ids[0], ids.length, ids[2]], ['coord', 3, 'yes'])
  assert.equal((await targets('')).length, 2, 'an unknown provider reaches only the two standing threads')
  assert.equal(await send('yes', 'hello'), true)
  assert.equal(await send('--flag', 'hello'), false)
  assert.deepEqual(sends, [['thread', 'send', 'yes', 'hello']])

  const broken = notifier(() => Promise.reject(Error('down')), base, '', same)
  assert.deepEqual(
    (await broken.targets('codex')).map((t) => t.error),
    ['missing_coordinator', 'discovery_failed', 'discovery_failed'],
  )
  assert.equal(await broken.send('yes', 'hello'), false)
})

test('when the thread lookup fails, the standing threads are still warned unless one has a pending question', async (t) => {
  const base = scratch(t)
  // A directory in the database's place exists but cannot be opened.
  mkdirSync(join(base, 'userdata/statev2.sqlite'), { recursive: true })
  const pending: Record<string, unknown> = { coord: 0 }
  const t3 = async (args: string[]) => {
    assert.deepEqual([args[0], args[1]], ['thread', 'show'])
    return JSON.stringify({ thread: { pendingRequestCount: pending[args[2]] ?? 1 } })
  }
  const targets = (driver: string) => notifier(t3, base, 'coord', same).targets(driver)
  const [agents, coord, main] = await targets('codex')
  assert.deepEqual(agents, { id: 'Agents', error: 'discovery_failed' })
  assert.deepEqual(coord, { id: 'coord' })
  assert.equal(main.error, 'waiting_for_input')
  assert.equal((await targets('')).length, 2, 'no agents are missed when the provider is unknown')
  pending.coord = 'unknown'
  assert.equal((await targets(''))[0].error, 'discovery_failed', 'an unreadable count is not zero')
})

test('a row still being written is ignored, and a damaged row makes the log unavailable', (t) => {
  const file = join(scratch(t), 'log.jsonl')
  writeFileSync(file, '')
  assert.deepEqual(readRows(file), [])
  writeFileSync(file, '{')
  assert.equal(readRows(file), null, 'broken text alone is not an empty log')
  writeFileSync(file, '{"n":1}\n{"n":2}')
  assert.deepEqual(readRows(file), [{ n: 1 }, { n: 2 }])
  appendFileSync(file, '\n{"n":')
  assert.deepEqual(readRows(file), [{ n: 1 }, { n: 2 }])
  appendFileSync(file, '\n{"n":4}\n')
  assert.equal(readRows(file), null)
})

test('a second alert run is refused while the first holds the state, and works after it', async (t) => {
  const dir = join(scratch(t), 'state')
  let entered = false
  await withState(dir, now, same, async () => {
    await assert.rejects(withState(dir, now, same, async () => void (entered = true)))
  })
  assert.equal(entered, false)
  await withState(dir, now, same, async () => void (entered = true))
  assert.equal(entered, true)
})
