import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, readdirSync } from 'node:fs'
import { join, resolve, dirname } from 'node:path'

const root = resolve('dot_local/share/quota-report')
function denied(hostname: string) {
  const host = hostname.toLowerCase().replace(/\.+$/, '')
  return host === 'openrouter.ai' || host.endsWith('.openrouter.ai')
}
function violations(code: string) {
  const rules = [
    /(?:^|[^a-z0-9-])openrouter\.ai\b/i,
    /\bfetch\s*\(|['"](?:node:)?(?:http|https|http2|undici)(?:\/[^'"]*)?['"]/i,
    /notify-send|collect\.py|--refresh|steward-checks\//,
    /session-cost[\s'",]+workstreams(?![^\n]*--no-collect)/,
    /\b(?:insert\s+into|update|delete\s+from|drop\s+table|alter\s+table|replace\s+into)\s+(?:workflow_|orchestration_|projection_)/i,
    /\b(?:writeFile|appendFile|truncate|rename|createWriteStream|open)(?:Sync)?\s*\([^)\n]*(?:\.sqlite|workflows\.jsonl|settings\.json|\.t3\/|workflow.state)/i,
    /(?:node:sqlite|better-sqlite3)|['"]sqlite3['"](?![\s,[]*['"]-readonly['"])/,
  ]
  return rules.filter((rule) => rule.test(code))
}

test('apex, arbitrary subdomains, case and trailing dots are forbidden', () => {
  for (const url of [
    'https://openrouter.ai',
    'https://api.openrouter.ai',
    'https://api.openrouter.ai.',
    'https://a.b.OPENROUTER.ai./path',
  ]) {
    assert.ok(denied(new URL(url).hostname))
    assert.ok(violations(url).length)
  }
  assert.equal(denied('notopenrouter.ai'), false)
  assert.equal(denied('openrouter.ai.example'), false)
})

test('unsafe dependencies, collectors, sends and state writes fail the fence', () => {
  for (const code of [
    'fetch (url)',
    "import 'node:https'",
    "require('http')",
    "import('undici')",
    'notify-send',
    'collect.py',
    '--refresh',
    'session-cost workstreams',
    '../steward-checks/burn-rate.ts',
    'update workflow_runs set status=1',
    'writeFileSync("statev2.sqlite",bytes)',
    "execFile('sqlite3',[db])",
  ])
    assert.ok(violations(code).length, code)
  assert.equal(violations('session-cost workstreams --no-collect').length, 0)
})

test('the shipped CLI and test harness use only local sources and read-only T3 data', () => {
  const files = [resolve('dot_local/bin/executable_quota-report')]
  for (const dir of [root, resolve('tests/quota-report')]) {
    for (const name of readdirSync(dir, { recursive: true, encoding: 'utf8' })) {
      if (name.endsWith('.ts') && name !== 'policy_fence.test.ts') files.push(join(dir, name))
    }
  }
  for (const file of files) {
    const code = readFileSync(file, 'utf8')
    assert.deepEqual(violations(code), [], file)
    if (!file.startsWith(root + '/')) continue
    assert.doesNotMatch(code, /\b(?:import|require)\s*\(/, file)
    for (const [, spec] of code.matchAll(/(?:\bfrom\s*|\bimport\s*)['"]([^'"]+)['"]/g)) {
      const path = resolve(dirname(file), spec)
      if (/\/(domain|usecases)\//.test(file))
        assert.ok(path.startsWith(root + '/domain/') && spec.startsWith('.'), file + ' imports ' + spec)
      else
        assert.ok(
          spec.startsWith('node:') || (spec.startsWith('.') && path.startsWith(root + '/')),
          file + ' imports ' + spec,
        )
    }
  }
})
