import { useEffect, useState } from 'react'
import { Alert, Button, Input, Label, Switch, TextField } from '@heroui/react'
import { api, errorText } from '../../api'
import type { Config, DeviceState, Jobs, SystemState } from '../../api'
import type { App } from '../../state'
import { vid } from '../../state'
import { useThemePreference } from '../theme'
import type { Theme } from '../theme'
import { BusyButton, Chip, Dot, Panel, useAction } from '../ui'
import { KeyIcon, PlugIcon, SyncIcon } from '../icons'

const DEVICE_LABEL: Record<DeviceState['status'], string> = {
  offline: '采集端离线',
  online: '采集端在线',
  refreshing: '采集端刷新中',
}

function hint(system: SystemState, tokenSet: boolean): string {
  if (system.syncing) return '正在查询场馆与场地'
  if (!tokenSet) return '尚未取得 Token'
  return system.needs_sync ? '账号或场馆配置待同步' : '账号与场馆配置已就绪'
}

/** 系统设置：采集端连接、Token 获取、配置同步与主题。 */
export function Settings({ app, notify, onReload }: {
  app: App
  notify: (kind: 'ok' | 'warn' | 'err', text: string) => void
  onReload: () => Promise<void>
}) {
  const { busy, run } = useAction(notify)
  const { theme, setTheme } = useThemePreference()
  const config: Config | null = app.config
  const system = app.system
  const device = app.connected ? app.device : null
  const tokenSet = app.device?.token_set ?? false

  const version = ['localhost', '127.0.0.1'].includes(globalThis.location?.hostname) ? system.version : null
  const update = () => run('update', async () => {
    if (!window.confirm('如有新版本，将中断运行中的任务并重启整个程序，是否继续？')) return
    return (await api.update()).msg
  })

  const fetchToken = () => run('token', async () => {
    const result = await api.fetchToken()
    await onReload()
    return { kind: result.ok ? 'ok' as const : 'err' as const, msg: result.msg }
  })

  const sync = () => run('sync', async () => {
    const result = await api.syncConfig()
    if (!result.ok) return { kind: 'err' as const, msg: result.msg || '同步失败' }
    await onReload()
    return result.msg || '配置已同步'
  })

  const http = system.http
  const changeHttp = (impersonate: string) => void run('http', async () => {
    const result = await api.patchConfig({ impersonate })
    if (!result.ok) return { kind: 'err' as const, msg: result.msg || '保存失败' }
    await onReload()
    return { kind: 'ok' as const, msg: '浏览器配置已更新' }
  })

  return (
    <>
      {!system.ready && system.setup_error && (
        <Alert status="danger">
          <Alert.Indicator />
          <Alert.Content>
            <Alert.Title>配置同步失败</Alert.Title>
            <Alert.Description>{system.setup_error}</Alert.Description>
          </Alert.Content>
        </Alert>
      )}

      <Panel
        title="采集端连接"
        desc="主服务主动连接 Windows 采集端；Token 只能经由采集端获取"
        actions={<BusyButton size="sm" variant="secondary" busy={busy === 'token'}
          isDisabled={device?.status !== 'online'} onPress={() => void fetchToken()}>
          <KeyIcon className="size-4" />自动获取 Token
        </BusyButton>}
        contentClassName="flex flex-col gap-3"
      >
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-sm">
          <span className="flex items-center gap-1.5">
            <PlugIcon className="size-4 text-muted" />
            <Chip tone={device?.status === 'online' ? 'success' : device?.status === 'refreshing' ? 'warning' : 'default'}>
              {device ? DEVICE_LABEL[device.status] : '采集端状态同步中'}
            </Chip>
          </span>
          <Dot tone="default">{device?.device || '未配置采集端地址'}</Dot>
          <Dot tone={app.connected ? 'success' : 'warning'}>{app.connected ? 'SSE 已连接' : 'SSE 断开'}</Dot>
        </div>
        {device?.last_refresh && (
          <p className={`text-xs ${device.last_refresh.ok ? 'text-success' : 'text-danger'}`}>
            最近刷新：{device.last_refresh.msg}
          </p>
        )}
        {device?.issued_at && <TokenLifetime device={device} />}
        <VidStatus vid={app.jobs.vid} busy={busy === 'vid'}
          onToggle={() => void run('vid', () => vid(!app.jobs.vid.running))} />
      </Panel>

      <Panel
        title="HTTP Session"
        desc="所有平台请求共用同一浏览器兼容配置"
        contentClassName="flex flex-wrap items-center gap-x-4 gap-y-2 text-sm"
      >
        <label className="flex items-center gap-2 text-xs text-muted">
          <span>浏览器配置</span>
          <select
            aria-label="浏览器配置"
            className="h-8 rounded-lg border border-separator bg-field px-2 text-xs text-foreground"
            value={http?.impersonate || ''}
            disabled={busy === 'http'}
            onChange={(event) => changeHttp(event.target.value)}
          >
            {(http?.options || []).map((option) => (
              <option key={option} value={option}>{option}</option>
            ))}
          </select>
        </label>
        <span className="text-xs text-muted">
          浏览器版本：<code>{http?.version || '未配置'}</code>
        </span>
        <span className="text-xs text-muted">
          curl_cffi 版本：<code>{http?.library || '未知'}</code>
        </span>
      </Panel>

      <Panel
        title="Token 与配置"
        desc={hint(system, tokenSet)}
        actions={<BusyButton size="sm" variant="secondary" busy={busy === 'sync'}
          isDisabled={!tokenSet} onPress={() => void sync()}>
          <SyncIcon className="size-4" />同步配置
        </BusyButton>}
        contentClassName="flex flex-col gap-3"
      >
        <TokenForm tokenSet={tokenSet} notify={notify} onSaved={onReload} />
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted">
          <span>账号配置{config?.ready ? '已就绪' : '未生成'}</span>
          <span>{config?.venue_order.length || 0} 个场馆</span>
          {system.syncing && <span className="text-warning">正在同步</span>}
        </div>
      </Panel>

      {version && (
        <Panel title="程序更新"
          desc={version.updating ? '正在更新并重启' : version.error || (version.waiting ? '等待预约任务结束后自动更新'
            : !version.latest ? '正在检查更新' : version.available ? '发现新版本' : '已是最新版本')}
          actions={<BusyButton size="sm" variant="secondary" busy={busy === 'update' || version.updating}
            isDisabled={!app.connected || version.updating} onPress={() => void update()}>更新并重启</BusyButton>}
          contentClassName="flex flex-wrap items-center gap-4 text-sm">
          <Switch isSelected={version.auto} isDisabled={!app.connected || version.updating || busy === 'autoUpdate'}
            onChange={auto => void run('autoUpdate', async () => { await api.autoUpdate(auto) })}>
            <Switch.Content>
              <Switch.Control><Switch.Thumb /></Switch.Control>
              <span>自动更新并重启</span>
            </Switch.Content>
          </Switch>
          <span>当前版本 <code title={version.current}>{version.current.slice(0, 8) || '—'}</code></span>
          <span>最新版本 <code title={version.latest}>{version.latest.slice(0, 8) || '—'}</code></span>
          {version.previous && <span className="text-danger">{version.previous}，本次运行已暂停自动安装</span>}
        </Panel>
      )}

      <Panel title="外观" desc="深色为默认主题；选择保存在本浏览器" contentClassName="flex flex-col gap-3">
        <ThemeChoice value={theme} onChange={setTheme} />
        <p className="text-xs text-muted">
          低亮度中性灰背景、细边框与紧凑间距，状态色只表达运行、警告与失败。
        </p>
      </Panel>
    </>
  )
}

