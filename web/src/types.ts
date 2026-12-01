export type AutoConfig = {
  slot_start: string
  slot_end: string
  save_order_at: string
  court_no: string
  daily_restart: boolean
}

export type Rules = {
  block: number
  max_minutes: number
  open: [string, string]
}

export type VenueConfig = {
  category: string
  id: string
  name: string
  icon: string
  offset_days: number
  target_date: string
  supports_leak: boolean
  courts: Record<string, string>
  auto: AutoConfig
  rules: Rules
  rules_known: boolean
}

export type Config = {
  order: { token_set: boolean }
  venues: Record<string, VenueConfig>
  venue_order: string[]
  default_venue: string
  error: string
}

export type Applied = {
  court: string
  name: string
  msg: string
  result: string
  scheduled_at?: string
  sent_at?: string
  returned_at?: string
  confirmed_at?: string
  elapsed_ms?: number
}

export type AutoState = {
  running: boolean
  phase: string
  msg: string
  applied: Applied[]
}

export type RefreshState = {
  running: boolean
  date: string
}

export type LeakState = {
  running: boolean
  msg: string
  dates: string[]
  paused: boolean
}

export type VenueJobs = {
  auto: AutoState
  refresh: RefreshState
  leak?: LeakState
}

export type RegisteredTask = {
  id: string
  priority: number
  selected: boolean
}

export type Jobs = {
  venues: Record<string, VenueJobs>
  vid: { running: boolean; count: number; stats: Array<Record<string, unknown>> }
  scheduler: {
    registered: RegisteredTask[]
    selected: string | null
    operation: { owner: string | null; label: string }
    results: Record<string, unknown>
  }
}

export type RefreshResult = {
  venue: string
  gym: string
  date: string
  court: string
  name: string
  ok: boolean
  ts: string
  avail?: Record<string, string>
  blocks?: Array<{
    time: string
    endTime: string
    status: string
    customerName?: string
    type?: string
  }>
  error?: string
}

export type LogEntry = {
  seq: number
  ts: string
  level: string
  msg: string
}

export type Order = {
  id: string
  date: string
  start: string
  end: string
  gym_id: string
  gym: string
  court: string
  court_id: string
}

export type OrdersState = {
  ok: boolean
  msg: string
  orders: Order[]
}

export type OrderState = {
  busy: boolean
  venue?: string
  scope?: string
  court?: string
  name?: string
  date?: string
  start?: string
  end?: string
  phase?: string
}

export type LeakRecord = {
  venue?: string
  found_at?: string
  court: string
  name: string
  date: string
  start: string
  end: string
  sent_at?: string
  returned_at?: string
  confirmed_at?: string
  result: string
  msg?: string
  elapsed_ms?: number
}

export type TokenRefreshOutcome = { ok: boolean; msg: string }

export type DeviceState = {
  status: 'offline' | 'online' | 'refreshing'
  device: string
  token_set: boolean
  issued_at: string
  last_refresh: TokenRefreshOutcome | null
}

export type Snapshot = {
  config: Config
  jobs: Jobs
  courts: RefreshResult[]
  logs: LogEntry[]
  leak_found: Record<string, LeakRecord>
  orders: OrdersState
  order: OrderState
  device: DeviceState
}

export type SseEvent = {
  _seq: number
  _topic: string
  data: unknown
}

export type Store = {
  config: Config | null
  jobs: Jobs
  courts: Record<string, RefreshResult>
  logs: LogEntry[]
  leakFound: Record<string, LeakRecord>
  orders: OrdersState
  order: OrderState
  device: DeviceState | null
  connected: boolean
}
