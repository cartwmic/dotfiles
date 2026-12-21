import { estimate } from '../domain/estimate.ts'
import type { Row } from '../domain/report.ts'

export function estimateRun(
  workflow: string,
  stage: string | undefined,
  host: string,
  now: number,
  read: (selector: string) => Row[] | null,
) {
  return estimate(read(workflow), workflow, stage, host, now)
}
