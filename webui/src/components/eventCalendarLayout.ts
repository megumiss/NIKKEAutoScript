export type CalendarItem = {
  id: string
  category: string
  subtype?: string | null
  title: string
  subtitle?: string
  start_time: number
  end_time: number
  stage_end_time?: number
  source_order: number
  banner_mode: 'image' | 'pass_composite' | 'placeholder'
  banner_url?: string
  character_url?: string
  background_url?: string
}

export type CalendarSpan = { item: CalendarItem; firstDay: number; lastDay: number }

const DAY_MS = 86_400_000

export function calendarDay(timestamp: number) {
  // 用 UTC 天序号表示浏览器本地日期，翻页时不受夏令时的 23/25 小时日影响。
  const date = new Date(timestamp * 1000)
  return Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / DAY_MS
}

export function dateFromDay(day: number) {
  return new Date(day * DAY_MS)
}

export function calendarSpan(item: CalendarItem): CalendarSpan {
  // 接口精度为秒，终点不包含在区间内，正好午夜结束时不占次日一列。
  return { item, firstDay: calendarDay(item.start_time), lastDay: calendarDay(item.end_time - 1) }
}

export function calendarBars(spans: CalendarSpan[], firstDay: number, lastDay: number) {
  const rowEnds: number[] = []
  const clipped = spans.map(span => ({
    ...span, start: Math.max(span.firstDay, firstDay), end: Math.min(span.lastDay, lastDay),
  })).filter(span => span.start <= span.end)
  clipped.sort((left, right) => left.start - right.start
    || left.end - right.end || left.item.source_order - right.item.source_order)
  return clipped.map(span => {
    let row = rowEnds.findIndex(end => end < span.start)
    if (row < 0) row = rowEnds.length
    rowEnds[row] = span.end
    return {
      item: span.item,
      column: `${span.start - firstDay + 1} / ${span.end - firstDay + 2}`,
      row: row + 1,
      days: span.end - span.start + 1,
      continuesBefore: span.firstDay < firstDay,
      continuesAfter: span.lastDay > lastDay,
    }
  })
}
