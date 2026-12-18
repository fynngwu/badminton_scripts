/** 可抢场地的四种视图：时段 / 场地 / 矩阵 / 时间轴。
 *
 *  四种视图只读取同一份候选列表（由 Availability 从查询结果派生），预约请求统一
 *  经由 onReserve 发出；各自只负责排版，不重复实现预约规则。
 */
import { useState } from 'react'
import type { RefreshResult, VenueConfig } from '../../api'
import {
  courtSort, duration, freeSpans, hm2min, slotsIn, type FreeSpan,
} from '../../lib'
import { BusyButton, Chip, Dot } from '../ui'
import { reserveKey, type BookingCandidate } from './Availability'

type ViewProps = {
  venue: VenueConfig
  results: RefreshResult[]
  candidates: BookingCandidate[]
  busy: string | null
  onReserve: (court: string, start: string, end: string) => void
}

const group = <T,>(items: T[], key: (item: T) => string) => {
  const map = new Map<string, T[]>()
  for (const item of items) map.set(key(item), [...(map.get(key(item)) || []), item])
  return [...map.entries()]
}

/** 场地编号按场馆配置排序；结果中没有的场地排在其后。 */
function courtColumns(venue: VenueConfig, results: RefreshResult[]) {
  const nos = new Set([...Object.keys(venue.courts), ...results.map((result) => result.court)])
  return [...nos].sort(courtSort).map((no) => ({ no, name: venue.courts[no] || no }))
}

/** 视图 A：按完整时段 start-end 分组，场地名称只在按钮上出现一次。 */
export function SlotView({ candidates, busy, onReserve }: ViewProps) {
  return (
    <div className="flex flex-col gap-1.5">
      {group(candidates, (item) => `${item.start}-${item.end}`).map(([slot, items]) => (
        <div key={slot} className="flex flex-wrap items-center gap-2 border-b border-separator py-3 last:border-0">
          <span className="w-24 shrink-0 font-mono text-xs font-medium">{slot}</span>
          {items.sort((a, b) => courtSort(a.court, b.court)).map((item) => (
            <BusyButton key={item.court} size="sm" variant="secondary" className="available"
              busy={busy === reserveKey(item.court, item.start, item.end)}
              onPress={() => onReserve(item.court, item.start, item.end)}>
              {item.name}
            </BusyButton>
          ))}
        </div>
      ))}
    </div>
  )
}

/** 视图 B：按场地分组，按钮只展示对应时段。 */
export function CourtView({ candidates, busy, onReserve }: ViewProps) {
  return (
    <div className="flex flex-col gap-1.5">
      {group(candidates, (item) => item.court)
        .sort(([a], [b]) => courtSort(a, b))
        .map(([court, items]) => (
          <div key={court} className="flex flex-wrap items-center gap-2 border-b border-separator py-3 last:border-0">
            <span className="w-20 shrink-0 text-xs font-medium">{items[0].name}</span>
            {items.map((item) => (
              <BusyButton key={`${item.start}-${item.end}`} size="sm" variant="secondary" className="available"
                busy={busy === reserveKey(item.court, item.start, item.end)}
                onPress={() => onReserve(item.court, item.start, item.end)}>
                {item.start}-{item.end}
              </BusyButton>
            ))}
          </div>
        ))}
    </div>
  )
}

