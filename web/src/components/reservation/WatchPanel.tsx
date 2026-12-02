import { useMemo, useState } from 'react'
import type { LeakRecord, LeakState, WatchConfig } from '../../api'
import type { VenueView } from '../../state'
import { courtSort, startOptions } from '../../lib'
import { BusyButton, Chip, Dot, Panel, useAction } from '../ui'
import { stoppingTask } from './AutoPanel'

const IN_PROGRESS = /正在(自动)?预约/

const WEEKDAYS = ['一', '二', '三', '四', '五', '六', '日']

type Tone = 'success' | 'warning' | 'accent' | 'default'

/** 当前阶段的一句话说明：本轮进度优先，其次看预约结果与任务是否注册。 */
function leakStatus(leak: LeakState, found: LeakRecord | undefined): { text: string; tone: Tone } {
  if (leak.scanning) {
    return leak.total > 0
      ? { text: `正在查询 ${leak.done}/${leak.total}`, tone: 'accent' }
      : { text: '正在核对订单', tone: 'accent' }
  }
  if (IN_PROGRESS.test(leak.msg)) return { text: '正在预约', tone: 'warning' }
  if (!leak.running) return { text: '未启动', tone: 'default' }
  if (found?.result === 'ok') return { text: '预约成功', tone: 'success' }
  return { text: '等待下一轮', tone: 'default' }
}

/** 检漏模式：所有场馆都显示本面板，能否启动由 supports_leak 决定。 */
export function WatchPanel({ venue, notify }: {
  venue: VenueView
  notify: (kind: 'ok' | 'warn' | 'err', text: string) => void
}) {
  const { busy, run } = useAction(notify)
  const supported = !!venue.venue?.supports_leak
  const leak = venue.jobs?.leak

  if (!supported) {
    return (
      <Panel title="检漏模式" contentClassName="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <Chip tone="default">暂不支持</Chip>
          <Dot tone="default">当前场馆暂不支持检漏</Dot>
        </div>
      </Panel>
    )
  }
  if (!leak) {
    // 已支持检漏但 jobs 快照尚未到达：给出等待状态，不隐藏整个面板。
    return (
      <Panel title="检漏模式" contentClassName="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <Chip tone="accent">状态同步中</Chip>
          <Dot tone="default">正在读取检漏状态，请稍候</Dot>
        </div>
      </Panel>
    )
  }

  const stopping = stoppingTask(venue, `watch:${venue.current}`)
  const stop = () => run('leak', () => venue.job('leak', false))
  const launch = (config: WatchConfig) => run('leak', async () => {
    await venue.saveWatch(config)
    return venue.job('leak', true)
  })

  return (
    <Panel
      title="检漏模式"
      desc={leak.running
        ? '本轮按启动时冻结的规则查询；修改规则请先停止检漏'
        : '按所选星期与场地周期查询，发现可约时段立即下单'}
      actions={leak.running && (
        <BusyButton size="sm" variant="danger" busy={busy === 'leak'} isDisabled={stopping}
          onPress={() => void stop()}>
          {stopping ? '停止中' : '停止检漏'}
        </BusyButton>
      )}
      contentClassName="flex flex-col gap-3"
    >
      {leak.running
        ? <RunningWatch venue={venue} leak={leak} />
        : <WatchEditor key={venue.current} venue={venue} busy={busy === 'leak'}
            stopping={stopping} onLaunch={launch} />}
    </Panel>
  )
}

/** 未启动：编辑检漏规则，点击「启动检漏」时保存并冻结。 */
function WatchEditor({ venue, busy, stopping, onLaunch }: {
  venue: VenueView
  busy: boolean
  stopping: boolean
  onLaunch: (config: WatchConfig) => void
}) {
  const gym = venue.venue!
  const [watch, setWatch] = useState<WatchConfig>(gym.watch)
  const courts = Object.keys(gym.courts).sort(courtSort)
  const toggle = (field: 'weekdays' | 'courts', value: number | string) =>
    setWatch((current) => {
      const list = current[field] as Array<number | string>
      const next = list.includes(value) ? list.filter((item) => item !== value) : [...list, value]
      return { ...current, [field]: [...next].sort() } as WatchConfig
    })
  const edit = (field: keyof WatchConfig, value: WatchConfig[keyof WatchConfig]) =>
    setWatch((current) => ({ ...current, [field]: value }))

  return (
    <>
      <Field label="目标星期">
        {WEEKDAYS.map((name, day) => (
          <BusyButton key={day} size="sm"
            variant={watch.weekdays.includes(day) ? 'primary' : 'secondary'}
            onPress={() => toggle('weekdays', day)}>
            周{name}
          </BusyButton>
        ))}
      </Field>
      <Field label="场地" extra={
        <span className="flex gap-1.5">
          <button type="button" className="text-xs text-muted hover:text-foreground"
            onClick={() => edit('courts', courts)}>全选</button>
          <button type="button" className="text-xs text-muted hover:text-foreground"
            onClick={() => edit('courts', [])}>清空</button>
        </span>
      }>
        {courts.map((no) => (
          <BusyButton key={no} size="sm"
            variant={watch.courts.includes(no) ? 'primary' : 'secondary'}
            onPress={() => toggle('courts', no)}>
            {gym.courts[no]}
          </BusyButton>
        ))}
      </Field>
      <div className="flex flex-wrap items-end gap-2">
        <TimeSelect label="最早开始" value={watch.start} onChange={(v) => edit('start', v)}
          options={startOptions(gym.rules)} />
        <TimeSelect label="最晚开始" value={watch.end} onChange={(v) => edit('end', v)}
          options={startOptions(gym.rules)} />
        <NumberField label="预约时长（分钟）" value={watch.duration} min={gym.rules.block}
          step={gym.rules.block} max={gym.rules.max_minutes}
          onChange={(v) => edit('duration', v)} />
        <NumberField label="每轮间隔（秒）" value={watch.interval} min={10} step={1}
          onChange={(v) => edit('interval', v)} />
        <BusyButton size="sm" variant="primary" busy={busy} isDisabled={stopping}
          onPress={() => onLaunch(watch)}>
          {stopping ? '停止中' : '启动检漏'}
        </BusyButton>
      </div>
    </>
  )
}

