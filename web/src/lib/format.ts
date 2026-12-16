/** 展示与筛选用的格式化：占用分段、分组、日志级别。 */
import type { LogCategory, LogEntry, RefreshResult } from '../api'

export function mergeBlocks(blocks: NonNullable<RefreshResult['blocks']>) {
  const busy = blocks.filter((block) => block.status != null && block.status !== '1')
  const out: Array<{
    key: string; start: string; end: string; status: string
    name?: string; type?: string
  }> = []
  for (const block of busy) {
    const key = block.customerName || `__s${block.status}__`
    const last = out.at(-1)
    if (last && last.key === key && last.end === block.time) {
      last.end = block.endTime
      continue
    }
    out.push({
      key, start: block.time, end: block.endTime, status: block.status,
      name: block.customerName, type: block.type,
    })
  }
  return out
}

export function groupByName<T extends { name?: string }>(spans: T[]) {
  const map = new Map<string, { name: string; spans: T[] }>()
  for (const span of spans) {
    const key = span.name || '未知'
    const group = map.get(key) || { name: key, spans: [] }
    group.spans.push(span)
    map.set(key, group)
  }
  return [...map.values()].sort((a, b) => a.name.localeCompare(b.name, 'zh-Hans-CN'))
}

export type LogLevel = 'error' | 'warn' | 'info'

export function logLevel(entry: LogEntry): LogLevel {
  if (entry.level === 'ERROR' || entry.level === 'CRITICAL') return 'error'
  if (entry.level === 'WARNING') return 'warn'
  return 'info'
}

/** 日志筛选：分类、级别下限与关键字（不分大小写）。 */
export function filterLogs(entries: LogEntry[], level: LogLevel | 'all', keyword: string,
                           categories: LogCategory[]): LogEntry[] {
  const needle = keyword.trim().toLowerCase()
  return entries.filter((entry) => {
    if (!categories.includes(entry.category)) return false
    const own = logLevel(entry)
    if (level === 'error' && own !== 'error') return false
    if (level === 'warn' && own === 'info') return false
    return !needle || entry.msg.toLowerCase().includes(needle)
  })
}
