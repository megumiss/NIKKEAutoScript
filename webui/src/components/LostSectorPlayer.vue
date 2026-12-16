<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AppIcon from './AppIcon.vue'
import LostSectorMap from './LostSectorMap.vue'
import { t } from '../i18n'
import { applyPatch, localized, materializeStates, type GridPoint, type LevelDefinition, type RouteSegment, type RuntimePatch, type RuntimeState } from '../features/lost-sector/model'

const props = defineProps<{ level: LevelDefinition }>()
const emit = defineEmits<{ exit: [] }>()
const mapRef = ref<InstanceType<typeof LostSectorMap>>()
const listRef = ref<HTMLElement>()
const stepIndex = ref(0)
const speed = ref(1)
const autoPlaying = ref(false)
const animating = ref(false)
const visualPositions = ref<Record<string, GridPoint>>({})
const transientState = ref<RuntimeState | null>(null)
const selectedEntityId = ref('')
const reducedMotion = ref(false)
let animation: { resolve: (value: boolean) => void; frame: number } | null = null
let autoGeneration = 0
let motionQuery: MediaQueryList | undefined

const states = computed(() => materializeStates(props.level))
const state = computed(() => states.value[stepIndex.value] || states.value[0])
const displayState = computed(() => transientState.value || state.value)
const currentStep = computed(() => props.level.steps[stepIndex.value])
const playbackAdvance = computed(() => currentStep.value?.part === 0 && props.level.steps[stepIndex.value + 1]?.part === 1 ? 2 : 1)
const currentSecondaryStep = computed(() => playbackAdvance.value === 2 ? props.level.steps[stepIndex.value + 1] : undefined)
const currentRoutes = computed(() => {
  const indices = [stepIndex.value]
  if (playbackAdvance.value === 2) indices.push(stepIndex.value + 1)
  return indices.flatMap(index => {
    const routes = props.level.frames[index]?.routes || []
    const ids = props.level.steps[index]?.routeIds
    return ids?.length ? routes.filter(route => ids.includes(route.id)) : routes
  })
})
const currentEvents = computed(() => {
  const events = [...(props.level.frames[stepIndex.value]?.events || [])]
  if (playbackAdvance.value === 2) events.push(...(props.level.frames[stepIndex.value + 1]?.events || []))
  return events
})
const activeActorId = computed(() => currentStep.value?.actorId || currentRoutes.value[0]?.actorId || props.level.actors[0]?.id || '')
const selectedEntity = computed(() => props.level.map.entities.find(entity => entity.id === selectedEntityId.value))
const selectedEntityState = computed(() => selectedEntityId.value ? displayState.value.entities[selectedEntityId.value] : undefined)
const actors = computed(() => props.level.actors.map(actor => ({
  ...actor,
  runtime: displayState.value.actors[actor.id],
})))

function segmentDuration(route: RouteSegment): number {
  if (route.duration !== undefined) return Math.max(0, route.duration * 1000)
  const lastTime = route.points[route.points.length - 1]?.time
  if (lastTime !== undefined && lastTime > 0) return lastTime * 1000
  if (route.kind === 'wait' || route.kind === 'jump') return 550
  let distance = 0
  for (let index = 1; index < route.points.length; index++) {
    distance += Math.abs(route.points[index].x - route.points[index - 1].x) + Math.abs(route.points[index].y - route.points[index - 1].y)
  }
  return Math.max(420, Math.min(2400, 260 + distance * 115))
}

function positionAt(route: RouteSegment, elapsed: number, duration: number): GridPoint {
  if (route.kind === 'jump') return elapsed >= duration ? route.points[route.points.length - 1] : route.points[0]
  if (route.points.length === 1 || route.kind === 'wait') return route.points[0]
  const hasTimes = route.points.every(point => point.time !== undefined)
  if (hasTimes) {
    const time = elapsed / 1000
    for (let index = 1; index < route.points.length; index++) {
      const from = route.points[index - 1], to = route.points[index]
      if (time <= to.time!) {
        const progress = Math.max(0, Math.min(1, (time - from.time!) / Math.max(.001, to.time! - from.time!)))
        return { x: from.x + (to.x - from.x) * progress, y: from.y + (to.y - from.y) * progress }
      }
    }
    return route.points[route.points.length - 1]
  }
  const lengths = route.points.slice(1).map((point, index) => Math.hypot(point.x - route.points[index].x, point.y - route.points[index].y))
  const total = lengths.reduce((sum, value) => sum + value, 0) || 1
  let remaining = total * Math.max(0, Math.min(1, elapsed / duration))
  for (let index = 0; index < lengths.length; index++) {
    if (remaining <= lengths[index] || index === lengths.length - 1) {
      const from = route.points[index], to = route.points[index + 1]
      const progress = Math.min(1, remaining / Math.max(.001, lengths[index]))
      return { x: from.x + (to.x - from.x) * progress, y: from.y + (to.y - from.y) * progress }
    }
    remaining -= lengths[index]
  }
  return route.points[route.points.length - 1]
}

