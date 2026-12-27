<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../api/client'
import { checkResourceUpdate } from '../features/resourceCheck'
import AppIcon from './AppIcon.vue'
import { t } from '../i18n'
import { useWorkspaceStore } from '../stores/workspace'

// 推图与收集品任务共用的资源就绪检查：未安装推图资源时展示跳转提示，已安装时静默检查更新。
const router = useRouter()
const workspace = useWorkspaceStore()
const campaignMissing = ref(false)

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
  <article v-if="campaignMissing" class="card group-card campaign-resource-card">
    <div class="group-body">
      <div class="field campaign-resource-banner">
        <div class="field-label">
          <div class="fname"><AppIcon name="alert-triangle" :size="14" /> {{ t('尚未下载推图资源') }}</div>
          <div class="fhelp">{{ t('自动推图所需的章节地图与模型资源已统一归入「资源」页管理，请先前往下载。') }}</div>
        </div>
        <div class="field-control">
          <button class="btn primary sm" type="button" @click="router.push('/resources?component=campaign')">{{ t('前往资源管理') }}</button>
        </div>
      </div>
    </div>
  </article>
</template>

<style scoped>
.campaign-resource-card { margin-bottom: 18px; }
.campaign-resource-card .group-body { padding: 4px 22px; }
.campaign-resource-banner { border-top: 0; }
.campaign-resource-banner .fname { display: flex; align-items: center; gap: 6px; color: var(--red); }
</style>
