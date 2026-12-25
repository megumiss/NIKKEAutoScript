<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api } from '../api/client'
import { t, uiLanguage } from '../i18n'
import { useInstancesStore } from '../stores/instances'
import AppIcon from './AppIcon.vue'
import CampaignMap, {
  type Block,
  type ChapterFacilities,
  type CollectiblePin,
  type CollectibleStatus,
  type Enemy,
  type Goal,
  type MechanismState,
  type PlannedRoutes,
  type Point,
  type RememberedEnemy,
} from './CampaignMap.vue'
import CampaignMarker from './CampaignMarker.vue'

const props = defineProps<{ name: string }>()

type Counts = Record<CollectibleStatus, number>
type ChapterRow = {
  chapter: number
  name: string
  total: number
  list_collected: number | null
  list_total: number | null
  list_source: string
  list_updated_at: number
  unlocked: boolean | null
  last_run_at: number
  is_full: boolean
  counts: Counts
  near_ex_count: number
  off_mesh_count: number
}
type OverviewPayload = {
  instance: string
  difficulty: 'normal' | 'hard'
  updated_at: number
  summary: Counts & { total_items: number; chapters_full: number; chapters_with_items: number }
  chapters: ChapterRow[]
}
type DetailItem = CollectiblePin & {
  index: number
  category: string
  world_xyz: [number, number, number]
  nearest_ex_label: string | null
  nearest_ex_dist: number | null
  edge_projected: boolean
  off_mesh_dist: number
  manual: boolean
  updated_at: number
}
type ChapterDetail = {
  instance: string
  chapter: number
  name: string
  difficulty: 'normal' | 'hard'
  map: { size: Point; digest: string }
  list_collected: number | null
  list_total: number | null
  list_source: string
  list_updated_at: number
  unlocked: boolean | null
  last_run_at: number
  counts: Counts
  items: DetailItem[]
  ex_markers: Array<{ id: string; kind: 'ex'; position: Point }>
  facilities: ChapterFacilities
  blocks: Block[]
}

type LiveSnapshot = {
  chapter: number
  difficulty: 'normal' | 'hard' | 'story'
  captured_at: number
  localization: string
  squad: Point | null
  enemies: Enemy[]
  memory?: {
    enemies: RememberedEnemy[]
    blocks: Block[]
    goal?: Goal
    route_goal?: Goal | null
    routes?: PlannedRoutes
    mechanisms?: { id: string; state: MechanismState }[]
  }
}

const instances = useInstancesStore()
const difficulty = ref<'normal' | 'hard'>('normal')
const chapterFilter = ref<'all' | 'missing' | 'issues'>('all')
const itemStatusFilter = ref<'all' | CollectibleStatus>('all')
const overviewCollapsed = ref(true)
const overview = ref<OverviewPayload | null>(null)
const selectedChapter = ref<number | null>(null)
const detail = ref<ChapterDetail | null>(null)
const selectedItemId = ref<string | null>(null)
const loadingOverview = ref(false)
const loadingDetail = ref(false)
const mutating = ref(false)
const error = ref('')
const mapError = ref(false)
const liveSnapshot = ref<LiveSnapshot | null>(null)
const liveRunning = ref(false)
let overviewGen = 0
let detailGen = 0
let liveGen = 0
let lastFollowedLiveKey = ''

const statusMeta: Record<CollectibleStatus, { label: string; cls: string }> = {
  confirmed: { label: '确定已收集', cls: 'st-confirmed' },
  likely_collected: { label: '可能已收集', cls: 'st-likely' },
  uncollected: { label: '未检查', cls: 'st-uncollected' },
  blocked_ex: { label: 'EX 阻挡', cls: 'st-ex' },
  unreachable: { label: '不可达', cls: 'st-unreachable' },
}

const categoryLabels: Record<string, string> = {
  bgm: 'BGM',
  memory: '遗失物/记忆',
  item: '收集品',
}

const filteredChapters = computed(() => {
  const rows = overview.value?.chapters ?? []
  if (chapterFilter.value === 'missing') {
    return rows.filter(ch => ch.total > 0 && !ch.is_full)
  }
  if (chapterFilter.value === 'issues') {
    return rows.filter(ch => ch.counts.blocked_ex > 0 || ch.counts.unreachable > 0 || ch.counts.likely_collected > 0)
  }
  return rows
})

const filteredItems = computed(() => {
  const items = detail.value?.items ?? []
  if (itemStatusFilter.value === 'all') return items
  return items.filter(it => it.status === itemStatusFilter.value)
})

