<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import AppIcon from './AppIcon.vue'
import EventCalendarActivity from './EventCalendarActivity.vue'
import { calendarBars, calendarDay, calendarSpan, dateFromDay, type CalendarItem } from './eventCalendarLayout'
import { api } from '../api/client'

const props = defineProps<{ language: string }>()
const emit = defineEmits<{ error: [message: string] }>()

const labels: Record<string, Record<string, string>> = {
  '活动日历': { 'en-US': 'Event calendar', 'ja-JP': 'イベントカレンダー' },
  '全部': { 'en-US': 'All', 'ja-JP': 'すべて' },
  '招募': { 'en-US': 'Recruitment', 'ja-JP': '募集' },
  '突袭': { 'en-US': 'Raid', 'ja-JP': 'レイド' },
  '超频': { 'en-US': 'Overclock', 'ja-JP': 'オーバークロック' },
  '时装': { 'en-US': 'Costumes', 'ja-JP': 'コスチューム' },
  '剧情活动': { 'en-US': 'Story events', 'ja-JP': 'ストーリーイベント' },
  '竞技场': { 'en-US': 'Arena', 'ja-JP': 'アリーナ' },
  '查看官方活动日历': { 'en-US': 'View official event calendar', 'ja-JP': '公式イベントカレンダーを見る' },
  '刷新': { 'en-US': 'Refresh', 'ja-JP': '更新' },
  '更新于': { 'en-US': 'Updated', 'ja-JP': '更新日時' },
  '加载中…': { 'en-US': 'Loading…', 'ja-JP': '読み込み中…' },
  '开始': { 'en-US': 'Starts', 'ja-JP': '開始' },
  '结束': { 'en-US': 'Ends', 'ja-JP': '終了' },
  '剩余': { 'en-US': 'Remaining', 'ja-JP': '残り' },
  '距离开始': { 'en-US': 'Starts in', 'ja-JP': '開始まで' },
  '距离Buff重置': { 'en-US': 'Until Buff reset', 'ja-JP': 'バフリセットまで' },
  'Buff 重置': { 'en-US': 'Buff reset', 'ja-JP': 'バフリセット' },
  '进行中': { 'en-US': 'In progress', 'ja-JP': '開催中' },
  '未开始': { 'en-US': 'Upcoming', 'ja-JP': '開催予定' },
  '已结束': { 'en-US': 'Ended', 'ja-JP': '終了済み' },
  '今日结束': { 'en-US': 'Ends today', 'ja-JP': '本日終了' },
  '即将结束': { 'en-US': 'Ending soon', 'ja-JP': 'まもなく終了' },
  '最后6小时': { 'en-US': 'Final 6 hours', 'ja-JP': '残り6時間' },
  '暂无进行中的活动': { 'en-US': 'No active events', 'ja-JP': '開催中のイベントはありません' },
  '暂无该时段数据': { 'en-US': 'No event data for these dates', 'ja-JP': 'この期間のイベントデータはありません' },
  '暂无匹配的活动': { 'en-US': 'No matching events', 'ja-JP': '条件に合うイベントはありません' },
  '活动数据加载失败': { 'en-US': 'Unable to load event data', 'ja-JP': 'イベントデータを読み込めません' },
  '刷新失败，显示上次获取的数据。': { 'en-US': 'Refresh failed. Showing the last available data.', 'ja-JP': '更新に失敗しました。前回取得したデータを表示しています。' },
  '暂无活动图': { 'en-US': 'Artwork unavailable', 'ja-JP': 'イベント画像はありません' },
  '不足1分钟': { 'en-US': 'Less than 1 minute', 'ja-JP': '1分未満' },
  '天': { 'en-US': 'd', 'ja-JP': '日' },
  '小时': { 'en-US': 'h', 'ja-JP': '時間' },
  '分钟': { 'en-US': 'm', 'ja-JP': '分' },
  '转盘': { 'en-US': 'Roulette', 'ja-JP': 'ルーレット' },
  '显示方式': { 'en-US': 'View', 'ja-JP': '表示形式' },
  '活动分类': { 'en-US': 'Event categories', 'ja-JP': 'イベントの分類' },
  '日历': { 'en-US': 'Calendar', 'ja-JP': 'カレンダー' },
  '卡片': { 'en-US': 'Cards', 'ja-JP': 'カード' },
  '本地时间': { 'en-US': 'Local time', 'ja-JP': 'ローカル時間' },
  '上一周': { 'en-US': 'Previous week', 'ja-JP': '前の週' },
  '下一周': { 'en-US': 'Next week', 'ja-JP': '次の週' },
  '今天': { 'en-US': 'Today', 'ja-JP': '今日' },
  '选择日期': { 'en-US': 'Select a date', 'ja-JP': '日付を選択' },
  '跨日活动': { 'en-US': 'Event timeline', 'ja-JP': 'イベントのタイムライン' },
  '活动详情': { 'en-US': 'Event details', 'ja-JP': 'イベントの詳細' },
  '当日活动': { 'en-US': 'Events on selected date', 'ja-JP': '選択日のイベント' },
}

