<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../api/client'
import { checkResourceUpdate } from '../features/resourceCheck'
import AppIcon from './AppIcon.vue'
import { t } from '../i18n'
import { useWorkspaceStore } from '../stores/workspace'
import type { Field } from '../types'

// 推图任务共用的设置组：资源下载、仓库源配置与更新已统一收口至侧边栏「资源」页，
// 这里只保留推图开关选项，并在未安装推图资源时提供一键跳转提示。
const router = useRouter()
const workspace = useWorkspaceStore()
const checkboxFields = computed<Field[]>(() => workspace.taskSchema?.groups
  .find((group: any) => group.key === 'CampaignSettings')?.fields
  .filter((field: Field) => field.widget === 'checkbox') ?? [])
const campaignMissing = ref(false)
const collapsed = ref(false)

async function checkCampaignResource() {
  try {
    const result: any = await api.get('/api/resource?check=0')
    const mod = result?.local?.modules?.campaign
    campaignMissing.value = mod ? !mod.installed : !result?.local?.exists
    if (!campaignMissing.value) void checkResourceUpdate('campaign')
  } catch {
    campaignMissing.value = false
  }
}

watch(() => workspace.selectedName, () => { void checkCampaignResource() }, { immediate: true })
</script>

<template>
  <article id="group-CampaignSettings" class="card group-card campaign-settings" :class="{ collapsed }">
    <button class="group-head" @click="collapsed = !collapsed">
      <div class="group-title">
        <h4>{{ t('推图设置') }}</h4>
      </div>
      <span class="group-summary">›</span>
    </button>
    <div class="group-body">
      <div v-if="campaignMissing" class="field campaign-resource-banner">
        <div class="field-label">
          <div class="fname"><AppIcon name="alert-triangle" :size="14" /> {{ t('尚未下载推图资源') }}</div>
          <div class="fhelp">{{ t('自动推图所需的章节地图与模型资源已统一归入「资源」页管理，请先前往下载。') }}</div>
        </div>
        <div class="field-control">
          <button class="btn primary sm" type="button" @click="router.push('/resources?component=campaign')">{{ t('前往资源管理') }}</button>
        </div>
      </div>
      <div v-for="field in checkboxFields" :id="`field-${field.key}`" :key="field.key" class="field">
        <div class="field-label">
          <div class="fname">{{ field.title }}</div>
          <div class="fhelp">{{ field.help }}</div>
        </div>
        <div class="field-control">
          <label class="switch"><input type="checkbox" :checked="field.value" :disabled="field.display !== 'show'" :aria-label="field.title" @change="workspace.save(field, $event)"><span class="slider"></span></label>
        </div>
      </div>
    </div>
  </article>
</template>

<style scoped>
.campaign-settings { margin-bottom:18px; }
.campaign-resource-banner .fname { display:flex; align-items:center; gap:6px; color:var(--red); }
</style>
