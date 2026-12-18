import { api } from '../../api'
import { Alert, Button } from '@heroui/react'
import type { App } from '../../state'
import type { VenueView } from '../../state'
import { Dot, Panel, SetupGuide, ToggleButton, useAction } from '../ui'
import { Availability, Occupancy, reserveKey } from './Availability'
import { AutoPanel } from './AutoPanel'
import { DatePicker } from './DatePicker'
import { WatchPanel } from './WatchPanel'

/** 场馆预约：自动预约、检漏模式、日期与场地刷新、可抢场地（点击即手动预约）与占用情况。 */
export function Reservation({ app, venue, notify, onOpenSettings }: {
  app: App
  venue: VenueView
  notify: (kind: 'ok' | 'warn' | 'err', text: string) => void
  onOpenSettings: () => void
}) {
  // 顶部两个面板各自持有操作忙碌状态，这里只负责日期切换与场地刷新。
  const { busy, run } = useAction(notify)
  const { config, venue: gym, date, offset, jobs, results } = venue
  const refresh = jobs?.refresh || { running: false }
  const order = app.order
  const manualTask = order.scope === 'manual' ? order.task_id : undefined

  const reserve = (court: string, start: string, end: string) =>
    run(reserveKey(court, start, end), () => venue.reserve(court, start, end))

  // 尚未生成完整业务配置：只给出初始化引导，其余内容等配置生成后自动出现。
  if (!config?.ready || !gym) {
    return <SetupGuide config={config} system={app.system} onOpenSettings={onOpenSettings} />
  }

  return (
    <>
      <AutoPanel venue={venue} notify={notify} />
      <WatchPanel venue={venue} notify={notify} />

      <Panel contentClassName="flex flex-col gap-3">
        <div className="flex flex-wrap items-center gap-3">
          <DatePicker offset={offset} targetDate={date} onChange={venue.changeDate} />
          <div className="ml-auto flex flex-wrap items-center gap-2">
            <Button size="sm" variant="ghost"
              onPress={() => venue.changeDate((offset + 1) % 3)}>
              下一日期
            </Button>
            <ToggleButton running={refresh.running} label="刷新场地" busy={busy === 'refresh'}
              onPress={() => void run('refresh', () => venue.job('refresh', !refresh.running))} />
          </div>
        </div>
        {venue.background && <Dot tone="warning">{venue.background}</Dot>}

        <details className="text-xs text-muted">
          <summary className="cursor-pointer py-1 hover:text-foreground">
            场地状态　{results.length} / {Object.keys(gym.courts).length} 块已查询
            <span className={refresh.running ? 'ml-3 text-success' : 'ml-3'}>
              {refresh.running ? '正在刷新场地' : '未刷新'}
            </span>
          </summary>
          <div className="mt-2 flex flex-wrap gap-2">
            {Object.entries(gym.courts).sort(([a], [b]) => a.localeCompare(b, 'zh-Hans-CN', { numeric: true }))
              .map(([no, name]) => {
                const result = results.find((item) => item.court === no)
                const free = result ? result.avail ? Object.values(result.avail).filter((status) => status === '1').length : 0 : 0
                return (
                  <span key={no} className="flex items-center gap-1.5 rounded-lg bg-surface-secondary px-2.5 py-1.5">
                    <span className="font-medium text-foreground">{name}</span>
                    {result
                      ? <span className={free ? 'text-success' : 'text-muted'}>{free ? `${free} 格空闲` : '无空闲'}</span>
                      : <span className="text-muted">未查询</span>}
                    {result && <span className="tabular-nums">{result.ts}</span>}
                  </span>
                )
              })}
          </div>
        </details>

        {order.busy && (
          <Alert status="warning">
            <Alert.Indicator />
            <Alert.Content>
              <Alert.Title>下单进行中</Alert.Title>
              <Alert.Description>
                {config.venues[order.venue || '']?.name || order.venue}
                {' '}{order.date} {order.name} {order.start}-{order.end}（{order.scope}/{order.phase}）
                {manualTask && (
                  <Button size="sm" variant="secondary" onPress={() => void run('stop-reserve', async () => {
                    const result = await api.stopReserve(manualTask)
                    return result.ok ? '已请求停止预约' : { kind: 'warn' as const, msg: '该任务已结束' }
                  })}>停止预约</Button>
                )}
              </Alert.Description>
            </Alert.Content>
          </Alert>
        )}

        <Availability venue={gym} date={date} results={results} busy={busy} onReserve={reserve} />
      </Panel>
      <Occupancy venue={gym} results={results} />
    </>
  )
}