interface TimelinePart { route: RouteSegment; delay: number; duration: number }
function timelineParts(routes: RouteSegment[]): { parts: TimelinePart[]; duration: number } {
  const phases = ['pre', 'main'] as const
  const parts: TimelinePart[] = []
  let timelineStart = 0
  for (const phase of phases) {
    const byActor = new Map<string, RouteSegment[]>()
    for (const route of routes.filter(item => (item.phase || 'main') === phase)) {
      const list = byActor.get(route.actorId) || []
      list.push(route)
      byActor.set(route.actorId, list)
    }
    let phaseDuration = 0
    for (const actorRoutes of byActor.values()) {
      let delay = timelineStart
      for (const route of actorRoutes) {
        const duration = segmentDuration(route)
        parts.push({ route, delay, duration })
        delay += duration
      }
      phaseDuration = Math.max(phaseDuration, delay - timelineStart)
    }
    timelineStart += phaseDuration
  }
  return { parts, duration: timelineStart }
}

/** 并行播放角色轨道，并按逻辑时间应用门、桥、爆炸等步骤内事件；取消时不改变逻辑帧。 */
function animateRoutes(routes: RouteSegment[], frameEvents: { time: number; patch: RuntimePatch }[]): Promise<boolean> {
  if (reducedMotion.value || (!routes.length && !frameEvents.length)) return Promise.resolve(true)
  const timeline = timelineParts(routes)
  const events = [...frameEvents].sort((a, b) => a.time - b.time)
  const duration = Math.max(timeline.duration, (events[events.length - 1]?.time || 0) * 1000)
  if (!duration) return Promise.resolve(true)
  transientState.value = JSON.parse(JSON.stringify(state.value)) as RuntimeState
  return new Promise(resolve => {
    const started = performance.now()
    const playbackSpeed = speed.value
    let eventIndex = 0
    const tick = (now: number) => {
      const elapsed = Math.min(duration, (now - started) * playbackSpeed)
      while (eventIndex < events.length && events[eventIndex].time * 1000 <= elapsed) {
        transientState.value = applyPatch(JSON.parse(JSON.stringify(transientState.value)), events[eventIndex].patch)
        eventIndex++
      }
      const positions: Record<string, GridPoint> = {}
      for (const part of timeline.parts) {
        if (elapsed < part.delay) continue
        positions[part.route.actorId] = positionAt(part.route, elapsed - part.delay, part.duration)
      }
      visualPositions.value = positions
      if (elapsed >= duration) {
        visualPositions.value = {}
        transientState.value = null
        animation = null
        animating.value = false
        resolve(true)
        return
      }
      if (animation) animation.frame = requestAnimationFrame(tick)
    }
    animation = { resolve, frame: requestAnimationFrame(tick) }
  })
}

/** 取消当前动画；finish 为真时直接完成本步，否则停留在本步初始帧。 */
function cancelAnimation(finish = false) {
  transientState.value = null
  if (!animation) return
  cancelAnimationFrame(animation.frame)
  const resolve = animation.resolve
  animation = null
  visualPositions.value = {}
  animating.value = false
  resolve(finish)
}
function stopAuto() { autoPlaying.value = false; autoGeneration++ }
async function goNext(): Promise<boolean> {
  if (stepIndex.value >= props.level.steps.length) return false
  if (animating.value) { cancelAnimation(true); return true }
  animating.value = true
  const completed = await animateRoutes(currentRoutes.value, currentEvents.value)
  if (completed) stepIndex.value += playbackAdvance.value
  animating.value = false
  return completed
}
async function nextManual() { stopAuto(); await goNext() }
function previous() {
  stopAuto()
  if (animating.value) { cancelAnimation(false); return }
  stepIndex.value = Math.max(0, stepIndex.value - 1)
}
function seek(index: number) {
  stopAuto()
  cancelAnimation(false)
  stepIndex.value = Math.max(0, Math.min(props.level.steps.length, index))
}
function onSeek(event: Event) { seek(Number((event.target as HTMLInputElement).value)) }
function delay(milliseconds: number) { return new Promise(resolve => window.setTimeout(resolve, milliseconds)) }
async function autoLoop() {
  const generation = ++autoGeneration
  while (autoPlaying.value && generation === autoGeneration && stepIndex.value < props.level.steps.length) {
    const completed = await goNext()
    if (!completed || generation !== autoGeneration) break
    await delay(180 / speed.value)
  }
  if (generation === autoGeneration) autoPlaying.value = false
}
function toggleAuto() {
  if (autoPlaying.value) { stopAuto(); return }
  if (stepIndex.value >= props.level.steps.length) stepIndex.value = 0
  autoPlaying.value = true
  if (!animating.value) void autoLoop()
}
function focusActor(id: string) { mapRef.value?.focusActor(id) }
function onKeydown(event: KeyboardEvent) {
  const target = event.target as HTMLElement
  if (target.closest('input,textarea,select,[contenteditable]')) return
  if (event.key === 'ArrowRight') { event.preventDefault(); void nextManual() }
  if (event.key === 'ArrowLeft') { event.preventDefault(); previous() }
  if (event.key === 'Home') { event.preventDefault(); seek(0) }
  if (event.key === ' ' && !target.closest('button')) { event.preventDefault(); toggleAuto() }
  if (event.key === 'Escape') stopAuto()
}
function onMotionChange(event: MediaQueryListEvent) { reducedMotion.value = event.matches; if (event.matches) cancelAnimation(true) }

