import { readFileSync } from 'node:fs'
import { object, type Row } from '../domain/report.ts'

export function readRows(file: string, workflow?: string): Row[] | null {
  try {
    const rows: Row[] = []
    for (const line of readFileSync(file, 'utf8').split('\n')) {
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
