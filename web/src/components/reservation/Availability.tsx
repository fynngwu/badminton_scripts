import { useMemo, useState, type ReactNode } from 'react'
import { Chip } from '@heroui/react'
import type { RefreshResult, VenueConfig } from '../../api'
import {
  computeRuns, courtSort, groupByName, isActivity, isEvening, mergeBlocks,
} from '../../lib'
import { Empty, Panel } from '../ui'
import { CourtView, MatrixView, SlotView, TimelineView } from './availabilityViews'

/** 一条可预约候选：四种视图共用，全部由 computeRuns 从同一份查询结果派生。 */
export type BookingCandidate = {
  court: string
  name: string
  start: string
  end: string
}

export type ViewKind = 'slot' | 'court' | 'matrix' | 'timeline'

const VIEWS: Array<{ id: ViewKind; label: string }> = [
  { id: 'slot', label: '时段' },
  { id: 'court', label: '场地' },
  { id: 'matrix', label: '矩阵' },
  { id: 'timeline', label: '时间轴' },
]

const VIEW_KEY = 'court-availability-view'

function readView(): ViewKind {
  const stored = localStorage.getItem(VIEW_KEY) as ViewKind | null
  return VIEWS.some((view) => view.id === stored) ? stored! : 'matrix'
}

/** 从查询结果派生唯一一份候选列表：预约规则只在 lib/booking 中实现一次。 */
export function useCandidates(results: RefreshResult[], venue: VenueConfig) {
  return useMemo(() => {
    const candidates: BookingCandidate[] = []
    for (const result of results) {
      for (const run of computeRuns(result, venue.rules)) {
        candidates.push({ court: result.court, name: result.name, ...run })
      }
    }
    return candidates.sort((a, b) => a.start.localeCompare(b.start) || courtSort(a.court, b.court))
  }, [results, venue.rules])
}

/** 预约按钮的忙碌 key：与 Reservation 的 run(`reserve:court-start-end`) 保持一致。 */
export const reserveKey = (court: string, start: string, end: string) =>
  `reserve:${court}-${start}-${end}`

/** 可抢场地：四种视图共用候选列表与 onReserve 回调。 */
export function Availability({ venue, date, results, busy, onReserve }: {
  venue: VenueConfig
  date: string
  results: RefreshResult[]
  busy: string | null
  onReserve: (court: string, start: string, end: string) => void
}) {
  const [view, setView] = useState<ViewKind>(readView)
  const candidates = useCandidates(results, venue)
  const change = (next: ViewKind) => {
    setView(next)
    localStorage.setItem(VIEW_KEY, next)
  }
  const props = { venue, results, candidates, busy, onReserve }

  return (
    <Panel
      title="可抢场地"
      desc={`${date} · 每笔最长 ${venue.rules.max_minutes} 分钟 · 最小 ${venue.rules.block} 分钟`}
      actions={<ViewSwitch value={view} onChange={change} />}
      contentClassName="flex flex-col gap-2"
    >
      {candidates.length === 0 && (
        <Empty title="暂无可抢场地">
          {results.length ? '当前查询结果中没有满足规则的连续空场' : '先刷新场地获取占用情况'}
        </Empty>
      )}
      {candidates.length > 0 && view === 'slot' && <SlotView {...props} />}
      {candidates.length > 0 && view === 'court' && <CourtView {...props} />}
      {candidates.length > 0 && view === 'matrix' && <MatrixView {...props} />}
      {candidates.length > 0 && view === 'timeline' && <TimelineView {...props} />}
    </Panel>
  )
}

/** 紧凑分段选择器；记住用户最后选择的视图。 */
function ViewSwitch({ value, onChange }: { value: ViewKind; onChange: (view: ViewKind) => void }) {
  return (
    <div className="flex overflow-hidden rounded-field border border-separator" role="tablist">
      {VIEWS.map((view) => (
        <button key={view.id} type="button" role="tab" aria-selected={value === view.id}
          onClick={() => onChange(view.id)}
          className={`px-2.5 py-1 text-xs transition-colors ${value === view.id
            ? 'bg-accent-soft font-medium text-accent-soft-foreground'
            : 'text-muted hover:text-foreground'}`}>
          {view.label}
        </button>
      ))}
    </div>
  )
}

