import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { alert, outcome } from '../usecases/alert.ts'
import { withState } from './state.ts'
import { client, digest, normalize } from './t3_usage.ts'
import { notifier } from './t3_notify.ts'
import type { Clean } from './log.ts'

export async function simulate(file: string, host: string, clean: Clean) {
  const ticks = JSON.parse(readFileSync(file, 'utf8'))
  if (!Array.isArray(ticks) || !ticks.length) throw Error('empty simulation')
  const dir = mkdtempSync(join(tmpdir(), 'quota-report-'))
  try {
    // Absolute executable, even if the user has a live T3 binary first on PATH.
    const binary = join(dir, 't3')
    writeFileSync(
      binary,
      '#!/bin/sh\ncase "$1 $2" in\n  "thread list") echo "[]" ;;\n  "thread send") exit 0 ;;\n  *) exit 1 ;;\nesac\n',
      { mode: 0o700 },
    )
    const steps = []
    for (const tick of ticks) {
      const now = Date.parse(tick.now)
      if (!Number.isFinite(now)) throw Error('invalid clock')
      const limits = normalize(
        clean(
          tick.limits ?? {
            accounts: [
              {
                driver: 'codex',
                id: 'fixture',
                limits: {
                  checkedAt: tick.now,
                  windows: [
                    {
                      id: 'session',
                      windowDurationMins: 300,
                      usedPercent: tick.usedPercent,
                      resetsAt: tick.resetsAt,
                    },
                  ],
                },
              },
            ],
          },
        ),
      )
      const notify = notifier(client(dir, binary), dir, 'coord', clean)
      const result = await withState(dir, now, clean, (state, save) =>
        alert(limits, state, now, host, 80, { ...notify, key: digest, save }),
      )
      steps.push({ now: tick.now, ...result })
    }
    const alerts = steps.flatMap((r) => r.alerts)
    return {
      steps,
      alerts,
      outcome: outcome(alerts),
      providers: [...new Set(steps.flatMap((r) => r.providers))],
      suppressions: steps.flatMap((r) => r.suppressions),
      state_transitions: steps.flatMap((r) => r.state_transitions),
    }
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
}
