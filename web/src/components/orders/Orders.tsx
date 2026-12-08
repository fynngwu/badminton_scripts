import { Switch, Table } from '@heroui/react'
import { api, errorText } from '../../api'
import type { Config, Order, RegisteredTask } from '../../api'
import type { App } from '../../state'
import { BusyButton, Chip, Dot, Empty, Panel, SetupGuide, useAction, useConfirm } from '../ui'

/** 订单管理：服务端只返回有效订单，这里提供刷新、取消与未确认订单核对。 */
export function Orders({ app, notify, onOpenSettings }: {
  app: App
  notify: (kind: 'ok' | 'warn' | 'err', text: string) => void
  onOpenSettings: () => void
}) {
  const { busy, run } = useAction(notify)
  const [confirmEl, ask] = useConfirm()
  const config: Config | null = app.config
  const orders = app.orders
  const current = app.order

  const refresh = () => run('refresh', async () => {
    const result = await api.orders()
    if (result.kind === 'setup') return { kind: 'warn' as const, msg: result.msg || '尚未生成场馆配置' }
    if (!result.ok) return { kind: 'warn' as const, msg: result.msg || '查询失败' }
    return `已刷新：${result.orders.length} 笔有效订单`
  })

  const cancel = (order: Order) => ask({
    title: '取消这笔预约？',
    body: `${order.date} · ${order.gym || order.gym_id} ${order.court} · ${order.start}-${order.end}`,
    confirmLabel: '取消预约',
    onConfirm: () => void run(`cancel:${order.id}`, async () => {
      try {
        const result = await api.cancelOrder(order.id)
        // 后端取消成功后已重新读取订单并经 orders.updated 推送，不再重复查询。
        if (result.ok) return result.msg || '取消成功'
        return { kind: 'warn' as const, msg: result.msg || '取消结果未知，请刷新核对' }
      } catch (error) {
        return { kind: 'warn' as const, msg: `取消结果未知，请刷新订单核对：${errorText(error)}` }
      }
    }),
  })

  // 自动退订开关的状态直接由调度器快照派生，不另存前端状态。
  const autoCancelTask = (order: Order): RegisteredTask | undefined =>
    app.jobs.scheduler.tasks.find((task) => task.id === `auto_cancel:${order.id}`)

  const toggleAutoCancel = (order: Order, running: boolean) =>
    run(`auto:${order.id}`, async () => {
      const result = await api.autoCancel(order.id, running)
      return result.ok
        ? { kind: 'ok' as const, msg: result.msg || (running ? '已开启自动退订' : '已关闭自动退订') }
        : { kind: 'warn' as const, msg: result.msg || '操作失败' }
    })

  const venueName = (id: string) =>
    Object.values(config?.venues || {}).find((venue) => venue.id === id)?.name || id

  if (!config?.ready) {
    return <SetupGuide config={config} system={app.system} onOpenSettings={onOpenSettings} />
  }

  return (
    <>
      {current.busy && (
        <Panel title={`订单核对（待确认 ${current.pending_count || 0} 笔）`} contentClassName="flex flex-col gap-2" desc="核对待确认订单，不阻塞其他预约目标">
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <Chip tone="warning">{current.scope}</Chip>
            <span>
              {config?.venues[current.venue || '']?.name || current.venue}
              {' '}{current.date} {current.name} {current.start}-{current.end}
            </span>
            <Dot tone="warning">阶段 {current.phase}</Dot>
            <BusyButton size="sm" variant="secondary" busy={busy === 'refresh'}
              onPress={() => void refresh()}>核对订单</BusyButton>
          </div>
        </Panel>
      )}

      <Panel
        title="我的预约"
        desc={orders.ok ? `有效订单 ${orders.orders.length} 笔` : orders.msg}
        actions={<BusyButton size="sm" variant="secondary" busy={busy === 'refresh'} onPress={() => void refresh()}>
          刷新订单
        </BusyButton>}
        contentClassName="flex flex-col gap-3"
      >
        {orders.orders.length === 0 ? (
          <Empty title="暂无有效预约">{orders.ok ? '刷新订单后显示当前账号的有效预约' : orders.msg}</Empty>
        ) : (
          <Table variant="secondary">
            <Table.ScrollContainer>
              <Table.Content aria-label="有效订单" className="min-w-[560px]">
                <Table.Header>
                  <Table.Column isRowHeader>日期</Table.Column>
                  <Table.Column>场馆</Table.Column>
                  <Table.Column>场地</Table.Column>
                  <Table.Column>时段</Table.Column>
                  <Table.Column>开场前 15 分钟自动退订</Table.Column>
                  <Table.Column className="text-right">操作</Table.Column>
                </Table.Header>
                <Table.Body>
                  {orders.orders.map((order) => (
                    <Table.Row key={order.id} id={order.id}>
                      <Table.Cell className="whitespace-nowrap font-mono text-xs">{order.date}</Table.Cell>
                      <Table.Cell>{order.gym || venueName(order.gym_id)}</Table.Cell>
                      <Table.Cell>{order.court}</Table.Cell>
                      <Table.Cell className="whitespace-nowrap font-mono text-xs">{order.start}-{order.end}</Table.Cell>
                      <Table.Cell>
                        <AutoCancelCell task={autoCancelTask(order)} disabled={busy !== null}
                          busy={busy === `auto:${order.id}`}
                          onChange={(running) => void toggleAutoCancel(order, running)} />
                      </Table.Cell>
                      <Table.Cell className="text-right">
                        <BusyButton size="sm" variant="danger-soft" busy={busy === `cancel:${order.id}`}
                          onPress={() => cancel(order)}>
                          取消预约
                        </BusyButton>
                      </Table.Cell>
                    </Table.Row>
                  ))}
                </Table.Body>
              </Table.Content>
            </Table.ScrollContainer>
          </Table>
        )}
      </Panel>
      {confirmEl}
    </>
  )
}

/** 自动退订开关：计划时间来自后端注册的定时任务，浏览器不参与计时。 */
function AutoCancelCell({ task, busy, disabled, onChange }: {
  task: RegisteredTask | undefined
  busy: boolean
  disabled: boolean
  onChange: (running: boolean) => void
}) {
  const planned = task?.run_at
    ? new Date(task.run_at * 1000).toLocaleString('zh-CN', {
      month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
    })
    : ''
  return (
    <div className="flex flex-col gap-1">
      <Switch isSelected={!!task} isDisabled={disabled} onChange={onChange}
        aria-label="开场前 15 分钟自动退订">
        <Switch.Content>
          <Switch.Control><Switch.Thumb /></Switch.Control>
          <span className="text-xs">{task ? '已开启' : '未开启'}</span>
        </Switch.Content>
      </Switch>
      {busy && <span className="text-xs text-muted">处理中…</span>}
      {planned && !busy && <span className="text-xs text-muted">计划退订：{planned}</span>}
    </div>
  )
}
