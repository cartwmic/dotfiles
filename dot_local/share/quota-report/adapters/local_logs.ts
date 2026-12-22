import { readFileSync } from 'node:fs'
import { object, type Row } from '../domain/report.ts'

function complete(line: string) {
  try {
    JSON.parse(line)
    return true
  } catch {
    return false
  }
}

export function readRows(file: string, workflow?: string): Row[] | null {
  try {
    const rows: Row[] = []
    const lines = readFileSync(file, 'utf8').split('\n')
    // Text after the last newline may be a row another process is still writing.
    const tail = lines.pop()!
    if (complete(tail)) lines.push(tail)
    // With no finished row before it, nothing shows this is a log at all.
    else if (tail.trim() && !lines.length) return null
    for (const line of lines) {
      if (!line.trim()) continue
      const row = JSON.parse(line)
      if (!object(row)) return null
      if (workflow && (row.workflow !== workflow || !['total', 'usage'].includes(String(row.outcome)))) continue
      rows.push(row)
    }
    return rows
  } catch {
    return null
  }
}
