<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import AppIcon from './AppIcon.vue'
import { api } from '../api/client'
import { t } from '../i18n'

const props = defineProps<{ name: string; language: string }>()

type SummaryItem = {
  id?: string
  task: string
  task_name?: string
  status?: 'success' | 'failed' | 'skipped' | 'running' | 'unfinished'
  started_at?: string
  duration_seconds?: number | null
}
type Summary = {
  date: string
  counts: Record<Exclude<SummaryItem['status'], undefined>, number>
  records: SummaryItem[]
  disabled_tasks?: SummaryItem[]
}
type Stat = { key: string; label: string; value: number; items: SummaryItem[] }

const summary = ref<Summary | null>(null)
const loading = ref(false)
const failed = ref(false)
const timeFormat = computed(() => new Intl.DateTimeFormat(props.language, {
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
}))
const stats = computed<Stat[]>(() => {
  const counts = summary.value?.counts
  const records = summary.value?.records || []
  const disabled = summary.value?.disabled_tasks || []
  return [
    { key: 'success', label: t('成功'), value: counts?.success || 0, items: records.filter(item => item.status === 'success') },
    { key: 'failed', label: t('失败'), value: counts?.failed || 0, items: records.filter(item => item.status === 'failed') },
    { key: 'skipped', label: t('已跳过'), value: counts?.skipped || 0, items: records.filter(item => item.status === 'skipped') },
    { key: 'unfinished', label: t('未完成'), value: counts?.unfinished || 0,
      items: records.filter(item => item.status === 'unfinished') },
    { key: 'disabled', label: t('未开启'), value: disabled.length, items: disabled },
  ]
})
let sequence = 0
let timer: number | undefined

async function load() {
  const name = props.name
  const current = ++sequence
  if (!name) {
    summary.value = null
    return
  }
  loading.value = true
  failed.value = false
  try {
    const result = await api.get(`/api/${encodeURIComponent(name)}/execution-summary`)
    if (current === sequence) summary.value = result
  } catch {
    if (current === sequence) failed.value = true
  } finally {
    if (current === sequence) loading.value = false
  }
}

function duration(item: SummaryItem) {
  if (item.status === 'running') return t('运行中')
  const seconds = item.duration_seconds
  if (seconds === null || seconds === undefined) return ''
  const total = Math.max(0, Math.round(seconds))
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  const rest = String(total % 60).padStart(2, '0')
  return hours ? `${hours}:${String(minutes).padStart(2, '0')}:${rest}` : `${minutes}:${rest}`
}

watch(() => [props.name, props.language], () => load(), { immediate: true })
onMounted(() => { timer = window.setInterval(load, 30_000) })
onBeforeUnmount(() => {
  sequence += 1
  window.clearInterval(timer)
})
</script>

<template>
  <section v-if="name" class="card execution-summary" aria-labelledby="execution-summary-title">
    <header class="summary-head">
      <div class="summary-heading">
        <span class="summary-icon"><AppIcon name="layers" :size="17" /></span>
        <h2 id="execution-summary-title">{{ t('今日执行') }}</h2>
      </div>
      <button type="button" class="summary-refresh" :title="t('刷新')" :disabled="loading" @click="load">
        <AppIcon name="refresh" :size="13" />
      </button>
    </header>
    <div v-if="failed" class="summary-error" role="status">{{ t('执行摘要加载失败') }}</div>
    <div class="summary-counts" aria-live="polite">
      <div v-for="stat in stats" :key="stat.key" class="summary-stat" :data-status="stat.key"
        :tabindex="stat.items.length ? 0 : undefined">
        <span class="stat-value">{{ stat.value }}</span><span>{{ stat.label }}</span>
        <div v-if="stat.items.length" class="stat-tooltip" role="tooltip">
          <div v-for="item in stat.items" :key="item.id || item.task" class="tooltip-item">
            <span class="tooltip-task">{{ item.task_name || item.task }}</span>
            <time v-if="item.started_at" :datetime="item.started_at">{{ timeFormat.format(new Date(item.started_at)) }}</time>
            <span v-if="duration(item)" class="tooltip-duration">{{ duration(item) }}</span>
          </div>
        </div>
      </div>
    </div>
    <footer class="summary-footer"><span>{{ summary?.date || '—' }}</span><span>{{ name }}</span></footer>
  </section>
