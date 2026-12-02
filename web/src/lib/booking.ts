/** 预约规则派生：可选的开始/结束时刻、空闲时段、场地排序。 */
import type { RefreshResult, Rules } from '../api'
import { fmtMin, hm2min } from './time'

export const courtSort = (a: string, b: string) =>
  a.localeCompare(b, 'zh-Hans-CN', { numeric: true })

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

const isTime = (value: string) => /^\d{1,2}:\d{2}$/.test(value)

function isFree(avail: Record<string, string> | undefined, time: string) {
  return avail?.[time] === '1'
}

export type Span = { start: string; end: string }

/** 一块场地上的真实连续空闲区间，不做任何切分。 */
export function freeSpans(result: RefreshResult, rules: Rules): Span[] {
  const unit = rules.block || 30
  const [begin, end] = rules.open.map(hm2min)
  const spans: Span[] = []
  let cursor = begin
  while (cursor < end) {
    if (!isFree(result.avail, fmtMin(cursor))) {
      cursor += unit
      continue
    }
    let stop = cursor
    while (stop < end && isFree(result.avail, fmtMin(stop))) stop += unit
    spans.push({ start: fmtMin(cursor), end: fmtMin(stop) })
    cursor = stop
  }
  return spans
}

/** 一段连续空闲区间内所有合法预约时段：按最小时间单位起算，单笔不超过最长时长。 */
export function slotsIn(span: Span, rules: Rules): Span[] {
  const unit = rules.block || 30
  const maxSlots = Math.max(1, Math.floor((rules.max_minutes || 120) / unit))
  const finish = hm2min(span.end)
  const out: Span[] = []
  for (let start = hm2min(span.start); start < finish; start += unit) {
    for (let slots = 1; slots <= maxSlots && start + slots * unit <= finish; slots += 1) {
      out.push({ start: fmtMin(start), end: fmtMin(start + slots * unit) })
    }
  }
  return out
}

/** 一块场地上可直接预约的时段：连续空闲区间按单笔最长时长切分。 */
export function computeRuns(result: RefreshResult, rules: Rules): Span[] {
  const unit = rules.block || 30
  const maxSlots = Math.max(1, Math.floor((rules.max_minutes || 120) / unit))
  return freeSpans(result, rules).flatMap((span) => {
    const finish = hm2min(span.end)
    const out: Span[] = []
    for (let start = hm2min(span.start); start < finish; start += maxSlots * unit) {
      out.push({ start: fmtMin(start), end: fmtMin(Math.min(start + maxSlots * unit, finish)) })
    }
    return out
  })
}

const ACTIVITY_KEYWORDS = ['工会', '比赛', '活动', '大会', '赛', '训练', '校队', '俱乐部', '考试', '赛事', '选拔', '羽毛球队']

export function isActivity(name: string | undefined) {
  return !!name && ACTIVITY_KEYWORDS.some((keyword) => name.includes(keyword))
}

export function isEvening(start: string) {
  return start >= '19:00' && start <= '21:30'
}
