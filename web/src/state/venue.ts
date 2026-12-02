import { useEffect, useMemo, useState } from 'react'
import { api } from '../api'
import { courtSort } from '../lib'
import type { WatchConfig } from '../api'
import type { App } from './app'

const VIEW_KEY = 'court-view-venue'
const DATE_KEY = 'court-view-dates'

const JOB_LABEL: Record<string, string> = { auto: '全自动', refresh: '场地刷新', leak: '检漏模式' }

/** VID 池属于设备而非场馆：启停作为一次性操作参与调度，由设备管理调用。 */
export async function vid(running: boolean) {
  const result = await api.job('vid', { running })
  if (!result.ok) throw new Error(result.msg || '操作失败')
  return result.started ? 'VID 已启动' : 'VID 已停止'
}

/** 相对今天的日期偏移（0 今天 / 1 明天 / 2 后天）对应的日期。 */
export function dateOfOffset(offset: number): string {
  const date = new Date()
  date.setDate(date.getDate() + offset)
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

function readDates(): Record<string, number> {
  try {
    return JSON.parse(sessionStorage.getItem(DATE_KEY) || '{}')
  } catch {
    return {}
  }
}

/** 页面当前显示的场馆与浏览日期；两者都只保存在本浏览器会话，服务端不保存。 */
export function useVenueView(app: App) {
  const [current, setCurrent] = useState(() => sessionStorage.getItem(VIEW_KEY) || '')
  const [dates, setDates] = useState<Record<string, number>>(readDates)

  useEffect(() => {
    const config = app.config
    if (!config) return
    if (config.venues[current]) return
    const fallback = config.venues[config.default_venue]
      ? config.default_venue
      : config.venue_order[0] || ''
    if (fallback) {
      setCurrent(fallback)
      sessionStorage.setItem(VIEW_KEY, fallback)
    }
  }, [app.config, current])

  const config = app.config
  const venue = config?.venues[current] || null
  // 浏览日期仅供刷新场地与手动预约；未浏览过该场馆时取自动任务配置的偏移。
  const offset = dates[current] ?? venue?.offset_days ?? 0
  const date = venue ? dateOfOffset(offset) : ''

  const results = useMemo(() => Object.values(app.courts)
    .filter((result) => result.venue === current && result.date === date)
    .sort((a, b) => courtSort(a.court, b.court)),
  [app.courts, current, date])

  /** 已提交停止请求、仍在安全退出的任务：按钮显示停止中。 */
  const stopping = useMemo(() => app.jobs.scheduler.tasks
    .filter((task) => task.state === 'stopping')
    .map((task) => task.id), [app.jobs])

  /** 其他场馆仍在运行的任务，用于在切换场馆时提醒。 */
  const background = useMemo(() => {
    if (!config) return ''
    const running: string[] = []
    for (const [key, group] of Object.entries(app.jobs.venues)) {
      if (key === current) continue
      const labels = (['auto', 'refresh', 'leak'] as const)
        .filter((name) => group[name]?.running)
        .map((name) => ({ auto: '全自动', refresh: '刷新场地', leak: '检漏模式' })[name])
      if (labels.length) running.push(`${config.venues[key]?.name || key}：${labels.join(' / ')} 运行中`)
    }
    return running.length ? `后台仍在运行 → ${running.join('；')}` : ''
  }, [config, current, app.jobs])

  const select = (key: string) => {
    setCurrent(key)
    sessionStorage.setItem(VIEW_KEY, key)
  }

  const patch = async (body: Record<string, unknown>) => {
    const result = await api.patchConfig(body)
    if (!result.ok) throw new Error(result.msg || '配置保存失败')
    return result
  }

  /** 切换浏览日期只改本地状态，不写 offset_days，不影响自动任务的目标日期。 */
  const changeDate = (next: number) => {
    setDates((value) => {
      const updated = { ...value, [current]: next }
      sessionStorage.setItem(DATE_KEY, JSON.stringify(updated))
      return updated
    })
  }

  const savePlan = (draft: Record<string, unknown>) => patch({ venue: current, ...draft })

  /** 保存检漏规则；校验与 config.toml 一致，失败时抛出后端给出的原因。 */
  const saveWatch = async (watch: WatchConfig) => {
    await patch({ venue: current, watch })
  }

  const job = async (name: string, running: boolean) => {
    if (name === 'vid') return vid(running)
    const result = await api.job(name, { venue: current, running, ...(name === 'refresh' ? { date } : {}) })
    if (!result.ok) throw new Error(result.msg || '操作失败')
    return `${JOB_LABEL[name] || name} 已${running ? '启动' : '停止'}`
  }

  const reserve = async (court: string, start: string, end: string) => {
    const outcome = await api.reserve({ venue: current, court_no: court, start, end, date })
    if (outcome.accepted) return { kind: 'ok' as const, msg: `提交中：${court} ${start}-${end}` }
    return {
      kind: 'warn' as const,
      msg: [outcome.label, outcome.msg].filter(Boolean).join(' · ') || '无法提交',
    }
  }

  return {
    current, venue, date, offset, jobs: venue ? app.jobs.venues[current] : undefined,
    results, stopping, leakFound: app.leakFound[current], background, config,
    select, patch, changeDate, savePlan, saveWatch, job, reserve,
  }
}

export type VenueView = ReturnType<typeof useVenueView>
