import type { OrdersState, Snapshot } from './types'

export class ApiError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(path, {
    ...init,
    cache: 'no-store',
    headers: {
      ...(init.body === undefined ? {} : { 'Content-Type': 'application/json' }),
      ...init.headers,
    },
  })
  const body = await response.json().catch(() => ({}))
  if (!response.ok) {
    const message = typeof body?.detail === 'string' ? body.detail : `HTTP ${response.status}`
    throw new ApiError(message, response.status)
  }
  return body as T
}

export const api = {
  state: () => request<Snapshot>('/api/state'),
  config: (body: Record<string, unknown>) =>
    request<{ ok: boolean; msg?: string; venues?: Record<string, string> }>(
      '/api/config', { method: 'PATCH', body: JSON.stringify(body) }),
  job: (name: string, body: Record<string, unknown>) =>
    request<{ ok: boolean; msg?: string; started?: boolean; count?: number }>(
      `/api/jobs/${name}`, { method: 'PUT', body: JSON.stringify(body) }),
  reserve: (body: Record<string, unknown>) =>
    request<{ accepted: boolean; kind?: string; label?: string; msg?: string }>(
      '/api/reserve', { method: 'POST', body: JSON.stringify(body) }),
  fetchToken: () =>
    request<{ ok: boolean; msg?: string; token_preview?: string }>(
      '/api/token/fetch', { method: 'POST', body: '{}' }),
  orders: () => request<OrdersState>('/api/orders'),
  cancelOrder: (id: string) =>
    request<{ ok: boolean; msg?: string }>(
      `/api/orders/${encodeURIComponent(id)}`, { method: 'DELETE' }),
}
