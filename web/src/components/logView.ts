import { useState } from 'react'
import type { LogLevel } from '../lib'

export type LogView = {
  open: boolean
  level: LogLevel | 'all'
  q: string
}

/** 日志面板的折叠状态、级别与关键字；跨页面切换时保持不变。 */
export function useLogView() {
  const [view, setView] = useState<LogView>({ open: false, level: 'all', q: '' })
  const update = (patch: Partial<LogView>) => setView((current) => ({ ...current, ...patch }))
  return [view, update] as const
}
