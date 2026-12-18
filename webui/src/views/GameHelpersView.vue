<script setup lang="ts">
import { computed, defineAsyncComponent, type Component } from 'vue'
import { useRouter } from 'vue-router'
import { useRouteInfo } from '../composables/useRouteInfo'
import { t } from '../i18n'

const LostSectorView = defineAsyncComponent(() => import('./LostSectorView.vue'))

interface GameHelperTab {
  key: string
  label: string
  component: Component
}

const router = useRouter()
const { helperTab } = useRouteInfo()

// 游戏助手子标签页列表，按顺序显示为顶部标签栏；新增助手模块时在此追加。
const helperTabs: GameHelperTab[] = [
  { key: 'lost-sector', label: '迷失地区', component: LostSectorView },
]

const activeTab = computed(() => helperTabs.find(tab => tab.key === helperTab.value) || helperTabs[0])

function openTab(key: string) {
  router.push(`/helpers/${key}`)
}
</script>

<template>
  <section class="view web-view helper-view">
    <nav class="web-tabs" :aria-label="t('游戏助手')">
      <button
        v-for="tab in helperTabs"
        :key="tab.key"
        type="button"
        class="web-tab"
        :class="{ active: activeTab.key === tab.key }"
        @click="openTab(tab.key)"
      >{{ t(tab.label) }}</button>
    </nav>
    <div class="helper-body">
      <component :is="activeTab.component" />
    </div>
  </section>
</template>

<style scoped>
.helper-body { flex: 1; min-height: 0; overflow: auto; padding: 24px; }
@media (max-width: 768px) {
  .helper-body { padding: 14px 12px 30px; }
}
</style>
