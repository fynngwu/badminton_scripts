import type { RefreshResult, Rules, VenueConfig } from './types'

export const fmtMin = (minutes: number) =>
  `${String(Math.floor(minutes / 60)).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}`

export const hm2min = (value: string) => {
  const [hour, minute] = value.split(':').map(Number)
  return hour * 60 + minute
}

export const isTime = (value: string) => /^\d{1,2}:\d{2}$/.test(value)

export function courtName(venue: VenueConfig | null | undefined, no: string) {
  return venue?.courts?.[no] || no
}

export function startOptions(rules: Rules): string[] {
  const [begin, end] = rules.open.map(hm2min)
  const unit = rules.block || 30
  const out: string[] = []
  for (let minute = begin; minute + unit <= end; minute += unit) out.push(fmtMin(minute))
  return out
}

export function endOptions(rules: Rules, start: string): string[] {
  if (!isTime(start)) return []
  const [begin] = rules.open.map(hm2min)
  const end = hm2min(rules.open[1])
  const unit = rules.block || 30
  const maxSlots = Math.max(1, Math.floor((rules.max_minutes || 120) / unit))
  const base = Math.max(begin, hm2min(start))
  const out: string[] = []
  for (let i = 1; i <= maxSlots; i += 1) {
    const minute = base + i * unit
    if (minute > end) break
    out.push(fmtMin(minute))
  }
  return out
}

export function isFree(avail: Record<string, string> | undefined, time: string) {
  if (!avail) return false
  return avail[time] === '1' || avail[String(Number(time.split(':')[0])) + ':' + time.split(':')[1]] === '1'
}

export function computeRuns(result: RefreshResult, rules: Rules) {
  const unit = rules.block || 30
  const maxSlots = Math.max(1, Math.floor((rules.max_minutes || 120) / unit))
  const [begin, end] = rules.open.map(hm2min)
  const runs: Array<{ start: string; end: string }> = []
  let cursor = begin
  while (cursor < end) {
    if (!isFree(result.avail, fmtMin(cursor))) {
      cursor += unit
      continue
    }
    let stop = cursor
    while (stop < end && isFree(result.avail, fmtMin(stop))) stop += unit
    let start = cursor
    while (start < stop) {
      const finish = Math.min(start + maxSlots * unit, stop)
      runs.push({ start: fmtMin(start), end: fmtMin(finish) })
      start += maxSlots * unit
    }
    cursor = stop
  }
  return runs
}

const ACTIVITY_KEYWORDS = ['工会', '比赛', '活动', '大会', '赛', '训练', '校队', '俱乐部', '考试', '赛事', '选拔', '羽毛球队']

export function isActivity(name: string | undefined) {
  return !!name && ACTIVITY_KEYWORDS.some((keyword) => name.includes(keyword))
}

export function isEvening(start: string) {
  return start >= '19:00' && start <= '21:30'
}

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

export const courtSort = (a: string, b: string) =>
  a.localeCompare(b, 'zh-Hans-CN', { numeric: true })
