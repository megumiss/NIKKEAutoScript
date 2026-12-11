<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import AppIcon from './AppIcon.vue'
import { api } from '../api/client'
import { t } from '../i18n'

const props = defineProps<{ name: string; language: string }>()

type ExecutionRecord = {
  id: string
  task: string
  task_name?: string
  status: 'success' | 'failed' | 'skipped' | 'interrupted' | 'running'
  started_at: string
  ended_at?: string | null
  duration_seconds?: number | null
  reason?: string
}
type Summary = {
  date: string
  total: number
  counts: Record<ExecutionRecord['status'], number>
  records: ExecutionRecord[]
}

const summary = ref<Summary | null>(null)
const loading = ref(false)
const failed = ref(false)
const records = computed(() => summary.value?.records.slice(0, 5) || [])
const timeFormat = computed(() => new Intl.DateTimeFormat(props.language, {
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
}))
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

function statusLabel(status: ExecutionRecord['status']) {
  return t({ success: '成功', failed: '失败', skipped: '已跳过', interrupted: '中断', running: '运行中' }[status])
}

function duration(record: ExecutionRecord) {
  if (record.status === 'running') return t('运行中')
  const seconds = record.duration_seconds
  if (seconds === null || seconds === undefined) return '—'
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
        <h2 id="execution-summary-title">{{ t('今日执行') }}</h2>
        <span v-if="summary">{{ summary.date }}</span>
      </div>
      <div class="summary-total">
        <strong>{{ summary?.total || 0 }}</strong><span>{{ t('次已结束') }}</span>
        <span v-if="summary?.counts.running" class="summary-running">{{ summary.counts.running }} {{ t('运行中') }}</span>
        <button type="button" class="summary-refresh" :title="t('刷新')" :disabled="loading" @click="load">
          <AppIcon name="refresh" :size="13" />
        </button>
      </div>
    </header>
    <div class="summary-counts" aria-live="polite">
      <span class="success"><b>{{ summary?.counts.success || 0 }}</b>{{ t('成功') }}</span>
      <span class="failed"><b>{{ summary?.counts.failed || 0 }}</b>{{ t('失败') }}</span>
      <span class="skipped"><b>{{ summary?.counts.skipped || 0 }}</b>{{ t('已跳过') }}</span>
      <span class="interrupted"><b>{{ summary?.counts.interrupted || 0 }}</b>{{ t('中断') }}</span>
    </div>
    <div v-if="records.length" class="summary-records">
      <div v-for="record in records" :key="record.id" class="summary-record" :data-status="record.status">
        <span class="record-dot" aria-hidden="true"></span>
        <span class="record-task">{{ record.task_name || record.task }}</span>
        <time :datetime="record.started_at">{{ timeFormat.format(new Date(record.started_at)) }}</time>
        <span class="record-duration">{{ duration(record) }}</span>
        <span class="record-status">{{ statusLabel(record.status) }}</span>
      </div>
    </div>
    <p v-else class="summary-empty" role="status">
      {{ loading ? t('加载中…') : failed ? t('执行摘要加载失败') : t('暂无今日执行记录') }}
    </p>
  </section>
</template>

<style scoped>
.execution-summary { margin-top:18px; padding:16px 18px; }
.summary-head, .summary-heading, .summary-total { display:flex; align-items:center; gap:10px; }
.summary-head { justify-content:space-between; }
.summary-heading h2 { font-size:16px; font-weight:600; }
.summary-heading > span { color:var(--text-3); font-size:11px; }
.summary-total { color:var(--text-2); font-size:12px; }
.summary-total > strong { color:var(--text); font-size:22px; font-weight:600; font-variant-numeric:tabular-nums; }
.summary-running { padding:3px 8px; border-radius:999px; color:var(--green); background:var(--green-soft); }
.summary-refresh { display:grid; width:28px; height:28px; place-items:center; border:0; border-radius:7px; background:transparent; color:var(--text-2); }
.summary-refresh:hover { background:var(--card-2); color:var(--text); }
.summary-refresh:disabled { opacity:.45; cursor:wait; }
.summary-counts { display:flex; flex-wrap:wrap; gap:8px 20px; margin-top:12px; padding:10px 12px; border-radius:8px; background:var(--card-2); }
.summary-counts > span { display:flex; align-items:center; gap:6px; color:var(--text-2); font-size:12px; }
.summary-counts b { color:var(--text); font-weight:600; font-variant-numeric:tabular-nums; }
.summary-counts .success b, .record-dot { color:var(--green); }
.summary-counts .failed b { color:var(--red); }
.summary-records { margin-top:8px; }
.summary-record { display:grid; grid-template-columns:7px minmax(0,1fr) auto 52px 48px; align-items:center; gap:10px; padding:9px 2px; font-size:12px; }
.summary-record + .summary-record { border-top:1px solid var(--border); }
.record-dot { width:6px; height:6px; border-radius:50%; background:currentColor; }
.summary-record[data-status='failed'] .record-dot { color:var(--red); }
.summary-record[data-status='skipped'] .record-dot { color:var(--text-3); }
.summary-record[data-status='interrupted'] .record-dot { color:var(--yellow); }
.record-task { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.summary-record time, .record-duration { color:var(--text-2); font-variant-numeric:tabular-nums; }
.record-duration { text-align:right; }
.record-status { color:var(--text-2); text-align:right; }
.summary-empty { padding:18px 0 4px; color:var(--text-3); font-size:12px; text-align:center; }
@media (max-width:720px) {
  .summary-record { grid-template-columns:7px minmax(0,1fr) auto; }
  .summary-record time { text-align:right; }
  .record-duration, .record-status { display:none; }
}
</style>
