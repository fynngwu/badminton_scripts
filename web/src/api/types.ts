export type AutoConfig = {
  slot_start: string
  slot_end: string
  save_order_at: string
  court_no: string
  daily_restart: boolean
}

/** 检漏规则：星期（0=周一）、场地编号、候选时段与每轮间隔。 */
export type WatchConfig = {
  weekdays: number[]
  courts: string[]
  start: string
  end: string
  duration: number
  interval: number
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
  /** 下一次启动检漏时使用的配置；运行中由 jobs.leak.config 给出冻结值。 */
  watch: WatchConfig
  rules: Rules
  rules_known: boolean
}

export type Config = {
  order: { token_set: boolean }
  venues: Record<string, VenueConfig>
  venue_order: string[]
  default_venue: string
  /** 已加载完整业务配置（用户资料与场馆场地都来自当前凭证账号）。 */
  ready: boolean
  /** 正在查询业务数据并生成配置。 */
  syncing: boolean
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

/** 本次自动任务启动时冻结的计划快照；运行期间不随配置热更新变化。 */
export type AutoPlan = {
  venue: string
  venue_name: string
  date: string
  court_no: string
  court_name: string
  start: string
  end: string
  trigger_at: string
}

export type AutoState = {
  running: boolean
  phase: string
  msg: string
  applied: Applied[]
  /** 已启动过的计划；任务结束后保留到下次启动，从未启动过为 null。 */
  plan: AutoPlan | null
}

export type RefreshState = {
  running: boolean
}

/** 检漏状态：running 为任务是否已注册，scanning 为本轮是否正在查询，其余为本轮进度。 */
export type LeakState = {
  running: boolean
  scanning: boolean
  msg: string
  dates: string[]
  /** 当前查询日期；本轮开始前为空。 */
  date: string
  /** 本次查询的场地总数（来自实际配置）。 */
  total: number
  /** 已返回结果的场地数。 */
  done: number
  ok: number
  failed: number
  /** 本次运行冻结的配置；未运行时为下一次启动将使用的配置。 */
  config: WatchConfig
  /** 距离下一轮的剩余秒数；本轮进行中或无计划时为 0。 */
  next_in: number
}

export type VenueJobs = {
  auto: AutoState
  refresh: RefreshState
  leak?: LeakState
}

/**
 * 当前注册任务的状态：等待到期（优先级 0）/ 已到期排队中（优先级大于 0）/
 * 正在执行（调度器只在任务自然结束后才选择下一个）/ 停止中（执行结束后注销）。
 */
export type TaskState = 'waiting' | 'ready' | 'executing' | 'stopping'

export type RegisteredTask = {
  id: string
  name: string
  /** 实时优先级（调度器实际用于排序的值）。 */
  priority: number
  state: TaskState
  /** 定时任务（如自动退订）的计划执行时刻（Unix 秒）；普通任务为 null。 */
  run_at: number | null
}

export type VidStat = {
  ok?: boolean
  total_ms?: number
  ts?: string
  tid?: number
  imp?: string
  error?: string
}

export type Jobs = {
  venues: Record<string, VenueJobs>
  vid: { running: boolean; count: number; stats: VidStat[] }
  /** tasks 已按优先级降序、同级按注册顺序排好，holder 为正在执行的任务。 */
  scheduler: {
    tasks: RegisteredTask[]
    holder: { id: string; name: string } | null
  }
}

/** 一块场地在某一预约日期的查询结果；status 为平台原始状态码。 */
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
  pending_count?: number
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

/** 下单受理结果；配置未生成时 kind 为 setup，前端提示先获取 Token 与同步配置。 */
export type ReserveOutcome = {
  accepted: boolean
  kind?: string
  label?: string
  msg?: string
}

/** 订单列表查询；配置未生成时 kind 为 setup。 */
export type OrdersOutcome = OrdersState & { kind?: string }

/** 配置初始化的状态：是否需要同步、是否正在同步、上一次失败的原因。 */
export type SystemState = {
  needs_sync: boolean
  setup_error: string
  config_error: string
  ready: boolean
  syncing: boolean
}

export type DeviceState = {
  status: 'offline' | 'online' | 'refreshing'
  device: string
  token_set: boolean
  issued_at: string
  issued_epoch?: number | null
  refresh_epoch?: number | null
  valid?: boolean
  last_refresh: TokenRefreshOutcome | null
  error?: string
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
  system: SystemState
}

export type SseEvent = {
  _seq: number
  _topic: string
  data: unknown
}

/** SSE 订阅的 topic；与 Server 的 EventBus 发布点一一对应。 */
export type Topic =
  | 'jobs' | 'log' | 'refresh.result' | 'refresh.reset' | 'config.updated'
  | 'device.updated' | 'system.updated' | 'order.result' | 'order.state'
  | 'orders.updated' | 'leak.found'

export type ConfigPatch = {
  venue?: string
  watch?: WatchConfig
  offset_days?: number
  token?: string
  slot_start?: string
  slot_end?: string
  save_order_at?: string
  court_no?: string
  daily_restart?: boolean
}

export type ConfigResult = {
  ok: boolean
  msg?: string
  venues?: Record<string, string>
}

export type JobResult = {
  ok: boolean
  msg?: string
  started?: boolean
  count?: number
}

export type OrderResult = {
  ok: boolean
  msg?: string
}

/** 前端共享状态：由 snapshot 整体建立，之后只由 SSE 事件更新。 */
export type Store = {
  config: Config | null
  jobs: Jobs
  courts: Record<string, RefreshResult>
  logs: LogEntry[]
  leakFound: Record<string, LeakRecord>
  orders: OrdersState
  order: OrderState
  device: DeviceState | null
  system: SystemState
  connected: boolean
}
