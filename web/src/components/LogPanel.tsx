import { Card, Chip } from '@heroui/react'
import type { LogEntry } from '../types'

export function LogPanel({ logs, connected }: { logs: LogEntry[]; connected: boolean }) {
  return (
    <Card>
      <Card.Header className="items-center gap-3">
        <Card.Title>实时运行日志</Card.Title>
        <Chip size="sm" variant="soft" color={connected ? 'success' : 'warning'}>
          {connected ? 'SSE 已连接' : 'SSE 断开，正在重连'}
        </Chip>
      </Card.Header>
      <Card.Content>
        <div className="max-h-80 overflow-y-auto rounded-lg bg-black/30 p-3 font-mono text-xs leading-5">
          {logs.length === 0 && <span className="text-muted">暂无日志</span>}
          {[...logs].reverse().map((entry) => (
            <div key={entry.seq} className={
              entry.level === 'ERROR' ? 'text-danger' :
              entry.level === 'WARNING' ? 'text-warning' : 'text-success'
            }>
              [{entry.ts}] [{entry.level}] {entry.msg}
            </div>
          ))}
        </div>
      </Card.Content>
    </Card>
  )
}
