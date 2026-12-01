import { useEffect } from 'react'
import type { Snapshot, SseEvent, Topic } from '../api'
import type { Action } from './store'

const TOPICS: Topic[] = [
  'jobs', 'log', 'refresh.result', 'refresh.reset', 'config.updated', 'device.updated',
  'system.updated', 'order.result', 'order.state', 'orders.updated', 'leak.found',
  'leak.scan',
]

/** SSE 是唯一的实时同步源：首帧为完整快照，之后按 topic 增量更新同一个 store。 */
export function useStream(dispatch: (action: Action) => void) {
  useEffect(() => {
    const source = new EventSource('/api/stream')
    const read = <T,>(event: Event) => JSON.parse((event as MessageEvent).data) as T
    source.addEventListener('snapshot', (event) => {
      try {
        dispatch({ type: 'snapshot', data: read<Snapshot>(event), live: true })
      } catch {
        dispatch({ type: 'disconnected' })
      }
    })
    for (const topic of TOPICS) {
      source.addEventListener(topic, (event) => {
        try {
          dispatch({ type: 'event', topic, data: read<SseEvent>(event).data })
        } catch {
          // 无法解析的帧直接丢弃；下一次快照会修复状态。
        }
      })
    }
    source.onerror = () => dispatch({ type: 'disconnected' })
    return () => source.close()
  }, [dispatch])
}
