import { useState } from 'react'
import { Button, Card, Chip } from '@heroui/react'
import type { Config, OrdersState } from '../types'

export function OrdersCard({ orders, config, onRefresh, onCancel }: {
  orders: OrdersState
  config: Config
  onRefresh: () => Promise<void>
  onCancel: (id: string) => Promise<void>
}) {
  const [busy, setBusy] = useState<string | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const gymName = (id: string) =>
    Object.values(config.venues).find((venue) => venue.id === id)?.name || id

  return (
    <Card>
      <Card.Header className="items-center gap-3">
        <Card.Title>我的预约</Card.Title>
        <Chip variant="soft" color={orders.ok ? 'success' : 'warning'}>
          {orders.ok ? `${orders.orders.length} 笔` : orders.msg}
        </Chip>
        <Button className="ml-auto" size="sm" variant="secondary" isDisabled={refreshing}
          onPress={async () => { setRefreshing(true); try { await onRefresh() } finally { setRefreshing(false) } }}>
          {refreshing ? '查询中…' : '刷新订单'}
        </Button>
      </Card.Header>
      <Card.Content className="flex flex-col gap-2">
        {orders.orders.length === 0 && <span className="text-sm text-muted">暂无有效预约</span>}
        {orders.orders.map((order) => (
          <div key={order.id} className="flex flex-wrap items-center gap-3 rounded-lg border border-default p-2">
            <span className="text-sm">
              {order.date} · {order.gym || gymName(order.gym_id)} {order.court} · {order.start}-{order.end}
            </span>
            <Button className="ml-auto" size="sm" variant="danger" isDisabled={busy === order.id || !orders.ok}
              onPress={async () => {
                if (!confirm(`确定取消这笔预约？\n${order.date} ${order.court} ${order.start}-${order.end}`)) return
                setBusy(order.id)
                try { await onCancel(order.id) } finally { setBusy(null) }
              }}>
              取消预约
            </Button>
          </div>
        ))}
      </Card.Content>
    </Card>
  )
}
