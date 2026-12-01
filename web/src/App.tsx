import { useEffect, useMemo, useState } from 'react'
import {
  Alert, Card, Chip, Spinner, toast,
} from '@heroui/react'
import { api } from './api'
import { useAppStore } from './store'
import type { Config, SystemState, VenueConfig } from './types'
import { VenueTabs } from './components/VenueTabs'
import { TokenBar } from './components/TokenBar'
import { Controls } from './components/Controls'
import { BookingPanel } from './components/BookingPanel'
import { Availability, Occupancy } from './components/Courts'
import { OrdersCard } from './components/OrdersCard'
import { LogPanel } from './components/LogPanel'

const VIEW_KEY = 'court-view-venue'

function errorText(error: unknown) {
  return error instanceof Error ? error.message : String(error)
}

function setupTitle(config: Config, system: SystemState): string {
  if (system.syncing || config.syncing) return '正在生成场馆配置'
  if (config.error) return '配置文件读取失败'
  if (system.setup_error) return '配置同步失败'
  if (config.ready) return '场馆配置不完整'
  return '尚未生成场馆配置'
}

export function App() {
  const { store, dispatch, hydrate } = useAppStore()
  const [current, setCurrent] = useState(() => sessionStorage.getItem(VIEW_KEY) || '')

  const config = store.config
  const venue = config?.venues[current] || null
  const jobs = venue ? store.jobs.venues[current] : undefined
  const date = venue?.target_date || ''

  useEffect(() => {
    api.state().then(hydrate).catch((error) => toast.danger(`状态读取失败：${errorText(error)}`))
  }, [hydrate])

  useEffect(() => {
    if (!config) return
    const fallback = config.venues[current] ? current : (config.venues[config.default_venue] ? config.default_venue : config.venue_order[0] || '')
    if (fallback && fallback !== current) {
      setCurrent(fallback)
      sessionStorage.setItem(VIEW_KEY, fallback)
    }
  }, [config, current])

  useEffect(() => {
    if (!store.notice) return
    const { kind, text } = store.notice
    if (kind === 'ok') toast.success(text)
    else if (kind === 'warn') toast.warning(text)
    else toast.danger(text)
    dispatch({ type: 'clear-notice' })
  }, [store.notice, dispatch])

  const note = useMemo(() => {
    if (!config) return ''
    const running: string[] = []
    for (const [key, group] of Object.entries(store.jobs.venues)) {
      if (key === current) continue
      const labels = Object.entries(group)
        .filter(([, value]) => value && (value as { running?: boolean }).running)
        .map(([name]) => ({ auto: '全自动', refresh: '刷新场地', leak: '检漏' }[name] || name))
      if (labels.length) running.push(`${config.venues[key]?.name || key}：${labels.join(' / ')} 运行中`)
    }
    return running.length ? `后台仍在运行 → ${running.join('；')}` : ''
  }, [config, current, store.jobs])

  const refresh = async () => {
    const snapshot = await api.state()
    hydrate(snapshot)
  }

  const patchConfig = async (body: Record<string, unknown>) => {
    const result = await api.config(body)
    if (!result.ok) throw new Error(result.msg || '配置保存失败')
    if (!store.connected) await refresh()
    return result
  }

  const saveToken = async (token: string) => {
    try {
      await patchConfig({ token })
      toast.success('Token 已保存')
      return true
    } catch (error) {
      toast.danger(errorText(error))
      return false
    }
  }

  const fetchToken = async () => {
    try {
      const result = await api.fetchToken()
      if (result.ok) toast.success(result.msg)
      else toast.danger(result.msg)
      // 取得新凭证后 Server 会自动同步配置；这里再拉一次状态，立即显示新场馆。
      await refresh()
    } catch (error) {
      toast.danger(`请求失败：${errorText(error)}`)
    }
  }

  const syncConfig = async () => {
    try {
      const result = await api.syncConfig()
      if (result.ok) toast.success(result.msg)
      else toast.danger(result.msg)
      if (!store.connected) await refresh()
    } catch (error) {
      toast.danger(`同步配置失败：${errorText(error)}`)
    }
  }

  const changeOffset = async (offset: number) => {
    try {
      const result = await patchConfig({ venue: current, offset_days: offset })
      toast.success(`日期已切换：${result.venues?.[current] || ''}`)
    } catch (error) {
      toast.danger(errorText(error))
    }
  }

  const savePlan = async (draft: Partial<VenueConfig['auto']>) => {
    try {
      await patchConfig({ venue: current, ...draft })
      return true
    } catch (error) {
      toast.danger(`全自动参数保存失败：${errorText(error)}`)
      return false
    }
  }

  const controlJob = async (name: string, running?: boolean) => {
    try {
      const target = running ?? (name === 'vid' ? !store.jobs.vid.running : false)
      const body: Record<string, unknown> = { running: target }
      if (name === 'vid') {
        const result = await api.job(name, body)
        if (!result.ok) throw new Error(result.msg || '操作失败')
        toast.success(result.started ? 'VID 已启动' : 'VID 已停止')
        return
      }
      body.venue = current
      if (name === 'refresh') body.date = date
      const result = await api.job(name, body)
      if (!result.ok) throw new Error(result.msg || '操作失败')
      toast.success(`${name} 请求已确认`)
    } catch (error) {
      toast.danger(errorText(error))
    }
  }

  const toggleJob = async (name: 'refresh' | 'auto' | 'leak') => {
    const state = name === 'refresh' ? jobs?.refresh : name === 'auto' ? jobs?.auto : jobs?.leak
    await controlJob(name, !state?.running)
  }

  const reserve = async (court: string, start: string, end: string, targetDate: string) => {
    try {
      const result = await api.reserve({ venue: current, court_no: court, start, end, date: targetDate })
      if (result.accepted) toast.success(`提交中：${court} ${start}-${end}`)
      else if (result.kind === 'setup') toast.warning(result.msg || '尚未生成场馆配置')
      else toast.warning([result.label, result.msg].filter(Boolean).join(' · ') || '无法提交')
    } catch (error) {
      toast.danger(`请求失败：${errorText(error)}`)
    }
  }

  const refreshOrders = async () => {
    try {
      const result = await api.orders()
      if (result.kind === 'setup') { toast.warning(result.msg || '尚未生成场馆配置'); return }
      if (!store.connected) await refresh()
    } catch (error) {
      toast.danger(`查询失败：${errorText(error)}`)
    }
  }

  const cancelOrder = async (id: string) => {
    try {
      const result = await api.cancelOrder(id)
      if (result.ok) toast.success(result.msg || '取消成功')
      else toast.warning(result.msg || '取消结果未知')
      await refreshOrders()
    } catch (error) {
      toast.danger(`取消结果未知，请刷新订单核对：${errorText(error)}`)
    }
  }

  if (!config) {
    return <main className="flex min-h-screen items-center justify-center"><Spinner size="lg" /></main>
  }
  // 尚未生成完整业务配置：只提供设备管理、凭证获取与配置同步；生成后由
  // config.updated 自动进入正常预约界面。
  if (!config.ready || !venue) {
    return (
      <main className="mx-auto flex max-w-6xl flex-col gap-4 px-4 py-6">
        <header className="flex flex-wrap items-center gap-3">
          <h1 className="text-xl font-semibold">场馆预约助手</h1>
          <Chip variant="soft" color={store.connected ? 'success' : 'warning'}>
            {store.connected ? '实时已连接' : '实时连接中断'}
          </Chip>
        </header>

        <Alert status={config.error || store.system.setup_error ? 'danger' : 'accent'}>
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>{setupTitle(config, store.system)}</Alert.Title>
            <Alert.Description>
              {config.error || store.system.setup_error
                || '先「自动获取 Token」，Server 会查询账号、场馆与场地并自动生成配置。'}
            </Alert.Description>
          </Alert.Content>
        </Alert>

        <Card>
          <Card.Content className="flex flex-col gap-4">
            <TokenBar
              device={store.connected ? store.device : null}
              system={store.system}
              tokenSet={config.order.token_set}
              venue={false}
              offset={0}
              targetDate=""
              onOffset={async () => undefined}
              onSaveToken={saveToken}
              onFetchToken={fetchToken}
              onSyncConfig={syncConfig}
            />
          </Card.Content>
        </Card>

        <LogPanel logs={store.logs} connected={store.connected} />
      </main>
    )
  }

  const results = Object.values(store.courts)
    .filter((result) => result.venue === current && result.date === date)

  return (
    <main className="mx-auto flex max-w-6xl flex-col gap-4 px-4 py-6">
      <header className="flex flex-wrap items-center gap-3">
        <h1 className="text-xl font-semibold">场馆预约助手</h1>
        <Chip variant="soft" color={store.connected ? 'success' : 'warning'}>
          {store.connected ? '实时已连接' : '实时连接中断'}
        </Chip>
      </header>

      {config.error && (
        <Alert status="danger">
          <Alert.Indicator /><Alert.Content><Alert.Title>{config.error}</Alert.Title></Alert.Content>
        </Alert>
      )}

      <Card>
        <Card.Content className="flex flex-col gap-4">
          <VenueTabs config={config} current={current} note={note}
            onChange={(key) => { setCurrent(key); sessionStorage.setItem(VIEW_KEY, key) }} />
          <TokenBar
            device={store.connected ? store.device : null}
            system={store.system}
            tokenSet={config.order.token_set}
            venue
            offset={venue.offset_days}
            targetDate={venue.target_date}
            onOffset={changeOffset}
            onSaveToken={saveToken}
            onFetchToken={fetchToken}
            onSyncConfig={syncConfig}
          />
          <Controls jobs={store.jobs} connected={store.connected} onJob={controlJob} />
        </Card.Content>
      </Card>

      <BookingPanel
        venue={venue}
        auto={jobs?.auto || { running: false, phase: 'idle', msg: '', applied: [] }}
        refresh={jobs?.refresh || { running: false, date: '' }}
        leak={jobs?.leak}
        found={store.leakFound[current]}
        onSavePlan={savePlan}
        onAuto={() => toggleJob('auto')}
        onRefresh={() => toggleJob('refresh')}
        onLeak={() => toggleJob('leak')}
      />

      {store.order.busy && (
        <Alert status="warning">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>全局订单协调</Alert.Title>
            <Alert.Description>
              {store.order.venue === current ? '当前场馆' : config.venues[store.order.venue || '']?.name || store.order.venue}
              {' '}{store.order.date} {store.order.name} {store.order.start}-{store.order.end}
              （{store.order.scope}/{store.order.phase}）
            </Alert.Description>
          </Alert.Content>
        </Alert>
      )}

      <Availability results={results} venue={venue} onReserve={reserve} />
      <Occupancy results={results} venue={venue} />
      <OrdersCard orders={store.orders} config={config} onRefresh={refreshOrders} onCancel={cancelOrder} />
      <LogPanel logs={store.logs} connected={store.connected} />
    </main>
  )
}
