/** 预约规则派生：可选的开始/结束时刻、空闲时段、场地排序。 */
import type { RefreshResult, Rules, VenueConfig } from '../api'
import { fmtMin, hm2min, isTime } from './time'

export const courtSort = (a: string, b: string) =>
  a.localeCompare(b, 'zh-Hans-CN', { numeric: true })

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
  return avail[time] === '1'
}

/** 一块场地上的连续空闲区间，按单笔最长时长切分为可直接预约的时段。 */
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
