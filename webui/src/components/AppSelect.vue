<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId } from 'vue'
import AppIcon from './AppIcon.vue'

const props = defineProps<{
  modelValue: any
  options: any[]
  disabled?: boolean
  placeholder?: string
  emptyText?: string
}>()
const emit = defineEmits(['update:modelValue', 'change', 'open'])
const open = ref(false)
const root = ref<HTMLElement>()
const pop = ref<HTMLElement>()
const popStyle = ref<Record<string, string>>({})
const activeIndex = ref(-1)
const listId = `app-select-${useId()}`

function valueOf(option: any) { return option !== null && typeof option === 'object' ? option.value ?? option : option }
function labelOf(option: any) { return option !== null && typeof option === 'object' ? option.label ?? String(option.value ?? '') : String(option) }
const currentLabel = computed(() => {
  const hit = (props.options || []).find(option => valueOf(option) === props.modelValue)
  if (hit) return labelOf(hit)
  return props.modelValue === undefined || props.modelValue === null || props.modelValue === '' ? (props.placeholder || '') : String(props.modelValue)
})

function toggle() {
  if (props.disabled) return
  open.value = !open.value
  if (!open.value || !root.value) return
  emit('open')
  activeIndex.value = Math.max(0, (props.options || []).findIndex(option => valueOf(option) === props.modelValue))
  // The popup is teleported to body so it can escape overflow:hidden cards;
  // position it under (or above) the button in viewport coordinates.
  const rect = root.value.getBoundingClientRect()
  const flip = rect.bottom + 270 > window.innerHeight && rect.top > 300
  popStyle.value = flip
    ? { left: `${rect.left}px`, width: `${rect.width}px`, bottom: `${window.innerHeight - rect.top + 6}px` }
    : { left: `${rect.left}px`, width: `${rect.width}px`, top: `${rect.bottom + 6}px` }
  nextTick(() => pop.value?.querySelector('.focused')?.scrollIntoView({ block: 'nearest' }))
}
function choose(option: any) {
  emit('update:modelValue', valueOf(option))
  emit('change', valueOf(option))
  open.value = false
  root.value?.querySelector('button')?.focus()
}
/**
 * 循环移动下拉选项的键盘高亮，并将目标滚入弹层可视区。
 * 空选项列表直接返回；焦点不离开触发按钮，避免输入和读屏上下文丢失。
 */
function moveActive(step: number) {
  const count = props.options?.length || 0
  if (!count) return
  activeIndex.value = (activeIndex.value + step + count) % count
  nextTick(() => pop.value?.querySelector('.focused')?.scrollIntoView({ block: 'nearest' }))
}
/**
 * 在触发按钮上处理 Esc、方向键、Home/End 与 Enter。
 * Esc 只关闭列表并阻止外层弹窗关闭；打开时 Enter 提交高亮项。
 */
function onTriggerKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && open.value) {
    event.preventDefault()
    event.stopPropagation()
    open.value = false
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault()
    if (!open.value) toggle()
    else moveActive(event.key === 'ArrowDown' ? 1 : -1)
  } else if (event.key === 'Home' || event.key === 'End') {
    event.preventDefault()
    if (!open.value) toggle()
    activeIndex.value = event.key === 'Home' ? 0 : Math.max(0, (props.options?.length || 1) - 1)
    nextTick(() => pop.value?.querySelector('.focused')?.scrollIntoView({ block: 'nearest' }))
  } else if (event.key === 'Enter' && open.value) {
    event.preventDefault()
    const option = props.options?.[activeIndex.value]
    if (option !== undefined) choose(option)
  }
}
function onDocClick(event: MouseEvent) {
  const target = event.target as Node
  if (root.value?.contains(target) || pop.value?.contains(target)) return
  open.value = false
}
function onKeydown(event: KeyboardEvent) {
  if (event.key !== 'Escape' || !open.value) return
  open.value = false
  root.value?.querySelector('button')?.focus()
}
onMounted(() => { document.addEventListener('click', onDocClick); document.addEventListener('keydown', onKeydown) })
onBeforeUnmount(() => { document.removeEventListener('click', onDocClick); document.removeEventListener('keydown', onKeydown) })
</script>

<template>
  <div ref="root" class="app-select" :class="{ open, disabled }">
    <button type="button" class="app-select-btn" :disabled="disabled" aria-haspopup="listbox" :aria-expanded="open" :aria-controls="open ? listId : undefined" :aria-activedescendant="open && activeIndex >= 0 ? `${listId}-${activeIndex}` : undefined" @click="toggle" @keydown="onTriggerKeydown">
      <span class="app-select-label">{{ currentLabel }}</span>
      <span class="app-select-arrow" aria-hidden="true">›</span>
    </button>
    <Teleport to="body">
      <div v-if="open" :id="listId" ref="pop" class="app-select-pop" :style="popStyle" role="listbox">
        <button v-for="(option, index) in options" :id="`${listId}-${index}`" :key="index" type="button" class="app-select-option" :class="{ active: valueOf(option) === modelValue, focused: activeIndex === index }" role="option" :aria-selected="valueOf(option) === modelValue" tabindex="-1" @click="choose(option)">
          <span class="app-select-option-label">{{ labelOf(option) }}</span>
          <span v-if="valueOf(option) === modelValue" class="app-select-check"><AppIcon name="check" :size="14" /></span>
        </button>
        <div v-if="!options?.length" class="app-select-empty">{{ emptyText || '—' }}</div>
      </div>
    </Teleport>
  </div>
</template>
