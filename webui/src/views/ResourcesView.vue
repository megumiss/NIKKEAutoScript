<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api/client'
import AppComboSelect from '../components/AppComboSelect.vue'
import AppIcon from '../components/AppIcon.vue'
import { t } from '../i18n'
import { useToastStore } from '../stores/toast'

type ModuleLocal = {
  key: string
  installed: boolean
  version: string | null
  paths: string[]
  size_bytes: number
  approx_size_mb: number
  meta: { chapters?: number; levels?: number; models?: number; bundle_version?: string }
}

type ResourceStatus = {
  state: string
  syncing: boolean
  condition: 'missing' | 'latest' | 'outdated' | 'unknown'
  repository: string
  repository_options: string[]
  git: boolean
  update_source: 'git' | 'mirrorchyan'
  can_selective: boolean
  module_order: string[]
  active_modules: string[]
  error: string
  log: string[]
  local: {
    path: string
    exists: boolean
    version: string | null
    sha: string | null
    branch: string | null
    updated_at: string | null
    synced_at: string | null
    source: string | null
    mode: string | null
    installed_modules: string[]
    modules: Record<string, ModuleLocal>
    total_size_bytes: number
    error?: string
  }
  remote: {
    repository?: string
    source?: string
    sha?: string | null
    branch?: string | null
    version?: string | null
    error?: string | null
    method?: string | null
  }
}

type ModulePresentation = {
  key: string
  title: string
  icon: string
  description: string
  openPath?: string
  openLabel?: string
}

const MODULE_SPECS: Record<string, ModulePresentation> = {
  campaign: {
    key: 'campaign',
    title: '剧情自动推图',
    icon: 'map',
    description: '章节地图运行包（道路概率与投影数据）与自动推图三角色 ONNX 模型，供「自动主线」任务使用。',
  },
  'lost-sector': {
    key: 'lost-sector',
    title: '迷失地区图鉴',
    icon: 'gamepad',
    description: '迷失地区 48 关本地求解攻略、交互场景元数据、游戏渲染底图与图标，供「游戏助手 → 迷失地区」使用。',
    openPath: '/helpers/lost-sector',
    openLabel: '打开迷失地区',
  },
}

const route = useRoute()
const router = useRouter()
const toast = useToastStore()

const resource = ref<ResourceStatus | null>(null)
const repoInput = ref('')
const checking = ref(false)
const savingRepo = ref(false)
const uninstallingKey = ref('')
const confirmUninstallKey = ref('')
const actionError = ref('')
let pollTimer: number | undefined

const highlightKey = computed(() => String(route.query.component || ''))
const isMirror = computed(() => resource.value?.update_source === 'mirrorchyan')
const canSelective = computed(() => Boolean(resource.value?.can_selective))
const isSyncing = computed(() => Boolean(resource.value?.syncing))

const moduleList = computed(() => {
  const status = resource.value
  const keys = status?.module_order?.length ? status.module_order : ['campaign', 'lost-sector']
  return keys.map(key => {
    const spec = MODULE_SPECS[key] || { key, title: key, icon: 'box', description: '' }
    const localMod = status?.local?.modules?.[key]
    return {
      ...spec,
      local: localMod || {
        key, installed: false, version: null, paths: [], size_bytes: 0, approx_size_mb: 0, meta: {},
      },
      active: Boolean(status?.syncing && (!status.active_modules.length || status.active_modules.includes(key))),
    }
  })
})

const installedCount = computed(() => moduleList.value.filter(item => item.local.installed).length)
const allInstalled = computed(() => moduleList.value.length > 0 && installedCount.value === moduleList.value.length)

function formatSize(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 MB'
  const mb = bytes / (1024 * 1024)
  if (mb >= 1024) return `${(mb / 1024).toFixed(2)} GB`
  return mb >= 10 ? `${mb.toFixed(0)} MB` : `${mb.toFixed(1)} MB`
}

function moduleDetail(mod: ModuleLocal): string {
  const parts: string[] = []
  if (mod.meta?.chapters) parts.push(`${mod.meta.chapters} ${t('章地图')}`)
  if (mod.meta?.models) parts.push(`${mod.meta.models} ${t('个模型')}`)
  if (mod.meta?.levels) parts.push(`${mod.meta.levels} ${t('关攻略')}`)
  if (mod.installed) {
    if (mod.version) parts.push(`${t('版本')} ${mod.version}`)
    parts.push(formatSize(mod.size_bytes))
  } else if (mod.approx_size_mb) {
    parts.push(`${t('约')} ${mod.approx_size_mb} MB`)
  }
  return parts.join(' · ')
}

