import { useEffect, useMemo, useState } from 'react'
import { api } from '../api'
import { courtSort } from '../lib'
import type { App } from './app'

const VIEW_KEY = 'court-view-venue'

const JOB_LABEL: Record<string, string> = { auto: '全自动', refresh: '场地刷新', leak: '检漏模式' }

/** VID 池属于设备而非场馆：启停作为一次性操作参与调度，由设备管理调用。 */
export async function vid(running: boolean) {
  const result = await api.job('vid', { running })
  if (!result.ok) throw new Error(result.msg || '操作失败')
  return result.started ? 'VID 已启动' : 'VID 已停止'
}

/** 页面当前显示的场馆；选择只保存在本浏览器会话，服务端不保存。 */
export function useVenueView(app: App) {
  const [current, setCurrent] = useState(() => sessionStorage.getItem(VIEW_KEY) || '')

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
  const date = venue?.target_date || ''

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

  const changeOffset = async (offset: number) => {
    const result = await patch({ venue: current, offset_days: offset })
    return `日期已切换：${result.venues?.[current] || ''}`
  }

  /** 目标日期在「今天 / 明天 / 后天」之间循环。 */
  const shiftOffset = async () => {
    const result = await patch({ venue: current, offset_days: ((venue?.offset_days ?? 0) + 1) % 3 })
    return `日期已切换：${result.venues?.[current] || ''}`
  }

  const savePlan = (draft: Record<string, unknown>) => patch({ venue: current, ...draft })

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
    current, venue, date, jobs: venue ? app.jobs.venues[current] : undefined,
    results, stopping, leakFound: app.leakFound[current], background, config,
    select, patch, changeOffset, shiftOffset, savePlan, job, reserve,
  }
}

export type VenueView = ReturnType<typeof useVenueView>
