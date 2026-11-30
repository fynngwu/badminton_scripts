import type { ReactNode } from 'react'
import { Button, Card, Chip } from '@heroui/react'
import type { RefreshResult, VenueConfig } from '../types'
import {
  computeRuns, courtSort, groupByName, isActivity, isEvening, mergeBlocks,
} from '../lib'

type FreeItem = { court: string; name: string; start: string; end: string; duration: number }

export function Availability({ results, venue, onReserve }: {
  results: RefreshResult[]
  venue: VenueConfig
  onReserve: (court: string, start: string, end: string, date: string) => Promise<void>
}) {
  const groups = new Map<string, FreeItem[]>()
  for (const result of results) {
    for (const run of computeRuns(result, venue.rules)) {
      const item = { court: result.court, name: result.name, ...run, duration: 0 }
      const list = groups.get(run.start) || []
      list.push(item)
      groups.set(run.start, list)
    }
  }
  const sorted = [...groups.entries()].map(([start, items]) => {
    const withDuration = items.map((item) => ({ ...item, duration: (Number(item.end.slice(0, 2)) * 60 + Number(item.end.slice(3))) - (Number(item.start.slice(0, 2)) * 60 + Number(item.start.slice(3))) }))
    withDuration.sort((a, b) => b.duration - a.duration || courtSort(a.court, b.court))
    return { start, items: withDuration }
  }).sort((a, b) => b.items[0].duration - a.items[0].duration || b.start.localeCompare(a.start))

  return (
    <Card>
      <Card.Header className="items-center gap-2">
        <Card.Title>可抢场地</Card.Title>
        <span className="text-xs text-muted">时长优先 · 同长按起始时间倒序 · 每段最多 {venue.rules.max_minutes} 分钟</span>
      </Card.Header>
      <Card.Content className="flex flex-col gap-3">
        {sorted.length === 0 && <span className="py-3 text-sm text-muted">暂无空闲场地</span>}
        {sorted.map(({ start, items }) => (
          <div key={start} className="flex flex-col gap-2 border-l-2 border-success pl-3">
            <div className="flex items-center gap-2">
              <Chip size="sm" variant="soft" color="success">{start} 起</Chip>
              <span className="text-xs text-muted">{items.length} 个场地</span>
            </div>
            <div className="flex flex-wrap gap-2">
              {items.map((item) => (
                <Button key={`${item.court}-${item.start}-${item.end}`} size="sm" variant="secondary"
                  onPress={() => void onReserve(item.court, item.start, item.end, results[0].date)}>
                  {item.name} · {item.start}-{item.end}
                </Button>
              ))}
            </div>
          </div>
        ))}
      </Card.Content>
    </Card>
  )
}

type Span = ReturnType<typeof mergeBlocks>[number] & { court: string; courtName: string }

export function Occupancy({ results, venue }: { results: RefreshResult[]; venue: VenueConfig }) {
  const spans: Span[] = results.flatMap((result) =>
    mergeBlocks(result.blocks || []).map((span) => ({
      ...span, court: result.court, courtName: result.name,
    })))
  if (!spans.length) {
    return (
      <Card>
        <Card.Header><Card.Title>已被占用</Card.Title></Card.Header>
        <Card.Content><span className="text-sm text-muted">暂无占用信息</span></Card.Content>
      </Card>
    )
  }
  const courses = spans.filter((span) => span.status === '0')
  const activities = spans.filter((span) => span.status !== '0' && (span.type === 'PC端' || isActivity(span.name)))
  const evening = spans.filter((span) => span.status !== '0' && !activities.includes(span) && isEvening(span.start))
  const day = spans.filter((span) => span.status !== '0' && !activities.includes(span) && !evening.includes(span))

  return (
    <Card>
      <Card.Header className="items-center gap-2">
        <Card.Title>已被占用</Card.Title>
        <span className="text-xs text-muted">仅 {venue.rules.open[0]}-{venue.rules.open[1]}</span>
      </Card.Header>
      <Card.Content className="flex flex-col gap-4">
        {courses.length > 0 && (
          <Group title="📚 课程时间" color="default">
            {[...new Map(courses.map((course) => [`${course.start}-${course.end}`, course])).values()].map((course) => (
              <span key={`${course.start}-${course.end}-${course.court}`} className="rounded-md border border-default px-2 py-1 font-mono text-xs">
                {course.start}-{course.end} · {course.courtName}
              </span>
            ))}
          </Group>
        )}
        {activities.length > 0 && (
          <Group title="🏆 活动 / 团体征用" color="default">
            {groupByName(activities).map((group) => (
              <div key={group.name} className="flex flex-col gap-1 rounded-lg border border-default p-2">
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
          <Group title="🔥 晚间热门时段" color="warning">
            {groupByName(evening).map((group) => (
              <div key={group.name} className="flex flex-col gap-1 rounded-lg border border-warning/40 p-2">
                <span className="text-sm">{group.name}</span>
                <div className="flex flex-wrap gap-1">
                  {group.spans.map((span) => (
                    <span key={`${span.court}-${span.start}`} className="rounded bg-warning/10 px-2 py-0.5 text-xs">
                      {span.courtName} {span.start}-{span.end}
                    </span>
                  ))}
                </div>
              </div>
            ))}
          </Group>
        )}
        {day.length > 0 && (
          <details className="border-t border-default pt-3">
            <summary className="cursor-pointer text-xs text-muted">👥 其他时段散客 —— 共 {new Set(day.map((span) => span.name)).size} 人 / {day.length} 段</summary>
            <div className="mt-2 flex flex-wrap gap-1">
              {day.map((span) => (
                <span key={`${span.court}-${span.start}-${span.end}`} className="rounded bg-default px-2 py-1 text-xs">
                  {span.courtName} · {span.name || '未知'} · {span.start}-{span.end}
                </span>
              ))}
            </div>
          </details>
        )}
      </Card.Content>
    </Card>
  )
}

function Group({ title, color, children }: { title: string; color: 'default' | 'warning'; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-2">
      <Chip size="sm" variant="soft" color={color}>{title}</Chip>
      <div className="flex flex-wrap gap-2">{children}</div>
    </div>
  )
}