const overallStateText = computed(() => {
  const value = resource.value
  if (!value) return t('正在检查资源…')
  if (value.syncing) return value.log.length ? value.log[value.log.length - 1] : t('正在同步资源…')
  if (value.state === 'failed') return t('同步失败')
  if (value.condition === 'missing') return t('尚未下载资源')
  if (value.condition === 'outdated') return t('有新版本可用')
  if (value.condition === 'latest') return t('已是最新')
  return value.remote?.error ? t('无法检查更新') : t('版本未知')
})

const overallStateClass = computed(() => [
  resource.value?.condition,
  { syncing: isSyncing.value, failed: resource.value?.state === 'failed' },
])

const modeHint = computed(() => {
  const value = resource.value
  if (!value) return ''
  if (value.update_source === 'mirrorchyan') {
    return t('Mirror酱模式：使用统一全量 / 增量资源包，一次同步全部扩展资源。')
  }
  if (!value.git) {
    return t('当前未检测到 Git，将下载完整压缩包，暂不支持按模块单独下载。')
  }
  return t('Git 按需模式：支持按模块稀疏下载、单独更新与卸载，节省流量与磁盘空间。')
})

const globalActionLabel = computed(() => {
  if (isSyncing.value) return t('同步中…')
  const value = resource.value
  if (!value) return t('同步资源')
  if (isMirror.value || !value.git) {
    if (!value.local.exists || !allInstalled.value) return t('下载全部资源')
    if (value.condition === 'outdated') return t('立即更新')
    return t('重新同步')
  }
  if (value.condition === 'outdated' && installedCount.value > 0) return t('更新已装模块')
  if (!allInstalled.value) return t('下载全部模块')
  return t('全部重新同步')
})

const errorMessage = computed(() => actionError.value || resource.value?.error || resource.value?.remote?.error || '')

async function load(check = true): Promise<void> {
  window.clearTimeout(pollTimer)
  if (check) checking.value = true
  try {
    const endpoint = check ? '/api/resource' : '/api/resource?check=0'
    const result: ResourceStatus = await api.get(endpoint)
    resource.value = result
    if (!savingRepo.value) repoInput.value = result.repository || ''
    actionError.value = ''
    if (result.syncing) {
      pollTimer = window.setTimeout(() => void load(false), 1500)
    } else if (!check) {
      pollTimer = window.setTimeout(() => void load(true), 300)
    }
  } catch (reason: any) {
    actionError.value = reason?.message || String(reason)
  } finally {
    if (check) checking.value = false
  }
}

async function saveRepository(value: string): Promise<void> {
  const trimmed = String(value || '').trim()
  if (!trimmed || trimmed === resource.value?.repository) return
  savingRepo.value = true
  actionError.value = ''
  try {
    const result: ResourceStatus = await api.patch('/api/resource/config', { repository: trimmed })
    resource.value = result
    repoInput.value = result.repository || trimmed
    toast.notify(t('资源仓库地址已保存'))
  } catch (reason: any) {
    actionError.value = reason?.message || String(reason)
    if (resource.value?.repository) repoInput.value = resource.value.repository
  } finally {
    savingRepo.value = false
  }
}

async function triggerSync(payload: { modules?: string[]; mode?: 'add' | 'set' } = {}): Promise<void> {
  confirmUninstallKey.value = ''
  actionError.value = ''
  try {
    await api.post('/api/resource/sync', payload)
  } catch (reason: any) {
    actionError.value = reason?.message || String(reason)
    return
  }
  await load(false)
}

function triggerGlobalSync(): void {
  const value = resource.value
  if (!value) return
  if (isMirror.value || !value.git) {
    void triggerSync({})
    return
  }
  if (value.condition === 'outdated' && installedCount.value > 0) {
    void triggerSync({})
    return
  }
  void triggerSync({ modules: value.module_order, mode: 'set' })
}

async function confirmUninstall(key: string): Promise<void> {
  if (confirmUninstallKey.value !== key) {
    confirmUninstallKey.value = key
    return
  }
  uninstallingKey.value = key
  confirmUninstallKey.value = ''
  actionError.value = ''
  try {
    const result: ResourceStatus = await api.post('/api/resource/uninstall', { modules: [key] })
    resource.value = result
    toast.notify(t('模块资源已卸载'))
  } catch (reason: any) {
    actionError.value = reason?.message || String(reason)
  } finally {
    uninstallingKey.value = ''
  }
}

watch(() => route.fullPath, () => { confirmUninstallKey.value = '' })
onMounted(() => { void load(true) })
onBeforeUnmount(() => window.clearTimeout(pollTimer))
</script>