function TokenLifetime({ device }: { device: DeviceState }) {
  const [now, setNow] = useState(Date.now())

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [])

  const stamp = device.issued_epoch
  const age = stamp == null ? null : Math.max(0, Math.floor(now / 1000 - stamp))
  const threshold = device.expires_epoch
  const lifetime = stamp != null && threshold != null ? Math.max(1, threshold - stamp) : null
  const expired = threshold != null && now / 1000 >= threshold

  return (
    <div className="flex flex-col gap-2 text-xs text-muted">
      <div>凭证获取时间：{device.issued_at}</div>
      {age !== null && (
        <>
          <div className="flex justify-between tabular-nums">
            <span>已使用 {Math.floor(age / 60)}m {age % 60}s</span>
            <span className={expired ? 'text-warning' : 'text-success'}>
              {expired ? '已到显示有效期' : '显示有效期内'}
            </span>
          </div>
          {lifetime != null && (
            <div className="h-1.5 overflow-hidden rounded-full bg-default/30">
              <div
                className={`h-full rounded-full ${expired ? 'bg-warning' : 'bg-success'}`}
                style={{ width: `${expired ? 100 : Math.min(age / lifetime * 100, 100)}%` }}
              />
            </div>
          )}
        </>
      )}
    </div>
  )
}