const tabs = [
  { key: 'all', label: '全部' },
  { key: 'version_event', label: '剧情活动' },
  { key: 'character_gacha', label: '招募' },
  { key: 'raid', label: '突袭' },
  { key: 'skin_gacha', label: '时装' },
  { key: 'simulation_room', label: '超频' },
  { key: 'arena', label: '竞技场' },
]
const viewModes = [{ key: 'calendar', label: '日历' }, { key: 'cards', label: '卡片' }] as const
const categoryLabels = new Map(tabs.map(tab => [tab.key, tab.label]))
const categoryOrder = new Map(tabs.map((tab, index) => [tab.key, index]))
const officialLanguage: Record<string, string> = { 'zh-CN': 'zh-TW', 'en-US': 'en', 'ja-JP': 'ja' }
const root = ref<HTMLElement>()
const detailColumn = ref<HTMLElement>()
const items = ref<CalendarItem[]>([])
const selectedCategories = ref<string[]>([])
try {
  const saved = JSON.parse(localStorage.getItem('nkas-calendar-categories') || '[]')
  if (Array.isArray(saved)) {
    selectedCategories.value = [...new Set(saved.filter(category => category !== 'all' && categoryLabels.has(category)))]
  }
} catch { /* 本地偏好损坏时恢复全部活动。 */ }
const viewMode = ref<'calendar' | 'cards'>(localStorage.getItem('nkas-calendar-view') === 'cards' ? 'cards' : 'calendar')
const layout = ref<'wide' | 'stacked' | 'compact'>('wide')
const loading = ref(true)
const refreshing = ref(false)
const loadFailed = ref(false)
const hasSnapshot = ref(false)
const updatedAt = ref(0)
const now = ref(Math.floor(Date.now() / 1000))
const today = computed(() => calendarDay(now.value))
const anchorDay = ref(today.value)
const selectedDay = ref(today.value)
const selectedId = ref<string | null>(null)
let clockTimer: number | undefined
let observer: ResizeObserver | undefined
let loadSequence = 0
let snapshotLanguage = ''
let initialSelection = true

const language = computed(() => props.language || 'zh-CN')
const officialUrl = computed(() => `https://www.blablalink.com/activity-calendar?lang=${officialLanguage[language.value] || 'en'}`)
const dateTimeFormat = computed(() => new Intl.DateTimeFormat(language.value, {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
}))
const timeFormat = computed(() => new Intl.DateTimeFormat(language.value, {
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
}))
const dayFormat = computed(() => new Intl.DateTimeFormat(language.value, {
  month: 'long', day: 'numeric', weekday: 'long', timeZone: 'UTC',
}))
const weekdayFormat = computed(() => new Intl.DateTimeFormat(language.value, { weekday: 'short', timeZone: 'UTC' }))
const periodFormat = computed(() => new Intl.DateTimeFormat(language.value, {
  year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC',
}))

const halfWindow = computed(() => layout.value === 'compact' ? 3 : 7)
const firstDay = computed(() => anchorDay.value - halfWindow.value)
const lastDay = computed(() => anchorDay.value + halfWindow.value)
const spanCount = computed(() => lastDay.value - firstDay.value + 1)
const dateCells = computed(() => Array.from({ length: spanCount.value }, (_, index) => {
  const day = firstDay.value + index
  const date = dateFromDay(day)
  const number = date.getUTCDate()
  return {
    day,
    weekday: weekdayFormat.value.format(date),
    weekdayIndex: date.getUTCDay(),
    number: number === 1 ? `${date.getUTCMonth() + 1}/1` : number,
  }
}))
const periodText = computed(() => {
  const formatter = periodFormat.value as Intl.DateTimeFormat & { formatRange?: (start: Date, end: Date) => string }
  const start = dateFromDay(firstDay.value)
  const end = dateFromDay(lastDay.value)
  return formatter.formatRange?.(start, end) ?? `${formatter.format(start)} – ${formatter.format(end)}`
})
const spans = computed(() => items.value.map(calendarSpan))
const inWindow = computed(() => spans.value.filter(span => span.firstDay <= lastDay.value && span.lastDay >= firstDay.value))
const bars = computed(() => calendarBars(inWindow.value.filter(span => matchesTab(span.item)), firstDay.value, lastDay.value))
const dayItems = computed(() => spans.value
  .filter(span => span.firstDay <= selectedDay.value && span.lastDay >= selectedDay.value))