<template>
  <section class="view resources-view">
    <article class="card resource-hero-card">
      <div class="task-hero">
        <div class="task-icon"><AppIcon name="download" :size="22" /></div>
        <div class="resource-summary">
          <h2>{{ t('扩展资源管理') }}<span class="resource-pill" :class="overallStateClass">{{ overallStateText }}</span></h2>
          <div class="sub">
            {{ t('更新源') }}：{{ isMirror ? t('Mirror酱') : t('Git源') }}
            <button class="inline-link" type="button" @click="router.push('/deploy')">{{ t('前往部署页切换') }}</button>
            <template v-if="resource?.local.version"> · {{ t('版本') }} <code class="ver-pill">{{ resource.local.version }}</code></template>
            <template v-if="resource?.local.sha"> · <code class="ver-pill">{{ resource.local.sha.slice(0, 8) }}</code></template>
            <template v-if="resource?.local.total_size_bytes"> · {{ t('已占用') }} {{ formatSize(resource.local.total_size_bytes) }}</template>
            <template v-if="resource?.local.synced_at"> · {{ t('同步于') }} {{ resource.local.synced_at }}</template>
          </div>
          <p v-if="modeHint" class="mode-hint">{{ modeHint }}</p>
        </div>
        <div class="resource-actions">
          <button class="btn" type="button" :disabled="checking || isSyncing" @click="load(true)">
            <span v-if="checking" class="btn-spin"></span>
            <AppIcon v-else name="refresh" :size="15" color="currentColor" />
            {{ checking ? t('检查中…') : t('检查更新') }}
          </button>
          <button
            class="btn"
            :class="resource?.condition === 'outdated' ? 'success' : 'primary'"
            type="button"
            :disabled="!resource || isSyncing || Boolean(uninstallingKey)"
            @click="triggerGlobalSync"
          >
            <span v-if="isSyncing" class="btn-spin"></span>
            <AppIcon v-else name="download" :size="15" color="currentColor" />
            {{ globalActionLabel }}
          </button>
        </div>
      </div>

      <div v-if="!isMirror && resource" class="repo-row">
        <div class="repo-label">
          <label class="fname" for="global-resource-repo">{{ t('资源仓库地址') }}</label>
          <div class="fhelp">{{ t('所有扩展资源共用的远端仓库地址，支持切换官方镜像源。') }}</div>
        </div>
        <div class="repo-control">
          <AppComboSelect
            input-id="global-resource-repo"
            :label="t('资源仓库地址')"
            :model-value="repoInput"
            :options="resource.repository_options"
            :disabled="isSyncing || savingRepo"
            @update:model-value="(val: string) => repoInput = val"
            @change="(val: string) => saveRepository(val)"
          />
        </div>
      </div>

      <div v-if="errorMessage" class="resource-alert error" role="status">
        <AppIcon name="alert-triangle" :size="15" />
        <span>{{ errorMessage }}</span>
      </div>

      <div v-if="isSyncing && resource?.log?.length" class="sync-log" role="status">
        <div v-for="(line, index) in resource.log.slice(-6)" :key="index" class="sync-log-line">{{ line }}</div>
      </div>
    </article>

    <div class="module-grid">
      <article
        v-for="mod in moduleList"
        :key="mod.key"
        class="card module-card"
        :class="{ highlighted: highlightKey === mod.key, installed: mod.local.installed }"
      >
        <div class="module-head">
          <div class="module-icon"><AppIcon :name="mod.icon" :size="20" /></div>
          <div class="module-title">
            <div class="module-title-row">
              <h3>{{ t(mod.title) }}</h3>
              <span v-if="mod.active" class="resource-pill syncing">{{ t('同步中…') }}</span>
              <span v-else-if="mod.local.installed && resource?.condition === 'outdated'" class="resource-pill outdated">{{ t('有新版本') }}</span>
              <span v-else-if="mod.local.installed" class="resource-pill latest">{{ t('已安装') }}</span>
              <span v-else class="resource-pill missing">{{ t('未安装') }}</span>
            </div>
            <div class="module-meta">{{ moduleDetail(mod.local) }}</div>
          </div>
        </div>

        <p class="module-desc">{{ t(mod.description) }}</p>

        <div class="module-foot">
          <div class="module-paths">
            <code v-for="path in mod.local.paths" :key="path" class="path-tag">{{ path }}</code>
          </div>
          <div class="module-actions">
            <button
              v-if="mod.local.installed && mod.openPath"
              class="btn sm"
              type="button"
              @click="router.push(mod.openPath)"
            >
              {{ t(mod.openLabel || '前往使用') }}
              <AppIcon name="arrow-right" :size="13" color="currentColor" />
            </button>

            <template v-if="canSelective">
              <button
                v-if="!mod.local.installed"
                class="btn primary sm"
                type="button"
                :disabled="isSyncing || Boolean(uninstallingKey)"
                @click="triggerSync({ modules: [mod.key], mode: 'add' })"
              >
                <AppIcon name="download" :size="13" color="currentColor" />
                {{ t('下载') }}
              </button>
              <template v-else>
                <button
                  class="btn sm"
                  :class="resource?.condition === 'outdated' ? 'success' : ''"
                  type="button"
                  :disabled="isSyncing || Boolean(uninstallingKey)"
                  @click="triggerSync({ modules: [mod.key], mode: 'add' })"
                >
                  <AppIcon name="refresh" :size="13" color="currentColor" />
                  {{ resource?.condition === 'outdated' ? t('更新') : t('重新同步') }}
                </button>
                <button
                  class="btn danger sm"
                  type="button"
                  :disabled="isSyncing || Boolean(uninstallingKey)"
                  @click="confirmUninstall(mod.key)"
                >
                  <AppIcon name="trash" :size="13" color="currentColor" />
                  {{ uninstallingKey === mod.key ? t('卸载中…') : (confirmUninstallKey === mod.key ? t('确认卸载') : t('卸载')) }}
                </button>
              </template>
            </template>
            <span v-else class="unified-note">{{ isMirror ? t('随 Mirror酱统一包同步') : t('随完整压缩包同步') }}</span>
          </div>
        </div>
      </article>
    </div>
  </section>
