import { Label, ListBox, Select, Switch } from '@heroui/react'
import type {
  AutoConfig, AutoState, FinishReason, Jobs, LeakRecord, LeakState, RefreshResult,
  TaskHistory, TaskState,
} from '../../api'
import type { App, VenueView } from '../../state'
import { mergePlan, useAutoPlan } from '../../state'
import { computeRuns, courtSort, endOptions, startOptions } from '../../lib'
import { BusyButton, Chip, Dot, Empty, Panel, SetupGuide, Stat, ToggleButton, useAction } from '../ui'

/** 任务中心：自动预约配置、检漏控制、VID 状态与调度状态。 */
export function Tasks({ app, venue, notify, onOpenSettings }: {
  app: App
  venue: VenueView
  notify: (kind: 'ok' | 'warn' | 'err', text: string) => void
  onOpenSettings: () => void
}) {
  const { busy, run } = useAction(notify)
  const { venue: gym, jobs, current } = venue
  const plan = useAutoPlan()
  if (!venue.config?.ready || !gym) {
    return <SetupGuide config={venue.config} system={app.system} onOpenSettings={onOpenSettings} />
  }
  // 草稿按场馆保存；其余字段始终取最新的服务端配置。
  const { draft, dirty } = plan.get(current, gym.auto)
  const planValue = mergePlan(gym.auto, draft, dirty)
  const auto = jobs?.auto || { running: false, phase: 'idle', msg: '', applied: [] }
  const leak = jobs?.leak
  // 旧任务已提交停止请求但仍在安全退出：面板显示停止中，并禁止重复启动。
  const stopping = (id: string) => app.jobs.scheduler.tasks
    .some((task) => task.id === id && task.state === 'stopping')
  const autoStopping = stopping(`auto:${current}`)
  const leakStopping = stopping(`watch:${current}`)

  /** 保存指定字段；成功后草稿立即对齐这批值，之后到达的旧配置不会覆盖它。 */
  const save = (values: Partial<AutoConfig>) => run('save', async () => {
    await venue.savePlan(values)
    plan.accepted(current, gym.auto, values)
    return '全自动参数已保存'
  })

  const edit = <K extends keyof AutoConfig>(field: K, value: AutoConfig[K]) => {
    plan.change(current, gym.auto, field, value)
  }

  const toggleAuto = () => run('auto', async () => {
    if (auto.running) return venue.job('auto', false)
    if (!planValue.court_no) return { kind: 'warn' as const, msg: '请先选择一个目标场地' }
    // 启动前保存全部未保存的字段，自动任务读取的是服务端配置。
    if (dirty.size > 0) {
      await venue.savePlan(planValue)
      plan.accepted(current, gym.auto, planValue)
    }
    return venue.job('auto', true)
  })

  return (
    <>
      <Panel
        title="自动预约"
        desc="到点后只发送一次下单请求；错过触发时刻本次取消，不补单"
        actions={<ToggleButton running={auto.running} label="全自动" busy={busy === 'auto'}
          stopping={autoStopping} onPress={() => void toggleAuto()} />}
        contentClassName="flex flex-col gap-4"
      >
        <AutoStatus auto={auto} />
        <div className="flex flex-wrap items-end gap-2">
          <TimeSelect label="开始" value={planValue.slot_start} options={startOptions(gym.rules)}
            onChange={(value) => edit('slot_start', value)} />
          <TimeSelect label="结束" value={planValue.slot_end} options={endOptions(gym.rules, planValue.slot_start)}
            onChange={(value) => edit('slot_end', value)} />
          <div className="flex flex-col gap-1">
            <span className="text-xs font-medium text-muted">触发时刻</span>
            <input
              aria-label="触发时刻"
              className="h-9 w-28 rounded-field border border-separator bg-field px-2 font-mono text-sm"
              value={planValue.save_order_at}
              onChange={(event) => edit('save_order_at', event.target.value)}
            />
          </div>
          <BusyButton size="sm" variant="secondary" busy={busy === 'save'}
            isDisabled={dirty.size === 0} onPress={() => void save(planValue)}>
            {dirty.size > 0 ? `保存参数（${dirty.size}）` : '已保存'}
          </BusyButton>
          <Switch
            isSelected={planValue.daily_restart}
            onChange={(value) => {
              edit('daily_restart', value)
              void save({ ...planValue, daily_restart: value })
            }}
          >
            <Switch.Content>
              <Switch.Control><Switch.Thumb /></Switch.Control>
              <span className="text-sm">跨天自动启动</span>
            </Switch.Content>
          </Switch>
        </div>

        <div className="flex flex-col gap-1.5">
          <Label>目标场地</Label>
          <div className="flex flex-wrap gap-1.5">
            {Object.keys(gym.courts).sort(courtSort).map((no) => (
              <BusyButton key={no} size="sm"
                busy={planValue.court_no === no && busy === 'save'}
                variant={planValue.court_no === no ? 'primary' : 'secondary'}
                onPress={() => {
                  edit('court_no', no)
                  void save({ ...planValue, court_no: no })
                }}>
                {gym.courts[no]}
              </BusyButton>
            ))}
          </div>
        </div>

        {auto.applied.length > 0 && (
          <div className="flex flex-col gap-1 rounded-lg border border-separator p-2 text-xs">
            {auto.applied.map((entry, index) => (
              <span key={`${entry.court}-${index}`} className="flex flex-wrap gap-x-2 text-muted">
                <span className="font-medium text-foreground">{entry.name}</span>
                <span>{entry.result}</span>
                {entry.scheduled_at && <span>触发 {entry.scheduled_at}</span>}
                {entry.sent_at && <span>下单 {entry.sent_at}</span>}
                {entry.elapsed_ms ? <span>{entry.elapsed_ms}ms</span> : null}
                {entry.msg && <span className="w-full">{entry.msg}</span>}
              </span>
            ))}
          </div>
        )}
      </Panel>

      {gym.supports_leak && leak && (
        <Panel
          title="检漏模式"
          desc="一轮并发查询全部配置场地，发现空位立即预约；有有效预约的日期自动跳过"
          actions={<ToggleButton running={leak.running} label="检漏模式" busy={busy === 'leak'}
            stopping={leakStopping}
            onPress={() => void run('leak', () => venue.job('leak', !leak.running))} />}
          contentClassName="flex flex-col gap-3"
        >
          <LeakStatus leak={leak} found={app.leakFound[current]} />
        </Panel>
      )}

      <Scheduler jobs={app.jobs} connected={app.connected} busy={busy} run={run} venue={venue} />

      <CourtStatus venue={gym} results={venue.results} />
    </>
  )
}

