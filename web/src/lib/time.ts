/** 时间格与时刻的纯计算：分钟数与 `HH:MM` 互转，不依赖任何业务状态。 */

export const hm2min = (value: string) => {
  const [hour, minute] = value.split(':').map(Number)
  return hour * 60 + minute
}

export const fmtMin = (minutes: number) =>
  `${String(Math.floor(minutes / 60)).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}`

export const duration = (start: string, end: string) => hm2min(end) - hm2min(start)