const detailMapUrl = computed(() => {
  if (!detail.value || !props.name) return ''
  return `/api/${encodeURIComponent(props.name)}/campaign/map/${detail.value.chapter}?v=${detail.value.map.digest}`
})

const detailExEnemies = computed<Enemy[]>(() => (detail.value?.ex_markers ?? []).map(m => ({ kind: 'ex', position: m.position })))

const isViewingLiveChapter = computed(() => Boolean(
  liveSnapshot.value
  && detail.value
  && liveSnapshot.value.chapter === detail.value.chapter
  && liveSnapshot.value.difficulty === detail.value.difficulty,
))

const liveSquad = computed<Point | null>(() => (isViewingLiveChapter.value ? liveSnapshot.value?.squad ?? null : null))
const liveEnemies = computed<Enemy[]>(() => {
  if (!isViewingLiveChapter.value || !liveSnapshot.value) return detailExEnemies.value
  return liveSnapshot.value.enemies.length ? liveSnapshot.value.enemies : detailExEnemies.value
})
const liveRemembered = computed<RememberedEnemy[]>(() => (isViewingLiveChapter.value ? liveSnapshot.value?.memory?.enemies ?? [] : []))
const liveBlocks = computed<Block[]>(() => {
  if (isViewingLiveChapter.value && liveSnapshot.value?.memory) {
    return liveSnapshot.value.memory.blocks ?? []
  }
  return detail.value?.blocks ?? []
})
const liveGoal = computed<Goal | null>(() => (isViewingLiveChapter.value ? liveSnapshot.value?.memory?.goal ?? null : null))
const liveRouteGoal = computed<Goal | null>(() => (isViewingLiveChapter.value ? liveSnapshot.value?.memory?.route_goal ?? null : null))
const liveRoutes = computed<PlannedRoutes>(() => (isViewingLiveChapter.value ? liveSnapshot.value?.memory?.routes ?? {} : {}))
const liveMechanismStates = computed<Record<string, MechanismState>>(() => {
  if (!isViewingLiveChapter.value || !liveSnapshot.value?.memory?.mechanisms) return {}
  return Object.fromEntries(
    liveSnapshot.value.memory.mechanisms.map(item => [item.id, item.state === 'on' ? 'on' : 'unknown']),
  )
})
const goalKinds: Record<string, string> = {
  enemy: '敌人',
  trigger: '地面机关',
  scout: '定点侦察',
  advance: '沿路推进',
  collectible: '收集品',
}

function jumpToLiveChapter() {
  if (!liveSnapshot.value) return
  const targetCh = liveSnapshot.value.chapter
  const targetDiff = liveSnapshot.value.difficulty
  if (targetDiff !== 'normal' && targetDiff !== 'hard') return
  if (difficulty.value !== targetDiff) {
    difficulty.value = targetDiff
    selectedChapter.value = targetCh
    void fetchOverview(true)
    return
  }
  selectChapter(targetCh)
}

async function fetchLiveSnapshot() {
  if (!props.name) return
  const gen = ++liveGen
  try {
    const res = await api.get(`/api/${encodeURIComponent(props.name)}/campaign`) as {
      running: boolean
      snapshot: LiveSnapshot | null
    }
    if (gen !== liveGen) return
    liveRunning.value = Boolean(res.running)
    liveSnapshot.value = res.snapshot
    if (res.running && res.snapshot?.chapter && res.snapshot.chapter >= 1) {
      const liveKey = `${res.snapshot.difficulty}:${res.snapshot.chapter}`
      if (liveKey !== lastFollowedLiveKey) {
        lastFollowedLiveKey = liveKey
        jumpToLiveChapter()
      }
    } else if (!res.running) {
      lastFollowedLiveKey = ''
    }
  } catch {
    // 实时快照不可用时静默回退到静态收集品视图
  }
}

const currentChapterIndex = computed(() => {
  const rows = overview.value?.chapters ?? []
  if (selectedChapter.value === null) return -1
  return rows.findIndex(ch => ch.chapter === selectedChapter.value)
})

function stepChapter(delta: number) {
  const rows = overview.value?.chapters ?? []
  const idx = currentChapterIndex.value
  if (idx < 0) return
  const next = rows[idx + delta]
  if (next) selectChapter(next.chapter)
}

