<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from 'vue'
import { useRouter } from 'vue-router'
import AppIcon from '../components/AppIcon.vue'
import LostSectorPlayer from '../components/LostSectorPlayer.vue'
import { useRouteInfo } from '../composables/useRouteInfo'
import { t } from '../i18n'
import { loadLevel, sectorLabel, SECTOR_IDS } from '../features/lost-sector/catalog'
import { demoLevel } from '../features/lost-sector/data/demo'
import { listImportedLevels, saveImportedLevel } from '../features/lost-sector/levelStore'
import { localized, parseLevel, type LevelDefinition } from '../features/lost-sector/model'
import { useToastStore } from '../stores/toast'

const router = useRouter()
const { lostSectorId } = useRouteInfo()
const toast = useToastStore()
const level = shallowRef<LevelDefinition>()
const imported = ref<LevelDefinition[]>([])
const loading = ref(false)
const loadError = ref('')
const importBusy = ref(false)
const fileInput = ref<HTMLInputElement>()
let expectedId = ''
let loadGeneration = 0

const importedIds = computed(() => new Set(imported.value.map(item => item.id)))
const isCatalog = computed(() => !lostSectorId.value)

async function refreshImported() {
  try { imported.value = await listImportedLevels() } catch (exception: any) { toast.error = exception.message }
}
function openLevel(id: string) { router.push(`/tools/lost-sector/${encodeURIComponent(id)}`) }
function requestImport(id = '') {
  expectedId = id
  fileInput.value?.click()
}
function onSectorClick(id: string) {
  if (SECTOR_IDS.includes(id) || importedIds.value.has(id)) openLevel(id)
  else requestImport(id)
}
async function onImport(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file || importBusy.value) return
  if (file.size > 25 * 1024 * 1024) { toast.error = t('关卡 JSON 不能超过 25 MB'); return }
  importBusy.value = true
  try {
    const importedLevel = parseLevel(JSON.parse(await file.text()))
    if (expectedId && importedLevel.id !== expectedId) throw new Error(`${t('文件关卡 ID 与所选入口不一致')}: ${importedLevel.id} / ${expectedId}`)
    await saveImportedLevel(importedLevel)
    await refreshImported()
    toast.notify(`${t('关卡已导入')}: ${localized(importedLevel.title)}`)
    openLevel(importedLevel.id)
  } catch (exception: any) {
    toast.error = `${t('导入失败')}: ${exception.message}`
  } finally {
    importBusy.value = false
    expectedId = ''
  }
}
function downloadTemplate() {
  const url = URL.createObjectURL(new Blob([JSON.stringify(demoLevel, null, 2)], { type: 'application/json' }))
  const link = document.createElement('a')
  link.href = url
  link.download = 'lost-sector-level-template.json'
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 0)
}

watch(lostSectorId, async id => {
  const generation = ++loadGeneration
  loadError.value = ''
  level.value = undefined
  if (!id) { loading.value = false; return }
  loading.value = true
  try {
    const result = await loadLevel(id)
    if (generation !== loadGeneration) return
    if (result) level.value = result
    else loadError.value = t('该关卡尚未导入数据')
  } catch (exception: any) {
    if (generation === loadGeneration) loadError.value = exception.message
  } finally {
    if (generation === loadGeneration) loading.value = false
  }
}, { immediate: true })
onMounted(refreshImported)
</script>

<template>
  <section class="view tools-view lost-sector-view">
    <article class="card task-hero sector-hero">
      <div class="task-icon"><AppIcon name="map" :size="23" /></div>
      <div class="sector-hero-text"><h2>{{ t('迷失地区') }}</h2><p>{{ t('数据驱动的等距地图与逐帧攻略播放器') }}</p></div>
      <span class="schema-badge">SCHEMA v1</span>
    </article>

    <div v-if="loading" class="card sector-empty"><AppIcon name="refresh" :size="22" /><p>{{ t('正在读取关卡…') }}</p></div>
    <LostSectorPlayer v-else-if="level" :level="level" @exit="router.push('/tools/lost-sector')" />
    <article v-else-if="loadError" class="card sector-empty">
      <AppIcon name="map" :size="28" /><h3>{{ sectorLabel(lostSectorId) }}</h3><p>{{ loadError }}</p>
      <div class="empty-actions"><button class="btn" @click="router.push('/tools/lost-sector')">{{ t('返回关卡列表') }}</button><button class="btn primary" :disabled="importBusy" @click="requestImport(lostSectorId)"><AppIcon name="import" :size="14" />{{ t('导入此关卡') }}</button></div>
    </article>

    <template v-else-if="isCatalog">
      <article class="card demo-card">
        <div class="demo-copy"><span class="demo-badge">{{ t('内置演示') }}</span><h3>{{ localized(demoLevel.title) }}</h3><p>{{ localized(demoLevel.subtitle) }}</p><div class="demo-meta"><span>{{ demoLevel.steps.length }} {{ t('步') }}</span><span>{{ demoLevel.actors.length }} {{ t('个角色') }}</span><span>{{ t('多轨时间线') }}</span><span>{{ t('动态机关') }}</span></div></div>
        <button class="btn primary" @click="openLevel(demoLevel.id)">{{ t('打开演示') }}<AppIcon name="arrow-right" :size="15" /></button>
      </article>

      <article class="card catalog-card">
        <div class="catalog-head"><div><h3>{{ t('关卡目录') }}</h3><p>{{ t('48 个关卡已按游戏内顺序内置；也可导入同 ID JSON 覆盖本地数据。') }}</p></div><div class="catalog-actions"><button class="btn sm" @click="downloadTemplate"><AppIcon name="download" :size="14" />{{ t('下载数据模板') }}</button><button class="btn sm" :disabled="importBusy" @click="requestImport()"><AppIcon name="import" :size="14" />{{ t('导入关卡 JSON') }}</button></div></div>
        <div class="sector-grid">
          <button v-for="(id, index) in SECTOR_IDS" :key="id" class="sector-card" :class="{ available: SECTOR_IDS.includes(id) || importedIds.has(id) }" @click="onSectorClick(id)">
            <span class="sector-order">{{ String(index + 1).padStart(2, '0') }}</span>
            <AppIcon :name="id.startsWith('ex-') ? 'layers' : 'map'" :size="18" />
            <strong>{{ sectorLabel(id) }}</strong>
            <span class="sector-status">{{ importedIds.has(id) ? t('已导入') : t('已内置') }}</span>
            <AppIcon name="arrow-right" :size="14" />
          </button>
        </div>
      </article>
      <p class="catalog-note"><AppIcon name="info-circle" :size="13" />{{ t('导入数据保存在当前浏览器的 IndexedDB；模板包含完整格式和自主演示内容。') }}</p>
    </template>
    <input ref="fileInput" class="file-input" type="file" accept=".json,application/json" @change="onImport">
  </section>
