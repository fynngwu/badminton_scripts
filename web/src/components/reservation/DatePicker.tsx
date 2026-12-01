import { ToggleButton, ToggleButtonGroup } from '@heroui/react'

const DATES = [
  { id: '0', label: '今天' },
  { id: '1', label: '明天' },
  { id: '2', label: '后天' },
]

/** 目标日期（相对今天）写入场馆配置，由服务端下发；场馆本身在顶栏切换。 */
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
