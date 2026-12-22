import { test, type TestContext } from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, rmSync, symlinkSync, existsSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { hostname, tmpdir } from 'node:os'
import { instanceDrivers } from '../../dot_local/share/quota-report/adapters/t3_settings.ts'

const launcher = resolve('dot_local/bin/executable_quota-report')
function sandbox(t: TestContext) {
  const home = mkdtempSync(join(tmpdir(), 'quota-'))
  t.after(() => rmSync(home, { recursive: true, force: true }))
  const ops = join(home, 'state/agent-ops')
  const base = join(home, 't3-home')
  for (const dir of [ops, base + '/userdata', home + '/.local/share', home + '/config/agent-harness']) {
    mkdirSync(dir, { recursive: true })
  }
  symlinkSync(resolve('dot_local/share/quota-report'), home + '/.local/share/quota-report')
  const env = {
    HOME: home,
    XDG_STATE_HOME: home + '/state',
    XDG_CONFIG_HOME: home + '/config',
    T3CODE_HOME: base,
    PATH: home + ':/usr/bin:/bin',
    AGENT_OPS_LOG: home + '/checks',
    STEWARD_HOSTNAME: 'wrong',
    INVOCATION_ID: 'timer',
    AGENT_COORDINATOR_THREAD_ID: 'coord',
  }
  symlinkSync(process.execPath, home + '/node')
  const sandboxSettings = join(base, 'userdata', 'settings.json')
  writeFileSync(
    sandboxSettings,
    JSON.stringify({
      usageLimitSources: {
        missing: {
          kind: 'example',
          label: 'missing',
          url: 'https://user:password@example.test/a?b=password',
          managementKey: 'private-value',
        },
        hub: { kind: 'hub', label: 'Hub' },
        credits: { kind: 'credits' },
      },
    }),
  )
  writeFileSync(home + '/config/agent-harness/quota-report.json', '{"warnUsedPercent":70}')
  writeFileSync(
    home + '/t3',
    `#!/bin/sh
set -eu
echo "$@" >> "$HOME/calls"
case "$1 $2" in
  "usage limits") cat "$HOME/limits" ;;
  "usage cost"|"usage tokens") echo '{"readAt":"2026-01-01T12:00:00Z","sinceDay":"2026-01-01","untilDay":"2026-01-01","buckets":[{"provider":"claude","costUsd":2,"totals":{"outputTokens":4}},{"provider":"claude","costUsd":1,"totals":{"outputTokens":6}}]}' ;;
  "thread list") echo '[{"threadId":"thread:delegated-task:busy%3A1","status":"running","providerInstanceId":"claudeAgent","createdBy":"agent"},{"threadId":"idle","status":"idle","providerInstanceId":"claudeAgent"},{"threadId":"other","status":"running","providerInstanceId":"codex"},{"threadId":"question","status":"running","providerInstanceId":"claudeAgent","waitingForInput":true}]' ;;
  "thread send") case "$*" in *busy*) if test ! -f "$HOME/retry"; then touch "$HOME/retry"; echo private-value >&2; exit 1; fi;; esac ;;
  *) exit 2 ;;
esac
`,
    { mode: 0o755 },
  )
  const now = new Date().toISOString()
  writeFileSync(
    home + '/limits',
    JSON.stringify({
      accounts: [
        {
          id: 'a',
          driver: 'claudeAgent',
          sourceLabel: 'Hub',
          limits: {
            checkedAt: now,
            windows: [{ id: 'weekly', label: 'Weekly', usedPercent: 72, remainingPercent: 28 }],
            resetCredits: { availableCount: 1 },
          },
        },
      ],
      quotaSources: [{ id: 'credits', remainingUsd: 12, token: 'private-value' }],
      notices: [
        'Hub HTTP 429 private-value Bearer abc123 sk-fake op://vault/item/key Authorization: hidden\u001b',
      ],
    }),
  )
  const read = (path: string) => readFileSync(path, 'utf8')
  const logs = () =>
    read(ops + '/quota-report.jsonl')
      .trim()
      .split('\n')
      .map((line) => JSON.parse(line))
  function run(...args: string[]) {
    try {
      return JSON.parse(execFileSync(launcher, [...args, '--json'], { env, encoding: 'utf8', stdio: 'pipe' }))
    } catch (error: any) {
      if (error.status !== 1 || !error.stdout) throw error
      return JSON.parse(error.stdout)
    }
  }
  return { home, base, ops, env, now, run, read, logs }
}

