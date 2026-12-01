import type {
  Config, DeviceState, Jobs, LeakRecord, LogEntry, OrderState, OrdersState, RefreshResult,
  Snapshot, Store, SystemState, Topic,
} from '../api'

export type NoticeKind = 'ok' | 'warn' | 'err'

export type Notice = {
  key: number
  kind: NoticeKind
  text: string
}

export type OrderNotice = {
  kind?: string
  label?: string
  msg?: string
  gym?: string
  name?: string
  date?: string
}

export type Action =
  | { type: 'snapshot'; data: Snapshot; live: boolean }
  | { type: 'event'; topic: Topic; data: unknown }
  | { type: 'disconnected' }
  | { type: 'notice'; kind: NoticeKind; text: string }
  | { type: 'clear-notice' }

export type AppStore = Store & { notice: Notice | null }

export const initialStore: AppStore = {
  config: null,
  jobs: {
    venues: {}, vid: { running: false, count: 0, stats: [] },
    scheduler: { tasks: [], holder: null, history: {} },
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

export const courtKey = (result: { venue: string; date: string; court: string }) =>
  `${result.venue}/${result.date}/${result.court}`

const courtIndex = (courts: RefreshResult[]) =>
  Object.fromEntries(courts.map((result) => [courtKey(result), result]))

function snapshotState(data: Snapshot, live: boolean): AppStore {
  return {
    ...initialStore,
    config: data.config,
    jobs: data.jobs,
    courts: courtIndex(data.courts),
    logs: data.logs,
    leakFound: data.leak_found || {},
    orders: data.orders,
    order: data.order,
    device: data.device,
    system: data.system,
    connected: live,
  }
}

export function noticeFor(kind: NoticeKind, text: string): Notice {
  return { key: Date.now(), kind, text }
}

function orderNotice(result: OrderNotice): Notice {
  const kind: NoticeKind = result.kind === 'ok' ? 'ok'
    : result.kind === 'busy' || result.kind === 'uncertain' ? 'warn' : 'err'
  const text = [result.label || '下单结果', result.gym, result.date, result.name, result.msg]
    .filter(Boolean).join(' · ')
  return noticeFor(kind, text)
}

function applyEvent(state: AppStore, topic: Topic, data: unknown): AppStore {
  switch (topic) {
    case 'jobs':
      return { ...state, jobs: data as Jobs }
    case 'log': {
      const entry = data as LogEntry
      const last = state.logs.at(-1)?.seq ?? 0
      if (entry.seq <= last) return state
      return { ...state, logs: [...state.logs, entry].slice(-400) }
    }
    case 'refresh.result': {
      const result = data as RefreshResult
      const courts = { ...state.courts }
      if (result.ok) courts[courtKey(result)] = result
      else delete courts[courtKey(result)]
      return { ...state, courts }
    }
    case 'refresh.reset': {
      const reset = data as { venue: string; date: string }
      const courts = Object.fromEntries(
        Object.entries(state.courts).filter(([, result]) =>
          result.venue !== reset.venue || result.date !== reset.date))
      return { ...state, courts }
    }
    case 'config.updated':
      return { ...state, config: data as Config }
    case 'device.updated':
      return { ...state, device: data as DeviceState }
    case 'system.updated':
      return { ...state, system: data as SystemState }
    case 'orders.updated':
      return { ...state, orders: data as OrdersState }
    case 'order.state':
      return { ...state, order: data as OrderState }
    case 'leak.scan': {
      const progress = data as { total: number; done: number; ok: number; failed: number }
      const venues = Object.fromEntries(Object.entries(state.jobs.venues).map(([key, group]) => {
        const leak = group.leak
        if (!leak || !leak.running) return [key, group]
        return [key, { ...group, leak: {
          ...leak, total: progress.total, done: progress.done,
          ok: progress.ok, failed: progress.failed,
        } }]
      }))
      return { ...state, jobs: { ...state.jobs, venues } }
    }
    case 'leak.found': {
      const record = data as LeakRecord
      return record.venue
        ? { ...state, leakFound: { ...state.leakFound, [record.venue]: record } }
        : state
    }
    case 'order.result':
      return { ...state, notice: orderNotice(data as OrderNotice) }
    default:
      return state
  }
}

/** 唯一的业务状态写入点：快照整体替换，SSE 事件按 topic 增量更新。 */
export function reducer(state: AppStore, action: Action): AppStore {
  switch (action.type) {
    case 'snapshot':
      // 延迟返回的 HTTP 快照不能覆盖已经同步的 SSE 状态。
      return !action.live && state.connected ? state : snapshotState(action.data, action.live)
    case 'disconnected':
      return { ...state, connected: false }
    case 'notice':
      return { ...state, notice: noticeFor(action.kind, action.text) }
    case 'clear-notice':
      return { ...state, notice: null }
    case 'event':
      return applyEvent(state, action.topic, action.data)
  }
}
