import { useState } from 'react'
import {
  Input, Label, ListBox, Select, TextField,
} from '@heroui/react'
import { BusyButton, Hint } from './Feedback'

const DATES = [
  { id: '0', label: '今天' },
  { id: '1', label: '明天' },
  { id: '2', label: '后天' },
]

export function TokenBar({ tokenSet, offset, targetDate, onOffset, onSaveToken, onFetchToken }: {
  tokenSet: boolean
  offset: number
  targetDate: string
  onOffset: (value: number) => Promise<void>
  onSaveToken: (value: string) => Promise<boolean>
  onFetchToken: () => Promise<void>
}) {
  const [token, setToken] = useState('')
  const [saving, setSaving] = useState(false)
  const [fetching, setFetching] = useState(false)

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
      <BusyButton
        variant="secondary"
        busy={fetching}
        onPress={async () => {
          setFetching(true)
          try { await onFetchToken() } finally { setFetching(false) }
        }}
      >
        🔑 自动获取 Token
      </BusyButton>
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
    </div>
  )
}