test('launcher reads independent sources, reconciles metadata and logs the actual host', (t) => {
  const { home, run, env, read, logs, base } = sandbox(t)
  writeFileSync(env.AGENT_OPS_LOG, '')
  const report = run('status')
  assert.equal(report.openrouter.recorded_cost_usd, 0)
  assert.equal(report.cost.providers[0].costUsd, 3)
  assert.equal(report.tokens.providers[0].totals.outputTokens, 10)
  assert.equal(report.accounts[0].resetCredits.availableCount, 1)
  assert.equal(report.quotaSources[0].remainingUsd, 12)
  assert.deepEqual(report.settings.missing, ['missing'])
  assert.equal(report.settings.sources[0].origin, 'https://example.test')
  assert.equal(logs()[0].host, hostname())
  assert.equal(logs()[0].trigger, 'manual')
  assert.equal(logs()[0].invocation_id, 'timer')
  assert.match(report.notices[0], /429/)
  assert.doesNotMatch(
    JSON.stringify([logs(), report]),
    /private-value|password|managementKey|Bearer|abc123|sk-fake|op:\/\/|hidden|\\u001b/,
  )
  for (const call of read(home + '/calls')
    .trim()
    .split('\n'))
    assert.ok(call.includes('--base-dir ' + base))
  writeFileSync(env.AGENT_OPS_LOG, '{')
  assert.equal(run('status').openrouter.status, 'unavailable')
})

test('only failed recipients retry and repeated refusals cool down', (t) => {
  const { home, run, logs, read } = sandbox(t)
  const first = run('alert')
  const second = run('alert')
  assert.equal(first.outcome, 'partial-delivery')
  assert.equal(first.trigger, 'systemd-timer')
  assert.deepEqual(
    first.alerts
      .filter((a: any) => a.level === 'threshold')
      .map((a: any) => a.recipient)
      .sort(),
    ['a6ef7baf-c273-4a3e-91f8-535cef4d7aaf', 'coord', 'thread:delegated-task:busy%3A1'],
  )
  const notices = first.alerts.filter((a: any) => a.level === 'provider-notice')
  assert.equal(notices.length, 2)
  assert.ok(notices.every((a: any) => /no running agents were told/.test(a.message)))
  assert.deepEqual(
    second.alerts.map((a: any) => a.recipient),
    ['thread:delegated-task:busy%3A1'],
  )
  assert.equal(second.alerts[0].delivery_status, 'delivered')
  assert.equal(run('alert').alerts.length, 0)
  assert.equal(logs().length, 3)
  assert.doesNotMatch(
    JSON.stringify(logs()) + read(home + '/calls') + read(home + '/state/quota-report/alerted.json'),
    /private-value|sk-fake|abc123|hidden/,
  )
})

test('isolated test alert sends exactly once, simulation never touches live T3 or state', (t) => {
  const { run, home, read, logs } = sandbox(t)
  run('alert', '--test-alert', 'isolated')
  const result = run('alert', '--simulate', 'tests/quota-report/fixtures/exhaustion.json')
  assert.deepEqual(
    result.alerts.filter((a: any) => a.recipient === 'coord').map((a: any) => a.level),
    ['runout', 'exhausted'],
  )
  assert.equal(
    read(home + '/calls')
      .trim()
      .split('\n').length,
    1,
  )
  assert.match(read(home + '/calls'), /thread send .*isolated/)
  assert.equal(existsSync(home + '/state/quota-report/alerted.json'), false)
  assert.deepEqual(
    logs().map((r) => r.trigger),
    ['test-alert', 'simulate'],
  )
})

test('estimate reads workflows independently of the check log override', (t) => {
  const { ops, run, now, logs } = sandbox(t)
  const sandboxWorkflows = join(ops, 'workflows.jsonl')
  writeFileSync(
    sandboxWorkflows,
    JSON.stringify({
      workflow: 'change',
      utc: now,
      stage: 'build',
      outcome: 'usage',
      input_tokens: 3,
      output_tokens: 5,
      cache_read_tokens: 0,
      cache_write_1h_tokens: 0,
      cache_write_5m_tokens: 1,
      cost_usd: 0.1,
      cost_total_usd: 0.1,
      incomplete: false,
    }),
  )
  assert.equal(run('estimate', '--workflow', 'change').estimate, null)
  assert.equal(run('estimate', '--workflow', 'change', '--stage', 'build').estimate.median.input_tokens, 3)
  assert.equal(logs()[1].sample_size, 1)
})

test('base override, missing settings and selectors fail safely', (t) => {
  const { home, run, read, logs, env } = sandbox(t)
  const base = join(home, 'empty-base')
  const r = run('status', '--base-dir', base)
  assert.equal(r.settings.status, 'unavailable')
  assert.equal(r.openrouter.status, 'unavailable')
  for (const call of read(home + '/calls')
    .trim()
    .split('\n'))
    assert.ok(call.includes('--base-dir ' + base))
  for (const args of [
    ['estimate', '--workflow', 'bad selector'],
    ['alert', '--test-alert', 'test', '--simulate', 'missing'],
  ]) {
    assert.throws(() => execFileSync(launcher, args, { env, stdio: 'pipe' }), { status: 2 })
  }
  assert.deepEqual(
    logs()
      .slice(1)
      .map((r) => r.error),
    ['arguments', 'arguments'],
  )
  assert.doesNotMatch(read(home + '/calls'), /thread send/)
  assert.doesNotMatch(JSON.stringify(logs()), /bad selector/)
})

