import { useState } from 'react'
import { Button, Chip } from '@heroui/react'
import type { Jobs } from '../types'

export function Controls({ jobs, connected, onJob }: {
  jobs: Jobs
  connected: boolean
  onJob: (name: string, running?: boolean) => Promise<void>
}) {
  const [busy, setBusy] = useState<string | null>(null)
  const last = jobs.vid.stats.at(-1) as { ok?: boolean; total_ms?: number } | undefined
  const run = async (name: string) => {
    setBusy(name)
    try { await onJob(name) } finally { setBusy(null) }
  }
  return (
    <div className="flex flex-wrap items-center gap-3">
      <Chip variant="soft" color={jobs.vid.running ? 'success' : 'default'}>
        VID 缓存：{jobs.vid.count}
      </Chip>
      <Chip variant="soft" color={connected ? 'success' : 'warning'}>
        {connected ? 'SSE 已连接' : 'SSE 未连接'}
      </Chip>
      <Button size="sm" variant={jobs.vid.running ? 'danger' : 'primary'}
        isDisabled={busy === 'vid'} onPress={() => void run('vid')}>
        {jobs.vid.running ? '停止 VID' : '启动 VID'}
      </Button>
      <span className="text-xs text-muted">
        最近 solve：{last ? (last.ok ? `${last.total_ms}ms` : '失败') : '-'}
      </span>
    </div>
  )
}
