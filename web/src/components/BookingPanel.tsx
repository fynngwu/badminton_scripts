import { useEffect, useState } from 'react'
import {
  Button, Card, Chip, Input, Label, ListBox, Select, Switch, TextField,
  ToggleButton, ToggleButtonGroup, toast,
} from '@heroui/react'
import type { AutoConfig, AutoState, LeakRecord, LeakState, RefreshState, VenueConfig } from '../types'
import { endOptions, startOptions } from '../lib'
import { BusyButton, Hint } from './Feedback'

type Draft = AutoConfig
type Field = keyof Draft

function TimeSelect({ label, value, options, onChange }: {
  label: string
  value: string
  options: string[]
  onChange: (value: string) => void
}) {
  return (
    <Select className="w-32" value={value || null} onChange={(next) => next != null && onChange(String(next))}>
      <Label>{label}</Label>
      <Select.Trigger><Select.Value /><Select.Indicator /></Select.Trigger>
      <Select.Popover>
        <ListBox>
          {options.map((option) => (
            <ListBox.Item key={option} id={option} textValue={option}>
              {option}<ListBox.ItemIndicator />
            </ListBox.Item>
          ))}
        </ListBox>
      </Select.Popover>
    </Select>
  )
}

export function BookingPanel({ venue, auto, refresh, leak, found, onSavePlan, onAuto, onRefresh, onLeak }: {
  venue: VenueConfig
  auto: AutoState
  refresh: RefreshState
  leak?: LeakState
  found?: LeakRecord
  onSavePlan: (draft: Partial<Draft>) => Promise<boolean>
  onAuto: () => Promise<void>
  onRefresh: () => Promise<void>
  onLeak: () => Promise<void>
}) {
  const [draft, setDraft] = useState<Draft>(venue.auto)
  const [dirty, setDirty] = useState<Set<Field>>(new Set())
  const [saving, setSaving] = useState(false)
  const [busy, setBusy] = useState<string | null>(null)

  useEffect(() => {
    if (dirty.size === 0) setDraft(venue.auto)
  }, [venue.auto, dirty.size])

  const change = <K extends Field>(key: K, value: Draft[K]) => {
    setDraft((current) => ({ ...current, [key]: value }))
    setDirty((current) => new Set(current).add(key))
  }

  const save = async (partial: Partial<Draft> = {}) => {
    setSaving(true)
    try {
      const ok = await onSavePlan({ ...draft, ...partial })
      if (ok) setDirty(new Set())
      return ok
    } finally {
      setSaving(false)
    }
  }

  const startAuto = async () => {
    if (!draft.court_no) { toast.warning('请先选择一个目标场地'); return }
    if (!await save()) return
    setBusy('auto')
    try { await onAuto() } finally { setBusy(null) }
  }

  const starts = startOptions(venue.rules)
  const ends = endOptions(venue.rules, draft.slot_start)
  const courtNos = Object.keys(venue.courts).sort((a, b) => a.localeCompare(b, 'zh-Hans-CN', { numeric: true }))

  return (
    <Card>
      <Card.Header className="flex flex-wrap items-center gap-3">
        <Card.Title>全自动</Card.Title>
        <Chip variant="soft" color={auto.running ? 'success' : 'default'}>
          {auto.running ? auto.phase : '未运行'}
        </Chip>
        <span className="text-xs text-muted">{auto.msg}</span>
        <div className="ml-auto flex gap-2">
          <BusyButton size="sm" variant={refresh.running ? 'danger' : 'secondary'} busy={busy === 'refresh'}
            onPress={async () => { setBusy('refresh'); try { await onRefresh() } finally { setBusy(null) } }}>
            {refresh.running ? '停止刷新' : '刷新场地'}
          </BusyButton>
          <BusyButton size="sm" variant={auto.running ? 'danger' : 'primary'} busy={busy === 'auto'}
            onPress={() => void (auto.running ? onAuto() : startAuto())}>
            {auto.running ? '停止全自动' : '启动全自动'}
          </BusyButton>
        </div>
      </Card.Header>
      <Card.Content className="flex flex-col gap-4">
        <div className="flex flex-wrap items-end gap-3">
          <TimeSelect label="开始" value={draft.slot_start} options={starts}
            onChange={(value) => change('slot_start', value)} />
          <TimeSelect label="结束" value={draft.slot_end} options={ends}
            onChange={(value) => change('slot_end', value)} />
          <TextField
            className="w-28"
            value={draft.save_order_at}
            onChange={(value) => change('save_order_at', value)}
          >
            <Label>触发时刻</Label>
            <Input placeholder="20:00:06" onBlur={() => void save()} />
          </TextField>
          <BusyButton size="sm" variant="secondary" busy={saving} onPress={() => void save()}>
            保存偏好
          </BusyButton>
          <Switch
            isSelected={draft.daily_restart}
            onChange={(value) => { change('daily_restart', value); void save({ daily_restart: value }) }}
          >
            <Switch.Content>
              <Switch.Control><Switch.Thumb /></Switch.Control>
              <span className="text-sm">跨天自动启动</span>
            </Switch.Content>
          </Switch>
        </div>

        <div>
          <div className="mb-2 flex items-center gap-2">
            <Label>目标场地</Label>
            <Hint>单选；选择后立即写入本场馆配置</Hint>
          </div>
          <ToggleButtonGroup
            aria-label="目标场地"
            selectionMode="single"
            selectedKeys={draft.court_no ? [draft.court_no] : []}
            onSelectionChange={(keys) => {
              const next = [...keys][0]
              if (typeof next !== 'string') return
              change('court_no', next)
              void save({ court_no: next })
            }}
          >
            {courtNos.map((no) => (
              <ToggleButton key={no} id={no}>{venue.courts[no]}</ToggleButton>
            ))}
          </ToggleButtonGroup>
        </div>

        {auto.applied.length > 0 && (
          <div className="flex flex-col gap-1 text-xs text-muted">
            {auto.applied.map((entry, index) => (
              <span key={`${entry.court}-${index}`}>
                {entry.name} · {entry.result} {entry.scheduled_at ? `· 触发 ${entry.scheduled_at}` : ''}
                {entry.msg ? ` · ${entry.msg}` : ''}
              </span>
            ))}
          </div>
        )}

        {venue.supports_leak && leak && (
          <div className="flex flex-wrap items-center gap-3 rounded-xl border border-default p-3">
            <div className="flex flex-col">
              <Label>常驻检漏</Label>
              <Hint>周二 / 周四 18:00–22:00；每日 19:55–20:05 暂停</Hint>
            </div>
            <Chip variant="soft" color={leak.running ? (leak.paused ? 'warning' : 'success') : 'default'}>
              {leak.running ? (leak.paused ? '定时暂停' : '运行中') : '已停止'}
            </Chip>
            <span className="text-xs text-muted">{leak.msg}</span>
            {found && (
              <span className="text-xs text-muted">
                发现 {found.found_at || '-'} · {found.name} · {found.date} {found.start}-{found.end}
                {' '}· {found.result}{found.msg ? ` · ${found.msg}` : ''}
              </span>
            )}
            <Button className="ml-auto" size="sm" variant={leak.running ? 'danger' : 'secondary'}
              onPress={async () => { setBusy('leak'); try { await onLeak() } finally { setBusy(null) } }}>
              {leak.running ? '停止检漏' : '启动检漏'}
            </Button>
          </div>
        )}
      </Card.Content>
    </Card>
  )
}
