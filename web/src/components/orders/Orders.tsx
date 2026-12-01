import { useMemo, useState } from 'react'
import { Table, Tabs } from '@heroui/react'
import { api, errorText } from '../../api'
import type { Config, Order } from '../../api'
import { today } from '../../lib'
import type { App } from '../../state'
import { BusyButton, Chip, Dot, Empty, Panel, useAction, useConfirm } from '../ui'

type Scope = 'active' | 'history'

/** 订单管理：有效订单、历史订单、取消与未确认订单核对。 */
export function Orders({ app, notify }: {
  app: App
  notify: (kind: 'ok' | 'warn' | 'err', text: string) => void
}) {
  const { busy, run } = useAction(notify)
  const [scope, setScope] = useState<Scope>('active')
  const [confirmEl, ask] = useConfirm()
  const config: Config | null = app.config
  const orders = app.orders
  const current = app.order

  const { active, history } = useMemo(() => {
    const day = today()
    const active: Order[] = []
    const history: Order[] = []
    for (const order of orders.orders) {
      ;(order.date >= day ? active : history).push(order)
    }
    return { active, history }
  }, [orders.orders])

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
        if (result.ok) {
          await api.orders()
          return result.msg || '取消成功'
        }
        return { kind: 'warn' as const, msg: result.msg || '取消结果未知，请刷新核对' }
      } catch (error) {
        return { kind: 'warn' as const, msg: `取消结果未知，请刷新订单核对：${errorText(error)}` }
      }
    }),
  })

  const venueName = (id: string) =>
    Object.values(config?.venues || {}).find((venue) => venue.id === id)?.name || id

  const rows = scope === 'active' ? active : history

  return (
    <>
      {current.busy && (
        <Panel title="未确认订单核对" contentClassName="flex flex-col gap-2" desc="下单结果未确认期间，所有场馆都不会产生新订单">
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
        desc={orders.ok ? `有效订单 ${active.length} 笔 · 历史 ${history.length} 笔` : orders.msg}
        actions={<BusyButton size="sm" variant="secondary" busy={busy === 'refresh'} onPress={() => void refresh()}>
          刷新订单
        </BusyButton>}
        contentClassName="flex flex-col gap-3"
      >
        <Tabs selectedKey={scope} onSelectionChange={(key) => setScope(String(key) as Scope)}>
          <Tabs.ListContainer>
            <Tabs.List aria-label="订单范围">
              <Tabs.Tab id="active">有效订单<Chip className="ml-1.5">{active.length}</Chip><Tabs.Indicator /></Tabs.Tab>
              <Tabs.Tab id="history">历史订单<Chip className="ml-1.5">{history.length}</Chip><Tabs.Indicator /></Tabs.Tab>
            </Tabs.List>
          </Tabs.ListContainer>
          <Tabs.Panel id={scope} className="pt-3">
            {rows.length === 0 ? (
              <Empty title={scope === 'active' ? '暂无有效预约' : '暂无历史订单'}>
                {orders.ok ? '刷新订单后显示当前账号的有效预约' : orders.msg}
              </Empty>
            ) : (
              <Table variant="secondary">
                <Table.ScrollContainer>
                  <Table.Content aria-label="订单列表" className="min-w-[560px]">
                    <Table.Header>
                      <Table.Column isRowHeader>日期</Table.Column>
                      <Table.Column>场馆</Table.Column>
                      <Table.Column>场地</Table.Column>
                      <Table.Column>时段</Table.Column>
                      <Table.Column className="text-right">操作</Table.Column>
                    </Table.Header>
                    <Table.Body>
                      {rows.map((order) => (
                        <Table.Row key={order.id} id={order.id}>
                          <Table.Cell className="whitespace-nowrap font-mono text-xs">{order.date}</Table.Cell>
                          <Table.Cell>{order.gym || venueName(order.gym_id)}</Table.Cell>
                          <Table.Cell>{order.court}</Table.Cell>
                          <Table.Cell className="whitespace-nowrap font-mono text-xs">{order.start}-{order.end}</Table.Cell>
                          <Table.Cell className="text-right">
                            {scope === 'active' && (
                              <BusyButton size="sm" variant="danger-soft" busy={busy === `cancel:${order.id}`}
                                onPress={() => cancel(order)}>
                                取消预约
                              </BusyButton>
                            )}
                          </Table.Cell>
                        </Table.Row>
                      ))}
                    </Table.Body>
                  </Table.Content>
                </Table.ScrollContainer>
              </Table>
            )}
          </Tabs.Panel>
        </Tabs>
      </Panel>
      {confirmEl}
    </>
  )
}
