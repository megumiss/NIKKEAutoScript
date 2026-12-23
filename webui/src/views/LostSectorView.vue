<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from 'vue'
import { useRouter } from 'vue-router'
import AppIcon from '../components/AppIcon.vue'
import LostSectorPlayer from '../components/LostSectorPlayer.vue'
import { api } from '../api/client'
import { checkResourceUpdate } from '../features/resourceCheck'
import { useRouteInfo } from '../composables/useRouteInfo'
import {
  loadCatalog, loadLevel, lostSectorAssetUrl, sectorLabel, setLostSectorAssetVersion,
} from '../features/lost-sector/catalog'
import { listImportedLevels, saveImportedLevel } from '../features/lost-sector/levelStore'
import {
  catalogFromLevel, parseLevel, type CatalogDefinition, type CatalogLevel, type LevelDefinition,
} from '../features/lost-sector/model'
import { useToastStore } from '../stores/toast'

type KindFilter = 'all' | 'normal' | 'ex'

const router = useRouter()
const { lostSectorId } = useRouteInfo()
const toast = useToastStore()
const catalog = shallowRef<CatalogDefinition>()
const imported = ref<LevelDefinition[]>([])
const level = shallowRef<LevelDefinition>()
const loadingCatalog = ref(false)
const loadingLevel = ref(false)
const resourceMissing = ref(false)
const catalogError = ref('')
const loadError = ref('')
const importBusy = ref(false)
const fileInput = ref<HTMLInputElement>()
const kindFilter = ref<KindFilter>('all')
const sortOrder = ref<'asc' | 'desc'>('asc')
const kindTabs: Array<{ key: KindFilter; label: string }> = [
  { key: 'all', label: '全部' }, { key: 'normal', label: '普通' }, { key: 'ex', label: 'EX 关卡' },
]
let expectedImportId = ''
let loadGeneration = 0

const isCatalog = computed(() => !lostSectorId.value)
const importedEntries = computed(() => imported.value.map(catalogFromLevel))
const allLevels = computed<CatalogLevel[]>(() => {
  const map = new Map<string, CatalogLevel>()
  for (const entry of catalog.value?.levels || []) map.set(entry.id, entry)
  for (const entry of importedEntries.value) map.set(entry.id, { ...entry, imported: true })
  return Array.from(map.values()).sort((a, b) => a.order - b.order || a.id.localeCompare(b.id, 'zh-CN', { numeric: true }))
})
const kindCounts = computed(() => ({
  all: allLevels.value.length,
  normal: allLevels.value.filter(entry => entry.kind === 'normal').length,
  ex: allLevels.value.filter(entry => entry.kind === 'ex').length,
}))
const filteredLevels = computed(() => {
  const list = allLevels.value.filter(entry => kindFilter.value === 'all' || entry.kind === kindFilter.value)
  return sortOrder.value === 'desc' ? [...list].reverse() : list
})
const catalogCounts = computed(() => catalog.value?.counts || {
  levels: allLevels.value.length,
  steps: allLevels.value.reduce((sum, entry) => sum + entry.steps, 0),
  frames: allLevels.value.reduce((sum, entry) => sum + entry.frames, 0),
  actors: allLevels.value.reduce((sum, entry) => sum + entry.actors, 0),
  routes: allLevels.value.reduce((sum, entry) => sum + entry.routes, 0),
  objects: allLevels.value.reduce((sum, entry) => sum + entry.objects, 0),
})
/** 检查扩展资源安装状态并读取静态目录，未下载时呈现资源页引导而不报红错。 */
async function refreshCatalog(): Promise<void> {
  loadingCatalog.value = true
  catalogError.value = ''
  resourceMissing.value = false
  try {
    try {
      const status: any = await api.get('/api/resource?check=0')
      const mod = status?.local?.modules?.['lost-sector']
      if (mod?.version || status?.local?.version) {
        setLostSectorAssetVersion(mod?.version || status?.local?.version)
      }
      if (mod && !mod.installed) {
        catalog.value = undefined
        resourceMissing.value = true
        return
      }
      if (mod?.installed) void checkResourceUpdate('lost-sector')
    } catch {
      // 资源状态接口不可用时继续尝试直接拉取目录，兼容静态预览环境。
    }
    const loaded = await loadCatalog()
    catalog.value = loaded
    if (!loaded) resourceMissing.value = true
  } catch (exception: any) {
    catalogError.value = exception?.message || '目录读取失败'
  } finally {
    loadingCatalog.value = false
  }
}

