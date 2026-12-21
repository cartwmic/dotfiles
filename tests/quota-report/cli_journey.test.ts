import { test, type TestContext } from 'node:test'
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdtempSync, mkdirSync, writeFileSync, readFileSync, rmSync, symlinkSync, existsSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { hostname, tmpdir } from 'node:os'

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
  assert.equal(first.alerts.filter((a: any) => a.level === 'provider-notice').length, 2)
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
