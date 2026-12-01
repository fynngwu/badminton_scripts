import { useMemo, useState, type ReactNode } from 'react'
import { Button, Chip, Label, ListBox, Select } from '@heroui/react'
import type { RefreshResult, VenueConfig } from '../../api'
import {
  computeRuns, courtSort, duration, endOptions, groupByName, hm2min, isActivity, isEvening, mergeBlocks,
  startOptions,
} from '../../lib'
import { BusyButton, Dot, Empty, Panel } from '../ui'

const fmtDuration = (minutes: number) => `${Math.floor(minutes / 60)} 小时${minutes % 60 ? ` ${minutes % 60} 分` : ''}`

/** 可抢场地：按空闲时长排序，点一次提交一笔手动预约。 */
export function Availability({ venue, date, results, busy, onReserve }: {
  venue: VenueConfig
  date: string
  results: RefreshResult[]
  busy: string | null
  onReserve: (court: string, start: string, end: string) => void
}) {
  const groups = useMemo(() => {
    const map = new Map<string, Array<{ court: string; name: string; start: string; end: string }>>()
    for (const result of results) {
      for (const run of computeRuns(result, venue.rules)) {
        map.set(run.start, [...(map.get(run.start) || []),
          { court: result.court, name: result.name, ...run }])
      }
    }
    return [...map.entries()]
      .map(([start, items]) => ({
        start,
        items: items.sort((a, b) => duration(b.start, b.end) - duration(a.start, a.end) || courtSort(a.court, b.court)),
      }))
      .sort((a, b) => duration(b.items[0].start, b.items[0].end) - duration(a.items[0].start, a.items[0].end)
        || b.start.localeCompare(a.start))
  }, [results, venue.rules])

  return (
    <Panel title="可抢场地" desc={`${date} · 时长优先 · 每笔最长 ${venue.rules.max_minutes} 分钟`}>
      {groups.length === 0 && (
        <Empty title="暂无可抢场地">{results.length ? '当前查询结果中没有满足规则的连续空场' : '先刷新场地获取占用情况'}</Empty>
      )}
      {groups.map(({ start, items }) => (
        <div key={start} className="flex flex-col gap-2 rounded-lg border border-separator p-2.5">
          <div className="flex items-center gap-2">
            <Chip size="sm" variant="soft" color="success">{start} 起</Chip>
            <span className="text-xs text-muted">
              {items.length} 块场地 · 最长 {fmtDuration(Math.max(...items.map((item) => duration(item.start, item.end))))}
            </span>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {items.map((item) => {
              const key = `${item.court}-${item.start}-${item.end}`
              return (
                <BusyButton key={key} size="sm" variant="secondary" busy={busy === key}
                  onPress={() => onReserve(item.court, item.start, item.end)}>
                  {item.name} · {item.start}-{item.end}
                </BusyButton>
              )
            })}
          </div>
        </div>
      ))}
    </Panel>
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

/** 手动预约：任意场地 + 任意合法时段；默认取第一个场地与规则内的第一个时段。 */
export function ManualBooking({ venue, date, onReserve }: {
  venue: VenueConfig
  date: string
  onReserve: (court: string, start: string, end: string) => Promise<void>
}) {
  const courts = Object.keys(venue.courts).sort(courtSort)
  const [court, setCourt] = useState(courts[0] || '')
  const [start, setStart] = useState(venue.auto.slot_start)
  const [end, setEnd] = useState(venue.auto.slot_end)
  const valid = hm2min(end) > hm2min(start) && endOptions(venue.rules, start).includes(end)

  return (
    <Panel title="手动预约" desc={`${date} · ${fmtDuration(venue.rules.max_minutes)}上限`} contentClassName="flex flex-wrap items-end gap-2">
      <Select className="w-32" value={court || null}
        onChange={(value) => value != null && setCourt(String(value))}>
        <Label>场地</Label>
        <Select.Trigger><Select.Value /><Select.Indicator /></Select.Trigger>
        <Select.Popover>
          <ListBox>
            {courts.map((no) => (
              <ListBox.Item key={no} id={no} textValue={venue.courts[no]}>
                {venue.courts[no]}<ListBox.ItemIndicator />
              </ListBox.Item>
            ))}
          </ListBox>
        </Select.Popover>
      </Select>
      <TimeField label="开始" value={start} options={startOptions(venue.rules)}
        onChange={(value) => { setStart(value); if (!endOptions(venue.rules, value).includes(end)) setEnd(endOptions(venue.rules, value)[0] || end) }} />
      <TimeField label="结束" value={end} options={endOptions(venue.rules, start)} onChange={setEnd} />
      <Button variant="primary" onPress={() => void onReserve(court, start, end)}
        isDisabled={!court || !valid}>
        提交预约
      </Button>
      <Dot tone="default">手动预约与全自动共用全局下单队列，同一时刻只发送一笔请求</Dot>
    </Panel>
  )
}

function TimeField({ label, value, options, onChange }: {
  label: string
  value: string
  options: string[]
  onChange: (value: string) => void
}) {
  return (
    <Select className="w-28" value={options.includes(value) ? value : null}
      onChange={(next) => next != null && onChange(String(next))}>
      <Label>{label}</Label>
      <Select.Trigger><Select.Value /><Select.Indicator /></Select.Trigger>
      <Select.Popover>
        <ListBox>
          {options.map((option) => (
            <ListBox.Item key={option} id={option} textValue={option}>
              {option}<ListBox.ItemIndicator />
            </ListBox.Item>
          ))}
        </ListBox>
      </Select.Popover>
    </Select>
  )
}