function goResources(): void {
  router.push('/resources?component=lost-sector')
}

/** 读取 IndexedDB 中的用户导入关卡；不可用时静默忽略，保持静态目录可用。 */
async function refreshImported(): Promise<void> {
  try {
    imported.value = (await listImportedLevels()).filter(item => item?.schemaVersion === 2)
  } catch {
    imported.value = []
  }
}

function openLevel(id: string): void {
  router.push(`/helpers/lost-sector/${encodeURIComponent(id)}`)
}

function requestImport(id = ''): void {
  expectedImportId = id
  fileInput.value?.click()
}

/** 导入并校验 schema v2 关卡 JSON，保存后直接打开对应关卡。 */
async function onImport(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file || importBusy.value) return
  if (file.size > 25 * 1024 * 1024) { toast.error = '关卡 JSON 不能超过 25 MB'; return }
  importBusy.value = true
  try {
    const importedLevel = parseLevel(JSON.parse(await file.text()))
    if (expectedImportId && importedLevel.id !== expectedImportId) {
      throw new Error(`文件关卡 ID 与所选入口不一致：${importedLevel.id} / ${expectedImportId}`)
    }
    await saveImportedLevel(importedLevel)
    await refreshImported()
    toast.notify(`关卡已导入：${importedLevel.title}`)
    openLevel(importedLevel.id)
  } catch (exception: any) {
    toast.error = `导入失败：${exception?.message || '文件格式无效'}`
  } finally {
    importBusy.value = false
    expectedImportId = ''
  }
}

function previewColumns(entry: CatalogLevel): number {
  return Math.max(1, ...(entry.preview || ['']).map(row => row.length))
}

/** 返回游戏渲染地图缩略图路径；浏览器导入的自定义关卡没有该资源，回退为字符缩略图。 */
function previewImage(entry: CatalogLevel): string {
  return lostSectorAssetUrl(`previews/${encodeURIComponent(entry.id)}.webp`)
}

function setKind(kind: KindFilter): void { kindFilter.value = kind }

function toggleSort(): void {
  sortOrder.value = sortOrder.value === 'asc' ? 'desc' : 'asc'
}

watch(lostSectorId, async id => {
  const generation = ++loadGeneration
  loadError.value = ''
  level.value = undefined
  if (!id) { loadingLevel.value = false; return }
  loadingLevel.value = true
  try {
    const result = await loadLevel(id)
    if (generation !== loadGeneration) return
    if (result) level.value = result
    else loadError.value = '没有找到该关卡的静态数据，可导入新的 schema v2 关卡包。'
  } catch (exception: any) {
    if (generation === loadGeneration) loadError.value = exception?.message || '关卡读取失败'
  } finally {
    if (generation === loadGeneration) loadingLevel.value = false
  }
}, { immediate: true })

onMounted(async () => {
  await Promise.all([refreshCatalog(), refreshImported()])
})
</script>

