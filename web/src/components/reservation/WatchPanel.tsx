import type { LeakRecord, LeakState } from '../../api'
import type { VenueView } from '../../state'
import { Chip, Dot, Panel, ToggleButton, useAction } from '../ui'
import { stoppingTask } from './AutoPanel'

const IN_PROGRESS = /正在(自动)?预约/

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

  const status = leakStatus(leak, venue.leakFound)
  const stopping = stoppingTask(venue, `watch:${venue.current}`)

  return (
    <Panel
      title="检漏模式"
      desc="一轮并发查询全部配置场地，发现空位立即预约；有有效预约的日期自动跳过"
      actions={
        <ToggleButton
          running={leak.running}
          label="检漏"
          busy={busy === 'leak'}
          stopping={stopping}
          onPress={() => void run('leak', () => venue.job('leak', !leak.running))}
        />
      }
      contentClassName="flex flex-col gap-3"
    >
      <div className="flex flex-wrap items-center gap-2">
        <Chip tone={status.tone}>{status.text}</Chip>
        <Dot tone={leak.failed ? 'warning' : 'default'}>{leak.msg || '等待启动'}</Dot>
      </div>
      <LeakProgress leak={leak} />
      <LeakFound found={venue.leakFound} />
    </Panel>
  )
}

/** 本轮进度：查询过程中场地数随结果返回增长，结束时保留最后一次整轮结果。 */
function LeakProgress({ leak }: { leak: LeakState }) {
  const querying = leak.scanning ? Math.max(0, leak.total - leak.done) : 0
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex flex-wrap gap-1.5">
        {leak.dates.map((date) => (
          <Chip key={date} tone={date === leak.date ? 'accent' : 'default'}>{date}</Chip>
        ))}
        {leak.dates.length === 0 && <span className="text-xs text-muted">当前没有目标日期</span>}
        {leak.running && leak.next_in > 0 && (
          <span className="text-xs text-muted">
            每轮间隔 <b className="font-semibold text-foreground tabular-nums">{leak.interval}s</b>
            {' · '}下一轮 <b className="font-semibold text-foreground tabular-nums">{leak.next_in}s</b>
          </span>
        )}
      </div>
      {leak.total > 0 && (
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
          <span className="font-mono">{leak.date}</span>
          <span className="text-muted">场地总数 <b className="font-semibold text-foreground tabular-nums">{leak.total}</b></span>
          <span className="text-muted">已完成 <b className="font-semibold text-foreground tabular-nums">{leak.done}</b></span>
          {querying > 0 && <span className="text-muted">查询中 <b className="font-semibold text-foreground tabular-nums">{querying}</b></span>}
          <span className="text-muted">成功 <b className="font-semibold text-success tabular-nums">{leak.ok}</b></span>
          <span className="text-muted">失败 <b className={`font-semibold tabular-nums ${leak.failed ? 'text-danger' : 'text-foreground'}`}>{leak.failed}</b></span>
        </div>
      )}
    </div>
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
