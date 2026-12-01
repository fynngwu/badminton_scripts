import { useCallback, useReducer } from 'react'
import { api, errorText } from '../api'
import type { Snapshot } from '../api'
import { initialStore, reducer } from './store'
import type { AppStore } from './store'
import { useStream } from './stream'

/** 所有页面共享的唯一业务状态；snapshot 与 SSE 事件都写入这里。 */
export function useAppStore() {
  const [app, dispatch] = useReducer(reducer, initialStore)
  useStream(dispatch)

  const hydrate = useCallback((data: Snapshot) => dispatch({ type: 'snapshot', data, live: false }), [])
  const load = useCallback(async () => {
    try {
      hydrate(await api.state())
    } catch (error) {
      dispatch({ type: 'notice', kind: 'err', text: `状态读取失败：${errorText(error)}` })
    }
  }, [hydrate])
  const notify = useCallback(
    (kind: 'ok' | 'warn' | 'err', text: string) => dispatch({ type: 'notice', kind, text }),
    [])
  const clearNotice = useCallback(() => dispatch({ type: 'clear-notice' }), [])

  return { app, hydrate, load, notify, clearNotice }
}

export type App = AppStore