<template>
  <div class="lost-sector-view">
    <input ref="fileInput" class="ls-hidden-file" type="file" accept=".json,application/json" @change="onImport" />

    <div v-if="loadingLevel" class="card ls-state-card">
      <span class="ls-loading-ring"></span><div><strong>正在读取关卡数据…</strong><p>加载地图、对象与逐帧攻略状态</p></div>
    </div>

    <LostSectorPlayer v-else-if="level" :level="level" :levels="allLevels" @exit="router.push('/helpers/lost-sector')" @switch="openLevel" />

    <div v-else-if="loadError && !isCatalog" class="card ls-state-card" :class="{ error: !resourceMissing }">
      <span class="ls-error-icon"><AppIcon :name="resourceMissing ? 'download' : 'alert-triangle'" :size="22" /></span>
      <div>
        <h3>{{ sectorLabel(lostSectorId) }}</h3>
        <p>{{ resourceMissing ? '迷失地区扩展资源尚未下载，请前往「资源」页下载后再查看，或手动导入 schema v2 关卡包。' : loadError }}</p>
      </div>
      <div class="ls-state-actions">
        <button v-if="resourceMissing" class="btn sm accent" type="button" @click="goResources"><AppIcon name="download" :size="13" color="currentColor" />前往资源管理</button>
        <button class="btn sm" type="button" @click="router.push('/helpers/lost-sector')">返回关卡列表</button>
        <button class="btn sm" :class="{ accent: !resourceMissing }" type="button" :disabled="importBusy" @click="requestImport(lostSectorId)"><AppIcon name="import" :size="13" />导入此关卡</button>
      </div>
    </div>

    <div v-else class="ls-catalog-shell">
      <header class="ls-hero" :class="{ compact: !allLevels.length }">
        <div class="ls-hero-copy">
          <span class="ls-eyebrow">NIKKE · LOST SECTOR ATLAS</span>
          <h2>迷失地区攻略图鉴</h2>
          <p class="ls-hero-note">注意事项：目前只验证了前8关的步骤，其余关卡可能有错误，如果发现问题请反馈。</p>
        </div>
        <div v-if="allLevels.length" class="ls-hero-stats">
          <div><strong>{{ catalogCounts.levels }}</strong><span>关卡</span></div>
          <div><strong>{{ catalogCounts.steps }}</strong><span>攻略步骤</span></div>
          <div><strong>{{ catalogCounts.frames }}</strong><span>状态帧</span></div>
          <div><strong>{{ catalogCounts.actors }}</strong><span>实际单位</span></div>
          <div><strong>{{ catalogCounts.routes }}</strong><span>路线段</span></div>
          <div><strong>{{ catalogCounts.objects }}</strong><span>地图对象</span></div>
        </div>
      </header>

      <section v-if="allLevels.length" class="ls-catalog-toolbar">
        <div class="ls-kind-tabs" role="tablist" aria-label="关卡类型">
          <button
            v-for="tab in kindTabs" :key="tab.key" type="button" role="tab" :aria-selected="kindFilter === tab.key"
            :class="{ active: kindFilter === tab.key }" @click="setKind(tab.key)"
          >{{ tab.label }}<span>{{ kindCounts[tab.key] }}</span></button>
        </div>
        <button
          class="ls-sort-btn"
          type="button"
          :title="sortOrder === 'asc' ? '当前升序，点击切换为降序' : '当前降序，点击切换为升序'"
          @click="toggleSort"
        >
          <AppIcon name="sort-v" :size="14" />
          <span>{{ sortOrder === 'asc' ? '升序' : '降序' }}</span>
        </button>
      </section>

      <div v-if="loadingCatalog" class="card ls-state-card"><span class="ls-loading-ring"></span><div><strong>正在整理关卡目录…</strong><p>读取 48 关的规模、特色与地图缩略预览</p></div></div>
      <div v-else-if="catalogError" class="card ls-state-card error">
        <span class="ls-error-icon"><AppIcon name="alert-triangle" :size="22" /></span>
        <div><h3>目录数据读取失败</h3><p>{{ catalogError }}</p></div>
        <div class="ls-state-actions"><button class="btn sm accent" type="button" @click="refreshCatalog">重新读取</button></div>
      </div>
      <div v-else-if="resourceMissing && !allLevels.length" class="card ls-state-card">
        <span class="ls-error-icon"><AppIcon name="download" :size="22" /></span>
        <div><h3>迷失地区资源尚未下载</h3><p>迷失地区 48 关攻略数据、场景元数据与游戏地图底图托管在扩展资源仓库中，请前往「资源」页手动下载。</p></div>
        <div class="ls-state-actions">
          <button class="btn sm accent" type="button" @click="goResources"><AppIcon name="download" :size="13" color="currentColor" />前往资源管理</button>
          <button class="btn sm" type="button" :disabled="importBusy" @click="requestImport()"><AppIcon name="import" :size="13" />导入关卡 JSON</button>
        </div>
      </div>

      <template v-else>
        <div class="ls-result-line">
          <span>显示 <b>{{ filteredLevels.length }}</b> / {{ allLevels.length }} 关</span>
        </div>

        <div v-if="filteredLevels.length" class="ls-catalog-grid">
          <article
            v-for="entry in filteredLevels" :key="entry.id" class="ls-catalog-card" :class="entry.kind"
            role="button" tabindex="0" @click="openLevel(entry.id)" @keydown.enter="openLevel(entry.id)" @keydown.space.prevent="openLevel(entry.id)"
          >
            <div class="ls-card-head">
              <span class="ls-card-order">#{{ String(entry.order).padStart(2, '0') }}</span>
              <span class="ls-card-kind">{{ entry.kind === 'ex' ? 'EX' : '普通' }}</span>
              <span v-if="entry.imported" class="ls-card-imported">本地</span>
            </div>
            <div class="ls-card-title-row">
              <h3>{{ entry.title }}</h3>
              <span class="ls-card-arrow"><AppIcon name="arrow-right" :size="15" /></span>
            </div>
            <div class="ls-card-preview">
              <img v-if="!entry.imported" class="ls-card-map-image" :src="previewImage(entry)" :alt="`${entry.title} 游戏地图预览`" loading="lazy" />
              <div v-else-if="entry.preview?.length" class="ls-mini-map" :style="{ gridTemplateColumns: `repeat(${previewColumns(entry)}, 7px)` }">
                <template v-for="(row, rowIndex) in entry.preview" :key="rowIndex">
                  <span v-for="(cell, cellIndex) in row.split('')" :key="cellIndex" :class="{ land: cell === '.', air: cell === '~' }"></span>
                </template>
              </div>
              <span v-else class="ls-preview-empty">LOST SECTOR</span>
              <span class="ls-preview-dims">{{ entry.width }} × {{ entry.height }}</span>
            </div>
            <div class="ls-card-features">
              <span v-for="feature in entry.features.slice(0, 4)" :key="feature">{{ feature }}</span>
              <span v-if="!entry.features.length" class="muted">标准路线</span>
            </div>
            <div class="ls-card-stats">
              <span><b>{{ entry.steps }}</b> 步</span>
              <span><b>{{ entry.actors }}</b> 单位</span>
              <span><b>{{ entry.goals }}</b> 目标</span>
              <span><b>{{ entry.objects }}</b> 机关</span>
            </div>
          </article>
        </div>

        <div v-else class="card ls-state-card">
          <span class="ls-error-icon"><AppIcon name="search-normal" :size="21" /></span>
          <div><h3>当前分类暂无关卡</h3><p>请切换上方关卡类型查看全部迷失地区。</p></div>
        </div>
      </template>
    </div>
  </div>
