import { Label, ToggleButton, ToggleButtonGroup } from '@heroui/react'
import type { Config } from '../types'

export function VenueTabs({ config, current, onChange, note }: {
  config: Config
  current: string
  onChange: (venue: string) => void
  note: string
}) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      <Label className="font-semibold">场馆</Label>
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
      <span className="ml-auto text-xs text-muted">{note}</span>
    </div>
  )
}
