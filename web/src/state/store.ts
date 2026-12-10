import type { RefreshResult, Snapshot, Store } from '../api'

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
  | { type: 'update'; data: Partial<Snapshot> }
  | { type: 'order-result'; data: OrderNotice }
  | { type: 'disconnected' }
  | { type: 'notice'; kind: NoticeKind; text: string }
  | { type: 'clear-notice' }

export type AppStore = Store & { notice: Notice | null }

export const initialStore: AppStore = {
  config: null,
  jobs: {
    venues: {}, vid: { running: false, count: 0, stats: [] },
    scheduler: { tasks: [], holder: null },
  },
  courts: {},
  logs: [],
  leakFound: {},
  orders: { ok: false, msg: '尚未查询', orders: [] },
  order: { busy: false },
  device: null,
  system: { needs_sync: false, setup_error: '', ready: false, syncing: false },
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
    case 'order-result':
      return { ...state, notice: orderNotice(action.data) }
    case 'update': {
      const { courts, logs, leak_found, ...sections } = action.data
      return {
        ...state, ...sections,
        courts: courts ? courtIndex(courts) : state.courts,
        logs: logs ? [...state.logs, ...logs].slice(-2000) : state.logs,
        leakFound: leak_found ?? state.leakFound,
      }
    }
  }
}