/** 任务调度面板：按 Scheduler 快照顺序（优先级降序、同级按注册顺序）展示全部任务。 */
function Scheduler({ jobs, connected, busy, run, venue }: {
  jobs: Jobs
  connected: boolean
  busy: string | null
  run: ReturnType<typeof useAction>['run']
  venue: VenueView
}) {
  const scheduler = jobs.scheduler
  // 直接使用服务端的有序快照，不在这里重新排序。
  const tasks = scheduler.tasks
  const holder = scheduler.holder
  const history = Object.entries(scheduler.history || {}).reverse()
  const vid = jobs.vid

  return (
    <Panel
      title="任务调度"
      desc="同一时刻只有一个任务持有执行权；一次性操作优先级 100，全自动临界阶段 50，检漏模式 10；优先级降序、同级按注册顺序排队"
      contentClassName="flex flex-col gap-4"
    >
      <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
        <Stat label="注册任务" value={tasks.length} />
        <Stat label="持有执行权" value={holder?.name || '空闲'}
          tone={holder ? 'warning' : 'success'}
          hint={holder ? holder.id : '没有任务持有执行权'} />
        <Stat label="等待/暂停"
          value={tasks.filter((task) => task.state === 'ready' || task.state === 'paused').length}
          hint="等待执行与暂停后恢复的任务按调度顺序排队" />
        <Stat label="SSE" value={connected ? '已连接' : '未连接'} tone={connected ? 'success' : 'warning'} />
      </div>

      {tasks.length === 0
        ? <Empty title="暂无注册任务">启动全自动、检漏模式或刷新场地后，任务会出现在这里</Empty>
        : (
          <div className="flex flex-col gap-1.5">
            <span className="text-[11px] text-muted">按调度顺序排列：优先级降序，相同优先级按注册顺序。</span>
            <div className="grid grid-cols-[minmax(0,2.2fr)_minmax(0,1fr)_4.5rem_6.5rem] gap-2 px-2 text-[11px] text-muted">
              <span>任务</span><span>ID</span><span className="text-right">优先级</span><span>状态</span>
            </div>
            {tasks.map((task) => (
              <div key={task.id}
                className={`grid grid-cols-[minmax(0,2.2fr)_minmax(0,1fr)_4.5rem_6.5rem] items-center gap-2 rounded-lg border px-2 py-1.5 text-xs ${
                  task.state === 'executing' ? 'border-warning/50 bg-warning-soft'
                    : task.state === 'handoff' || task.state === 'paused'
                      ? 'border-warning/30' : 'border-separator'}`}>
                <div className="flex min-w-0 flex-col">
                  <span className="truncate font-medium">{task.name}</span>
                  {(task.hint || task.description) && (
                    <span className="truncate text-[11px] text-muted">
                      {[task.hint, task.description].filter(Boolean).join(' · ')}
                    </span>
                  )}
                </div>
                <span className="truncate font-mono text-[11px] text-muted">{task.id}</span>
                <span className="text-right font-mono tabular-nums">{task.priority}</span>
                <TaskStateChip state={task.state} />
              </div>
            ))}
          </div>
        )}

      <div className="flex flex-col gap-1.5 border-t border-separator pt-3">
        <span className="text-xs font-medium">VID 池</span>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <Chip tone={vid.running ? 'success' : 'default'}>{vid.running ? '运行中' : '未运行'}</Chip>
          <span className="text-xs text-muted">队列 <b className="font-semibold text-foreground tabular-nums">{vid.count}</b></span>
          <span className="text-xs text-muted">最近 solve <b className="font-semibold text-foreground tabular-nums">{lastSolve(vid.stats)}</b></span>
          <BusyButton size="sm" variant={vid.running ? 'danger' : 'secondary'}
            busy={busy === 'vid'} onPress={() => void run('vid', () => venue.job('vid', !vid.running))}>
            {vid.running ? '停止 VID' : '启动 VID'}
          </BusyButton>
          <Dot tone="default">VID 池独立运行；启动/停止作为一次性操作参与调度</Dot>
        </div>
      </div>

      <div className="flex flex-col gap-1.5 border-t border-separator pt-3">
        <span className="text-xs font-medium">
          历史任务结果 <span className="text-muted">（最近 {history.length} 条；与上方注册任务分开显示）</span>
        </span>
        {history.length === 0
          ? <span className="text-xs text-muted">暂无已结束任务</span>
          : history.map(([key, value]) => (
            <span key={key} className="flex flex-wrap gap-x-2 rounded-md border border-separator px-2 py-1 text-[11px] text-muted">
              <span className="font-mono text-foreground">{key}</span>
              <HistoryResult entry={value} />
            </span>
          ))}
      </div>
    </Panel>
  )
}