const agenda = computed(() => dayItems.value.map(span => span.item).filter(matchesTab).sort(compareItems))
const activeItems = computed(() => items.value.filter(item => item.start_time <= now.value && item.end_time > now.value))
const cards = computed(() => activeItems.value.filter(matchesTab).sort(compareItems))
const selectedItem = computed(() => inWindow.value.find(span => span.item.id === selectedId.value && matchesTab(span.item))?.item)

function t(source: string) {
  return labels[source]?.[language.value] || source
}

function matchesTab(item: CalendarItem) {
  return !selectedCategories.value.length || selectedCategories.value.includes(item.category)
}

function compareItems(left: CalendarItem, right: CalendarItem) {
  return left.end_time - right.end_time
    || (categoryOrder.get(left.category) ?? 99) - (categoryOrder.get(right.category) ?? 99)
    || left.start_time - right.start_time
    || left.source_order - right.source_order
}

function formatDateTime(timestamp: number) {
  return dateTimeFormat.value.format(new Date(timestamp * 1000))
}

function dayLabel(day: number) {
  return dayFormat.value.format(dateFromDay(day))
}

function categoryLabel(category: string) {
  return t(categoryLabels.get(category) || category)
}

function subtypeLabel(subtype?: string | null) {
  if (subtype === 'roulette') return t('转盘')
  if (subtype === 'pass') return 'PASS'
  return subtype || ''
}

