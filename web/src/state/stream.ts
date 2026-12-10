import { useEffect } from 'react'
import type { Snapshot } from '../api'
import type { Action, OrderNotice } from './store'

export function useStream(dispatch: (action: Action) => void) {
  useEffect(() => {
    const source = new EventSource('/api/stream')
    const read = <T,>(event: Event) => JSON.parse((event as MessageEvent).data) as T
    source.addEventListener('snapshot', (event) =>
      dispatch({ type: 'snapshot', data: read<Snapshot>(event), live: true }))
    source.addEventListener('update', (event) =>
      dispatch({ type: 'update', data: read<Partial<Snapshot>>(event) }))
    source.addEventListener('order.result', (event) =>
      dispatch({ type: 'order-result', data: read<OrderNotice>(event) }))
    source.onerror = () => dispatch({ type: 'disconnected' })
    return () => source.close()
  }, [dispatch])
}
