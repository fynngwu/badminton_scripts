import { useEffect, useRef } from 'react'
import { Button, Input, ScrollShadow } from '@heroui/react'
import type { LogCategory, LogEntry } from '../api'
import { filterLogs, logLevel } from '../lib'
import type { LogLevel } from '../lib'
import { LOG_CATEGORIES, useLogView } from './logView'
import { Dot } from './ui'
import { TerminalIcon } from './icons'

const LEVEL_TEXT: Record<LogLevel, string> = {
  error: 'text-danger',
  warn: 'text-warning',
  info: '',
}

const LEVELS: Array<{ id: LogLevel | 'all'; label: string }> = [
  { id: 'all', label: '全部' },
  { id: 'warn', label: '警告及以上' },
  { id: 'error', label: '仅错误' },
]

const CATEGORY_LABELS: Record<LogCategory, string> = {
  task: '任务',
  credential: '凭证',
  vid: 'VID',
}

const MAX_LINES = 2000

/** 独立的实时日志页面。 */
export function LogPanel({ logs, connected }: { logs: LogEntry[]; connected: boolean }) {
  const [view, setView] = useLogView()
  const box = useRef<HTMLDivElement>(null)
  const shown = filterLogs(logs, view.level, view.q, view.categories).slice(-MAX_LINES)
  const allCategories = view.categories.length === LOG_CATEGORIES.length
  const toggleCategory = (category: LogCategory) => setView({
    categories: view.categories.includes(category)
      ? view.categories.filter((item) => item !== category)
      : [...view.categories, category],
  })
  const counts = logs.reduce<Record<string, number>>((acc, entry) => {
    const level = logLevel(entry)
    acc[level] = (acc[level] || 0) + 1
    return acc
  }, {})

  useEffect(() => {
    if (box.current) box.current.scrollTop = box.current.scrollHeight
  }, [shown.at(-1)?.seq, view.level, view.q])

  return (
    <section
      aria-label="实时日志"
      className="min-w-0 rounded-2xl bg-surface px-4 shadow-surface sm:px-5"
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-3 py-4">
        <div className="flex items-center gap-1.5">
          <TerminalIcon className="size-4" />
          <span className="text-base font-semibold">实时日志</span>
        </div>
        <Dot tone={connected ? 'success' : 'warning'}>
          {connected ? 'SSE 已连接' : 'SSE 断开，正在重连'}
        </Dot>
        <span className="text-xs tabular-nums text-muted">
          {logs.length} 条{counts.error ? ` · ${counts.error} 错误` : ''}{counts.warn ? ` · ${counts.warn} 警告` : ''}
        </span>
        {(
          <div className="ml-auto flex flex-wrap items-center gap-1.5">
            {LEVELS.map((level) => (
              <Button key={level.id} size="sm" className="h-8 px-3 text-xs"
                variant="ghost" aria-pressed={view.level === level.id}
                onPress={() => setView({ level: level.id })}>
                {level.label}
              </Button>
            ))}
            <Input
              className="h-9 w-44 text-sm"
              aria-label="搜索日志"
              value={view.q}
              placeholder="搜索日志内容"
              onChange={(event) => setView({ q: event.target.value })}
            />
          </div>
        )}
      </div>
      <div role="group" aria-label="日志分类" className="flex flex-wrap items-center gap-2 pb-3">
        <Button size="sm" className="h-8 px-3 text-xs"
          variant="ghost" aria-pressed={allCategories}
          onPress={() => setView({ categories: [...LOG_CATEGORIES] })}>
          全部
        </Button>
        {LOG_CATEGORIES.map((category) => (
          <Button key={category} size="sm" className="h-8 px-3 text-xs"
            variant="ghost" aria-pressed={view.categories.includes(category)}
            onPress={() => toggleCategory(category)}>
            {CATEGORY_LABELS[category]}
          </Button>
        ))}
      </div>
      {(
        <ScrollShadow ref={box} className="h-[calc(100dvh-236px)] min-h-56 overflow-auto border-t border-separator py-3 font-mono text-xs leading-6">
          {shown.length === 0 && <span className="text-muted">暂无日志</span>}
          {shown.map((entry) => (
            <div key={entry.seq} className={`whitespace-pre-wrap break-all ${LEVEL_TEXT[logLevel(entry)]}`}>
              <span className="text-muted">{entry.ts}</span>{' '}
              <span className={`rounded bg-surface-secondary px-1 text-[11px] uppercase ${LEVEL_TEXT[logLevel(entry)]}`}>
                {entry.level}
              </span>{' '}
              {entry.msg}
            </div>
          ))}
        </ScrollShadow>
      )}
    </section>
  )
}