watch(() => props.level.id, () => { stopAuto(); cancelAnimation(false); stepIndex.value = 0; selectedEntityId.value = '' })
watch(stepIndex, async index => {
  selectedEntityId.value = ''
  await nextTick()
  const list = listRef.value
  const item = list?.querySelector<HTMLElement>(`[data-step="${index}"]`)
  if (list && item) list.scrollTo({ top: Math.max(0, item.offsetTop - list.clientHeight / 2), behavior: reducedMotion.value ? 'auto' : 'smooth' })
})
onMounted(() => {
  document.addEventListener('keydown', onKeydown)
  motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)')
  reducedMotion.value = motionQuery.matches
  motionQuery.addEventListener('change', onMotionChange)
})
onBeforeUnmount(() => {
  stopAuto()
  cancelAnimation(false)
  document.removeEventListener('keydown', onKeydown)
  motionQuery?.removeEventListener('change', onMotionChange)
})
</script>

<template>
  <div class="sector-player">
    <article class="card level-heading">
      <button class="btn sm" @click="emit('exit')"><AppIcon name="undo" :size="14" />{{ t('返回关卡列表') }}</button>
      <div class="level-title"><h3>{{ localized(level.title) }}</h3><p v-if="level.subtitle">{{ localized(level.subtitle) }}</p></div>
      <div class="level-stats"><a v-if="level.source" class="source-link" :href="level.source.url" target="_blank" rel="noopener noreferrer">{{ level.source.name }} {{ level.source.version }}</a><span>{{ level.steps.length }} {{ t('步') }}</span><span>{{ level.actors.length }} {{ t('个角色') }}</span><span>{{ level.map.width }}×{{ level.map.height }}</span></div>
    </article>

    <article class="card actor-bar">
      <button v-for="actor in actors" :key="actor.id" class="actor-chip" :class="{ active: activeActorId === actor.id }" @click="focusActor(actor.id)">
        <span class="actor-dot" :style="{ background: actor.color || '#40b0ff' }"></span>
        <strong>{{ localized(actor.name) }}</strong>
        <span v-if="actor.kind === 'squad'">{{ actor.runtime.members || 0 }} {{ t('人') }}</span>
        <span v-else>{{ t('机器人') }}</span>
        <small v-if="actor.runtime.carrierId">{{ t('搭载中') }}</small>
        <small v-else>{{ actor.runtime.position.x }}, {{ actor.runtime.position.y }}</small>
      </button>
      <div class="member-capacity">{{ t('编队容量') }} <strong>{{ actors.filter(actor => actor.kind === 'squad').reduce((sum, actor) => sum + (actor.runtime.members || 0), 0) }} / {{ displayState.maxMembers }}</strong></div>
    </article>

    <div class="player-layout">
      <article class="card map-card">
        <LostSectorMap ref="mapRef" :level="level" :state="displayState" :routes="currentRoutes" :visual-positions="visualPositions" :current-step="stepIndex" :active-actor-id="activeActorId" @select-entity="selectedEntityId = $event" @select-actor="focusActor" />
        <div class="selection-bar">
          <template v-if="selectedEntity">
            <strong>{{ selectedEntity.label }}</strong><span>{{ selectedEntity.kind }}</span>
            <span v-if="selectedEntity.requiredMembers">{{ t('人数需求') }} {{ selectedEntity.requiredMembers }}</span>
            <span v-if="selectedEntityState?.open !== undefined">{{ t(selectedEntityState.open ? '已开启' : '已关闭') }}</span>
            <span v-if="selectedEntityState?.active">{{ t('已激活') }}</span>
            <code>{{ selectedEntity.position.x }}, {{ selectedEntity.position.y }}</code>
          </template>
          <span v-else>{{ t('点击地图对象查看状态；路线显示当前步骤。') }}</span>
        </div>
      </article>

      <aside class="card playback-card">
        <div class="playback-head"><span>{{ stepIndex }} / {{ level.steps.length }} {{ t('步') }}</span><span v-if="displayState.goalMet" class="complete-badge"><AppIcon name="check" :size="13" />{{ t('已完成') }}</span></div>
        <input class="step-slider" type="range" min="0" :max="level.steps.length" :value="stepIndex" :aria-label="t('步骤进度')" @input="onSeek">
        <div class="playback-controls">
          <button class="btn sm" :disabled="stepIndex === 0" @click="seek(0)"><AppIcon name="undo" :size="14" />{{ t('首步') }}</button>
          <button class="btn sm" :disabled="stepIndex === 0" @click="previous">{{ t('上一步') }}</button>
          <button class="btn primary next-button" :disabled="stepIndex >= level.steps.length && !animating" @click="nextManual">{{ t('下一步') }}<AppIcon name="arrow-right" :size="15" /></button>
          <button class="btn sm" :class="{ accent: autoPlaying }" @click="toggleAuto"><AppIcon :name="autoPlaying ? 'stop' : 'play'" :size="14" />{{ t(autoPlaying ? '暂停' : '自动') }}</button>
        </div>
        <div class="speed-control"><span>{{ t('播放速度') }}</span><div><button v-for="value in [.5, 1, 2]" :key="value" :class="{ active: speed === value }" :aria-pressed="speed === value" @click="speed = value">{{ value }}×</button></div></div>
        <p class="keyboard-hint">{{ t('← → 切换步骤，空格自动播放，Home 返回首步') }}</p>
        <section class="current-step" aria-live="polite">
          <template v-if="currentStep"><span class="current-label">{{ t('当前步骤') }} {{ stepIndex + 1 }}</span><h4>{{ localized(currentStep.title) }}</h4><p v-if="currentSecondaryStep" class="parallel-step">{{ t('同时') }} · {{ localized(currentSecondaryStep.title) }}</p><p v-if="currentStep.detail">{{ localized(currentStep.detail) }}</p></template>
          <template v-else><span class="current-label">{{ t('攻略结束') }}</span><h4>{{ displayState.goalMet ? t('全部步骤已完成') : t('已到最后一个可用帧') }}</h4></template>
        </section>
        <div ref="listRef" class="step-list">
          <button v-for="(step, index) in level.steps" :key="index" :data-step="index" class="step-item" :class="{ active: index === stepIndex, done: index < stepIndex }" @click="seek(index)">
            <span class="step-number"><AppIcon v-if="index < stepIndex" name="check" :size="12" /><template v-else>{{ index + 1 }}</template></span>
            <span>{{ localized(step.title) }}</span>
          </button>
        </div>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.sector-player { display: flex; flex-direction: column; gap: 16px; }