function formatProgress(ch: { list_collected: number | null; list_total: number | null; total: number; counts: Counts }) {
  if (ch.list_collected != null && ch.list_total != null) {
    return `${ch.list_collected}/${ch.list_total}`
  }
  return `${ch.counts.confirmed}/${ch.total}`
}

function formatTime(ts: number) {
  if (!ts) return '—'
  return new Date(ts * 1000).toLocaleString(uiLanguage.value)
}

function barWidth(count: number, total: number) {
  if (!total || count <= 0) return '0%'
  return `${Math.min(100, (count / total) * 100).toFixed(1)}%`
}

async function fetchOverview(keepSelection = true) {
  if (!props.name) return
  const gen = ++overviewGen
  loadingOverview.value = true
  try {
    const res = await api.get(
      `/api/${encodeURIComponent(props.name)}/campaign/collectibles?difficulty=${difficulty.value}`,
    ) as OverviewPayload
    if (gen !== overviewGen) return
    overview.value = res
    error.value = ''
    if (!keepSelection || selectedChapter.value === null) {
      const firstNeed = res.chapters.find(c => c.total > 0 && !c.is_full) ?? res.chapters.find(c => c.total > 0)
      if (firstNeed) {
        selectedChapter.value = firstNeed.chapter
        void fetchDetail(firstNeed.chapter)
      } else {
        selectedChapter.value = null
        detail.value = null
      }
    } else if (selectedChapter.value !== null) {
      void fetchDetail(selectedChapter.value)
    }
  } catch (err) {
    if (gen === overviewGen) error.value = String(err)
  } finally {
    if (gen === overviewGen) loadingOverview.value = false
  }
}

async function fetchDetail(chapter: number) {
  if (!props.name) return
  const gen = ++detailGen
  loadingDetail.value = true
  try {
    const res = await api.get(
      `/api/${encodeURIComponent(props.name)}/campaign/collectibles/${chapter}?difficulty=${difficulty.value}`,
    ) as ChapterDetail
    if (gen !== detailGen) return
    detail.value = res
    mapError.value = false
    if (selectedItemId.value && !res.items.some(it => it.id === selectedItemId.value)) {
      selectedItemId.value = null
    }
    error.value = ''
  } catch (err) {
    if (gen === detailGen) error.value = String(err)
  } finally {
    if (gen === detailGen) loadingDetail.value = false
  }
}

function selectChapter(chapter: number) {
  selectedChapter.value = chapter
  selectedItemId.value = null
  itemStatusFilter.value = 'all'
  void fetchDetail(chapter)
}

function onSelectMapItem(itemId: string) {
  selectedItemId.value = itemId
  const el = document.getElementById(`col-item-${itemId}`)
  el?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
}

async function toggleItemStatus(item: DetailItem) {
  if (!detail.value || mutating.value) return
  mutating.value = true
  const nextStatus: CollectibleStatus = item.status === 'confirmed' ? 'uncollected' : 'confirmed'
  try {
    const updated = await api.post(
      `/api/${encodeURIComponent(props.name)}/campaign/collectibles/${detail.value.chapter}/item`,
      { difficulty: difficulty.value, item_id: item.id, status: nextStatus },
    ) as ChapterDetail
    detail.value = updated
    await fetchOverview(true)
  } catch (err) {
    error.value = String(err)
  } finally {
    mutating.value = false
  }
}

async function resetChapter() {
  if (!detail.value || mutating.value) return
  mutating.value = true
  try {
    const updated = await api.post(
      `/api/${encodeURIComponent(props.name)}/campaign/collectibles/${detail.value.chapter}/reset`,
      { difficulty: difficulty.value, clear_list_progress: false },
    ) as ChapterDetail
    detail.value = updated
    await fetchOverview(true)
  } catch (err) {
    error.value = String(err)
  } finally {
    mutating.value = false
  }
}

watch(() => props.name, () => {
  liveSnapshot.value = null
  liveRunning.value = false
  lastFollowedLiveKey = ''
  selectedChapter.value = null
  detail.value = null
  void fetchOverview(false)
  void fetchLiveSnapshot()
}, { immediate: true })

watch(difficulty, () => {
  if (!props.name) return
  if (selectedChapter.value !== null && liveSnapshot.value && liveSnapshot.value.difficulty === difficulty.value && liveSnapshot.value.chapter === selectedChapter.value) {
    void fetchOverview(true)
    return
  }
  selectedChapter.value = null
  detail.value = null
  void fetchOverview(false)
})