function remainingTextUntil(timestamp: number) {
  const seconds = timestamp - now.value
  if (seconds < 60) return t('不足1分钟')
  const days = Math.floor(seconds / 86400)
  const hours = Math.floor((seconds % 86400) / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  const parts = []
  if (days) parts.push(`${days}${t('天')}`)
  if (hours || days) parts.push(`${hours}${t('小时')}`)
  if (!days) parts.push(`${minutes}${t('分钟')}`)
  return parts.join(' ')
}

function endsToday(item: CalendarItem) {
  return item.start_time <= now.value && item.end_time > now.value && calendarDay(item.end_time - 1) === today.value
}

function statusLabel(item: CalendarItem) {
  if (item.end_time <= now.value) return t('已结束')
  if (item.start_time > now.value) return t('未开始')
  if (item.end_time - now.value <= 6 * 3600) return t('最后6小时')
  if (endsToday(item)) return t('今日结束')
  if (item.end_time - now.value <= 86400) return t('即将结束')
  return t('进行中')
}

function itemTimings(item: CalendarItem) {
  const fields: { label: string; value: string; emphasis?: boolean }[] = [
    { label: t('开始'), value: formatDateTime(item.start_time) },
    { label: t('结束'), value: formatDateTime(item.end_time) },
  ]
  if (item.start_time > now.value) {
    fields.push({ label: t('距离开始'), value: remainingTextUntil(item.start_time), emphasis: true })
  } else if (item.end_time > now.value) {
    fields.push({ label: t('剩余'), value: remainingTextUntil(item.end_time), emphasis: true })
  }
  if (item.stage_end_time && item.stage_end_time > now.value && item.end_time > now.value) {
    fields.push(
      { label: t('Buff 重置'), value: formatDateTime(item.stage_end_time) },
      { label: t('距离Buff重置'), value: remainingTextUntil(item.stage_end_time), emphasis: true },
    )
  }
  return fields
}

function activityProps(item: CalendarItem) {
  return {
    item,
    category: categoryLabel(item.category),
    subtype: subtypeLabel(item.subtype),
    status: statusLabel(item),
    warning: item.start_time <= now.value && item.end_time > now.value && item.end_time - now.value <= 86400,
    timings: itemTimings(item),
    placeholder: t('暂无活动图'),
  }
}

function eventLabel(item: CalendarItem) {
  return `${item.title} · ${categoryLabel(item.category)} · ${formatDateTime(item.start_time)} – ${formatDateTime(item.end_time)}`
}

function agendaLabel(item: CalendarItem) {
  if (calendarDay(item.end_time - 1) === selectedDay.value) {
    const time = calendarDay(item.end_time) === selectedDay.value
      ? timeFormat.value.format(new Date(item.end_time * 1000)) : '24:00'
    return `${t('结束')} ${time}`
  }
  if (calendarDay(item.start_time) === selectedDay.value) {
    return `${t('开始')} ${timeFormat.value.format(new Date(item.start_time * 1000))}`
  }
  return categoryLabel(item.category)
}

function selectDay(day: number) {
  initialSelection = false
  selectedDay.value = day
  selectedId.value = null
}

function moveWeek(weeks: number) {
  anchorDay.value = weeks ? anchorDay.value + weeks * 7 : today.value
  selectDay(anchorDay.value)
}

function selectCategory(category: string) {
  initialSelection = false
  if (category === 'all') selectedCategories.value = []
  else {
    const index = selectedCategories.value.indexOf(category)
    if (index >= 0) selectedCategories.value.splice(index, 1)
    else selectedCategories.value.push(category)
  }
  if (!selectedItem.value) selectedId.value = null
}

function selectEvent(item: CalendarItem, fromAgenda = false) {
  initialSelection = false
  const { firstDay: start, lastDay: end } = calendarSpan(item)
  selectedDay.value = Math.max(firstDay.value, start, Math.min(selectedDay.value, end))
  selectedId.value = item.id
  if (fromAgenda || layout.value === 'stacked') {
    void nextTick(() => {
      detailColumn.value?.focus({ preventScroll: true })
      detailColumn.value?.scrollIntoView({ block: 'nearest' })
    })
  }
}

async function loadCalendar(forceRefresh = false) {
  const sequence = ++loadSequence
  const requestedLanguage = language.value
  if (snapshotLanguage !== requestedLanguage) {
    hasSnapshot.value = false
    items.value = []
    updatedAt.value = 0
  }
  loading.value = !hasSnapshot.value
  refreshing.value = forceRefresh
  loadFailed.value = false
  try {
    const params = new URLSearchParams({ language: requestedLanguage, scope: 'timeline' })
    if (forceRefresh) params.set('refresh', '1')
    const result = await api.get(`/api/calendar?${params.toString()}`)
    if (sequence !== loadSequence) return
    if (!Array.isArray(result.items)) throw new Error(t('活动数据加载失败'))
    items.value = result.items.filter((item: CalendarItem) => Number.isSafeInteger(item?.start_time)
      && Number.isSafeInteger(item.end_time) && item.start_time > 0 && item.end_time > item.start_time)
    updatedAt.value = Number(result.updated_at || 0)
    snapshotLanguage = requestedLanguage
    hasSnapshot.value = true
    now.value = Math.floor(Date.now() / 1000)
    if (initialSelection) {
      initialSelection = false
      if (layout.value !== 'compact') {
        const featured = activeItems.value.find(item => matchesTab(item) && item.category === 'character_gacha')
          ?? activeItems.value.find(matchesTab)
        if (featured) selectedId.value = featured.id
      }
    }
  } catch (exception: unknown) {
    if (sequence !== loadSequence) return
    loadFailed.value = true
    emit('error', exception instanceof Error ? exception.message : t('活动数据加载失败'))
  } finally {
    if (sequence === loadSequence) {
      loading.value = false
      refreshing.value = false
    }
  }
}

function updateLayout(width: number) {
  layout.value = width < 610 ? 'compact' : width < 860 ? 'stacked' : 'wide'
  if (selectedDay.value < firstDay.value || selectedDay.value > lastDay.value) anchorDay.value = selectedDay.value
}

watch(today, (day, previous) => {
  if (selectedDay.value === previous) selectedDay.value = day
  if (anchorDay.value === previous && Math.abs(selectedDay.value - day) <= halfWindow.value) anchorDay.value = day
})
watch(viewMode, value => localStorage.setItem('nkas-calendar-view', value))
watch(selectedCategories, value => localStorage.setItem('nkas-calendar-categories', JSON.stringify(value)), { deep: true })
watch(language, () => loadCalendar())
onMounted(() => {
  if (root.value) {
    updateLayout(root.value.clientWidth)
    observer = new ResizeObserver(([entry]) => updateLayout(entry.contentRect.width))
    observer.observe(root.value)
  }
  void loadCalendar()
  clockTimer = window.setInterval(() => {
    const previous = now.value
    now.value = Math.floor(Date.now() / 1000)
    const crossedStageBoundary = items.value.some(item => item.stage_end_time
      && previous < item.stage_end_time && now.value >= item.stage_end_time)
    if (!loading.value && !refreshing.value && (crossedStageBoundary || calendarDay(previous) !== today.value)) {
      void loadCalendar()
    }
  }, 60 * 1000)
})
onBeforeUnmount(() => {
  loadSequence += 1
  observer?.disconnect()
  window.clearInterval(clockTimer)
})
</script>

<template>
  <section ref="root" class="card event-calendar" :data-layout="layout" aria-labelledby="event-calendar-title">
    <header class="calendar-head">
      <div class="calendar-heading">
        <span class="calendar-icon"><AppIcon name="calendar" color="currentColor" :size="18" /></span>
        <h2 id="event-calendar-title">{{ t('活动日历') }}</h2>
        <a class="calendar-source" :href="officialUrl" :aria-label="t('查看官方活动日历')"
          target="_blank" rel="noopener noreferrer" :title="updatedAt ? `${t('更新于')} ${formatDateTime(updatedAt)}` : undefined">
          {{ updatedAt ? `${t('更新于')} ${formatDateTime(updatedAt)}` : t('查看官方活动日历') }}
          <AppIcon name="external" :size="12" />
        </a>
      </div>
      <div class="calendar-actions">
        <div class="calendar-views" role="group" :aria-label="t('显示方式')">
          <button v-for="mode in viewModes" :key="mode.key" class="btn sm" type="button"
            :aria-pressed="viewMode === mode.key" @click="viewMode = mode.key">{{ t(mode.label) }}</button>
        </div>
        <button class="btn sm calendar-refresh" type="button" :disabled="loading || refreshing" @click="loadCalendar(true)">
          <span :class="{ spinning: refreshing }"><AppIcon name="refresh" color="currentColor" :size="14" /></span>
          {{ t('刷新') }}
        </button>
      </div>
    </header>

    <p v-if="loadFailed && hasSnapshot" class="calendar-notice" role="status">{{ t('刷新失败，显示上次获取的数据。') }}</p>
    <p v-if="loading" class="calendar-empty" role="status">{{ t('加载中…') }}</p>
    <p v-else-if="loadFailed && !hasSnapshot" class="calendar-empty" role="status">{{ t('活动数据加载失败') }}</p>
    <template v-else>
      <div v-if="viewMode === 'calendar'" class="calendar-toolbar">
        <div class="calendar-period">
          <strong aria-live="polite">{{ periodText }}</strong><span>{{ t('本地时间') }}</span>
        </div>
        <div class="calendar-navigation">
          <button class="btn sm week-arrow previous" type="button" :aria-label="t('上一周')" @click="moveWeek(-1)">
            <AppIcon name="arrow-right" :size="14" />
          </button>
          <button class="btn sm" type="button" @click="moveWeek(0)">{{ t('今天') }}</button>
          <button class="btn sm week-arrow" type="button" :aria-label="t('下一周')" @click="moveWeek(1)">
            <AppIcon name="arrow-right" :size="14" />
          </button>
        </div>
      </div>
      <div class="calendar-filters" role="group" :aria-label="t('活动分类')">
        <button v-for="tab in tabs" :key="tab.key" class="btn sm calendar-filter" type="button" :data-category="tab.key"
          :aria-pressed="tab.key === 'all' ? !selectedCategories.length : selectedCategories.includes(tab.key)" @click="selectCategory(tab.key)">
          <span v-if="tab.key !== 'all'" class="kind-dot" aria-hidden="true"></span>{{ t(tab.label) }}
        </button>
      </div>

      <div v-if="viewMode === 'calendar'" class="calendar-content">
        <div class="calendar-frame" :style="{ '--calendar-columns': spanCount }">
          <div class="calendar-days" role="group" :aria-label="t('选择日期')">
            <button v-for="cell in dateCells" :key="cell.day" type="button" class="calendar-day"
              :data-weekday="cell.weekdayIndex" :class="{ 'is-today': cell.day === today }" :aria-current="cell.day === today ? 'date' : undefined"
              :aria-pressed="cell.day === selectedDay" :aria-label="dayLabel(cell.day)" @click="selectDay(cell.day)">
              <span>{{ cell.day === today ? t('今天') : cell.weekday }}</span><b>{{ cell.number }}</b>
            </button>
          </div>
          <div v-if="layout !== 'compact'" class="calendar-tracks">
            <div class="calendar-lines" aria-hidden="true">
              <span v-for="cell in dateCells" :key="cell.day"
                :class="{ 'is-today': cell.day === today, 'is-selected': cell.day === selectedDay }"></span>
            </div>
            <div v-if="bars.length" class="calendar-bars" role="group" :aria-label="t('跨日活动')">
              <button v-for="bar in bars" :key="bar.item.id" type="button" class="calendar-bar"
                :data-category="bar.item.category" :style="{ gridColumn: bar.column, gridRow: bar.row }"
                :aria-pressed="selectedItem?.id === bar.item.id" :title="eventLabel(bar.item)"
                :aria-label="eventLabel(bar.item)" @click="selectEvent(bar.item)">
                <span v-if="bar.continuesBefore && bar.days > 1" class="bar-continuation" aria-hidden="true">‹</span>
                <span class="bar-category">{{ categoryLabel(bar.item.category) }}</span>
                <span class="bar-title">{{ bar.item.title }}</span>
                <span v-if="endsToday(bar.item) && bar.days >= 4" class="bar-ending">{{ t('今日结束') }}</span>
                <span v-if="bar.continuesAfter && bar.days > 1" class="bar-continuation bar-end" aria-hidden="true">›</span>
              </button>
            </div>
            <p v-else class="calendar-empty track-empty">{{ t(inWindow.length ? '暂无匹配的活动' : '暂无该时段数据') }}</p>
          </div>
        </div>

        <aside ref="detailColumn" class="calendar-inspect" tabindex="-1" :aria-label="t(selectedItem ? '活动详情' : '当日活动')">
          <EventCalendarActivity v-if="selectedItem" :key="selectedItem.id" v-bind="activityProps(selectedItem)" eager />
          <div v-else class="calendar-agenda">
            <h3>{{ dayLabel(selectedDay) }}</h3>
            <div v-if="agenda.length" class="agenda-list">
              <button v-for="item in agenda" :key="item.id" type="button" class="agenda-event"
                :data-category="item.category" @click="selectEvent(item, true)">
                <span class="kind-dot" aria-hidden="true"></span>
                <span class="agenda-title">{{ item.title }}</span>
                <span class="agenda-time">{{ agendaLabel(item) }}</span>
              </button>
            </div>
            <p v-else class="agenda-empty">{{ t(dayItems.length ? '暂无匹配的活动' : '暂无该时段数据') }}</p>
          </div>
        </aside>
      </div>
      <div v-else-if="cards.length" class="event-grid">
        <EventCalendarActivity v-for="item in cards" :key="item.id" v-bind="activityProps(item)" />
      </div>
      <p v-else class="calendar-empty">{{ t(activeItems.length ? '暂无匹配的活动' : '暂无进行中的活动') }}</p>
    </template>
  </section>
</template>

<style scoped>
.event-calendar {
  --calendar-surface:var(--bg);
  --calendar-subtle:var(--card);
  --calendar-alert:#a3441c;
  --calendar-thursday-ink:#6045a0;
  --calendar-weekend-ink:#91461d;
  --calendar-selected-ink:#fff;
  --calendar-today-edge:rgba(0,153,255,.32);
  --calendar-bar-alpha:.1;
  --calendar-bar-hover:.16;
  --calendar-bar-selected:.22;
  --calendar-inset:20px;
  margin-top:30px;
  padding-bottom:var(--calendar-inset);
  overflow:hidden;
  background:var(--calendar-surface);
}
:global([data-theme='dark'] .event-calendar) {
  --calendar-surface:var(--card);
  --calendar-subtle:var(--card-2);
  --calendar-alert:#ffae86;
  --calendar-thursday-ink:#baa7ff;
  --calendar-weekend-ink:#f4b387;
  --calendar-selected-ink:#102230;
  --calendar-today-edge:rgba(64,176,255,.45);
  --calendar-bar-alpha:.18;
  --calendar-bar-hover:.25;
  --calendar-bar-selected:.34;
}
[data-category] { --calendar-item-rgb:0, 153, 255; --calendar-item-wash:rgba(var(--calendar-item-rgb), var(--calendar-bar-alpha)); }
[data-category='version_event'] { --calendar-item-rgb:133, 89, 220; }
[data-category='raid'] { --calendar-item-rgb:35, 157, 113; }
[data-category='simulation_room'] { --calendar-item-rgb:224, 143, 53; }
[data-category='skin_gacha'] { --calendar-item-rgb:194, 75, 147; }
[data-category='arena'] { --calendar-item-rgb:111, 143, 176; }
.calendar-head, .calendar-toolbar { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:10px 16px; padding:14px var(--calendar-inset); }
.calendar-head { border-bottom:1px solid var(--border); }
.calendar-heading, .calendar-actions, .calendar-views, .calendar-period, .calendar-navigation { display:flex; align-items:center; flex-wrap:wrap; gap:8px; }
.calendar-heading { gap:10px; }
.calendar-heading h2 { font-size:17px; font-weight:700; }
.calendar-icon { display:grid; width:34px; height:34px; place-items:center; border-radius:9px; background:var(--accent-soft); color:var(--accent-2); }
.calendar-source { display:inline-flex; align-items:center; gap:4px; padding:4px 0; color:var(--text-2); font-size:11px; text-decoration:none; transition:color .16s; }
.calendar-source:is(:hover, :focus-visible) { color:var(--accent-2); }
.calendar-views { gap:3px; padding:3px; border-radius:9px; background:var(--calendar-subtle); }
.calendar-views .btn { min-width:52px; border-color:transparent; border-radius:7px; background:transparent; color:var(--text-2); }
.calendar-views .btn[aria-pressed='true'] { border-color:transparent; background:var(--calendar-surface); color:var(--text); box-shadow:0 1px 4px rgba(0,0,0,.08); font-weight:650; }
.calendar-refresh > span { display:inline-flex; }
.calendar-refresh .spinning { animation:calendar-spin 1s linear infinite; }
@keyframes calendar-spin { to { transform:rotate(360deg); } }
.calendar-toolbar { padding-block:18px 10px; }
.calendar-period { color:var(--text-2); font-size:12px; }
.calendar-period strong { color:var(--text); font-size:16px; font-weight:650; letter-spacing:-.02em; font-variant-numeric:tabular-nums; }
.calendar-period > span { font-size:11px; }
.calendar-navigation { gap:6px; }
.calendar-navigation .btn { border-color:var(--border); border-radius:8px; background:transparent; }
.week-arrow.btn { min-width:32px; padding-inline:6px; }
.week-arrow.previous .app-icon { transform:rotate(180deg); }
.calendar-filters { display:flex; flex-wrap:wrap; gap:5px; padding:0 var(--calendar-inset) 14px; }
.calendar-head + .calendar-filters, .calendar-notice + .calendar-filters { padding-top:14px; }
.calendar-filter.btn { gap:7px; min-height:30px; border-color:transparent; background:transparent; color:var(--text-2); transition:background .16s,color .16s; }
.calendar-filter.btn:hover { border-color:transparent; background:var(--calendar-item-wash); color:var(--text); }
.calendar-filter[aria-pressed='true'] { border-color:transparent; background:var(--calendar-item-wash); color:var(--text); font-weight:650; }
.kind-dot { flex:none; width:7px; height:7px; border-radius:50%; background:rgb(var(--calendar-item-rgb)); }
.calendar-notice { padding:10px var(--calendar-inset) 0; color:var(--calendar-alert); font-size:12px; }
.calendar-empty { padding:28px 12px 12px; color:var(--text-2); font-size:13px; text-align:center; }
.calendar-content { display:grid; grid-template-columns:minmax(0, 1fr) minmax(250px, 30%); align-items:start; gap:16px; padding-inline:var(--calendar-inset); }
.calendar-frame { min-width:0; overflow:hidden; border:1px solid var(--border); border-radius:10px; }
.calendar-days, .calendar-lines, .calendar-bars { display:grid; grid-template-columns:repeat(var(--calendar-columns), minmax(0, 1fr)); }
.calendar-days { border-bottom:1px solid var(--border); background:var(--calendar-subtle); }
.calendar-day { display:grid; min-width:0; min-height:60px; place-content:center; justify-items:center; gap:3px; padding:5px 1px; border:0; border-inline-end:1px solid var(--border); background:transparent; color:var(--text); transition:background .16s; }
.calendar-day span { color:var(--text-2); font-size:11px; white-space:nowrap; }
.calendar-day[data-weekday='4'] { background:var(--violet-soft); }
.calendar-day[data-weekday='4'] span { color:var(--calendar-thursday-ink); font-weight:650; }
.calendar-day:is([data-weekday='0'], [data-weekday='6']) { background:var(--yellow-soft); }
.calendar-day:is([data-weekday='0'], [data-weekday='6']) span { color:var(--calendar-weekend-ink); font-weight:650; }
.calendar-day b { display:grid; min-width:28px; min-height:28px; padding-inline:3px; place-items:center; border-radius:8px; font-size:13px; font-weight:650; font-variant-numeric:tabular-nums; transition:background .16s,color .16s; }
.calendar-day:last-child, .calendar-lines > span:last-child { border-inline-end:0; }
.calendar-day.is-today, .calendar-lines .is-today { background:var(--accent-soft); box-shadow:inset 1px 0 0 var(--calendar-today-edge), inset -1px 0 0 var(--calendar-today-edge); }
.calendar-day.is-today span { color:var(--accent-2); font-weight:650; }
.calendar-day[aria-pressed='true'] { background:var(--accent-soft); }
.calendar-day[aria-pressed='true'] span { color:var(--accent-2); }
.calendar-day[aria-pressed='true'] b { background:var(--accent-2); color:var(--calendar-selected-ink); }
.calendar-day:not(.is-today):hover { background:var(--button-bg-hover); }
.calendar-tracks { position:relative; min-height:48px; }
.calendar-lines { position:absolute; inset:0; pointer-events:none; }
.calendar-lines > span { border-inline-end:1px solid var(--border); }
.calendar-lines .is-selected:not(.is-today) { background:var(--accent-soft); }
.calendar-bars { position:relative; grid-auto-rows:30px; gap:5px 0; padding:8px 0; }
.calendar-bar {
  --bar-fill:var(--calendar-item-wash);
  display:flex; min-width:0; align-items:center; gap:6px; margin-inline:3px; padding:0 9px;
  border:0; border-radius:6px;
  background:linear-gradient(var(--bar-fill), var(--bar-fill)) var(--calendar-surface);
  color:var(--text); text-align:start; font-size:12px; font-weight:500;
  transition:background .16s;
}
.calendar-bar:hover { --bar-fill:rgba(var(--calendar-item-rgb), var(--calendar-bar-hover)); }
.calendar-bar[aria-pressed='true'] { --bar-fill:rgba(var(--calendar-item-rgb), var(--calendar-bar-selected)); font-weight:600; }
.calendar-day:focus-visible, .calendar-bar:focus-visible, .agenda-event:focus-visible { outline:2px solid var(--accent-2); outline-offset:-2px; }
.bar-category { flex:none; color:var(--text-2); font-size:11px; font-weight:500; }
.bar-title { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.bar-continuation { flex:none; color:var(--text-2); font-size:15px; }
.bar-end, .bar-ending { margin-inline-start:auto; }
.bar-ending { flex:none; color:var(--calendar-alert); font-size:11px; font-weight:650; white-space:nowrap; }
.track-empty { position:relative; padding:22px 10px; }
.calendar-inspect { min-width:0; }
.calendar-agenda { padding:14px; border:1px solid var(--border); border-radius:10px; background:var(--calendar-subtle); }
.calendar-agenda h3 { font-size:15px; font-weight:600; line-height:1.5; }
.agenda-list { display:grid; gap:6px; margin-top:12px; }
.agenda-event { display:flex; flex-wrap:wrap; align-items:center; gap:5px 8px; min-height:40px; padding:8px 10px; border:0; border-radius:7px; background:var(--calendar-surface); color:var(--text); text-align:start; font-size:12px; transition:background .16s; }
.agenda-event:hover { background:var(--calendar-item-wash); }
.agenda-title { overflow-wrap:anywhere; line-height:1.5; }
.agenda-time { margin-inline-start:auto; color:var(--text-2); font-size:11px; font-variant-numeric:tabular-nums; }
.agenda-empty { margin-top:10px; color:var(--text-2); font-size:12px; line-height:1.6; }
.event-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(min(100%, 290px), 1fr)); gap:16px; padding-inline:var(--calendar-inset); }
.event-grid :deep(.calendar-activity) { transition:border-color .18s,box-shadow .18s,transform .18s; }
.event-grid :deep(.calendar-activity):hover { border-color:rgba(var(--calendar-item-rgb), .4); box-shadow:var(--shadow-hover); transform:translateY(-2px); }
.event-calendar[data-layout='stacked'] .calendar-content, .event-calendar[data-layout='compact'] .calendar-content { grid-template-columns:minmax(0, 1fr); }
.event-calendar[data-layout='compact'] { --calendar-inset:12px; }
.event-calendar[data-layout='compact'] .calendar-heading { flex:1 1 100%; }
.event-calendar[data-layout='compact'] .calendar-actions { width:100%; justify-content:space-between; }
.event-calendar[data-layout='compact'] .calendar-views { flex:1; }
.event-calendar[data-layout='compact'] .calendar-views .btn { flex:1; }
.event-calendar[data-layout='compact'] .calendar-days { border-bottom:0; }
@media (pointer:coarse) {
  .calendar-actions .btn, .calendar-navigation .btn, .calendar-filter, .agenda-event { min-height:44px; }
  .week-arrow.btn { min-width:44px; }
  .calendar-bars { grid-auto-rows:44px; }
}
@media (prefers-reduced-motion:reduce) {
  .calendar-refresh .spinning { animation:none; }
  .calendar-day, .calendar-day b, .calendar-bar, .agenda-event, .event-grid :deep(.calendar-activity) { transition:none; }
}
</style>
