import { useState } from 'react'
import { Label, ListBox, Select, Switch } from '@heroui/react'
import type { AutoConfig, AutoPlan, AutoState } from '../../api'
import type { VenueView } from '../../state'
import { dateOfOffset } from '../../state'
import { courtSort, endOptions, startOptions } from '../../lib'
import { BusyButton, Chip, Dot, Panel, useAction } from '../ui'

const AUTO_PHASE: Record<string, string> = {
  init: '初始化', critical: '临界阶段', fetching_token: '获取 Token', ordering: '下单中',
  waiting: '等待下单', done: '已结束', stopped: '已停止', idle: '未运行',
}

const OFFSETS = [0, 1, 2]

/**
 * 自动预约：未启动时编辑下一次启动的配置，运行期间只展示冻结的 AutoPlan。
 *
 * 启动时先保存本次配置，后端据此生成 AutoPlan 并注册 AutoTask；运行期间隐藏全部
 * 可编辑项，避免热更新后的配置或浏览日期改变正在执行任务的显示。
 */
export function AutoPanel({ venue, notify }: {
  venue: VenueView
  notify: (kind: 'ok' | 'warn' | 'err', text: string) => void
}) {
  const { busy, run } = useAction(notify)
  const { current } = venue
  const gym = venue.venue!
  const auto = venue.jobs?.auto || { running: false, phase: 'idle', msg: '', applied: [], plan: null }
  // 旧任务已提交停止请求但仍在安全退出：面板显示停止中，并禁止重复启动。
  const stopping = stoppingTask(venue, `auto:${current}`)

  const toggleAuto = (plan: AutoConfig, offset: number) => run('auto', async () => {
    if (auto.running) return venue.job('auto', false)
    if (!plan.court_no) return { kind: 'warn' as const, msg: '请先选择一个目标场地' }
    // 启动前保存本次配置（含目标日期偏移），后端从当前配置生成 AutoPlan。
    await venue.savePlan({ ...plan, offset_days: offset })
    return venue.job('auto', true)
  })

  return (
    <Panel
      title="自动预约"
      desc="到点后只发送一次下单请求；错过触发时刻本次取消，不补单"
      actions={<AutoStatus auto={auto} stopping={stopping} />}
      contentClassName="flex flex-col gap-4"
    >
      {/* 编辑器以场馆为 key：切换场馆时按该场馆的配置重新初始化。 */}
      {auto.running && auto.plan
        ? <RunningPlan plan={auto.plan} busy={busy === 'auto'} stopping={stopping}
            onStop={() => void toggleAuto(gym.auto, gym.offset_days)} />
        : <AutoConfigEditor key={current} venue={venue} auto={auto} busy={busy === 'auto'}
            stopping={stopping} onLaunch={(plan, offset) => void toggleAuto(plan, offset)} />}
      <AutoResults auto={auto} />
    </Panel>
  )
}

