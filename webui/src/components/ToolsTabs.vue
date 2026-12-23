<script setup lang="ts">
import { useRouter } from 'vue-router'
import AppIcon from './AppIcon.vue'
import { useRouteInfo } from '../composables/useRouteInfo'
import { t } from '../i18n'

const router = useRouter()
const { toolsTab } = useRouteInfo()
const systemTabs = [
  { key: 'hosts', label: 'Hosts 修改', icon: 'globe' },
  { key: 'world', label: '游戏区服', icon: 'gamepad' },
  { key: 'shortcuts', label: '快捷键设置', icon: 'gear' },
  { key: 'clone', label: '游戏多开', icon: 'gamepad' },
  { key: 'driver', label: '虚拟鼠标驱动', icon: 'layers' },
  { key: 'console', label: '控制台', icon: 'terminal-square' },
]
</script>

<template>
  <nav class="tools-tabs" :aria-label="t('常用工具')">
    <button v-for="tab in systemTabs" :key="tab.key" class="tools-tab" :class="{ active: toolsTab === tab.key }" @click="router.push(`/tools/${tab.key}`)"><AppIcon :name="tab.icon" :size="16" /> {{ t(tab.label) }}</button>
  </nav>
</template>

<style scoped>
.tools-tab { display: inline-flex; gap: 6px; align-items: center; min-height: 36px; }
@media (max-width: 768px) { .tools-tab { min-height: 44px; } }
</style>