/** 历史结果直接展示后端给出的结束原因，再附用户能核对的业务字段。 */
function HistoryResult({ entry }: { entry: TaskHistory }) {
  const reason = FINISH_REASON[entry.reason] || FINISH_REASON.failed
  return (
    <>
      <span className={reason.className}>{reason.label}</span>
      {entry.error && <span className="text-danger">{entry.error}</span>}
      <HistoryDetail result={entry.result} />
    </>
  )
}

function HistoryDetail({ result }: { result: unknown }) {
  if (result === null || result === undefined) {
    // 被 Operation 时间戳去重的操作没有执行结果。
    return <span className="text-muted">操作已跳过（同一操作已执行过）</span>
  }
  if (typeof result !== 'object') return <span>{String(result)}</span>
  const record = result as Record<string, unknown>
  const text = (key: string) => typeof record[key] === 'string' ? record[key] as string : ''
  return (
    <>
      {text('msg') && <span className="min-w-0 truncate">{text('msg')}</span>}
      {text('order_id') && <span className="font-mono">订单 {text('order_id')}</span>}
      {text('sent_at') && <span className="font-mono">下单 {text('sent_at')}</span>}
    </>
  )
}

const FINISH_REASON: Record<FinishReason, { label: string; className: string }> = {
  success: { label: '成功', className: 'text-success' },
  failed: { label: '失败', className: 'text-danger' },
  skipped: { label: '已跳过', className: 'text-muted' },
  stopped: { label: '已停止', className: 'text-warning' },
  missed: { label: '错过计划时刻', className: 'text-warning' },
}

const TASK_STATE: Record<TaskState, { label: string; tone: 'success' | 'warning' | 'danger' | 'accent' | 'default' }> = {
  executing: { label: '执行中', tone: 'warning' },
  handoff: { label: '交接中', tone: 'warning' },
  ready: { label: '等待执行', tone: 'accent' },
  paused: { label: '已暂停', tone: 'accent' },
  waiting: { label: '尚未到期', tone: 'default' },
  stopping: { label: '停止中', tone: 'danger' },
}

function TaskStateChip({ state }: { state: TaskState }) {
  const item = TASK_STATE[state] || TASK_STATE.waiting
  return <Chip tone={item.tone}>{item.label}</Chip>
}

/** 自动任务阶段的展示名称；critical 表示已进入临界阶段（优先级 50）。 */
const AUTO_PHASE: Record<string, string> = {
  init: '初始化', critical: '临界阶段', fetching_token: '获取 Token', ordering: '下单中',
  waiting: '等待下单', done: '已结束', stopped: '已停止', idle: '未运行',
}

function AutoStatus({ auto }: { auto: AutoState }) {
  const critical = auto.phase === 'critical'
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Chip tone={!auto.running ? 'default' : critical ? 'warning' : 'success'}>
        {auto.running ? (AUTO_PHASE[auto.phase] || auto.phase) : '未运行'}
      </Chip>
      <Dot tone={!auto.running ? 'default' : critical ? 'warning' : 'success'}>
        {auto.msg || '等待启动'}
      </Dot>
    </div>
  )
}

