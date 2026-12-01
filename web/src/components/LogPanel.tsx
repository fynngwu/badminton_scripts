import { useEffect, useRef } from 'react'
import { Button, Input, ScrollShadow } from '@heroui/react'
import type { LogEntry } from '../api'
import { filterLogs, logLevel } from '../lib'
import type { LogLevel } from '../lib'
import { useLogView } from './logView'
import { Dot } from './ui'
import { ChevronDownIcon, ChevronRightIcon, TerminalIcon } from './icons'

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

const MAX_LINES = 300

/** 全局可折叠的实时日志；在所有页面底部常驻。 */
export function LogPanel({ logs, connected }: { logs: LogEntry[]; connected: boolean }) {
  const [view, setView] = useLogView()
  const box = useRef<HTMLDivElement>(null)
  const shown = filterLogs(logs, view.level, view.q).slice(-MAX_LINES)
  const counts = logs.reduce<Record<string, number>>((acc, entry) => {
    const level = logLevel(entry)
    acc[level] = (acc[level] || 0) + 1
    return acc
  }, {})

  useEffect(() => {
    if (view.open && box.current) box.current.scrollTop = box.current.scrollHeight
  }, [view.open, shown.length])

  return (
    <section
      aria-label="实时日志"
      className="sticky bottom-0 z-30 -mx-3 border-t border-separator bg-surface/95 px-3 pb-[env(safe-area-inset-bottom)] backdrop-blur-md sm:-mx-6 sm:px-6"
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 py-2">
        <Button
          size="sm"
          variant="ghost"
          aria-expanded={view.open}
          className="gap-1.5 px-2"
          onPress={() => setView({ open: !view.open })}
        >
          {view.open ? <ChevronDownIcon className="size-4" /> : <ChevronRightIcon className="size-4" />}
          <TerminalIcon className="size-4" />
          <span className="text-sm font-medium">实时日志</span>
        </Button>
        <Dot tone={connected ? 'success' : 'warning'}>
          {connected ? 'SSE 已连接' : 'SSE 断开，正在重连'}
        </Dot>
        <span className="text-xs tabular-nums text-muted">
          {logs.length} 条{counts.error ? ` · ${counts.error} 错误` : ''}{counts.warn ? ` · ${counts.warn} 警告` : ''}
        </span>
        {view.open && (
          <div className="ml-auto flex flex-wrap items-center gap-1.5">
            {LEVELS.map((level) => (
              <Button key={level.id} size="sm" className="h-7 px-2 text-xs"
                variant={view.level === level.id ? 'secondary' : 'ghost'}
                onPress={() => setView({ level: level.id })}>
                {level.label}
              </Button>
            ))}
            <Input
              className="h-7 w-44 text-xs"
              aria-label="搜索日志"
              value={view.q}
              placeholder="搜索日志内容"
              onChange={(event) => setView({ q: event.target.value })}
            />
          </div>
        )}
      </div>
      {view.open && (
        <ScrollShadow ref={box} className="h-48 overflow-auto pb-2 font-mono text-xs leading-5">
          {shown.length === 0 && <span className="text-muted">暂无日志</span>}
          {shown.map((entry) => (
            <div key={entry.seq} className={`whitespace-pre-wrap break-all ${LEVEL_TEXT[logLevel(entry)]}`}>
              <span className="text-muted">{entry.ts}</span>{' '}
              <span className={`rounded bg-surface-secondary px-1 text-[10px] uppercase ${LEVEL_TEXT[logLevel(entry)]}`}>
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
