import { useState } from 'react'
import {
  Chip, Input, Label, ListBox, Select, TextField,
} from '@heroui/react'
import { BusyButton, Hint } from './Feedback'
import type { DeviceState } from '../types'

const DATES = [
  { id: '0', label: '今天' },
  { id: '1', label: '明天' },
  { id: '2', label: '后天' },
]

const DEVICE_LABEL = {
  offline: { label: '采集端离线', color: 'default' },
  online: { label: '采集端在线', color: 'success' },
  refreshing: { label: '采集端刷新中', color: 'warning' },
} as const

export function TokenBar({ device, tokenSet, offset, targetDate, onOffset, onSaveToken, onFetchToken }: {
  device: DeviceState | null
  tokenSet: boolean
  offset: number
  targetDate: string
  onOffset: (value: number) => Promise<void>
  onSaveToken: (value: string) => Promise<boolean>
  onFetchToken: () => Promise<void>
}) {
  const [token, setToken] = useState('')
  const [saving, setSaving] = useState(false)
  const status = device ? DEVICE_LABEL[device.status] : { label: '采集端状态同步中', color: 'default' as const }

  const save = async () => {
    if (!token.trim()) return
    setSaving(true)
    try {
      if (await onSaveToken(token.trim())) setToken('')
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="flex flex-wrap items-end gap-3">
      <TextField value={token} onChange={setToken} className="min-w-64 flex-1">
        <Label>Token</Label>
        <Input placeholder={tokenSet ? '已配置（粘贴新 token 覆盖）' : '粘贴 token'} />
      </TextField>
      <BusyButton variant="primary" busy={saving} isDisabled={!token.trim()} onPress={save}>
        保存 Token
      </BusyButton>
      <div className="flex flex-col items-start gap-1">
        <span role="status" className="flex items-center gap-2">
          <Chip variant="soft" color={status.color} size="sm">{status.label}</Chip>
          {device?.device && <Hint>{device.device}</Hint>}
        </span>
        <BusyButton variant="secondary" busy={device?.status === 'refreshing'}
          isDisabled={device?.status !== 'online'} onPress={onFetchToken}>
          🔑 自动获取 Token
        </BusyButton>
      </div>
      <Select
        className="w-32"
        value={String(offset)}
        onChange={(value) => value != null && void onOffset(Number(value))}
      >
        <Label>日期</Label>
        <Select.Trigger><Select.Value /><Select.Indicator /></Select.Trigger>
        <Select.Popover>
          <ListBox>
            {DATES.map((date) => (
              <ListBox.Item key={date.id} id={date.id} textValue={date.label}>
                {date.label}<ListBox.ItemIndicator />
              </ListBox.Item>
            ))}
          </ListBox>
        </Select.Popover>
      </Select>
      <Hint>目标：{targetDate || '-'}</Hint>
      {device?.last_refresh && device.status !== 'refreshing' && (
        <p role="status" className={`basis-full text-xs ${device.last_refresh.ok ? 'text-success' : 'text-danger'}`}>
          最近刷新：{device.last_refresh.msg}
        </p>
      )}
    </div>
  )
}
