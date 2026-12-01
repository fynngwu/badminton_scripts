/** 时间格与时刻的纯计算：分钟数与 `HH:MM` 互转，不依赖任何业务状态。 */

export const hm2min = (value: string) => {
  const [hour, minute] = value.split(':').map(Number)
  return hour * 60 + minute
}

export const fmtMin = (minutes: number) =>
  `${String(Math.floor(minutes / 60)).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}`

export const isTime = (value: string) => /^\d{1,2}:\d{2}$/.test(value)

export const duration = (start: string, end: string) => hm2min(end) - hm2min(start)

/** 今天的本地日期（`YYYY-MM-DD`），与服务端的预约日期口径一致。 */
export const today = () => {
  const now = new Date()
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`
}
