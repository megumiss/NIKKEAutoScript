<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { storeToRefs } from 'pinia'
import AppIcon from '../components/AppIcon.vue'
import EventCalendar from '../components/EventCalendar.vue'
import ExecutionSummary from '../components/ExecutionSummary.vue'
import { t } from '../i18n'
import { useInstancesStore } from '../stores/instances'
import { useSystemStore } from '../stores/system'
import { useToastStore } from '../stores/toast'
import { useUiStore } from '../stores/ui'

const instancesStore = useInstancesStore()
const { instances } = storeToRefs(instancesStore)
const { displayStatus, displayStatusClass, initials, avatarUrl, lifecycle } = instancesStore
const { systemStatus } = storeToRefs(useSystemStore())
const { enter } = useUiStore()
const toast = useToastStore()
const selectedInstanceName = ref(localStorage.getItem('nkas-dashboard-instance') || '')
const selectorOpen = ref(false)
const instancePanel = ref<HTMLElement>()
watch(instances, value => {
  if (value.length && !value.some(instance => instance.name === selectedInstanceName.value)) {
    selectedInstanceName.value = value[0].name
  }
  if (value.length < 2) selectorOpen.value = false
}, { immediate: true })
watch(selectedInstanceName, name => {
  if (name) localStorage.setItem('nkas-dashboard-instance', name)
  else localStorage.removeItem('nkas-dashboard-instance')
})
const selectedInstance = computed(() => instances.value.find(instance => instance.name === selectedInstanceName.value))
function chooseInstance(name: string) {
  selectedInstanceName.value = name
  selectorOpen.value = false
}
function closeSelector(event: FocusEvent) {
  if (!instancePanel.value?.contains(event.relatedTarget as Node | null)) selectorOpen.value = false
}
function calendarError(message: string) { toast.error = message }
</script>

<template>
  <section class="view dashboard-view">
    <div class="dashboard-top">
      <article v-if="selectedInstance" ref="instancePanel" class="card inst-card" :class="{ 'is-switching': selectorOpen }"
        @mouseleave="selectorOpen = false" @focusout="closeSelector" @keydown.esc="selectorOpen = false">
        <div class="inst-card-head">
          <span class="inst-avatar" :class="{ idle: displayStatusClass(selectedInstance.name, selectedInstance.state, selectedInstance.current_task) === 'idle' }"><img v-if="avatarUrl(selectedInstance.avatar)" class="inst-avatar-img" :src="avatarUrl(selectedInstance.avatar)" :alt="selectedInstance.name"><template v-else>{{ initials(selectedInstance.name) }}</template><span class="ring" :class="displayStatusClass(selectedInstance.name, selectedInstance.state, selectedInstance.current_task)"></span></span>
          <h2>{{ selectedInstance.name }}</h2>
          <span class="status-pill" :class="displayStatusClass(selectedInstance.name, selectedInstance.state, selectedInstance.current_task)"><span v-if="displayStatusClass(selectedInstance.name, selectedInstance.state, selectedInstance.current_task) === 'running'" class="pulse"></span>{{ displayStatus(selectedInstance.name, selectedInstance.state, selectedInstance.current_task) }}</span>
          <button v-if="instances.length > 1" type="button" class="instance-switch" :aria-label="t('切换实例')" aria-controls="dashboard-instance-list"
            :aria-expanded="selectorOpen" @mouseenter="selectorOpen = true" @focus="selectorOpen = true" @click="selectorOpen = true">
            <span>{{ t('切换') }}</span><AppIcon name="sort-v" :size="13" />
          </button>
        </div>
        <div class="inst-now"><span class="k">{{ t('当前任务') }}</span><span :title="selectedInstance.current_task">{{ selectedInstance.current_task || t('无') }}</span></div>
        <div class="inst-card-foot">
          <button type="button" class="btn sm" :class="selectedInstance.state === 1 ? 'danger' : 'success'" @click="lifecycle(selectedInstance.state === 1 ? 'stop' : 'start', selectedInstance.name)"><AppIcon :name="selectedInstance.state === 1 ? 'stop' : 'play'" :size="13" /> {{ selectedInstance.state === 1 ? t('停止') : t('启动') }}</button>
          <button type="button" class="btn sm" @click="enter(selectedInstance.name)">{{ t('进入') }} <AppIcon name="arrow-right" :size="13" /></button>
        </div>
        <Transition name="selector">
          <div v-if="selectorOpen" id="dashboard-instance-list" class="instance-selector">
            <header class="selector-head"><span>{{ t('选择实例') }}</span><span class="selector-count">{{ instances.length }}</span></header>
            <div class="instance-options" role="listbox" :aria-label="t('选择实例')">
              <button v-for="instance in instances" :key="instance.name" type="button" class="instance-option"
                :class="{ 'is-selected': selectedInstanceName === instance.name }" role="option"
                :aria-selected="selectedInstanceName === instance.name" @click="chooseInstance(instance.name)">
                <span class="inst-avatar" :class="{ idle: displayStatusClass(instance.name, instance.state, instance.current_task) === 'idle' }"><img v-if="avatarUrl(instance.avatar)" class="inst-avatar-img" :src="avatarUrl(instance.avatar)" :alt="instance.name"><template v-else>{{ initials(instance.name) }}</template><span class="ring" :class="displayStatusClass(instance.name, instance.state, instance.current_task)"></span></span>
                <span class="option-name">{{ instance.name }}</span>
                <span class="option-status" :class="displayStatusClass(instance.name, instance.state, instance.current_task)">{{ displayStatus(instance.name, instance.state, instance.current_task) }}</span>
                <AppIcon v-if="selectedInstanceName === instance.name" class="option-check" name="check" :size="15" />
              </button>
            </div>
          </div>
        </Transition>
      </article>
      <ExecutionSummary :name="selectedInstanceName" :language="systemStatus.language" />
    </div>
    <EventCalendar :language="systemStatus.language" @error="calendarError" />
  </section>