// 收集品任务运行时每推送新快照，同步实时位置/路径与持久化的收集品状态
watch([
  () => instances.campaignRevisions[props.name],
  () => instances.instances.find(item => item.name === props.name)?.state,
], () => {
  if (!props.name) return
  void fetchLiveSnapshot()
  void fetchOverview(true)
})
</script>

<template>
  <article class="card collectible-panel">
    <header class="col-head">
      <div>
        <h3>{{ t('收集品进度与补漏') }}</h3>
        <span class="sub">
          {{ t('区分确定已收集、可能已收集与异常跳过点位，支持点击地图与手动核销补漏。') }}
        </span>
      </div>
      <div class="col-head-controls">
        <div class="diff-tabs" role="tablist">
          <button
            type="button"
            class="diff-btn"
            :class="{ active: difficulty === 'normal' }"
            @click="difficulty = 'normal'"
          >
            {{ t('普通') }} · NORMAL
          </button>
          <button
            type="button"
            class="diff-btn hard"
            :class="{ active: difficulty === 'hard' }"
            @click="difficulty = 'hard'"
          >
            {{ t('困难') }} · HARD
          </button>
        </div>
        <button type="button" class="btn sm" :disabled="loadingOverview" @click="fetchOverview(true)">
          <AppIcon name="refresh" :size="13" /> {{ t('刷新') }}
        </button>
      </div>
    </header>

    <div v-if="overview" class="col-summary-bar">
      <div class="kpi">
        <span class="kpi-label">{{ t('已满章节') }}</span>
        <strong>{{ overview.summary.chapters_full }} / {{ overview.summary.chapters_with_items }}</strong>
      </div>
      <div class="kpi st-confirmed">
        <span class="kpi-label">{{ t('确定已收集') }}</span>
        <strong>{{ overview.summary.confirmed }}</strong>
      </div>
      <div class="kpi st-likely">
        <span class="kpi-label">{{ t('可能已收集') }}</span>
        <strong>{{ overview.summary.likely_collected }}</strong>
      </div>
      <div class="kpi st-uncollected">
        <span class="kpi-label">{{ t('未检查') }}</span>
        <strong>{{ overview.summary.uncollected }}</strong>
      </div>
      <div class="kpi st-ex">
        <span class="kpi-label">{{ t('EX 阻挡') }}</span>
        <strong>{{ overview.summary.blocked_ex }}</strong>
      </div>
      <div class="kpi st-unreachable">
        <span class="kpi-label">{{ t('地形/旋转不可达') }}</span>
        <strong>{{ overview.summary.unreachable }}</strong>
      </div>
    </div>

    <section class="chapter-grid-section" :class="{ collapsed: overviewCollapsed }">
      <div class="section-bar overview-toggle-bar">
        <button
          type="button"
          class="overview-toggle"
          :aria-expanded="!overviewCollapsed"
          @click="overviewCollapsed = !overviewCollapsed"
        >
          <span class="toggle-chevron" :class="{ open: !overviewCollapsed }">›</span>
          <b>{{ t('章节总览') }} ({{ filteredChapters.length }})</b>
          <span class="toggle-hint">{{ overviewCollapsed ? t('点击展开') : t('点击收起') }}</span>
        </button>
        <div v-if="!overviewCollapsed" class="filter-pills">
          <button type="button" class="pill" :class="{ active: chapterFilter === 'all' }" @click="chapterFilter = 'all'">
            {{ t('全部章节') }}
          </button>
          <button type="button" class="pill" :class="{ active: chapterFilter === 'missing' }" @click="chapterFilter = 'missing'">
            {{ t('仅看未满') }}
          </button>
          <button type="button" class="pill" :class="{ active: chapterFilter === 'issues' }" @click="chapterFilter = 'issues'">
            {{ t('需排查/补漏') }}
          </button>
        </div>
      </div>

      <template v-if="!overviewCollapsed">
        <div v-if="!filteredChapters.length" class="col-empty">
          {{ loadingOverview ? t('加载中…') : t('当前筛选条件下暂无章节。') }}
        </div>
        <div v-else class="chapter-grid">
          <button
            v-for="ch in filteredChapters"
            :key="ch.chapter"
            type="button"
            class="chapter-card"
            :class="{ selected: selectedChapter === ch.chapter, full: ch.is_full }"
            @click="selectChapter(ch.chapter)"
          >
            <div class="ch-card-top">
              <span class="ch-num">CH {{ String(ch.chapter).padStart(2, '0') }}</span>
              <span class="ch-prog" :class="{ full: ch.is_full }">
                {{ formatProgress(ch) }}
              </span>
            </div>
            <div class="ch-name">{{ ch.name }}</div>
            <div class="ch-bar" aria-hidden="true">
              <span class="seg-confirmed" :style="{ width: barWidth(ch.counts.confirmed, ch.total) }" />
              <span class="seg-likely" :style="{ width: barWidth(ch.counts.likely_collected, ch.total) }" />
              <span class="seg-ex" :style="{ width: barWidth(ch.counts.blocked_ex, ch.total) }" />
              <span class="seg-unreachable" :style="{ width: barWidth(ch.counts.unreachable, ch.total) }" />
            </div>
            <div class="ch-badges">
              <span v-if="ch.is_full" class="mini-badge ok">{{ t('已满') }}</span>
              <span v-if="ch.counts.likely_collected" class="mini-badge likely">{{ t('可能') }} {{ ch.counts.likely_collected }}</span>
              <span v-if="ch.counts.blocked_ex" class="mini-badge ex">EX {{ ch.counts.blocked_ex }}</span>
              <span v-if="ch.counts.unreachable" class="mini-badge err">{{ t('不可达') }} {{ ch.counts.unreachable }}</span>
              <span v-if="!ch.is_full && ch.off_mesh_count && !ch.counts.unreachable" class="mini-badge hint">{{ t('含离网点') }}</span>
            </div>
          </button>
        </div>
      </template>
    </section>

    <section v-if="detail" class="chapter-detail-section">
      <div class="detail-head">
        <div>
          <h4>
            CH {{ String(detail.chapter).padStart(2, '0') }} · {{ detail.name }}
            <span class="difficulty-tag" :class="detail.difficulty">{{ detail.difficulty.toUpperCase() }}</span>
            <span v-if="liveRunning && isViewingLiveChapter" class="live-pill">{{ t('运行中') }}</span>
          </h4>
          <small class="sub">
            {{ t('列表/小地图进度') }}：
            <b>{{ detail.list_collected != null && detail.list_total != null ? `${detail.list_collected}/${detail.list_total}` : t('未同步') }}</b>
            <template v-if="detail.list_updated_at"> · {{ formatTime(detail.list_updated_at) }}</template>
          </small>
        </div>
        <div class="detail-head-actions">
          <button
            v-if="liveRunning && liveSnapshot?.chapter && !isViewingLiveChapter"
            type="button"
            class="btn sm primary"
            @click="jumpToLiveChapter"
          >
            {{ t('跟随当前章') }} CH {{ String(liveSnapshot.chapter).padStart(2, '0') }}
          </button>
          <button
            type="button"
            class="btn sm"
            :disabled="currentChapterIndex <= 0"
            @click="stepChapter(-1)"
          >
            ‹ {{ t('上一章') }}
          </button>
          <button
            type="button"
            class="btn sm"
            :disabled="currentChapterIndex < 0 || currentChapterIndex >= (overview?.chapters.length ?? 0) - 1"
            @click="stepChapter(1)"
          >
            {{ t('下一章') }} ›
          </button>
          <button type="button" class="btn sm" :disabled="mutating" @click="resetChapter">
            {{ t('重置本章记录') }}
          </button>
        </div>
      </div>

      <div class="detail-grid">
        <div class="detail-map-col">
          <CampaignMap
            v-if="detail.map && !mapError"
            :image="detailMapUrl"
            :size="detail.map.size"
            :squad="liveSquad"
            :enemies="liveEnemies"
            :remembered="liveRemembered"
            :blocks="liveBlocks"
            :goal="liveGoal"
            :route-goal="liveRouteGoal"
            :routes="liveRoutes"
            :facilities="detail.facilities"
            :mechanism-states="liveMechanismStates"
            :collectibles="detail.items"
            :selected-collectible-id="selectedItemId"
            :interactive="true"
            :label="`CH ${detail.chapter} ${t('收集品地图')}`"
            @error="mapError = true"
            @select-collectible="onSelectMapItem"
          />
          <div v-else class="col-empty">{{ t('章节底图不可用') }}</div>
          <div v-if="isViewingLiveChapter && (liveGoal || liveRoutes.execution)" class="live-status-strip">
            <span v-if="liveGoal">
              <b>{{ t('执行目标') }}：</b>
              {{ t(goalKinds[liveGoal.kind] || liveGoal.kind) }} · {{ liveGoal.id }}
              <small v-if="liveGoal.reason_text">（{{ t(liveGoal.reason_text) }}）</small>
            </span>
            <span v-if="liveRoutes.execution" class="route-dist">
              ━ {{ t('本段路线') }} · {{ liveRoutes.execution.distance.toFixed(1) }} {{ t('世界单位') }}
              <template v-if="liveRoutes.execution.uses_portal"> · {{ t('经传送门') }}</template>
            </span>
          </div>
          <div class="detail-legend">
            <span v-if="liveSquad"><CampaignMarker kind="squad" :size="15" />{{ t('小队') }}</span>
            <span><CampaignMarker kind="collectible" state="confirmed" :size="15" />{{ t('确定已收集') }} ({{ detail.counts.confirmed }})</span>
            <span><CampaignMarker kind="collectible" state="likely_collected" :size="15" />{{ t('可能已收集') }} ({{ detail.counts.likely_collected }})</span>
            <span><CampaignMarker kind="collectible" state="uncollected" :size="15" />{{ t('未检查') }} ({{ detail.counts.uncollected }})</span>
            <span><CampaignMarker kind="collectible" state="blocked_ex" :size="15" />{{ t('EX 阻挡') }} ({{ detail.counts.blocked_ex }})</span>
            <span><CampaignMarker kind="collectible" state="unreachable" :size="15" />{{ t('地形/旋转不可达') }} ({{ detail.counts.unreachable }})</span>
            <span><CampaignMarker kind="ex" :size="15" />EX</span>
          </div>
        </div>

        <div class="detail-list-col">
          <div class="section-bar">
            <b>{{ t('点位清单') }} ({{ filteredItems.length }}/{{ detail.items.length }})</b>
            <div class="filter-pills">
              <button type="button" class="pill sm" :class="{ active: itemStatusFilter === 'all' }" @click="itemStatusFilter = 'all'">{{ t('全部') }}</button>
              <button type="button" class="pill sm" :class="{ active: itemStatusFilter === 'uncollected' }" @click="itemStatusFilter = 'uncollected'">{{ t('未检查') }}</button>
              <button type="button" class="pill sm" :class="{ active: itemStatusFilter === 'likely_collected' }" @click="itemStatusFilter = 'likely_collected'">{{ t('可能') }}</button>
              <button type="button" class="pill sm" :class="{ active: itemStatusFilter === 'blocked_ex' }" @click="itemStatusFilter = 'blocked_ex'">EX</button>
              <button type="button" class="pill sm" :class="{ active: itemStatusFilter === 'unreachable' }" @click="itemStatusFilter = 'unreachable'">{{ t('不可达') }}</button>
            </div>
          </div>

          <div v-if="!filteredItems.length" class="col-empty compact">{{ t('当前筛选下无收集品点位。') }}</div>
          <div v-else class="item-list">
            <div
              v-for="item in filteredItems"
              :id="`col-item-${item.id}`"
              :key="item.id"
              class="item-row"
              :class="{ selected: selectedItemId === item.id }"
              @click="selectedItemId = item.id"
            >
              <div class="item-main">
                <div class="item-title-line">
                  <CampaignMarker kind="collectible" :state="item.status" :size="16" />
                  <span class="item-idx">#{{ item.index }}</span>
                  <strong class="item-label">{{ item.label }}</strong>
                  <span class="cat-tag">{{ t(categoryLabels[item.category] || item.category) }}</span>
                  <span class="status-tag" :class="statusMeta[item.status].cls">{{ t(statusMeta[item.status].label) }}</span>
                </div>
                <div class="item-meta">
                  <code>3D ({{ item.world_xyz.join(', ') }})</code>
                  <span v-if="item.near_ex" class="warn-chip ex">{{ t('近 EX') }} {{ item.nearest_ex_label }} ({{ item.nearest_ex_dist }}u)</span>
                  <span v-if="item.off_mesh" class="warn-chip err">{{ t('离网') }} {{ item.off_mesh_dist }}u</span>
                  <span v-else-if="item.edge_projected" class="warn-chip info">{{ t('路边贴边') }}</span>
                  <span v-if="item.manual" class="warn-chip info">{{ t('手动') }}</span>
                </div>
                <p v-if="item.reason" class="item-reason">{{ item.reason }}</p>
              </div>
              <button
                type="button"
                class="btn xs"
                :class="item.status === 'confirmed' ? '' : 'primary'"
                :disabled="mutating"
                @click.stop="toggleItemStatus(item)"
              >
                {{ item.status === 'confirmed' ? t('重置未收') : t('标为已收') }}
              </button>
            </div>
          </div>
        </div>
      </div>
    </section>

    <p v-if="error" class="col-error" role="status">{{ error }}</p>
  </article>
