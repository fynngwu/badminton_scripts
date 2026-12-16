import { useState } from 'react'
import type { LogCategory } from '../api'
import type { LogLevel } from '../lib'

export const LOG_CATEGORIES: LogCategory[] = ['task', 'credential', 'vid']
const STORAGE_KEY = 'court-log-categories'

function readCategories(): LogCategory[] {
  try {
    const stored = JSON.parse(localStorage.getItem(STORAGE_KEY) || 'null')
    if (Array.isArray(stored)) {
      return LOG_CATEGORIES.filter((category) => stored.includes(category))
    }
  } catch {
    // 忽略损坏的本地记录
  }
  return [...LOG_CATEGORIES]
}

export type LogView = {
  open: boolean
  level: LogLevel | 'all'
  q: string
  categories: LogCategory[]
}

/** 日志面板的折叠状态、级别、关键字与分类；跨页面切换时保持不变。 */
export function useLogView() {
  const [view, setView] = useState<LogView>(() => ({
    open: false, level: 'all', q: '', categories: readCategories(),
  }))
  const update = (patch: Partial<LogView>) => setView((current) => {
    const next = { ...current, ...patch }
    if (patch.categories) localStorage.setItem(STORAGE_KEY, JSON.stringify(next.categories))
    return next
  })
  return [view, update] as const
}
