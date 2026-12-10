<script setup lang="ts">
import { nextTick, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { storeToRefs } from 'pinia'
import AppSelect from './AppSelect.vue'
import { api } from '../api/client'
import { t } from '../i18n'
import { useModalStore } from '../stores/modal'

const modalStore = useModalStore()
const { modal, originOptions, deployTemplateOptions, modalConfirmMessage, modalAlertTitle, modalAlertMessage } = storeToRefs(modalStore)
const { confirmModal } = modalStore
// 路由切换时关闭弹窗，避免弹窗残留遮挡新页面（移动端尤其明显）
const route = useRoute()
watch(() => route.fullPath, () => { modal.value.type = '' })
// 头像由后端托管（/avatars/），列表从 API 获取。
const avatarFiles = ref<string[]>([])
const card = ref<HTMLElement>()
let previousFocus: HTMLElement | null = null

watch(() => modal.value.type, async (type, previousType) => {
  if (type) {
    if (!previousType) previousFocus = document.activeElement as HTMLElement | null
    await nextTick()
    const firstInput = card.value?.querySelector<HTMLElement>('input:not([disabled]), select:not([disabled]), textarea:not([disabled])')
    ;(firstInput || card.value)?.focus()
    return
  }
  if (previousType && previousFocus?.isConnected) previousFocus.focus()
  if (previousType) previousFocus = null
})
/**
 * 处理弹窗的 Esc 关闭与 Tab 焦点循环。
 * 只遍历当前可见、可用的原生控件；没有可聚焦控件时焦点保留在弹窗容器。
 */
function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape') {
    event.preventDefault()
    modal.value.type = ''
    return
  }
  if (event.key !== 'Tab' || !card.value) return
  const focusable = Array.from(card.value.querySelectorAll<HTMLElement>('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')).filter(element => element.offsetParent !== null)
  if (!focusable.length) {
    event.preventDefault()
    card.value.focus()
    return
  }
  const first = focusable[0]
  const last = focusable[focusable.length - 1]
  if (event.shiftKey && (document.activeElement === first || document.activeElement === card.value)) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault()
    first.focus()
  }
}
onMounted(async () => { try { avatarFiles.value = await api.get('/api/avatars') } catch { avatarFiles.value = [] } })
</script>

<template>
  <div v-if="modal.type" class="modal-mask" @click.self="modal.type = ''" @keydown="onKeydown">
    <div ref="card" class="modal-card" role="dialog" aria-modal="true" aria-labelledby="app-modal-title" tabindex="-1">
      <h3 id="app-modal-title">{{ modal.type === 'create' ? t('新建实例') : modal.type === 'avatar' ? t('更改头像') : modal.type === 'rename' ? t('重命名') : modal.type === 'resetDeploy' ? t('还原默认') : modal.type === 'confirm' ? t('确认') : modal.type === 'alert' ? modalAlertTitle : t('删除') }}</h3>
      <template v-if="modal.type === 'create'">
        <label class="modal-field">{{ t('名称') }}<input v-model="modal.name" @keyup.enter="confirmModal"></label>
        <label class="modal-field">{{ t('复制来源实例') }}<AppSelect v-model="modal.origin" :options="originOptions"/></label>
        <template v-if="modal.origin !== 'template-nkas'">
          <label class="modal-field modal-switch">{{ t('保留执行时间') }}<span class="switch sm"><input type="checkbox" v-model="modal.keepSchedule"><span class="slider"></span></span></label>
          <p class="modal-hint">{{ t('关闭时，新实例各任务的执行时间将重置为默认值') }}</p>
        </template>
        <div class="modal-field">
          <span class="avatar-picker-label">{{ t('头像') }}</span>
          <div class="avatar-picker">
            <button type="button" class="avatar-opt text" :class="{ active: !modal.avatar }" @click="modal.avatar = ''">{{ t('无') }}</button>
            <button v-for="file in avatarFiles" :key="file" type="button" class="avatar-opt" :class="{ active: modal.avatar === file }" :title="file" @click="modal.avatar = file"><img :src="`/avatars/${file}`" alt=""></button>
          </div>
        </div>
      </template>
      <template v-else-if="modal.type === 'avatar'">
        <p class="modal-text">{{ t('为') }} {{ modal.name }} {{ t('选择头像') }}</p>
        <div class="modal-field">
          <div class="avatar-picker">
            <button type="button" class="avatar-opt text" :class="{ active: !modal.avatar }" @click="modal.avatar = ''">{{ t('无') }}</button>
            <button v-for="file in avatarFiles" :key="file" type="button" class="avatar-opt" :class="{ active: modal.avatar === file }" :title="file" @click="modal.avatar = file"><img :src="`/avatars/${file}`" alt=""></button>
          </div>
        </div>
      </template>
      <template v-else-if="modal.type === 'rename'">
        <label class="modal-field">{{ t('名称') }}<input v-model="modal.name" @keyup.enter="confirmModal"></label>
      </template>
      <template v-else-if="modal.type === 'resetDeploy'">
        <p class="modal-text">{{ t('将全部部署配置还原为默认值？') }}{{ t('此操作不可恢复。') }}</p>
        <p class="modal-text">安全入口开关和密钥保持不变。</p>
        <label class="modal-field">{{ t('模板') }}<AppSelect v-model="modal.template" :options="deployTemplateOptions"/></label>
      </template>
      <p v-else-if="modal.type === 'confirm'" class="modal-text">{{ modalConfirmMessage }}</p>
      <p v-else-if="modal.type === 'alert'" class="modal-text">{{ modalAlertMessage }}</p>
      <p v-else class="modal-text">{{ t('删除') }} {{ modal.name }}？{{ t('此操作不可恢复。') }}</p>
      <div class="modal-actions">
        <button v-if="modal.type !== 'alert'" class="btn" @click="modal.type = ''">{{ t('取消') }}</button>
        <button class="btn" :class="modal.type === 'delete' || modal.type === 'resetDeploy' ? 'danger' : 'primary'" :disabled="modal.busy || ((modal.type === 'create' || modal.type === 'rename') && !modal.name.trim())" @click="confirmModal">{{ modal.type === 'alert' ? t('知道了') : t('确定') }}</button>
      </div>
    </div>
  </div>
</template>
