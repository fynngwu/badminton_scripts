import type { LeakRecord, LeakState } from '../../api'
import type { VenueView } from '../../state'
import { Chip, Dot, Panel, ToggleButton, useAction } from '../ui'
import { stoppingTask } from './AutoPanel'

const IN_PROGRESS = /正在(自动)?预约/

/** 当前阶段的一句话说明：本轮进度优先，其次看预约结果与任务是否注册。 */
function leakStatus(leak: LeakState, found: LeakRecord | undefined):
{ text: string; tone: 'success' | 'warning' | 'accent' | 'default' } {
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

/** 检漏模式：启停、运行状态、本轮查询进度与预约结果。 */
export function WatchPanel({ venue, notify }: {
  venue: VenueView
  notify: (kind: 'ok' | 'warn' | 'err', text: string) => void
}) {
  const { busy, run } = useAction(notify)
  const leak = venue.jobs?.leak
  if (!leak) return null
  const status = leakStatus(leak, venue.leakFound)

  return (
    <Panel
      title="检漏模式"
      desc="一轮并发查询全部配置场地，发现空位立即预约；有有效预约的日期自动跳过"
      actions={<ToggleButton running={leak.running} label="检漏模式" busy={busy === 'leak'}
        stopping={stoppingTask(venue, `watch:${venue.current}`)}
        onPress={() => void run('leak', () => venue.job('leak', !leak.running))} />}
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