</template>

<style scoped>
.collectible-panel { flex:none; overflow:hidden; margin-bottom:18px; }
.col-head { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; padding:18px 22px; border-bottom:1px solid var(--border); }
.col-head h3 { margin:0 0 4px; font-size:16px; }
.sub { color:var(--text-2); font-size:12px; }
.col-head-controls { display:flex; align-items:center; gap:10px; flex-wrap:wrap; }
.diff-tabs { display:inline-flex; border:1px solid var(--border); border-radius:8px; overflow:hidden; }
.diff-btn { border:0; background:transparent; color:var(--text-2); padding:6px 12px; font-size:12px; font-weight:600; cursor:pointer; }
.diff-btn.active { background:var(--accent-soft); color:var(--accent); }
.diff-btn.hard.active { background:var(--red-soft); color:var(--red); }

.col-summary-bar { display:grid; grid-template-columns:repeat(auto-fit, minmax(115px, 1fr)); gap:10px; padding:14px 22px; border-bottom:1px solid var(--border); }
.kpi { display:flex; flex-direction:column; gap:3px; padding:9px 12px; border:1px solid var(--border); border-radius:8px; }
.kpi-label { font-size:11px; color:var(--text-2); }
.kpi strong { font-size:17px; }
.kpi.st-confirmed strong { color:#4ade80; }
.kpi.st-likely strong { color:#7dd3fc; }
.kpi.st-uncollected strong { color:#ffbe4f; }
.kpi.st-ex strong { color:#c998ff; }
.kpi.st-unreachable strong { color:#ff6b7a; }

.chapter-grid-section { padding:16px 22px; border-bottom:1px solid var(--border); }
.chapter-grid-section.collapsed { padding:11px 22px; }
.chapter-grid-section.collapsed .overview-toggle-bar { margin-bottom:0; }
.overview-toggle { display:inline-flex; align-items:center; gap:8px; border:0; background:transparent; color:var(--text); padding:2px 0; cursor:pointer; font-size:13px; }
.toggle-chevron { display:inline-block; font-size:16px; line-height:1; color:var(--text-2); transition:transform .16s ease; }
.toggle-chevron.open { transform:rotate(90deg); }
.toggle-hint { font-size:11px; color:var(--text-2); font-weight:400; }
.detail-head-actions { display:flex; align-items:center; gap:6px; flex-wrap:wrap; }
.section-bar { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:12px; font-size:13px; }
.filter-pills { display:flex; gap:6px; flex-wrap:wrap; }
.pill { border:1px solid var(--border); background:transparent; color:var(--text-2); border-radius:999px; padding:4px 10px; font-size:12px; cursor:pointer; }
.pill.sm { padding:2px 8px; font-size:11px; }
.pill.active { border-color:var(--accent); color:var(--accent); background:var(--accent-soft); }

.chapter-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(150px, 1fr)); gap:8px; max-height:270px; overflow:auto; padding-right:2px; }
.chapter-card { text-align:left; border:1px solid var(--border); background:transparent; color:var(--text); border-radius:8px; padding:9px 10px; cursor:pointer; display:flex; flex-direction:column; gap:5px; transition:border-color .15s, background .15s; }
.chapter-card:hover { border-color:var(--accent); }
.chapter-card.selected { border-color:var(--accent); background:var(--accent-soft); }
.chapter-card.full { border-color:rgba(74,222,128,.35); }
.ch-card-top { display:flex; justify-content:space-between; align-items:center; font-size:11px; }
.ch-num { color:var(--text-2); font-weight:600; font-family:var(--font-mono,monospace); }
.ch-prog { font-weight:700; font-family:var(--font-mono,monospace); color:#ffbe4f; }
.ch-prog.full { color:#4ade80; }
.ch-name { font-size:13px; font-weight:600; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.ch-bar { display:flex; height:4px; border-radius:99px; overflow:hidden; background:rgba(148,163,184,.2); }
.seg-confirmed { background:#4ade80; }
.seg-likely { background:#7dd3fc; }
.seg-ex { background:#c998ff; }
.seg-unreachable { background:#ff6b7a; }
.ch-badges { display:flex; gap:4px; flex-wrap:wrap; min-height:16px; }
.mini-badge { font-size:10px; padding:1px 5px; border-radius:4px; }
.mini-badge.ok { background:rgba(74,222,128,.16); color:#4ade80; }
.mini-badge.likely { background:rgba(125,211,252,.16); color:#7dd3fc; }
.mini-badge.ex { background:rgba(201,152,255,.16); color:#c998ff; }
.mini-badge.err { background:rgba(255,107,122,.16); color:#ff6b7a; }
.mini-badge.hint { background:rgba(148,163,184,.16); color:var(--text-2); }

.chapter-detail-section { padding:18px 22px; }
.detail-head { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; margin-bottom:14px; }
.detail-head h4 { margin:0 0 3px; font-size:15px; display:flex; align-items:center; gap:8px; }
.difficulty-tag { font-size:11px; padding:2px 7px; border-radius:5px; color:var(--accent); background:var(--accent-soft); }
.difficulty-tag.hard { color:var(--red); background:var(--red-soft); }
.live-pill { font-size:11px; padding:2px 7px; border-radius:999px; color:#4ade80; background:rgba(74,222,128,.16); font-weight:600; }
.live-status-strip { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:6px 12px; border:1px solid var(--border); border-radius:8px; padding:8px 12px; margin-top:10px; font-size:12px; }
.live-status-strip small { color:var(--text-2); }
.live-status-strip .route-dist { color:#e0a800; font-weight:500; }

.detail-grid { display:grid; grid-template-columns:minmax(0,1.45fr) minmax(300px,1fr); gap:18px; }
.detail-map-col,.detail-list-col { min-width:0; }
.detail-legend { display:flex; flex-wrap:wrap; gap:8px 14px; border:1px solid var(--border); border-radius:8px; padding:9px 12px; margin-top:10px; font-size:12px; }
.detail-legend > span { display:inline-flex; align-items:center; gap:5px; }

.item-list { display:flex; flex-direction:column; gap:8px; max-height:500px; overflow:auto; padding-right:2px; }
.item-row { display:flex; justify-content:space-between; align-items:flex-start; gap:10px; border:1px solid var(--border); border-radius:8px; padding:10px 12px; cursor:pointer; }
.item-row.selected { border-color:#ffd166; background:rgba(255,209,102,.08); }
.item-main { min-width:0; flex:1; display:flex; flex-direction:column; gap:5px; }
.item-title-line { display:flex; align-items:center; gap:6px; flex-wrap:wrap; font-size:12px; }
.item-idx { font-family:var(--font-mono,monospace); color:var(--text-2); }
.item-label { font-size:13px; overflow-wrap:anywhere; }
.cat-tag { font-size:10px; padding:1px 6px; border-radius:4px; background:rgba(148,163,184,.16); color:var(--text-2); }
.status-tag { font-size:11px; padding:1px 6px; border-radius:4px; font-weight:600; }
.status-tag.st-confirmed { background:rgba(74,222,128,.16); color:#4ade80; }
.status-tag.st-likely { background:rgba(125,211,252,.16); color:#7dd3fc; }
.status-tag.st-uncollected { background:rgba(255,190,79,.16); color:#ffbe4f; }
.status-tag.st-ex { background:rgba(201,152,255,.16); color:#c998ff; }
.status-tag.st-unreachable { background:rgba(255,107,122,.16); color:#ff6b7a; }

.item-meta { display:flex; flex-wrap:wrap; gap:6px; align-items:center; font-size:11px; color:var(--text-2); }
.item-meta code { font-family:var(--font-mono,monospace); }
.warn-chip { padding:1px 6px; border-radius:4px; font-size:10px; }
.warn-chip.ex { background:rgba(201,152,255,.16); color:#c998ff; }
.warn-chip.err { background:rgba(255,107,122,.16); color:#ff6b7a; }
.warn-chip.info { background:rgba(125,211,252,.14); color:#7dd3fc; }
.item-reason { margin:0; font-size:12px; color:var(--text-2); line-height:1.45; }

.btn.xs { padding:4px 9px; font-size:11px; flex:none; }
.col-empty { min-height:120px; display:grid; place-items:center; color:var(--text-2); font-size:13px; }
.col-empty.compact { min-height:80px; }
.col-error { margin:0; padding:0 22px 14px; color:var(--red); font-size:12px; }

@media(max-width:960px) {
  .detail-grid { grid-template-columns:1fr; }
}
</style>