/** 运行期间：只展示任务冻结的配置与实际进度，不提供编辑。 */
function RunningWatch({ venue, leak }: { venue: VenueView; leak: LeakState }) {
  const found = venue.leakFound
  const status = leakStatus(leak, found)
  const config = leak.config
  const querying = leak.scanning ? Math.max(0, leak.total - leak.done) : 0
  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <Chip tone={status.tone}>{status.text}</Chip>
        <Dot tone={leak.failed ? 'warning' : 'default'}>{leak.msg || '等待检查'}</Dot>
        <Chip tone="warning">本次规则已冻结</Chip>
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted">
        <span>星期 {config.weekdays.map((day) => `周${WEEKDAYS[day]}`).join('')}</span>
        <span>场地 {config.courts.map((no) => venue.venue?.courts[no] || no).join(' ')}</span>
        <span className="font-mono">{config.start}–{config.end} 起 · {config.duration} 分钟</span>
        <span>间隔 <b className="font-semibold text-foreground tabular-nums">{config.interval}s</b></span>
        {leak.next_in > 0 && (
          <span>下一轮 <b className="font-semibold text-foreground tabular-nums">{leak.next_in}s</b></span>
        )}
      </div>
      <div className="flex flex-wrap gap-1.5">
        {leak.dates.map((date) => (
          <Chip key={date} tone={date === leak.date ? 'accent' : 'default'}>{date}</Chip>
        ))}
        {leak.dates.length === 0 && <span className="text-xs text-muted">当前没有目标日期</span>}
      </div>
      {leak.total > 0 && (
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
          <span className="font-mono">{leak.date}</span>
          <span className="text-muted">并发查询 <b className="font-semibold text-foreground tabular-nums">{leak.done}/{leak.total}</b></span>
          {querying > 0 && <span className="text-muted">查询中 <b className="font-semibold text-foreground tabular-nums">{querying}</b></span>}
          <span className="text-muted">成功 <b className="font-semibold text-success tabular-nums">{leak.ok}</b></span>
          <span className="text-muted">失败 <b className={`font-semibold tabular-nums ${leak.failed ? 'text-danger' : 'text-foreground'}`}>{leak.failed}</b></span>
        </div>
      )}
      <LeakFound found={found} />
    </>
  )
}

function LeakFound({ found }: { found?: LeakRecord }) {
  if (!found) return null
  return (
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
  )
}

function Field({ label, extra, children }: {
  label: string
  extra?: React.ReactNode
  children: React.ReactNode
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-center gap-2">
        <span className="text-xs font-medium text-muted">{label}</span>
        {extra && <span className="ml-auto">{extra}</span>}
      </div>
      <div className="flex flex-wrap gap-1.5">{children}</div>
    </div>
  )
}

function TimeSelect({ label, value, options, onChange }: {
  label: string
  value: string
  options: string[]
  onChange: (value: string) => void
}) {
  const choices = useMemo(() => (options.includes(value) ? options : [value, ...options]), [options, value])
  return (
    <label className="flex flex-col gap-1 text-xs text-muted">
      {label}
      <select className="h-8 rounded-field border border-separator bg-field px-2 text-sm text-foreground"
        value={value} onChange={(event) => onChange(event.target.value)}>
        {choices.map((option) => <option key={option} value={option}>{option}</option>)}
      </select>
    </label>
  )
}

function NumberField({ label, value, min, step, max, onChange }: {
  label: string
  value: number
  min: number
  step: number
  max?: number
  onChange: (value: number) => void
}) {
  return (
    <label className="flex flex-col gap-1 text-xs text-muted">
      {label}
      <input type="number" min={min} max={max} step={step} value={value}
        className="h-8 w-24 rounded-field border border-separator bg-field px-2 font-mono text-sm text-foreground"
        onChange={(event) => onChange(Number(event.target.value))} />
    </label>
  )
}