</template>

<style scoped>
.lost-sector-view { max-width: 1680px; margin: 0 auto; }.sector-hero { margin-bottom: 14px; }.sector-hero-text { flex: 1; }.sector-hero-text p { margin-top: 4px; color: var(--text-2); font-size: 12.5px; }.schema-badge { padding: 5px 9px; border: 1px solid var(--border); border-radius: 8px; color: var(--text-3); font: 10.5px var(--font-mono,monospace); }
.sector-empty { display: flex; flex-direction: column; gap: 12px; align-items: center; justify-content: center; min-height: 360px; padding: 32px; color: var(--text-2); text-align: center; }.sector-empty h3 { color: var(--text); }.empty-actions { display: flex; gap: 10px; margin-top: 8px; }
.demo-card { display: flex; gap: 24px; align-items: center; margin-bottom: 16px; padding: 22px; border-color: var(--button-border-hover); background: linear-gradient(115deg,var(--accent-soft),transparent 55%),var(--card); }.demo-copy { flex: 1; }.demo-badge { display: inline-block; margin-bottom: 8px; padding: 3px 8px; border-radius: 6px; color: var(--accent); background: var(--accent-soft); font-size: 11px; font-weight: 700; }.demo-copy h3 { font-size: 19px; }.demo-copy p { margin-top: 6px; color: var(--text-2); font-size: 12.5px; }.demo-meta { display: flex; gap: 7px; margin-top: 13px; flex-wrap: wrap; }.demo-meta span { padding: 4px 8px; border-radius: 7px; color: var(--text-2); background: var(--card-2); font-size: 11px; }
.catalog-card { padding: 20px; }.catalog-head { display: flex; gap: 16px; align-items: flex-start; justify-content: space-between; margin-bottom: 18px; }.catalog-head h3 { font-size: 16px; }.catalog-head p { margin-top: 5px; color: var(--text-2); font-size: 12px; }.catalog-actions { display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }.sector-grid { display: grid; grid-template-columns: repeat(auto-fill,minmax(150px,1fr)); gap: 10px; }.sector-card { display: grid; grid-template-columns: auto auto 1fr auto; gap: 7px; align-items: center; min-height: 76px; padding: 12px; border: 1px solid var(--border); border-radius: 10px; color: var(--text-3); background: var(--card-2); text-align: left; }.sector-card:hover { border-color: var(--accent); color: var(--accent); }.sector-card.available { border-color: var(--green); color: var(--green); background: var(--green-soft); }.sector-card strong { color: var(--text); font-size: 13px; }.sector-order { font: 10px var(--font-mono,monospace); }.sector-status { grid-column: 3 / -1; color: var(--text-3); font-size: 10.5px; }.sector-card.available .sector-status { color: var(--green); }.catalog-note { display: flex; gap: 6px; align-items: center; justify-content: center; margin: 12px 0 0; color: var(--text-3); font-size: 11px; }.file-input { display: none; }
@media (max-width: 760px) { .demo-card,.catalog-head { align-items: stretch; flex-direction: column; }.catalog-actions { justify-content: flex-start; }.sector-grid { grid-template-columns: repeat(2,minmax(0,1fr)); }.sector-card { min-height: 88px; }.catalog-card { padding: 14px; }.catalog-actions .btn { min-height: 44px; }.catalog-note { align-items: flex-start; text-align: left; } }
</style>