test('independent windows retry only failed delivery and prune history without touching the workflow log', (t) => {
  const { home, now, run, read, env, ops } = sandbox(t)
  env.AGENT_COORDINATOR_THREAD_ID = ''
  writeFileSync(join(ops, 'coordinator-thread-id'), 'file-coord\n')
  const dir = join(home, 'state/quota-report')
  mkdirSync(dir)
  writeFileSync(join(dir, 'history.jsonl'), JSON.stringify({ account: 'old', at: '2000-01-01T00:00:00Z' }) + '\n')
  const limits = {
    accounts: [
      {
        id: 'acct+plus',
        driver: 'claudeAgent',
        limits: {
          checkedAt: now,
          windows: [
            { id: 'one', usedPercent: 85, label: 'Monthly spend' },
            { id: 'two', usedPercent: 100, label: 'Weekly · model' },
            { id: 'old', usedPercent: 100, resetsAt: now },
            { id: '  ', usedPercent: 90 },
          ],
        },
      },
    ],
  }
  writeFileSync(home + '/limits', JSON.stringify(limits))
  const first = run('alert')
  assert.equal(first.alerts.length, 6)
  assert.equal(first.alerts.filter((a: any) => a.recipient === 'file-coord').length, 2)
  assert.deepEqual(
    first.suppressions.map((r: any) => r.reason),
    ['expired', 'ambiguous'],
  )
  const history = read(dir + '/history.jsonl')
    .trim()
    .split('\n')
  assert.equal(history.length, 2)
  assert.doesNotMatch(history.join(''), /acct|old/)
  const next = run('alert')
  assert.deepEqual(
    next.alerts.map((a: any) => a.level),
    ['threshold'],
  )
  assert.equal(
    read(dir + '/history.jsonl')
      .trim()
      .split('\n').length,
    2,
  )
  assert.equal(existsSync(join(ops, 'workflows.jsonl')), false)
})

test('notice cooldown expires on the fixture clock, while stale and expired readings stay silent', (t) => {
  const { home, run } = sandbox(t)
  const ticks = [0, 0.5, 6].map((hour) => {
    const now = new Date(Date.UTC(2026, 0, 1) + hour * 3600000).toISOString()
    return {
      now,
      limits: {
        accounts: [
          {
            id: 'stale',
            driver: 'codex',
            limits: { checkedAt: '2025-12-30T00:00:00Z', windows: [{ id: 'primary', usedPercent: 100 }] },
          },
        ],
        notices: ['codex: HTTP 429'],
      },
    }
  })
  writeFileSync(home + '/fixture', JSON.stringify(ticks))
  const result = run('alert', '--simulate', home + '/fixture')
  assert.deepEqual(
    result.steps.map((r: any) => r.alerts.length),
    [2, 0, 2],
  )
  assert.ok(result.alerts.every((a: any) => a.level === 'provider-notice'))
  assert.equal(existsSync(home + '/calls'), false)
})

