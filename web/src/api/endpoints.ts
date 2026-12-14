import { request } from './client'
import type {
  ConfigPatch, ConfigResult, JobResult, OrderResult, OrdersOutcome, ReserveOutcome,
  Snapshot, TokenRefreshOutcome,
} from './types'

const send = (method: string) =>
  (body: unknown = {}) => ({ method, body: JSON.stringify(body) })

/** Server HTTP 接口；实时状态走 /api/stream，这里只负责动作与快照读取。 */
export const api = {
  state: () => request<Snapshot>('/api/state'),
  patchConfig: (patch: ConfigPatch) => request<ConfigResult>('/api/config', send('PATCH')(patch)),
  job: (name: string, body: Record<string, unknown>) =>
    request<JobResult>(`/api/jobs/${name}`, send('PUT')(body)),
  reserve: (body: Record<string, unknown>) =>
    request<ReserveOutcome>('/api/reserve', send('POST')(body)),
  stopReserve: (id: string) =>
    request<OrderResult>(`/api/reserve/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  update: () => request<{ updating: boolean; msg: string }>('/api/update', send('POST')()),
  autoUpdate: (auto: boolean) => request('/api/update', send('PATCH')({ auto })),
  fetchToken: () => request<TokenRefreshOutcome>('/api/token/fetch', send('POST')()),
  syncConfig: () => request<OrderResult>('/api/config/sync', send('POST')()),
  orders: () => request<OrdersOutcome>('/api/orders'),
  cancelOrder: (id: string) =>
    request<OrderResult>(`/api/orders/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  autoCancel: (id: string, running: boolean) =>
    request<OrderResult>(`/api/orders/${encodeURIComponent(id)}/auto-cancel`, send('PUT')({ running })),
}