/** 未启动：编辑下一次启动的配置，点击「启动全自动」时保存并冻结。 */
function AutoConfigEditor({ venue, auto, busy, stopping, onLaunch }: {
  venue: VenueView
  auto: AutoState
  busy: boolean
  stopping: boolean
  onLaunch: (plan: AutoConfig, offset: number) => void
}) {
  const gym = venue.venue!
  const [plan, setPlan] = useState<AutoConfig>(gym.auto)
  const [autoOffset, setAutoOffset] = useState(gym.offset_days)
  const edit = <K extends keyof AutoConfig>(field: K, value: AutoConfig[K]) =>
    setPlan((draft) => ({ ...draft, [field]: value }))

  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-medium text-muted">目标预约日期</span>
        <div className="flex gap-1.5">
          {OFFSETS.map((offset) => (
            <BusyButton key={offset} size="sm"
              variant={autoOffset === offset ? 'primary' : 'secondary'}
              onPress={() => setAutoOffset(offset)}>
              {['今天', '明天', '后天'][offset]}
            </BusyButton>
          ))}
        </div>
        <span className="font-mono text-xs text-muted">{dateOfOffset(autoOffset)}</span>
      </div>

      <div className="flex flex-wrap items-end gap-2">
        <TimeSelect label="开始" value={plan.slot_start} options={startOptions(gym.rules)}
          onChange={(value) => edit('slot_start', value)} />
        <TimeSelect label="结束" value={plan.slot_end} options={endOptions(gym.rules, plan.slot_start)}
          onChange={(value) => edit('slot_end', value)} />
        <div className="flex flex-col gap-1">
          <span className="text-xs font-medium text-muted">触发时刻</span>
          <input aria-label="触发时刻"
            className="h-9 w-28 rounded-field border border-separator bg-field px-2 font-mono text-sm"
            value={plan.save_order_at}
            onChange={(event) => edit('save_order_at', event.target.value)} />
        </div>
        <Switch isSelected={plan.daily_restart}
          onChange={(value) => edit('daily_restart', value)}>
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
              variant={plan.court_no === no ? 'primary' : 'secondary'}
              onPress={() => edit('court_no', no)}>
              {gym.courts[no]}
            </BusyButton>
          ))}
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2">
        <BusyButton size="sm" variant="primary" busy={busy} isDisabled={stopping}
          onPress={() => onLaunch(plan, autoOffset)}>
          {stopping ? '停止中' : '启动全自动'}
        </BusyButton>
        {!plan.court_no && <Dot tone="warning">请先选择目标场地</Dot>}
        {auto.plan && !auto.running && <Dot tone="default">上次计划见下方结果</Dot>}
      </div>
    </>
  )
}

/** 运行期间：只展示后端返回的 AutoPlan，不读配置、不读浏览日期。 */
function RunningPlan({ plan, busy, stopping, onStop }: {
  plan: AutoPlan
  busy: boolean
  stopping: boolean
  onStop: () => void
}) {
  return (
    <div className="flex flex-col gap-3 rounded-lg border border-accent/40 bg-accent-soft p-3">
      <div className="flex flex-wrap items-center gap-2">
        <Chip tone="warning">本次计划已锁定</Chip>
        <Dot tone="default">如需修改配置，先停止再重新启动</Dot>
      </div>
      <div className="flex flex-col gap-0.5">
        <span className="font-mono text-2xl font-semibold tabular-nums text-foreground">
          {plan.date}
        </span>
        <span className="font-mono text-xl font-semibold tabular-nums text-success">
          {plan.start}-{plan.end}
        </span>
      </div>
      <div className="flex flex-wrap gap-x-5 gap-y-1 text-xs text-muted">
        <span>场馆 <b className="font-semibold text-foreground">{plan.venue_name}</b></span>
        <span>目标场地 <b className="font-semibold text-foreground">{plan.court_name}</b></span>
        <span>下单触发 <b className="font-mono font-semibold text-foreground">{plan.trigger_at}</b></span>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <BusyButton size="sm" variant="danger" busy={busy} isDisabled={stopping} onPress={onStop}>
          {stopping ? '停止中' : '停止全自动'}
        </BusyButton>
      </div>
    </div>
  )
}

/** 本场馆的任务已提交停止请求但仍在安全退出。 */
export function stoppingTask(venue: VenueView, id: string): boolean {
  return venue.stopping.includes(id)
}

/** 自动任务阶段的展示名称；critical 表示已进入临界阶段（优先级 50）。 */
function AutoStatus({ auto, stopping }: { auto: AutoState; stopping: boolean }) {
  const critical = auto.phase === 'critical'
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Chip tone={stopping ? 'warning' : !auto.running ? 'default' : critical ? 'warning' : 'success'}>
        {stopping ? '停止中' : auto.running ? (AUTO_PHASE[auto.phase] || auto.phase) : '未运行'}
      </Chip>
      <Dot tone={!auto.running ? 'default' : critical ? 'warning' : 'success'}>
        {auto.msg || '等待启动'}
      </Dot>
    </div>
  )
}

/** 本次（或最近一次）任务的预约结果，与上方计划对应。 */
function AutoResults({ auto }: { auto: AutoState }) {
  if (auto.applied.length === 0) return null
  return (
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
  )
}

export function TimeSelect({ label, value, options, onChange }: {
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