/** 视图 C（默认）：行是完整可预约时段，列是场地；绿色单元格可点击直接下单。 */
export function MatrixView({ venue, results, candidates, busy, onReserve }: ViewProps) {
  const columns = courtColumns(venue, results)
  const rows = [...new Set(candidates.map((item) => `${item.start}-${item.end}`))]
    .sort((a, b) => a.localeCompare(b))
  const index = new Map(candidates.map((item) => [`${item.start}-${item.end}/${item.court}`, item]))
  const queried = new Set(results.map((result) => result.court))

  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-max border-separate border-spacing-0 text-xs">
        <thead>
          <tr>
            <th className="sticky left-0 z-10 bg-surface px-2 py-1.5 text-left font-medium text-muted">预约时段</th>
            {columns.map(({ no, name }) => (
              <th key={no} className="px-1.5 py-2.5 text-center font-medium">
                {name}
                {!queried.has(no) && <span className="ml-1 text-[10px] text-muted">未查询</span>}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row}>
              <th className="sticky left-0 z-10 bg-surface px-2 py-1 text-left font-medium tabular-nums">{row}</th>
              {columns.map(({ no }) => {
                const item = index.get(`${row}/${no}`)
                return (
                  <td key={no} className="px-1 py-1 text-center">
                    {item ? (
                      <BusyButton size="sm" variant="secondary" className="available w-full min-w-11 px-0"
                        aria-label={`预约 ${item.name} ${item.start}-${item.end}`}
                        busy={busy === reserveKey(item.court, item.start, item.end)}
                        onPress={() => onReserve(item.court, item.start, item.end)}>
                        <span className="text-success">✓</span>
                      </BusyButton>
                    ) : (
                      <span className={queried.has(no) ? 'text-muted' : 'text-muted/25'}
                        title={queried.has(no) ? '不可预约' : '尚未查询'}>—</span>
                    )}
                  </td>
                )
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/** 视图 D：每个场地一行，横轴是当天营业时间；绿色区间是真实连续空闲区间。 */
export function TimelineView({ venue, results, busy, onReserve }: ViewProps) {
  const [open, setOpen] = useState<string | null>(null)
  const [begin, end] = venue.rules.open.map(hm2min)
  const span = Math.max(1, end - begin)
  const percent = (minute: number) => `${((minute - begin) / span) * 100}%`
  const rows = [...results].sort((a, b) => courtSort(a.court, b.court))

  return (
    <div className="flex flex-col gap-1.5">
      {rows.map((result) => {
        const free = freeSpans(result, venue.rules)
        return (
          <div key={result.court} className="flex flex-col gap-2 border-b border-separator py-3 last:border-0">
            <div className="flex items-center gap-2">
              <span className="w-20 shrink-0 text-xs font-medium">{result.name}</span>
              <div className="relative h-3 flex-1 overflow-hidden rounded-full bg-default">
                {free.map((item) => (
                  <span key={`${item.start}-${item.end}`}
                    className="absolute inset-y-0 bg-success/70"
                    style={{ left: percent(hm2min(item.start)), width: percent(hm2min(item.end)) }} />
                ))}
              </div>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {free.map((item) => (
                <button key={`${item.start}-${item.end}`} type="button"
                  onClick={() => setOpen(open === `${result.court}/${item.start}`
                    ? null : `${result.court}/${item.start}`)}
                  className={`rounded-md border px-2 py-0.5 font-mono text-xs transition-colors ${
                    open === `${result.court}/${item.start}`
                      ? 'border-success bg-success-soft text-success' : 'border-separator text-muted hover:text-foreground'}`}>
                  {item.start}-{item.end} 空闲
                </button>
              ))}
              {free.length === 0 && <span className="text-xs text-muted">无连续空闲</span>}
            </div>
            {free.filter((item) => open === `${result.court}/${item.start}`).map((item) => (
              <SlotPicker key={item.start} court={result.court} name={result.name} span={item}
                rules={venue.rules} busy={busy} onReserve={onReserve} />
            ))}
          </div>
        )
      })}
    </div>
  )
}

/** 连续空闲区间内的合法子时段：规则与其它视图相同，来自 slotsIn。 */
function SlotPicker({ court, name, span, rules, busy, onReserve }: {
  court: string
  name: string
  span: FreeSpan
  rules: VenueConfig['rules']
  busy: string | null
  onReserve: (court: string, start: string, end: string) => void
}) {
  const slots = slotsIn(span, rules)
  return (
    <div className="flex flex-wrap items-center gap-1.5 border-t border-separator pt-1.5">
      <Chip tone="default">{name} 选择时段</Chip>
      <span className="text-xs text-muted">共 {slots.length} 个合法时段</span>
      {slots.map((slot) => (
        <BusyButton key={`${slot.start}-${slot.end}`} size="sm" variant="secondary" className="available"
          busy={busy === reserveKey(court, slot.start, slot.end)}
          onPress={() => onReserve(court, slot.start, slot.end)}>
          {slot.start}-{slot.end} · {duration(slot.start, slot.end)} 分
        </BusyButton>
      ))}
      {slots.length === 0 && <Dot tone="warning">该区间内没有满足规则的时段</Dot>}
    </div>
  )
}