</template>

<style scoped>
.lost-sector-view { padding-bottom: 4px; }
.ls-hidden-file { display: none; }
.ls-catalog-shell { display: flex; flex-direction: column; gap: 14px; max-width: 1720px; margin: 0 auto; }
.ls-hero { position: relative; display: grid; grid-template-columns: minmax(0,1fr) auto; gap: 28px; overflow: hidden; padding: 26px 28px; border: 1px solid rgba(102,198,225,.24); border-radius: 18px; color: #eafcff; background: radial-gradient(650px 240px at 15% 0, rgba(50,173,208,.25), transparent 64%), radial-gradient(420px 260px at 90% 100%, rgba(92,121,240,.2), transparent 66%), linear-gradient(125deg, #0b2735 0%, #071923 54%, #0b2734 100%); box-shadow: 0 14px 34px rgba(0,0,0,.15); }
.ls-hero.compact { grid-template-columns: minmax(0, 1fr); }
.ls-hero::before { position: absolute; inset: 0; background-image: linear-gradient(rgba(122,207,230,.055) 1px, transparent 1px), linear-gradient(90deg, rgba(122,207,230,.055) 1px, transparent 1px); background-size: 36px 36px; content: ''; pointer-events: none; }
.ls-hero::after { position: absolute; top: -140px; right: 16%; width: 360px; height: 360px; border: 1px solid rgba(118,214,237,.12); border-radius: 50%; box-shadow: 0 0 0 46px rgba(118,214,237,.035), 0 0 0 92px rgba(118,214,237,.02); content: ''; pointer-events: none; }
.ls-hero-copy, .ls-hero-stats { position: relative; z-index: 1; }
.ls-eyebrow { display: inline-block; margin-bottom: 9px; color: #7dd7eb; font: 800 10px 'Cascadia Code', Consolas, monospace; letter-spacing: .18em; }
.ls-hero h2 { color: #f5fdff; font-size: 31px; line-height: 1.2; letter-spacing: -.03em; }
.ls-hero-copy p { max-width: 780px; margin-top: 9px; color: #a5c7d2; font-size: 13px; line-height: 1.65; }
.ls-hero-copy p.ls-hero-note { color: #ffd79a; }
.ls-hero-stats { display: grid; grid-template-columns: repeat(3, minmax(92px, 1fr)); gap: 8px; min-width: 340px; align-content: center; }
.ls-hero-stats div { display: flex; flex-direction: column; gap: 3px; padding: 11px 12px; border: 1px solid rgba(124,203,226,.17); border-radius: 12px; background: rgba(4,19,27,.48); backdrop-filter: blur(6px); }
.ls-hero-stats strong { color: #f2fdff; font: 750 21px 'Cascadia Code', Consolas, monospace; line-height: 1.1; }
.ls-hero-stats span { color: #90b8c5; font-size: 10px; }

.ls-catalog-toolbar { display: flex; gap: 10px; align-items: center; padding: 8px 10px; border: 1px solid var(--border); border-radius: 14px; background: var(--card); box-shadow: var(--shadow); }
.ls-kind-tabs { display: flex; flex: none; gap: 3px; padding: 3px; border-radius: 10px; background: var(--card-2); }
.ls-kind-tabs button { display: inline-flex; gap: 5px; align-items: center; height: 30px; padding: 0 11px; border: 0; border-radius: 8px; color: var(--text-2); background: transparent; font-size: 12px; font-weight: 650; white-space: nowrap; }
.ls-kind-tabs button span { color: var(--text-3); font: 10px 'Cascadia Code', Consolas, monospace; }
.ls-kind-tabs button.active { color: var(--text); background: var(--card); box-shadow: 0 1px 4px rgba(0,0,0,.12); }
.ls-kind-tabs button.active span { color: var(--accent); }
.ls-sort-btn { margin-left: auto; display: inline-flex; gap: 6px; align-items: center; height: 34px; padding: 0 12px; border: 1px solid var(--border); border-radius: 10px; color: var(--text-2); background: var(--card-2); font-size: 12px; font-weight: 650; white-space: nowrap; cursor: pointer; transition: border-color .16s, color .16s, background .16s; }
.ls-sort-btn:hover { border-color: var(--accent); color: var(--text); background: var(--card); }
.ls-result-line { display: flex; gap: 12px; align-items: center; padding: 0 3px; color: var(--text-3); font-size: 11px; }
.ls-result-line b { color: var(--text-2); }

.ls-catalog-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(254px, 1fr)); gap: 13px; }
.ls-catalog-card { position: relative; display: flex; flex-direction: column; min-height: 248px; padding: 14px 14px 12px; overflow: hidden; border: 1px solid var(--border); border-radius: 14px; background: var(--card); box-shadow: var(--shadow); cursor: pointer; outline: 0; transition: transform .16s, border-color .16s, box-shadow .16s; }
.ls-catalog-card::before { position: absolute; top: 0; right: 0; left: 0; height: 2px; background: linear-gradient(90deg, transparent, #42c5ee, transparent); opacity: .55; content: ''; }
.ls-catalog-card.ex::before { background: linear-gradient(90deg, transparent, #ffc86b, transparent); }
.ls-catalog-card:hover, .ls-catalog-card:focus-visible { transform: translateY(-3px); border-color: var(--border-light); box-shadow: var(--shadow-hover); }
.ls-card-head { display: flex; gap: 6px; align-items: center; color: var(--text-3); font: 9.5px 'Cascadia Code', Consolas, monospace; }
.ls-card-order { color: var(--text-3); }
.ls-card-kind { padding: 2px 6px; border-radius: 5px; color: var(--accent); background: var(--accent-soft); font-weight: 750; }
.ls-catalog-card.ex .ls-card-kind { color: #d57b1c; background: var(--yellow-soft); }
:root[data-theme='dark'] .ls-catalog-card.ex .ls-card-kind { color: #ffdb99; }
.ls-card-imported { padding: 2px 6px; border-radius: 5px; color: var(--green); background: var(--green-soft); font-weight: 700; }
.ls-card-title-row { display: flex; gap: 8px; align-items: center; justify-content: space-between; margin-top: 11px; }
.ls-card-title-row h3 { color: var(--text); font-size: 20px; line-height: 1.2; }
.ls-card-arrow { display: inline-flex; flex: none; align-items: center; justify-content: center; width: 28px; height: 28px; border: 1px solid var(--border); border-radius: 50%; color: var(--text-3); background: var(--card-2); transition: background .16s, color .16s, border-color .16s; }
.ls-catalog-card:hover .ls-card-arrow { border-color: var(--accent); color: #fff; background: var(--accent); }
.ls-card-preview { position: relative; display: flex; align-items: center; justify-content: center; height: 104px; margin-top: 11px; overflow: hidden; border: 1px solid var(--border); border-radius: 11px; background: radial-gradient(circle at 50% 35%, rgba(61,167,197,.17), transparent 62%), linear-gradient(145deg, #0c2531, #08161f); }
.ls-catalog-card.ex .ls-card-preview { background: radial-gradient(circle at 50% 35%, rgba(229,157,67,.19), transparent 62%), linear-gradient(145deg, #2a2318, #13161a); }
.ls-card-map-image { display: block; width: 100%; height: 100%; object-fit: cover; transform: scale(1.05); transition: transform .2s; }
.ls-catalog-card:hover .ls-card-map-image { transform: scale(1.1); }
.ls-mini-map { display: grid; gap: 1px; grid-auto-rows: 7px; }
.ls-mini-map span { width: 7px; height: 7px; border-radius: 1.5px; opacity: 0; }
.ls-mini-map span.land { opacity: 1; background: linear-gradient(135deg, #dcebee, #8bb0bd); box-shadow: 0 0 3px rgba(148,224,244,.12); }
.ls-mini-map span.air { opacity: 1; border: 1px solid #51c9e4; background: rgba(44,151,180,.2); }
.ls-preview-dims { position: absolute; right: 8px; bottom: 6px; color: rgba(183,230,242,.58); font: 9px 'Cascadia Code', Consolas, monospace; }
.ls-preview-empty { color: rgba(140,205,223,.45); font: 800 11px 'Cascadia Code', Consolas, monospace; letter-spacing: .15em; }
.ls-card-features { display: flex; gap: 5px; flex-wrap: wrap; min-height: 23px; margin-top: 9px; }
.ls-card-features span { padding: 2px 6px; border-radius: 5px; color: var(--text-2); background: var(--card-2); font-size: 9.5px; }
.ls-card-features .muted { color: var(--text-3); }
.ls-card-stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 4px; margin-top: auto; padding-top: 10px; border-top: 1px solid var(--border); color: var(--text-3); font-size: 9px; }
.ls-card-stats span { white-space: nowrap; }
.ls-card-stats b { color: var(--text); font: 700 11px 'Cascadia Code', Consolas, monospace; }

.ls-state-card { display: flex; gap: 14px; align-items: center; padding: 22px; color: var(--text-2); font-size: 12px; }
.ls-state-card > div { min-width: 0; }
.ls-state-card strong, .ls-state-card h3 { display: block; color: var(--text); font-size: 15px; }
.ls-state-card p { margin-top: 4px; color: var(--text-3); line-height: 1.5; }
.ls-state-card.error { border-color: rgba(255,85,119,.26); }
.ls-error-icon { display: inline-flex; flex: none; align-items: center; justify-content: center; width: 42px; height: 42px; border-radius: 12px; color: var(--red); background: var(--red-soft); }
.ls-state-actions { display: flex; flex: none; gap: 7px; align-items: center; margin-left: auto; }
.ls-loading-ring { width: 25px; height: 25px; flex: none; border: 3px solid var(--border-light); border-top-color: var(--accent); border-radius: 50%; animation: ls-view-spin .8s linear infinite; }
@keyframes ls-view-spin { to { transform: rotate(360deg); } }

@media (max-width: 1180px) {
  .ls-hero { grid-template-columns: 1fr; gap: 18px; padding: 22px; }
  .ls-hero-stats { grid-template-columns: repeat(3, minmax(0,1fr)); min-width: 0; }
}
@media (prefers-reduced-motion: reduce) { .ls-loading-ring { animation: none; } .ls-catalog-card { transition: none; } }
</style>