function LeakStatus({ leak, found }: { leak: LeakState; found?: LeakRecord }) {
  // 整轮进度：查询中 = 场地总数 - 已返回；查询结束后保持最后一次整轮结果。
  const querying = Math.max(0, leak.total - leak.done)
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <Chip tone={leak.running ? 'success' : 'default'}>{leak.running ? '运行中' : '已停止'}</Chip>
        <Dot tone={leak.failed ? 'warning' : 'default'}>{leak.msg || '等待启动'}</Dot>
      </div>
      <div className="flex flex-wrap gap-1.5">
        {leak.dates.map((date) => (
          <Chip key={date} tone={date === leak.date ? 'accent' : 'default'}>{date}</Chip>
        ))}
        {leak.dates.length === 0 && <span className="text-xs text-muted">当前没有目标日期</span>}
      </div>
      {leak.running && leak.total === 0 && !leak.failed && (
        <Dot tone="default">本轮到下次查询之间；下一轮会重新统计整轮场地进度</Dot>
      )}
      {leak.total > 0 && (
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
          <span className="font-mono">{leak.date}</span>
          <span className="text-muted">场地总数 <b className="font-semibold text-foreground tabular-nums">{leak.total}</b></span>
          <span className="text-muted">已完成 <b className="font-semibold text-foreground tabular-nums">{leak.done}</b></span>
          <span className="text-muted">查询中 <b className="font-semibold text-foreground tabular-nums">{querying}</b></span>
          <span className="text-muted">成功 <b className="font-semibold text-success tabular-nums">{leak.ok}</b></span>
          <span className="text-muted">失败 <b className={`font-semibold tabular-nums ${leak.failed ? 'text-danger' : 'text-foreground'}`}>{leak.failed}</b></span>
          {querying > 0 && <Chip tone="accent">并发查询中 {leak.done}/{leak.total}</Chip>}
        </div>
      )}
      {found && (
        <div className="flex flex-wrap gap-x-3 gap-y-1 rounded-lg border border-separator p-2 text-xs">
          <span className="font-medium">{found.name}</span>
          <span className="font-mono">{found.date} {found.start}-{found.end}</span>
          <span className="text-muted">发现 {found.found_at || '-'}</span>
          {found.sent_at && <span className="text-muted">下单 {found.sent_at}</span>}
          {found.confirmed_at && <span className="text-muted">确认 {found.confirmed_at}</span>}
          <Chip tone={found.result === 'ok' ? 'success' : found.result === 'pending' ? 'warning' : 'danger'}>
            {found.result}
          </Chip>
          {found.msg && <span className="w-full text-muted">{found.msg}</span>}
        </div>
      )}
    </div>
  )
}

function lastSolve(stats: Array<{ ok?: boolean; total_ms?: number }>) {
  const last = stats.at(-1)
  if (!last) return '-'
  return last.ok ? `${Math.round(last.total_ms || 0)}ms` : '失败'
}

function TimeSelect({ label, value, options, onChange }: {
  label: string
  value: string
  options: string[]
  onChange: (value: string) => void
}) {
  return (
    <Select className="w-28" value={options.includes(value) ? value : null}
      onChange={(next) => next != null && onChange(String(next))}>
      <Label>{label}</Label>
      <Select.Trigger><Select.Value /><Select.Indicator /></Select.Trigger>
      <Select.Popover>
        <ListBox>
          {options.map((option) => (
            <ListBox.Item key={option} id={option} textValue={option}>
              {option}<ListBox.ItemIndicator />
            </ListBox.Item>
          ))}
        </ListBox>
      </Select.Popover>
    </Select>
  )
}


/** 目标日期的场地空闲概览：与场馆预约页共享同一份查询结果。 */
function CourtStatus({ venue, results }: { venue: NonNullable<VenueView['venue']>; results: RefreshResult[] }) {
  return (
    <div className="flex flex-col gap-1.5">
      <span className="text-xs text-muted">目标日期场地空闲（{venue.target_date}）</span>
      <div className="flex flex-wrap gap-1.5">
        {Object.entries(venue.courts).sort(([a], [b]) => courtSort(a, b)).map(([no, name]) => {
          const result = results.find((item) => item.court === no)
          const free = result ? computeRuns(result, venue.rules).length : 0
          return (
            <span key={no} className="flex items-center gap-1.5 rounded-md border border-separator px-2 py-1 text-xs">
              <span className="font-medium">{name}</span>
              <span className={free ? 'text-success' : 'text-muted'}>
                {result ? (free ? `${free} 段可约` : '无空闲') : '未查询'}
              </span>
            </span>
          )
        })}
      </div>
    </div>
  )
}
