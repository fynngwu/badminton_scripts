import { Label, ListBox, Select, Switch } from '@heroui/react'
import type { AutoConfig, AutoState } from '../../api'
import type { VenueView } from '../../state'
import { mergePlan, useAutoPlan } from '../../state'
import { courtSort, endOptions, startOptions } from '../../lib'
import { BusyButton, Chip, Dot, Panel, ToggleButton, useAction } from '../ui'

const AUTO_PHASE: Record<string, string> = {
  init: '初始化', critical: '临界阶段', fetching_token: '获取 Token', ordering: '下单中',
  waiting: '等待下单', done: '已结束', stopped: '已停止', idle: '未运行',
}

/** 自动预约：参数草稿、保存、启停与本次预约结果。 */
export function AutoPanel({ venue, notify }: {
  venue: VenueView
  notify: (kind: 'ok' | 'warn' | 'err', text: string) => void
}) {
  const { busy, run } = useAction(notify)
  const { current } = venue
  const gym = venue.venue!
  const plan = useAutoPlan()
  // 草稿按场馆保存；其余字段始终取最新的服务端配置。
  const { draft, dirty } = plan.get(current, gym.auto)
  const planValue = mergePlan(gym.auto, draft, dirty)
  const auto = venue.jobs?.auto || { running: false, phase: 'idle', msg: '', applied: [], plan: null }
  // 旧任务已提交停止请求但仍在安全退出：面板显示停止中，并禁止重复启动。
  const stopping = stoppingTask(venue, `auto:${current}`)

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
    <Panel
      title="自动预约"
      desc="到点后只发送一次下单请求；错过触发时刻本次取消，不补单"
      actions={<ToggleButton running={auto.running} label="全自动" busy={busy === 'auto'}
        stopping={stopping} onPress={() => void toggleAuto()} />}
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
  )
}

/** 本场馆的任务已提交停止请求但仍在安全退出。 */
export function stoppingTask(venue: VenueView, id: string): boolean {
  return venue.stopping.includes(id)
}

/** 自动任务阶段的展示名称；critical 表示已进入临界阶段（优先级 50）。 */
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