</template>

<style scoped>
.execution-summary { position:relative; z-index:2; display:flex; flex-direction:column; width:100%; min-height:150px; margin:0; padding:14px 16px; }
.summary-head, .summary-heading { display:flex; align-items:center; gap:8px; }
.summary-head { flex:none; width:100%; min-width:0; height:34px; justify-content:space-between; }
.summary-heading h2 { font-size:16px; font-weight:600; }
.summary-icon { display:grid; width:34px; height:34px; flex:none; place-items:center; border-radius:9px; background:var(--accent-soft); color:var(--accent-2); }
.summary-refresh { display:grid; width:28px; height:28px; place-items:center; border:0; border-radius:7px; background:transparent; color:var(--text-2); }
.summary-refresh:hover { background:var(--card-2); color:var(--text); }
.summary-refresh:disabled { opacity:.45; cursor:wait; }
.summary-error { color:var(--red); font-size:12px; }
.summary-counts { display:grid; flex:none; grid-template-columns:repeat(3, minmax(0,1fr)); align-items:center; gap:8px; min-width:0; min-height:54px; margin-top:9px; padding-top:9px; border-top:1px solid var(--border); }
.summary-stat { position:relative; display:flex; align-items:center; gap:6px; color:var(--text-2); font-size:12px; outline:none; }
.stat-value { color:var(--text); font-weight:600; font-variant-numeric:tabular-nums; }
.summary-stat[data-status='success'] .stat-value { color:var(--green); }
.summary-stat[data-status='failed'] .stat-value { color:var(--red); }
.summary-stat[data-status='disabled'] { margin-left:0; }
.summary-footer { display:flex; flex:none; align-items:center; justify-content:space-between; gap:10px; min-height:30px; margin-top:auto; padding-top:10px; border-top:1px solid var(--border); color:var(--text-3); font-size:11px; }
.summary-footer span:last-child { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.stat-tooltip { position:absolute; z-index:5; top:calc(100% + 14px); left:0; display:none; width:320px; max-height:300px; overflow:auto; padding:6px 10px; border:1px solid var(--border); border-radius:9px; background:var(--card); box-shadow:var(--shadow-hover); color:var(--text-2); font-size:12px; }
.summary-stat:last-child .stat-tooltip { right:0; left:auto; }
.summary-stat:is(:hover, :focus-visible, :focus-within) .stat-tooltip { display:block; }
.summary-counts:hover .summary-stat:not(:hover) .stat-tooltip { display:none; }
.summary-stat:focus-visible { border-radius:4px; box-shadow:0 0 0 2px var(--accent-soft); }
.tooltip-item { display:flex; align-items:center; gap:12px; min-height:30px; }
.tooltip-item + .tooltip-item { border-top:1px solid var(--border); }
.tooltip-task { flex:1; min-width:0; overflow:hidden; color:var(--text); text-overflow:ellipsis; white-space:nowrap; }
.tooltip-item time, .tooltip-duration { flex:none; font-variant-numeric:tabular-nums; }
.tooltip-duration { width:42px; text-align:right; }
@media (max-width:720px) {
  .execution-summary { width:100%; }
  .summary-head, .summary-counts { width:100%; }
  .summary-head { justify-content:space-between; }
  .summary-stat[data-status='disabled'] { margin-left:0; }
  .stat-tooltip, .summary-stat:last-child .stat-tooltip { right:auto; left:0; width:min(320px, calc(100vw - 80px)); }
}
</style>
