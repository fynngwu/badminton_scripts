/** 只展示日期，自动计划和手动查询分别由调用方维护。 */
export function DatePicker({ offset, targetDate, onChange }: {
  offset: number
  targetDate: string
  onChange: (offset: number) => void
}) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      <div className="segment" role="group" aria-label="选择日期">
        {['今天', '明天', '后天'].map((label, index) => (
          <button key={label} type="button" aria-pressed={index === offset}
            onClick={() => index !== offset && onChange(index)}>
            {label}
          </button>
        ))}
      </div>
      <span className="text-xs text-muted tabular-nums">{targetDate || '-'}</span>
    </div>
  )
}