/** 验证码池：独立运行，启动/停止作为一次性操作参与调度。 */
function VidStatus({ vid: pool, busy, onToggle }: {
  vid: Jobs['vid']
  busy: boolean
  onToggle: () => void
}) {
  const last = pool.stats.at(-1)
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-separator pt-3">
      <span className="text-xs font-medium">VID 池</span>
      <Chip tone={pool.running ? 'success' : 'default'}>{pool.running ? '运行中' : '未运行'}</Chip>
      <span className="text-xs text-muted">队列 <b className="font-semibold text-foreground tabular-nums">{pool.count}</b></span>
      <span className="text-xs text-muted">
        最近 solve <b className="font-semibold text-foreground tabular-nums">
          {last ? (last.ok ? `${Math.round(last.total_ms || 0)}ms` : '失败') : '-'}
        </b>
      </span>
      <BusyButton size="sm" variant={pool.running ? 'danger' : 'secondary'}
        busy={busy} onPress={onToggle}>
        {pool.running ? '停止 VID' : '启动 VID'}
      </BusyButton>
    </div>
  )
}

function ThemeChoice({ value, onChange }: { value: Theme; onChange: (theme: Theme) => void }) {
  return (
    <div className="flex gap-1.5">
      {(['dark', 'light'] as const).map((theme) => (
        <Button key={theme} size="sm" variant={value === theme ? 'primary' : 'secondary'}
          onPress={() => onChange(theme)}>
          {theme === 'dark' ? '深色' : '浅色'}
        </Button>
      ))}
    </div>
  )
}

function TokenForm({ tokenSet, notify, onSaved }: {
  tokenSet: boolean
  notify: (kind: 'ok' | 'warn' | 'err', text: string) => void
  onSaved: () => Promise<void>
}) {
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState(false)
  const save = async () => {
    if (!token.trim()) return
    setBusy(true)
    try {
      const result = await api.patchConfig({ token: token.trim() })
      if (!result.ok) throw new Error(result.msg || 'Token 保存失败')
      setToken('')
      notify('ok', 'Token 已保存')
      await onSaved()
    } catch (error) {
      notify('err', errorText(error))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="flex flex-wrap items-end gap-2">
      <TextField className="min-w-64 flex-1" value={token} onChange={setToken}>
        <Label>手工填写 Token</Label>
        <Input placeholder={tokenSet ? '已配置（粘贴新 Token 覆盖）' : '粘贴 Token'} />
      </TextField>
      <BusyButton variant="secondary" busy={busy} isDisabled={!token.trim()} onPress={() => void save()}>
        保存 Token
      </BusyButton>
    </div>
  )
}
