<script setup lang="ts">
import { ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import AppIcon from '../components/AppIcon.vue'
import EventCalendar from '../components/EventCalendar.vue'
import ExecutionSummary from '../components/ExecutionSummary.vue'
import { t } from '../i18n'
import { useInstancesStore } from '../stores/instances'
import { useModalStore } from '../stores/modal'
import { useSystemStore } from '../stores/system'
import { useToastStore } from '../stores/toast'
import { useUiStore } from '../stores/ui'

const instancesStore = useInstancesStore()
const { instances } = storeToRefs(instancesStore)
const { displayStatus, displayStatusClass, initials, avatarUrl, lifecycle } = instancesStore
const { systemStatus } = storeToRefs(useSystemStore())
const { enter } = useUiStore()
const { openCreateModal } = useModalStore()
const toast = useToastStore()
const selectedInstanceName = ref(localStorage.getItem('nkas-dashboard-instance') || '')
watch(instances, value => {
  if (value.length && !value.some(instance => instance.name === selectedInstanceName.value)) {
    selectedInstanceName.value = value[0].name
  }
}, { immediate: true })
watch(selectedInstanceName, name => {
  if (name) localStorage.setItem('nkas-dashboard-instance', name)
  else localStorage.removeItem('nkas-dashboard-instance')
})
function calendarError(message: string) { toast.error = message }
</script>

<template>
  <section class="view">
    <div class="section-title" style="margin-top:0">{{ t('实例') }}</div>
    <div class="inst-grid">
      <article v-for="instance in instances" :key="instance.name" class="card inst-card hoverable"
        :class="{ 'is-running': displayStatusClass(instance.name, instance.state, instance.current_task) === 'running', 'is-selected': selectedInstanceName === instance.name }"
        role="button" tabindex="0" :aria-pressed="selectedInstanceName === instance.name"
        @click="selectedInstanceName = instance.name" @keydown.enter="selectedInstanceName = instance.name"
        @keydown.space.prevent="selectedInstanceName = instance.name">
        <div class="inst-card-head">
          <span class="inst-avatar" :class="{ idle: displayStatusClass(instance.name, instance.state, instance.current_task) === 'idle' }"><img v-if="avatarUrl(instance.avatar)" class="inst-avatar-img" :src="avatarUrl(instance.avatar)" :alt="instance.name"><template v-else>{{ initials(instance.name) }}</template><span class="ring" :class="displayStatusClass(instance.name, instance.state, instance.current_task)"></span></span>
          <h3>{{ instance.name }}</h3>
          <span class="status-pill" :class="displayStatusClass(instance.name, instance.state, instance.current_task)"><span v-if="displayStatusClass(instance.name, instance.state, instance.current_task) === 'running'" class="pulse"></span>{{ displayStatus(instance.name, instance.state, instance.current_task) }}</span>
        </div>
        <div class="inst-now"><span class="k">{{ t('当前任务') }}</span><span :title="instance.current_task">{{ instance.current_task || t('无') }}</span></div>
        <div class="inst-card-foot">
          <button type="button" class="btn sm" :class="instance.state === 1 ? 'danger' : 'success'" @click.stop="lifecycle(instance.state === 1 ? 'stop' : 'start', instance.name)"><AppIcon :name="instance.state === 1 ? 'stop' : 'play'" :size="13" /> {{ instance.state === 1 ? t('停止') : t('启动') }}</button>
          <button type="button" class="btn sm" @click.stop="enter(instance.name)">{{ t('进入') }} <AppIcon name="arrow-right" :size="13" /></button>
        </div>
      </article>
      <button class="card add-card" @click="openCreateModal"><AppIcon name="plus" :size="24" /><span>{{ t('新建实例') }}</span></button>
    </div>
    <ExecutionSummary :name="selectedInstanceName" :language="systemStatus.language" />
    <EventCalendar :language="systemStatus.language" @error="calendarError" />
  </section>
</template>

<style scoped>
.inst-grid { grid-template-columns:repeat(auto-fill, minmax(260px, 1fr)); gap:12px; }
.inst-card { padding:14px 16px; cursor:pointer; }
.inst-card.is-selected { border-color:var(--accent); box-shadow:0 0 0 2px var(--accent-soft); }
.inst-card:focus-visible { outline:2px solid var(--accent-2); outline-offset:2px; }
.inst-card-head { gap:10px; margin-bottom:9px; }
.inst-card-head .inst-avatar { width:34px; height:34px; font-size:14px; }
.inst-card-head h3 { min-width:0; overflow:hidden; font-size:15px; text-overflow:ellipsis; white-space:nowrap; }
.inst-card-head .status-pill { margin-left:auto; padding:3px 10px; font-size:11px; }
.inst-now { gap:12px; padding:8px 0 0; font-size:12.5px; }
.inst-now > span:last-child { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.inst-card-foot { gap:8px; margin-top:12px; }
.inst-card-foot .btn { flex:1; padding-inline:10px; }
.add-card { min-height:132px; }
</style>
