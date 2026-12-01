import { Switch, ToggleButton, ToggleButtonGroup } from '@heroui/react'
import type { Config } from '../../api'
import { Dot } from '../ui'

export function VenueTabs({ config, current, note, onChange }: {
  config: Config
  current: string
  note: string
  onChange: (venue: string) => void
}) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      <ToggleButtonGroup
        aria-label="选择场馆"
        selectionMode="single"
        disallowEmptySelection
        selectedKeys={[current]}
        onSelectionChange={(keys) => {
          const next = [...keys][0]
          if (typeof next === 'string' && next !== current) onChange(next)
        }}
      >
        {config.venue_order.map((key, index) => {
          const venue = config.venues[key]
          return (
            <ToggleButton key={key} id={key}>
              {index > 0 && <ToggleButtonGroup.Separator />}
              {venue.icon} {venue.name}
            </ToggleButton>
          )
        })}
      </ToggleButtonGroup>
      {note && <Dot tone="warning">{note}</Dot>}
    </div>
  )
}

const DATES = [
  { id: '0', label: '今天' },
  { id: '1', label: '明天' },
  { id: '2', label: '后天' },
]

/** 目标日期（相对今天）与目标场地都写入场馆配置，由服务端下发。 */
export function DatePicker({ offset, targetDate, onChange }: {
  offset: number
  targetDate: string
  onChange: (offset: number) => void
}) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      <ToggleButtonGroup
        aria-label="选择日期"
        selectionMode="single"
        disallowEmptySelection
        selectedKeys={[String(offset)]}
        onSelectionChange={(keys) => {
          const next = [...keys][0]
          if (typeof next === 'string' && Number(next) !== offset) onChange(Number(next))
        }}
      >
        {DATES.map((date, index) => (
          <ToggleButton key={date.id} id={date.id}>
            {index > 0 && <ToggleButtonGroup.Separator />}
            {date.label}
          </ToggleButton>
        ))}
      </ToggleButtonGroup>
      <span className="text-xs text-muted">目标日期 {targetDate || '-'}</span>
    </div>
  )
}

export function DailyRestart({ value, onChange }: {
  value: boolean
  onChange: (value: boolean) => void
}) {
  return (
    <Switch isSelected={value} onChange={onChange}>
      <Switch.Content>
        <Switch.Control><Switch.Thumb /></Switch.Control>
        <span className="text-sm">跨天自动启动</span>
      </Switch.Content>
    </Switch>
  )
}