.level-heading { display: flex; gap: 16px; align-items: center; padding: 18px 20px; }.level-title { flex: 1; min-width: 0; }.level-title h3 { font-size: 19px; }.level-title p { margin-top: 5px; color: var(--text-2); font-size: 12.5px; line-height: 1.5; }.level-stats { display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }.level-stats span,.source-link { padding: 4px 9px; border-radius: 8px; color: var(--text-2); background: var(--card-2); font: 11.5px var(--font-mono,monospace); }.source-link { color: var(--accent); text-decoration: none; }
.actor-bar { display: flex; gap: 8px; align-items: center; padding: 10px; overflow-x: auto; }.actor-chip { display: grid; grid-template-columns: 8px auto auto; gap: 2px 8px; align-items: center; min-width: 155px; padding: 9px 11px; border: 1px solid var(--border); border-radius: 9px; color: var(--text-2); background: var(--card-2); text-align: left; }.actor-chip:hover,.actor-chip.active { border-color: var(--accent); color: var(--text); }.actor-chip.active { background: var(--accent-soft); }.actor-chip strong { color: var(--text); font-size: 12.5px; }.actor-chip span { font-size: 11px; }.actor-chip small { grid-column: 2 / -1; color: var(--text-3); font: 10.5px var(--font-mono,monospace); }.actor-dot { grid-row: 1 / 3; width: 8px; height: 8px; border-radius: 50%; }.member-capacity { margin-left: auto; padding: 0 10px; color: var(--text-2); font-size: 12px; white-space: nowrap; }.member-capacity strong { display: block; margin-top: 3px; color: var(--text); }
.player-layout { display: grid; grid-template-columns: minmax(0,1.7fr) minmax(330px,.85fr); gap: 16px; align-items: start; }.map-card { overflow: hidden; min-width: 0; }.selection-bar { display: flex; gap: 10px; align-items: center; min-height: 42px; padding: 9px 14px; border-top: 1px solid var(--border); color: var(--text-2); font-size: 11.5px; flex-wrap: wrap; }.selection-bar strong { color: var(--text); }.selection-bar code { margin-left: auto; color: var(--text-3); }
.playback-card { padding: 18px; overflow: hidden; }.playback-head { display: flex; align-items: center; justify-content: space-between; color: var(--text); font-size: 18px; font-weight: 700; font-variant-numeric: tabular-nums; }.complete-badge { display: inline-flex; gap: 4px; align-items: center; color: var(--green); font-size: 12px; }.step-slider { width: 100%; height: 5px; margin: 14px 0 18px; accent-color: var(--accent); cursor: pointer; }
.playback-controls { display: grid; grid-template-columns: auto auto 1fr auto; gap: 7px; }.playback-controls .btn { padding-right: 11px; padding-left: 11px; white-space: nowrap; }.next-button { min-width: 94px; }.speed-control { display: flex; gap: 12px; align-items: center; justify-content: space-between; margin-top: 14px; color: var(--text-2); font-size: 12px; }.speed-control > div { display: flex; gap: 5px; }.speed-control button { min-width: 42px; padding: 5px 8px; border: 1px solid var(--button-border); border-radius: 999px; color: var(--text-2); background: var(--button-bg); }.speed-control button.active { border-color: var(--accent); color: var(--accent); background: var(--accent-soft); }.keyboard-hint { margin-top: 10px; color: var(--text-3); font-size: 10.5px; line-height: 1.5; }
.current-step { min-height: 115px; margin-top: 16px; padding: 14px; border: 1px solid var(--border-light); border-radius: 10px; background: var(--card-2); }.current-label { color: var(--accent); font-size: 11px; font-weight: 700; }.current-step h4 { margin-top: 7px; font-size: 14px; line-height: 1.65; }.current-step p { margin-top: 6px; color: var(--text-2); font-size: 12px; }
.step-list { max-height: 330px; margin-top: 12px; overflow: auto; border-top: 1px solid var(--border); }.step-item { display: grid; grid-template-columns: 25px 1fr; gap: 8px; width: 100%; padding: 10px 5px; border: 0; border-bottom: 1px solid var(--border); color: var(--text-2); background: transparent; text-align: left; font-size: 11.5px; line-height: 1.55; }.step-item:hover { background: var(--card-2); }.step-item.active { color: var(--text); background: var(--accent-soft); }.step-item.done { color: var(--text-3); }.step-number { display: inline-flex; align-items: center; justify-content: center; width: 22px; height: 22px; border-radius: 6px; color: var(--text-3); background: var(--card-2); font: 10.5px var(--font-mono,monospace); }.step-item.active .step-number { color: var(--accent); }.step-item.done .step-number { color: var(--green); background: var(--green-soft); }
.playback-card .next-button.btn.primary { border-color: #8edcec; color: #20363f; background: #8edcec; }.playback-card .next-button.btn.primary:hover { border-color: #c5f3fa; color: #17272e; background: #c5f3fa; }.step-slider { accent-color: #62d9ef; }.current-step { border-color: rgba(98,217,239,.28); }.current-label { color: #8edcec; }.current-step h4 { font-size: 15.5px; }.step-item.active { border: 1px solid #7baab5; border-radius: 8px; color: #e8fbff; background: rgba(98,217,239,.08); }.step-item.active .step-number { color: #bcefff; }.speed-control button.active { border-color: #7baab5; color: #bcefff; background: rgba(98,217,239,.1); }
@media (max-width: 1100px) { .player-layout { grid-template-columns: 1fr; }.playback-card { order: -1; }.step-list { max-height: 250px; }.level-heading { flex-wrap: wrap; }.level-stats { justify-content: flex-start; } }
@media (max-width: 600px) { .level-heading { align-items: flex-start; }.level-title { flex-basis: 100%; }.playback-controls { grid-template-columns: 1fr 1fr; }.playback-controls .btn { min-height: 44px; }.speed-control button { min-height: 44px; }.member-capacity { display: none; } }
</style>