</template>

<style scoped>
.dashboard-top { display:grid; grid-template-columns:repeat(2, minmax(0,360px)); align-items:stretch; gap:12px; }
.inst-card { position:relative; display:flex; flex-direction:column; height:100%; min-height:150px; padding:14px 16px; overflow:hidden; border-radius:12px; }
.dashboard-top :deep(.execution-summary) { height:100%; }
.inst-card-head { display:flex; flex:none; align-items:center; gap:10px; height:34px; margin-bottom:9px; transition:opacity .12s ease; }
.inst-card-head .inst-avatar { width:34px; height:34px; font-size:14px; }
.inst-card-head h2 { min-width:0; overflow:hidden; font-size:16px; font-weight:600; text-overflow:ellipsis; white-space:nowrap; }
.inst-card-head .status-pill { margin-left:auto; padding:3px 10px; font-size:11px; }
.instance-switch { display:flex; flex:none; align-items:center; gap:3px; min-height:30px; margin-right:-6px; padding:0 6px; border:0; border-radius:7px; background:transparent; color:var(--text-2); font-size:12px; }
.instance-switch:hover, .instance-switch:focus-visible, .instance-switch[aria-expanded='true'] { background:var(--accent-soft); color:var(--accent-2); }
.instance-switch:focus-visible, .instance-option:focus-visible { outline:2px solid var(--accent-2); outline-offset:1px; }
.inst-now { display:flex; flex:none; gap:12px; padding:8px 0 0; font-size:12.5px; transition:opacity .12s ease; }
.inst-now > span:last-child { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.inst-card-foot { display:grid; flex:none; grid-template-columns:repeat(2, minmax(0,1fr)); gap:8px; margin-top:auto; padding-top:12px; transition:opacity .12s ease; }
.inst-card-foot .btn { min-width:0; padding-inline:10px; }
.inst-card.is-switching > :not(.instance-selector) { opacity:0; }
.instance-selector { position:absolute; z-index:2; inset:0; display:flex; flex-direction:column; min-height:150px; padding:12px; border-radius:inherit; background:var(--card); transform-origin:top center; }
.selector-head { display:flex; flex:none; align-items:center; justify-content:space-between; height:28px; padding:0 4px 8px; color:var(--text-2); font-size:12px; font-weight:500; }
.selector-count { min-width:20px; padding:1px 6px; border-radius:10px; background:var(--card-2); color:var(--text-2); font-size:11px; text-align:center; }
.instance-options { display:flex; flex:1; flex-direction:column; gap:4px; min-height:0; overflow-y:auto; overscroll-behavior:contain; }
.instance-option { display:flex; flex:none; align-items:center; gap:10px; min-height:44px; padding:5px 9px; border:0; border-radius:8px; background:transparent; color:var(--text); text-align:left; transition:background .15s ease,color .15s ease; }
.instance-option:hover { background:var(--card-2); }
.instance-option.is-selected { background:var(--accent-soft); }
.instance-option .inst-avatar { width:30px; height:30px; font-size:12px; }
.option-name { min-width:0; overflow:hidden; font-size:13px; font-weight:500; text-overflow:ellipsis; white-space:nowrap; }
.option-status { margin-left:auto; color:var(--text-3); font-size:11px; white-space:nowrap; }
.option-status.running { color:var(--green); }
.option-status.error { color:var(--red); }
.option-check { flex:none; color:var(--accent-2); }
.selector-enter-active { transition:opacity .18s ease,transform .22s cubic-bezier(.2,.8,.2,1); }
.selector-leave-active { transition:opacity .12s ease,transform .12s ease; }
.selector-enter-from, .selector-leave-to { opacity:0; transform:translateY(6px) scale(.99); }
.dashboard-view :deep(.execution-summary), .dashboard-view :deep(.event-calendar) { border-radius:12px; }
.dashboard-view :deep(.event-calendar) { margin-top:14px; }
@media (max-width:720px) {
  .dashboard-top { grid-template-columns:minmax(0,1fr); }
}
@media (prefers-reduced-motion:reduce) {
  .inst-card-head, .inst-now, .inst-card-foot, .instance-option, .selector-enter-active, .selector-leave-active { transition:none; }
}
</style>
