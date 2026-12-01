import { useCallback, useEffect, useReducer } from 'react'
import type {
  Config, DeviceState, Jobs, LeakRecord, LogEntry, OrderState, OrdersState, RefreshResult,
  Snapshot, SseEvent, Store, SystemState,
} from './types'

type Notice = {
  key: number
  kind: 'ok' | 'warn' | 'err'
  text: string
}

type Action =
  | { type: 'snapshot'; data: Snapshot; live: boolean }
  | { type: 'event'; topic: string; data: unknown }
  | { type: 'disconnected' }
  | { type: 'clear-notice' }

export type AppStore = Store & { notice: Notice | null }

const initial: AppStore = {
  config: null,
  jobs: {
    venues: {}, vid: { running: false, count: 0, stats: [] },
    scheduler: { registered: [], selected: null, operation: { owner: null, label: '' }, results: {} },
  },
  courts: {},
  logs: [],
  leakFound: {},
  orders: { ok: false, msg: '尚未查询', orders: [] },
  order: { busy: false },
  device: null,
  system: { needs_sync: false, setup_error: '', config_error: '', ready: false, syncing: false },
  connected: false,
  notice: null,
}

const courtKey = (result: RefreshResult) =>
  `${result.venue}/${result.date}/${result.court}`

function snapshotState(data: Snapshot, live: boolean): AppStore {
  return {
    ...initial,
    config: data.config,
    jobs: data.jobs,
    courts: Object.fromEntries(data.courts.map((result) => [courtKey(result), result])),
    logs: data.logs,
    leakFound: data.leak_found || {},
    orders: data.orders,
    order: data.order,
    device: data.device,
    system: data.system,
    connected: live,
  }
}

function reducer(state: AppStore, action: Action): AppStore {
  if (action.type === 'snapshot') {
    // 延迟返回的 HTTP 快照不能覆盖已经同步的 SSE 状态。
    return !action.live && state.connected ? state : snapshotState(action.data, action.live)
  }
  if (action.type === 'disconnected') return { ...state, connected: false }
  if (action.type === 'clear-notice') return { ...state, notice: null }
  const topic = action.topic
  const data = action.data as never
  if (topic === 'jobs') return { ...state, jobs: data as Jobs }
  if (topic === 'log') {
    const entry = data as LogEntry
    const last = state.logs.at(-1)?.seq ?? 0
    if (entry.seq <= last) return state
    return { ...state, logs: [...state.logs, entry].slice(-400) }
  }
  if (topic === 'refresh.result') {
    const result = data as RefreshResult
    const key = courtKey(result)
    const courts = { ...state.courts }
    if (result.ok) courts[key] = result
    else delete courts[key]
    return { ...state, courts }
  }
  if (topic === 'refresh.reset') {
    const reset = data as { venue: string; date: string }
    const courts = Object.fromEntries(
      Object.entries(state.courts).filter(([, result]) =>
        result.venue !== reset.venue || result.date !== reset.date))
    return { ...state, courts }
  }
  if (topic === 'config.updated') return { ...state, config: data as Config }
  if (topic === 'device.updated') return { ...state, device: data as DeviceState }
  if (topic === 'system.updated') return { ...state, system: data as SystemState }
  if (topic === 'orders.updated') return { ...state, orders: data as OrdersState }
  if (topic === 'order.state') return { ...state, order: data as OrderState }
  if (topic === 'leak.found') {
    const record = data as LeakRecord
    const venue = record.venue
    return venue ? { ...state, leakFound: { ...state.leakFound, [venue]: record } } : state
  }
  if (topic === 'order.result') {
    const result = data as { kind?: string; label?: string; msg?: string; gym?: string; name?: string; date?: string }
    const kind = result.kind === 'ok' ? 'ok' : result.kind === 'busy' || result.kind === 'uncertain' ? 'warn' : 'err'
    const text = [result.label || '下单结果', result.gym, result.date, result.name, result.msg]
      .filter(Boolean).join(' · ')
    return { ...state, notice: { key: Date.now(), kind, text } }
  }
  return state
}

export function useAppStore() {
  const [store, dispatch] = useReducer(reducer, initial)

  useEffect(() => {
    const source = new EventSource('/api/stream')
    const listen = (topic: string) => {
      source.addEventListener(topic, (event) => {
        try {
          const message = JSON.parse((event as MessageEvent).data) as SseEvent
          dispatch({ type: 'event', topic, data: message.data })
        } catch {
          // Malformed frames are ignored; the next snapshot repairs state.
        }
      })
    }
    source.onerror = () => dispatch({ type: 'disconnected' })
    source.addEventListener('snapshot', (event) => {
      try {
        dispatch({ type: 'snapshot', data: JSON.parse((event as MessageEvent).data) as Snapshot, live: true })
      } catch {
        dispatch({ type: 'disconnected' })
      }
    })
    for (const topic of [
      'jobs', 'log', 'refresh.result', 'refresh.reset', 'config.updated', 'device.updated',
      'system.updated',
      'order.result', 'order.state', 'orders.updated', 'leak.found',
    ]) listen(topic)
    return () => source.close()
  }, [])

  const hydrate = useCallback((data: Snapshot) => dispatch({ type: 'snapshot', data, live: false }), [])

  return { store, dispatch, hydrate }
}