for (const mapped of [true, false]) {
  test(`SQLite routes Claude alerts using ${mapped ? 'configured seats' : 'default instances'}`, (t) => {
    const { home, base, env, read, run } = sandbox(t)
    const userdata = join(base, 'userdata')
    const sqlite = execFileSync('sh', ['-c', 'command -v sqlite3'], { encoding: 'utf8' }).trim()
    symlinkSync(sqlite, home + '/sqlite3')
    const providerInstances = mapped
      ? {
          'seat-builder': { driver: 'claudeAgent', apiKey: 'fixture-credential' },
          'seat-pending': { driver: 'claudeAgent' },
          'codex-seat': { driver: 'codex' },
        }
      : {}
    const config = join(userdata, 'settings.json')
    writeFileSync(config, JSON.stringify({ providerInstances }))
    assert.deepEqual(
      instanceDrivers(base),
      mapped ? { 'seat-builder': 'claudeAgent', 'seat-pending': 'claudeAgent', 'codex-seat': 'codex' } : {},
    )
    const limits = JSON.parse(read(home + '/limits'))
    limits.notices = []
    if (!mapped) limits.accounts[0].driver = 'claude'
    writeFileSync(home + '/limits', JSON.stringify(limits))

    // Build only TEMP tables and save their snapshot inside the private sandbox.
    const schema = `
      CREATE TEMP TABLE orchestration_v2_projection_runs AS
      WITH runs(thread_id, instance) AS (VALUES
        ('builder','${mapped ? 'seat-builder' : 'claudeAgent'}'),
        ('pending','${mapped ? 'seat-pending' : 'claudeAgent'}'),
        ('archived','claudeAgent'), ('human','claudeAgent'), ('other','codex-seat'),
        ('unmapped','seat-claude'))
      SELECT thread_id, instance AS provider_instance_id, instance AS provider, 'running' AS status FROM runs;
      CREATE TEMP TABLE orchestration_v2_projection_threads AS
      SELECT thread_id, CASE WHEN thread_id='archived' THEN '2026-01-01' END AS archived_at,
        NULL AS deleted_at, json_object('createdBy', CASE WHEN thread_id='human' THEN 'user' ELSE 'agent' END) AS payload_json
      FROM orchestration_v2_projection_runs;
      CREATE TEMP TABLE orchestration_v2_projection_runtime_requests AS
      SELECT 'pending' AS thread_id, 'pending' AS status;
    `
    execFileSync('sqlite3', ['-readonly', ':memory:', schema, '.backup temp statev2.sqlite'], { cwd: userdata, env })
    const output = execFileSync(launcher, ['alert', '--json'], { env, encoding: 'utf8' })
    const { outcome, alerts } = JSON.parse(output)
    assert.equal(outcome, 'alerted')
    assert.deepEqual(alerts.map((a: any) => a.recipient).sort(), [
      'a6ef7baf-c273-4a3e-91f8-535cef4d7aaf',
      'builder',
      'coord',
    ])
    assert.ok(alerts.every((a: any) => a.delivery_status === 'delivered' && !a.delivery_error))
    assert.match(read(home + '/calls'), /thread send builder Quota advisory · claude(?:Agent)? /)
    assert.doesNotMatch(read(home + '/calls'), /thread list/)
    assert.doesNotMatch(output, /fixture-credential|waiting_for_input/)
    if (mapped) {
      env.AGENT_COORDINATOR_THREAD_ID = 'pending'
      const blocked = run('alert')
      assert.deepEqual(
        blocked.alerts.map((a: any) => [a.recipient, a.delivery_error]),
        [['pending', 'waiting_for_input']],
      )
      assert.doesNotMatch(read(home + '/calls'), /thread send pending/)
    }
  })
}

test('alerts salvage valid history and expire only notices without recent deliveries', (t) => {
  const { home, now, run, read } = sandbox(t)
  const dir = join(home, 'state/quota-report')
  mkdirSync(dir)
  const point = { account: 'valid', at: now, resetsAt: null, usedPercent: 20 }
  const history = join(dir, 'history.jsonl')
  writeFileSync(
    history,
    [
      '{',
      'null',
      JSON.stringify(point),
      JSON.stringify({ ...point, usedPercent: 'bad' }),
      JSON.stringify({ ...point, resetsAt: 'bad' }),
      JSON.stringify({ at: now }),
    ].join('\n'),
  )
  const file = join(dir, 'alerted.json')
  const old = Date.parse(now) - 15 * 86400000
  const mixed = { previous: old, current: Date.parse(now) }
  writeFileSync(file, JSON.stringify({ windows: {}, notices: { expired: { coord: old }, empty: {}, mixed } }))
  writeFileSync(home + '/retry', '')
  assert.equal(run('alert').outcome, 'alerted')
  const points = read(history)
    .trim()
    .split('\n')
    .map((line) => JSON.parse(line))
  assert.equal(points.length, 2)
  assert.deepEqual(points[0], point)
  const { notices } = JSON.parse(read(file))
  assert.deepEqual(notices.mixed, mixed)
  assert.equal(notices.expired, undefined)
  assert.equal(notices.empty, undefined)
  assert.equal(run('alert').outcome, 'quiet')
  for (const broken of ['{', '']) {
    writeFileSync(file, broken)
    assert.equal(run('alert').error, 'alert_state')
    assert.equal(read(file), broken)
  }
})

test('quoted credentials are scrubbed without rewriting short environment values or emails', (t) => {
  const { home, base, env, logs, read, run } = sandbox(t)
  const config = join(base, 'userdata/settings.json')
  writeFileSync(config, JSON.stringify({ usageLimitSources: { hub: { apiKey: 'tiny' } } }))
  Object.assign(env, { DEBUG_TOKEN: '1', TEST_SECRET: 'abcdef' })
  const limits = JSON.parse(read(home + '/limits'))
  limits.notices = ['HTTP 401 a1@example.test tiny abcdef {"apiKey": "fake value", "managementKey":"fake-key"}']
  writeFileSync(home + '/limits', JSON.stringify(limits))
  const report = run('status')
  for (const result of [report, logs()[0]]) {
    assert.match(result.notices[0], /HTTP 401 a1@example\.test/)
    assert.doesNotMatch(result.notices[0], /tiny|abcdef|fake|value/)
  }
})