</template>

<style scoped>
.resources-view { display: flex; flex-direction: column; gap: 16px; }
.resources-view > * { flex-shrink: 0; }
.resource-hero-card { overflow: hidden; }
.resource-hero-card .task-hero { margin-bottom: 0; }
.resource-summary { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.resource-summary h2 { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.resource-actions { display: flex; flex-wrap: wrap; gap: 10px; }
.mode-hint { margin: 8px 0 0; font-size: 12.5px; color: var(--text-2); line-height: 1.5; }
.inline-link { margin-left: 8px; padding: 0; border: 0; background: none; color: var(--accent); font: inherit; font-size: 12.5px; cursor: pointer; text-decoration: underline; }
.resource-pill { padding: 3px 8px; border-radius: 6px; font-size: 12px; font-weight: 600; color: var(--accent); background: var(--accent-soft); }
.resource-pill.latest { color: var(--green, #16a34a); background: rgba(34, 197, 94, .14); }
.resource-pill.missing, .resource-pill.outdated, .resource-pill.failed { color: var(--red); background: var(--red-soft); }
.repo-row { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 14px 22px; border-top: 1px solid var(--border); flex-wrap: wrap; }
.repo-label { flex: 1; min-width: 220px; }
.repo-control { flex: 1.4; min-width: 280px; }
.resource-alert { display: flex; align-items: center; gap: 8px; padding: 10px 22px 14px; font-size: 12.5px; }
.resource-alert.error { color: var(--red); }
.sync-log { margin: 0 22px 16px; padding: 10px 14px; border-radius: 10px; background: var(--surface-2, rgba(127, 127, 127, .08)); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: var(--text-2); display: flex; flex-direction: column; gap: 4px; }
.sync-log-line { overflow-wrap: anywhere; }
.module-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; }
.module-card { padding: 20px 22px; display: flex; flex-direction: column; gap: 12px; border: 1px solid var(--border); transition: border-color .18s ease, box-shadow .18s ease; }
.module-card.highlighted { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft); }
.module-head { display: flex; align-items: flex-start; gap: 14px; }
.module-icon { width: 40px; height: 40px; border-radius: 12px; display: grid; place-items: center; background: var(--surface-2, rgba(127, 127, 127, .1)); flex-shrink: 0; }
.module-title { flex: 1; min-width: 0; }
.module-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.module-title-row h3 { margin: 0; font-size: 16px; font-weight: 700; }
.module-meta { margin-top: 4px; font-size: 12.5px; color: var(--text-2); }
.module-desc { margin: 0; font-size: 13px; line-height: 1.6; color: var(--text-2); flex: 1; }
.module-foot { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; padding-top: 10px; border-top: 1px solid var(--border); }
.module-paths { display: flex; gap: 6px; flex-wrap: wrap; }
.path-tag { padding: 2px 7px; border-radius: 6px; font-size: 11.5px; background: var(--surface-2, rgba(127, 127, 127, .1)); color: var(--text-2); }
.module-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.unified-note { font-size: 12px; color: var(--text-2); }
@media (max-width: 700px) {
  .resource-actions { width: 100%; justify-content: flex-end; }
}
</style>