type Span = ReturnType<typeof mergeBlocks>[number] & { court: string; courtName: string }

/** 占用情况：课程、活动、晚间散客与其他散客分组展示。 */
export function Occupancy({ venue, results }: { venue: VenueConfig; results: RefreshResult[] }) {
  const spans = useMemo<Span[]>(() => results.flatMap((result) =>
    mergeBlocks(result.blocks || []).map((span) => ({
      ...span, court: result.court, courtName: result.name,
    }))), [results])

  const courses = spans.filter((span) => span.status === '0')
  const activities = spans.filter((span) => span.status !== '0' && (span.type === 'PC端' || isActivity(span.name)))
  const evening = spans.filter((span) => span.status !== '0' && !activities.includes(span) && isEvening(span.start))
  const day = spans.filter((span) => span.status !== '0' && !activities.includes(span) && !evening.includes(span))
  const freeNow = results.reduce((count, result) => count + computeRuns(result, venue.rules).length, 0)

  return (
    <Panel
      title="占用情况"
      desc={`${results.length} 块场地 · 可预约时段 ${venue.rules.open[0]}-${venue.rules.open[1]} · 空闲 ${freeNow} 段`}
    >
      {spans.length === 0 && <Empty title="暂无占用信息">先刷新场地获取占用情况</Empty>}
      {courses.length > 0 && (
        <Group title="课程时间">
          {[...new Map(courses.map((course) => [`${course.start}-${course.end}-${course.court}`, course])).values()]
            .map((course) => (
              <span key={`${course.start}-${course.end}-${course.court}`}
                className="rounded-md border border-separator px-2 py-0.5 font-mono text-xs">
                {course.start}-{course.end} · {course.courtName}
              </span>
            ))}
        </Group>
      )}
      {activities.length > 0 && (
        <Group title="活动 / 团体征用">
          {groupByName(activities).map((group) => (
            <div key={group.name} className="flex flex-col gap-1 rounded-lg border border-separator p-2">
              <span className="text-sm font-medium">{group.name}</span>
              <div className="flex flex-wrap gap-1">
                {group.spans.map((span) => (
                  <span key={`${span.court}-${span.start}`} className="rounded bg-default px-2 py-0.5 text-xs">
                    {span.courtName} {span.start}-{span.end}
                  </span>
                ))}
              </div>
            </div>
          ))}
        </Group>
      )}
      {evening.length > 0 && (
        <Group title="晚间热门时段" tone="warning">
          {groupByName(evening).map((group) => (
            <div key={group.name} className="flex flex-col gap-1 rounded-lg border border-warning/40 p-2">
              <span className="text-sm">{group.name}</span>
              <div className="flex flex-wrap gap-1">
                {group.spans.map((span) => (
                  <span key={`${span.court}-${span.start}`} className="rounded bg-warning-soft px-2 py-0.5 text-xs">
                    {span.courtName} {span.start}-{span.end}
                  </span>
                ))}
              </div>
            </div>
          ))}
        </Group>
      )}
      {day.length > 0 && (
        <details className="border-t border-separator pt-2">
          <summary className="cursor-pointer text-xs text-muted">
            其他时段散客 —— 共 {new Set(day.map((span) => span.name)).size} 人 / {day.length} 段
          </summary>
          <div className="mt-2 flex flex-wrap gap-1">
            {day.map((span) => (
              <span key={`${span.court}-${span.start}-${span.end}`} className="rounded bg-default px-2 py-0.5 text-xs">
                {span.courtName} · {span.name || '未知'} · {span.start}-{span.end}
              </span>
            ))}
          </div>
        </details>
      )}
    </Panel>
  )
}

function Group({ title, tone = 'default', children }: {
  title: string
  tone?: 'default' | 'warning'
  children: ReactNode
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <Chip size="sm" variant="soft" color={tone}>{title}</Chip>
      <div className="flex flex-wrap gap-1.5">{children}</div>
    </div>
  )
}
