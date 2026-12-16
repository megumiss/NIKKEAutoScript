<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AppIcon from './AppIcon.vue'
import { t } from '../i18n'
import { actorPoint, buildTerrain, diamondPath, fitBounds, gridToScreen, routePoints, type Bounds, type ScreenPoint } from '../features/lost-sector/geometry'
import { localized, type ActorDefinition, type GridPoint, type LevelDefinition, type MapEntity, type RouteSegment, type RuntimeState } from '../features/lost-sector/model'

const props = withDefaults(defineProps<{
  level: LevelDefinition
  state: RuntimeState
  routes: RouteSegment[]
  visualPositions: Record<string, GridPoint>
  currentStep: number
  activeActorId?: string
}>(), { activeActorId: '' })
const emit = defineEmits<{ selectEntity: [string]; selectActor: [string] }>()

const svgRef = ref<SVGSVGElement>()
const terrain = computed(() => buildTerrain(props.level.map))
const view = ref<Bounds>({ x: 0, y: 0, width: 100, height: 100 })
const showLabels = ref(true)
const follow = ref(true)
const selectedId = ref('')
const squadOffsets = [[-7, -8], [0, -12], [7, -8], [-4, -1], [4, -1]]
const dragging = ref(false)
let initialized = false
let gesture: { id: number; x: number; y: number; view: Bounds; moved: boolean } | null = null
let observer: ResizeObserver | undefined

const viewBox = computed(() => `${view.value.x} ${view.value.y} ${view.value.width} ${view.value.height}`)
const zoomText = computed(() => `${Math.round(terrain.value.bounds.width / view.value.width * 100)}%`)
const dense = computed(() => view.value.width > 1900)
const activeRoutes = computed(() => props.routes.map((route, index) => ({
  ...route,
  points: routePoints(route.points),
  color: ['#f4f6f8', '#70dfa0', '#c792ea', '#64e5ff'][route.track ?? index % 4],
  arrowId: `ls-arrow-${index}`,
  end: actorPoint(route.points[route.points.length - 1]),
})))

function entityCenter(entity: MapEntity): ScreenPoint {
  const size = entity.size || [1, 1]
  const point = gridToScreen({ x: entity.position.x + size[0] / 2, y: entity.position.y + size[1] / 2 })
  return { x: point.x, y: point.y - 8 }
}
function entityArea(entity: MapEntity): string {
  if (['goal', 'box', 'door', 'terminal'].includes(entity.kind)) return ''
  return (entity.cells?.length ? entity.cells : [entity.position]).map(point => diamondPath(point.x, point.y)).join('')
}
function entityWeight(entity: MapEntity): number {
  let total = 0
  for (const actor of props.level.actors) {
    const runtime = props.state.actors[actor.id]
    if (!runtime || runtime.carrierId || runtime.asleep) continue
    const position = props.visualPositions[actor.id] || runtime.position
    if (position.x === entity.position.x && position.y === entity.position.y) total += actor.kind === 'squad' ? runtime.members || 0 : actor.weight || 1
  }
  for (const item of props.level.map.entities) {
    if (item.kind !== 'box') continue
    const runtime = props.state.entities[item.id]
    const position = runtime?.position || item.position
    if (!runtime?.carrierId && position.x === entity.position.x && position.y === entity.position.y) total += 1
  }
  return total
}
function runtimePosition(entity: MapEntity, runtime: RuntimeState['entities'][string]): MapEntity {
  return runtime.position ? { ...entity, position: runtime.position } : entity
}
function displayCells(entity: MapEntity, runtime: RuntimeState['entities'][string]): GridPoint[] {
  const meta = entity.meta || {}
  let cells = (entity.cells?.length ? entity.cells : [entity.position]).map(point => ({ ...point }))
  if (entity.variant === 'dynamic' && runtime.present === false && Array.isArray(meta.absentCells)) cells = (meta.absentCells as GridPoint[]).map(point => ({ ...point }))
  if (entity.variant !== 'rotate' || !runtime.angle || !meta.area) return cells
  const area = meta.area as { x: number; y: number; size: number }
  const cx = area.x + area.size / 2, cy = area.y + area.size / 2
  const turns = Math.round(runtime.angle / 90) % 4
  return cells.map(point => {
    let x = point.x + .5, y = point.y + .5
    for (let index = 0; index < turns; index++) {
      const dx = x - cx, dy = y - cy
      x = cx - dy
      y = cy + dx
    }
    return { x: Math.round(x - .5), y: Math.round(y - .5) }
  })
}
const entityViews = computed(() => props.level.map.entities.map(entity => {
  const rawRuntime = props.state.entities[entity.id] || {}
  const positioned = runtimePosition(entity, rawRuntime)
  const weight = entityWeight(positioned)
  const occupied = positioned.kind === 'plate' && positioned.variant === 'hold' && weight > 0
    && (!positioned.requiredMembers || weight >= positioned.requiredMembers)
  const runtime = { ...rawRuntime, active: Boolean(rawRuntime.active || occupied) }
  const cells = displayCells(positioned, runtime)
  const display = cells.length ? { ...positioned, cells } : positioned
  return {
    entity: display,
    runtime,
    hidden: Boolean(runtime.carrierId || (entity.kind === 'rock' && runtime.broken) || runtime.detonated),
    center: entityCenter(display),
    area: entityArea(display),
    weight,
  }
}).filter(item => !item.hidden).sort((a, b) => a.center.y - b.center.y))

interface ActorView {
  definition: ActorDefinition
  runtime: RuntimeState['actors'][string]
  point: ScreenPoint
  stack: number
  passengers: string[]
}
const actorViews = computed(() => {
  const visible = props.level.actors.filter(actor => {
    const runtime = props.state.actors[actor.id]
    return runtime && (!runtime.carrierId || props.visualPositions[actor.id])
  })
  const groups = new Map<string, number>()
  const views: ActorView[] = visible.map(definition => {
    const runtime = props.state.actors[definition.id]
    const position = props.visualPositions[definition.id] || runtime.position
    const key = `${Math.round(position.x * 10)},${Math.round(position.y * 10)}`
    const stack = groups.get(key) || 0
    groups.set(key, stack + 1)
    const point = actorPoint(position)
    point.x += (stack % 3 - Math.min(stack, 2) / 2) * 15
    point.y -= Math.floor(stack / 3) * 12
    return {
      definition,
      runtime,
      point,
      stack,
      passengers: props.level.actors.filter(actor => props.state.actors[actor.id]?.carrierId === definition.id && !props.visualPositions[actor.id]).map(actor => localized(actor.name)),
    }
  })
  return views.sort((a, b) => a.point.y - b.point.y)
})

function colorClass(item: typeof entityViews.value[number]): string {
  const color = item.runtime.color || item.entity.meta?.color || (['red', 'blue'].includes(item.entity.variant || '') ? item.entity.variant : '')
  return color ? `color-${color}` : ''
}
function kindLabel(kind: MapEntity['kind']): string {
  return t({ plate: '踏板', door: '门', portal: '传送门', goal: '箱子', enemy: '异构体群', rock: '岩石', box: '搬运箱', terminal: '控制台', bridge: '桥', capacity: '编队扩充格', hazard: '危险地形' }[kind] || kind)
}
function entityDescription(item: typeof entityViews.value[number]): string {
  const states = []
  if (item.runtime.open !== undefined) states.push(t(item.runtime.open ? '已开启' : '已关闭'))
  if (item.runtime.active) states.push(t('已激活'))
  if (item.runtime.collected) states.push(t('已收集'))
  if (item.runtime.defeated) states.push(t('已击败'))
  if (item.runtime.broken && !item.runtime.repaired) states.push(t('故障'))
  if (item.entity.requiredMembers) states.push(`${item.weight} / ${item.entity.requiredMembers} ${t('人')}`)
  return [kindLabel(item.entity.kind), item.entity.label, ...states].join(' · ')
}
function actorDescription(item: ActorView): string {
  const members = item.definition.kind === 'squad' ? ` · ${item.runtime.members || 0} ${t('人')}` : ''
  const passengers = item.passengers.length ? ` · ${t('搭载')}: ${item.passengers.join(', ')}` : ''
  return `${localized(item.definition.name)}${members}${passengers}`
}
function selectEntity(id: string) { selectedId.value = id; emit('selectEntity', id) }
function selectActor(id: string) { emit('selectActor', id) }

/** 将当前 SVG 视口适配到完整有效地形，保留容器宽高比。 */
function fit() {
  const rect = svgRef.value?.getBoundingClientRect()
  view.value = fitBounds(terrain.value.bounds, rect?.width || 800, rect?.height || 600)
}
/** 以指定角色为中心设置局部视口，供角色 chips 和播放定位按钮调用。 */
function focusActor(id: string) {
  const actor = actorViews.value.find(item => item.definition.id === id)
  if (!actor) return
  view.value = fitBounds({ x: actor.point.x - 260, y: actor.point.y - 210, width: 520, height: 420 }, svgRef.value?.clientWidth || 800, svgRef.value?.clientHeight || 600)
}
function focusRoutes() {
  const points = props.routes.flatMap(route => route.points.map(actorPoint))
  if (!points.length) { focusActor(props.activeActorId); return }
  const minX = Math.min(...points.map(point => point.x)), maxX = Math.max(...points.map(point => point.x))
  const minY = Math.min(...points.map(point => point.y)), maxY = Math.max(...points.map(point => point.y))
  const width = Math.max(520, maxX - minX + 300), height = Math.max(400, maxY - minY + 260)
  view.value = fitBounds({ x: (minX + maxX) / 2 - width / 2, y: (minY + maxY) / 2 - height / 2, width, height }, svgRef.value?.clientWidth || 800, svgRef.value?.clientHeight || 600)
}
function zoom(factor: number, clientX?: number, clientY?: number) {
  const rect = svgRef.value?.getBoundingClientRect()
  if (!rect) return
  const anchorX = clientX === undefined ? view.value.x + view.value.width / 2 : view.value.x + (clientX - rect.left) / rect.width * view.value.width
  const anchorY = clientY === undefined ? view.value.y + view.value.height / 2 : view.value.y + (clientY - rect.top) / rect.height * view.value.height
  const width = Math.max(180, Math.min(terrain.value.bounds.width * 4, view.value.width * factor))
  const height = view.value.height * width / view.value.width
  const rx = (anchorX - view.value.x) / view.value.width, ry = (anchorY - view.value.y) / view.value.height
  view.value = { x: anchorX - width * rx, y: anchorY - height * ry, width, height }
}
function onPointerDown(event: PointerEvent) {
  if (event.button !== 0 || (event.target as Element).closest('.entity,.actor')) return
  svgRef.value?.focus({ preventScroll: true })
  gesture = { id: event.pointerId, x: event.clientX, y: event.clientY, view: { ...view.value }, moved: false }
  dragging.value = true
  svgRef.value?.setPointerCapture(event.pointerId)
}
function onPointerMove(event: PointerEvent) {
  if (!gesture || gesture.id !== event.pointerId) return
  const rect = svgRef.value!.getBoundingClientRect()
  const dx = event.clientX - gesture.x, dy = event.clientY - gesture.y
  if (Math.abs(dx) + Math.abs(dy) > 3) gesture.moved = true
  view.value = { ...gesture.view, x: gesture.view.x - dx / rect.width * gesture.view.width, y: gesture.view.y - dy / rect.height * gesture.view.height }
}
function onPointerUp(event: PointerEvent) {
  if (gesture?.id !== event.pointerId) return
  gesture = null
  dragging.value = false
}
function onKeydown(event: KeyboardEvent) {
  if (event.key === '+' || event.key === '=') { event.preventDefault(); zoom(.8) }
  if (event.key === '-') { event.preventDefault(); zoom(1.25) }
  if (event.key === '0') { event.preventDefault(); fit() }
}

watch(() => props.level.id, async () => { selectedId.value = ''; await nextTick(); fit() })
watch(() => props.currentStep, () => { if (follow.value) nextTick(focusRoutes) })
onMounted(async () => {
  await nextTick()
  fit()
  zoom(.84)
  initialized = true
  observer = new ResizeObserver(() => { if (!initialized) fit() })
  if (svgRef.value) observer.observe(svgRef.value)
})
onBeforeUnmount(() => observer?.disconnect())
defineExpose({ fit, focusActor, focusRoutes })
</script>

<template>
  <div class="sector-map-shell">
    <div class="map-toolbar">
      <button class="map-tool" :title="t('缩小')" @click="zoom(1.25)"><AppIcon name="minus" :size="15" /><span class="sr-only">{{ t('缩小') }}</span></button>
      <span class="map-zoom">{{ zoomText }}</span>
      <button class="map-tool" :title="t('放大')" @click="zoom(.8)"><AppIcon name="plus" :size="15" /><span class="sr-only">{{ t('放大') }}</span></button>
      <button class="map-tool text-tool" @click="fit"><AppIcon name="grid" :size="14" />{{ t('全部') }}</button>
      <button class="map-tool text-tool" :disabled="!activeActorId" @click="focusActor(activeActorId)"><AppIcon name="map" :size="14" />{{ t('定位角色') }}</button>
      <button class="map-tool text-tool" :class="{ active: follow }" :aria-pressed="follow" @click="follow = !follow">{{ t('自动跟随') }}</button>
      <button class="map-tool text-tool" :class="{ active: showLabels }" :aria-pressed="showLabels" @click="showLabels = !showLabels">{{ t('编号') }}</button>
    </div>
    <svg ref="svgRef" class="sector-map" :class="{ dragging }" :viewBox="viewBox" role="img" :aria-label="localized(level.title)" tabindex="0" @pointerdown="onPointerDown" @pointermove="onPointerMove" @pointerup="onPointerUp" @pointercancel="onPointerUp" @wheel.prevent="zoom($event.deltaY > 0 ? 1.15 : .87, $event.clientX, $event.clientY)" @keydown="onKeydown">
      <defs>
        <radialGradient id="ls-map-bg" cx="48%" cy="42%" r="75%"><stop offset="0" stop-color="#1c2c39" /><stop offset=".62" stop-color="#101b25" /><stop offset="1" stop-color="#091119" /></radialGradient>
        <linearGradient id="ls-floor-top" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#e3e2de" /><stop offset=".48" stop-color="#d5d5d1" /><stop offset="1" stop-color="#c7cbca" /></linearGradient>
        <linearGradient id="ls-flight-top" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#354b58" /><stop offset="1" stop-color="#263b47" /></linearGradient>
        <linearGradient id="ls-box-top" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#fff0ae" /><stop offset="1" stop-color="#c99b3f" /></linearGradient>
        <pattern id="ls-bg-grid" width="72" height="72" patternUnits="userSpaceOnUse"><path d="M72 0H0V72" fill="none" stroke="#5d7484" stroke-width=".6" opacity=".13" /></pattern>
        <pattern id="ls-bridge-planks" width="12" height="12" patternUnits="userSpaceOnUse" patternTransform="rotate(26)"><rect width="12" height="12" fill="#65747a" /><path d="M0 0V12" stroke="#c4ced1" stroke-width="2" /></pattern>
        <pattern id="ls-honeycomb" width="14" height="12" patternUnits="userSpaceOnUse"><path d="M3 1 9 1 13 6 9 11 3 11 0 6Z" fill="none" stroke="#fff" stroke-width="1" opacity=".8" /></pattern>
        <filter id="ls-entity-shadow" x="-80%" y="-80%" width="260%" height="280%"><feDropShadow dx="0" dy="5" stdDeviation="4" flood-color="#000" flood-opacity=".55" /></filter>
        <filter id="ls-route-glow" x="-30%" y="-30%" width="160%" height="160%"><feGaussianBlur stdDeviation="2.2" result="blur" /><feMerge><feMergeNode in="blur" /><feMergeNode in="SourceGraphic" /></feMerge></filter>
        <filter id="ls-target-glow" x="-100%" y="-100%" width="300%" height="300%"><feDropShadow dx="0" dy="0" stdDeviation="5" flood-color="#ffd166" flood-opacity=".7" /></filter>
        <marker v-for="route in activeRoutes" :key="route.arrowId" :id="route.arrowId" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 0 10 5 0 10 3 5Z" :fill="route.color" /></marker>
      </defs>
      <rect class="map-backdrop" :x="view.x" :y="view.y" :width="view.width" :height="view.height" fill="url(#ls-map-bg)" />
      <rect class="map-grid" :x="view.x" :y="view.y" :width="view.width" :height="view.height" fill="url(#ls-bg-grid)" />
      <g class="terrain" aria-hidden="true">
        <path class="terrain-left floor" :d="terrain.left.floor" /><path class="terrain-right floor" :d="terrain.right.floor" />
        <path class="terrain-left flight" :d="terrain.left.flight" /><path class="terrain-right flight" :d="terrain.right.flight" />
        <path class="terrain-top floor" :d="terrain.top.floor" /><path class="terrain-top flight" :d="terrain.top.flight" />
        <path class="terrain-marks" :d="terrain.marks" />
        <path class="terrain-sheen" :d="terrain.top.floor" />
        <path class="terrain-outline" :d="terrain.outline" />
        <path class="wall-side left" :d="terrain.wallLeft" /><path class="wall-side right" :d="terrain.wallRight" />
        <path class="wall-top" :d="terrain.wallTop" /><path class="wall-outline" :d="terrain.wallTop" />
      </g>
      <g class="routes" aria-hidden="true">
        <template v-for="route in activeRoutes" :key="route.id">
          <polyline class="route-outline" :points="route.points" :class="route.kind" />
          <polyline class="route-line" :class="route.kind" :points="route.points" :style="{ stroke: route.color }" :marker-end="`url(#${route.arrowId})`" />
          <circle class="route-target-halo" :cx="route.end.x" :cy="route.end.y" r="14" :style="{ stroke: route.color }" />
          <circle class="route-target" :cx="route.end.x" :cy="route.end.y" r="7" :style="{ stroke: route.color }" />
        </template>
      </g>
      <g class="entities">
        <g v-for="item in entityViews" :key="item.entity.id" class="entity" :class="[item.entity.kind, item.entity.variant, colorClass(item), { active: item.runtime.active, open: item.runtime.open, complete: item.runtime.collected || item.runtime.defeated, broken: item.runtime.broken && !item.runtime.repaired, armed: item.runtime.armed, charged: item.runtime.charged, absent: item.runtime.present === false, selected: selectedId === item.entity.id }]" role="button" tabindex="0" :aria-label="entityDescription(item)" @click.stop="selectEntity(item.entity.id)" @keydown.enter.stop="selectEntity(item.entity.id)" @keydown.space.prevent.stop="selectEntity(item.entity.id)">
          <title>{{ entityDescription(item) }}</title>
          <path v-if="item.area" class="entity-area" :d="item.area" />
          <g :transform="`translate(${item.center.x} ${item.center.y})`">
            <g class="entity-visual-scale">
            <template v-if="item.entity.kind === 'plate' || item.entity.kind === 'capacity'">
              <g class="object-visual plate-visual">
                <ellipse class="plate-base" cy="1" rx="18" ry="9" />
                <ellipse class="plate-mark" rx="15" ry="7.5" />
                <ellipse class="plate-ring-inner" rx="10" ry="5" />
                <ellipse class="plate-glyph" rx="4" ry="2" />
                <path v-if="item.entity.variant === 'toggleColor'" class="plate-toggle" d="M-6-5-1-8 4-5M6 5 1 8-4 5" />
                <path v-if="item.entity.seconds" class="plate-clock" d="M0-6V0L4 2" />
                <path v-if="item.entity.kind === 'capacity'" class="capacity-plus" d="M-5 0H5M0-4V4" />
                <path v-if="item.runtime.broken && !item.runtime.repaired" class="plate-broken" d="M-6-6 6 6M6-6-6 6" />
                <ellipse v-if="item.runtime.active" class="plate-light" rx="18" ry="9" />
              </g>
              <text v-if="showLabels && (!dense || item.runtime.active)" y="-23">{{ item.entity.label }}</text>
              <text v-if="item.entity.requiredMembers" class="entity-sub" y="-34">{{ item.weight }}/{{ item.entity.requiredMembers }}</text>
            </template>
            <template v-else-if="item.entity.kind === 'door'">
              <g class="object-visual door-visual" :transform="item.entity.orientation === 'vertical' ? 'rotate(90)' : ''">
                <path class="door-post-side" d="M-25-18-18-22-18 5-25 9ZM18-22 25-18 25 9 18 5Z" />
                <path class="door-post" d="M-25-18-18-22-12-18-12 4-18 8-25 4ZM18-22 25-18 31-14 31 7 25 11 18 5Z" />
                <path class="door-cap" d="M-25-18-18-24-12-20-18-15ZM18-22 25-26 31-22 25-17Z" />
                <g class="door-bars"><path class="door-field" d="M-12-16 18-20 18 0-12 4Z" /></g>
              </g>
              <text v-if="showLabels && !dense" y="-34">{{ item.entity.label }}</text>
            </template>
            <template v-else-if="item.entity.kind === 'portal'">
              <g class="object-visual portal-visual">
                <ellipse class="portal-base" cy="2" rx="23" ry="11" />
                <ellipse class="portal-ring outer" rx="20" ry="9" /><ellipse class="portal-ring" rx="14" ry="6" /><ellipse class="portal-core" rx="8" ry="3" />
                <path class="portal-fin" d="M-17-7-12-15-8-8M17-7 12-15 8-8" />
              </g>
              <text v-if="showLabels && (!dense || activeRoutes.some(route => route.label && localized(route.label) === item.entity.label))" y="-25">{{ item.entity.label }}</text>
            </template>
            <template v-else-if="item.entity.kind === 'goal' || item.entity.kind === 'box'">
              <g class="object-visual chest-visual">
                <ellipse class="object-shadow" cy="6" rx="17" ry="7" />
                <g v-if="item.entity.kind === 'box' && item.entity.variant === 'bomb'" class="bomb-visual"><circle class="bomb-body" cy="-4" r="12" /><path class="bomb-highlight" d="M-6-10Q-2-15 4-11" /><path class="bomb-fuse" d="M5-15 9-22 14-20" /><circle v-if="item.runtime.armed" class="bomb-light" cx="14" cy="-20" r="3" /></g>
                <template v-else><path class="box-front" d="M-13-7 0 0 0 14-13 7Z" /><path class="box-side" d="M0 0 13-7 13 7 0 14Z" />
                <path class="box-mark" d="M-13-7 0-14 13-7 0 0Z" />
                <path class="box-lid" d="M-13-7-10-14 0-20 10-14 13-7 0-14Z" />
                <path class="box-band" d="M-3-12 3-12 3-2 8 0 8 8 3 10 3 2-3 5Z" />
                <path v-if="item.entity.variant === 'hack'" class="hack-circuit" d="M-7-7 0-3 7-7M0-3V5M-4 1H4" />
                <circle class="box-lock" cy="1" r="3" /></template>
              </g>
              <text v-if="showLabels && !dense" y="-29">{{ item.entity.label }}</text>
            </template>
            <template v-else-if="item.entity.kind === 'enemy'">
              <g class="object-visual enemy-visual">
                <ellipse class="object-shadow" cy="5" rx="24" ry="9" />
                <g v-for="offset in [-11, 0, 11]" :key="offset" class="enemy-unit" :transform="`translate(${offset} ${Math.abs(offset) / 3})`">
                  <path class="enemy-leg" d="M-6 3-9 10M6 3 9 10M-5-2-10-6M5-2 10-6" />
                  <path class="enemy-body" d="M-7-9 0-14 7-9 6 3 0 7-6 3Z" />
                  <path class="enemy-armor" d="M-5-8 0-11 5-8 4-3-4-3Z" /><circle class="enemy-core" cy="-5" r="2.7" />
                </g>
              </g>
              <text v-if="showLabels && !dense" y="-29">{{ item.entity.label }}</text>
            </template>
            <template v-else-if="item.entity.kind === 'terminal'">
              <g class="object-visual terminal-visual">
                <ellipse class="object-shadow" cy="5" rx="15" ry="6" />
                <path class="terminal-base" d="M-12 1 0-5 12 1 0 8Z" />
                <path class="terminal-mark" d="M-9-18 0-23 9-18 9-3 0 2-9-3Z" />
                <path class="terminal-screen" d="M-5-15 0-18 5-15 0-12Z" />
                <circle class="terminal-light" cx="-3" cy="-7" r="1.5" /><circle class="terminal-light" cx="3" cy="-9" r="1.5" />
                <path v-if="item.entity.variant === 'rotate'" class="rotate-icon" d="M-13-20Q-18-9-8-5M-13-20-16-15M-13-20-8-17M13-2Q18-13 8-17M13-2 16-7M13-2 8-5" />
                <g v-else-if="item.entity.variant === 'dice'" class="dice-pips"><circle cx="-3" cy="-15" r="1.2" /><circle cx="3" cy="-13" r="1.2" /><circle cx="0" cy="-10" r="1.2" /></g>
              </g>
              <text v-if="showLabels && !dense" y="-31">{{ item.entity.label }}</text>
            </template>
            <template v-else-if="item.entity.kind === 'rock'">
              <g class="object-visual rock-visual"><path class="rock-mark back" d="M-15 2-11-10-2-14 4-5 2 5-9 9Z" /><path class="rock-mark" d="M-3 5 0-12 10-16 17-5 12 8 2 12Z" /><path class="rock-facet" d="M0-12 6-3 17-5M6-3 12 8M6-3-3 5" /></g>
              <text v-if="showLabels && !dense" y="-26">{{ item.entity.label }}</text>
            </template>
            <template v-else-if="item.entity.kind === 'bridge'">
              <path class="bridge-rail" d="M-22-4 22-4M-22 4 22 4" />
              <text v-if="showLabels && !dense" y="-19">{{ item.entity.label }}</text>
            </template>
            <template v-else-if="item.entity.kind === 'hazard'">
              <path class="hazard-bolt" d="M-3-17 7-17 1-7 8-7-6 9-1-3-8-3Z" />
            </template>
            </g>
          </g>
        </g>
      </g>
      <g class="actors">
        <g v-for="item in actorViews" :key="item.definition.id" class="actor" :class="[item.definition.kind, { asleep: item.runtime.asleep }]" :transform="`translate(${item.point.x} ${item.point.y})`" role="button" tabindex="0" :aria-label="actorDescription(item)" @click.stop="selectActor(item.definition.id)" @keydown.enter.stop="selectActor(item.definition.id)">
          <title>{{ actorDescription(item) }}</title>
          <g class="actor-visual">
            <ellipse class="actor-shadow" cy="9" rx="23" ry="9" />
            <path class="actor-platform-side" d="M-21 2 0-9 21 2 21 8 0 18-21 8Z" />
            <path class="actor-base" d="M-21 0 0-11 21 0 0 11Z" :style="{ stroke: item.definition.color || '#40b0ff' }" />
            <path class="actor-direction" d="M-4 7 0 11 4 7" :style="{ stroke: item.definition.color || '#40b0ff' }" />
            <g v-if="item.definition.kind === 'robot'" class="robot-visual">
              <g v-if="item.definition.robotType === 'transport'" class="robot-transport">
                <path class="robot-canopy" d="M-19-8-10-19 10-19 19-8 13 4-13 4Z" />
                <path class="robot-spokes" d="M0-19-19-8M0-19 19-8M0-19V4M-10-19-13 4M10-19 13 4M-19-8 19-8" />
                <path class="robot-platform" d="M-14 4 0 11 14 4 0-3Z" />
              </g>
              <g v-else-if="item.definition.robotType === 'insulator'" class="robot-insulator">
                <path class="robot-cage" d="M-16-13 0-23 16-13 16 2 0 12-16 2Z" />
                <path class="robot-cage inner" d="M-9-10 0-16 9-10 9-1 0 5-9-1Z" />
                <path class="robot-spokes" d="M0-23V-16M-16-13-9-10M16-13 9-10M-16 2-9-1M16 2 9-1M0 12V5M-16-13 0-3 16-13M-16 2 0-3 16 2" />
                <path class="robot-bolt" d="M1-11-4-3H1L-1 3 5-6H1Z" />
              </g>
              <g v-else class="robot-standard">
                <ellipse v-if="['flyingCarrier','flyingBridge'].includes(item.definition.robotType || '')" class="robot-rotor" cy="-17" rx="19" ry="6" />
                <path class="robot-leg" d="M-8 1-11 7M8 1 11 7" />
                <path class="robot-body" d="M-11-14 0-20 11-14 10 1 0 7-10 1Z" />
                <path class="robot-armor" d="M-7-12 0-16 7-12 5-5-5-5Z" />
                <path v-if="item.definition.robotType === 'flyingCarrier'" class="robot-carrier" d="M-7-11 0-15 7-11 0-7ZM-7-11V-3L0 1 7-3V-11M0-7V1" />
                <path v-if="item.definition.robotType === 'punch'" class="robot-fists" d="M-17-8-11-12-7-8-8-1-15 0-19-4ZM17-8 11-12 7-8 8-1 15 0 19-4Z" />
                <path v-if="item.definition.robotType === 'hack'" class="robot-antenna" d="M0-20V-27M-7-24Q0-31 7-24M-4-21Q0-25 4-21" />
                <path v-if="item.definition.robotType === 'repair'" class="robot-repair" d="M-3-13H3V-8H8V-2H3V3H-3V-2H-8V-8H-3Z" />
                <path v-if="['bridge','flyingBridge'].includes(item.definition.robotType || '')" class="robot-bridge" d="M-10-12H10M-10-7H10M-10-2H10M-7-14V0M0-14V0M7-14V0" />
              </g>
            </g>
            <g v-else class="squad-visual">
              <path class="squad-base" d="M-13-4 0-11 13-4 13 3 0 10-13 3Z" :style="{ stroke: item.definition.color || '#40b0ff' }" />
              <g v-for="(offset, index) in squadOffsets" :key="index" class="squad-member" :transform="`translate(${offset[0]} ${offset[1]})`"><circle cy="-3" r="3.1" /><path class="member-body" d="M-4 4-3 0 3 0 4 4Z" /><path class="member-hair" d="M-3-3Q-3-7 0-7T3-3L1-4 0-2-2-4Z" /></g>
              <text class="squad-count" x="13" y="-17">{{ item.runtime.members || 0 }}</text>
            </g>
          </g>
          <rect class="actor-label-bg" x="-34" y="-48" width="68" height="17" rx="8" />
          <text class="actor-label" y="-36">{{ localized(item.definition.name) }}</text>
          <g v-if="item.passengers.length" class="passenger-badge" transform="translate(20 -24)"><circle r="9" /><text class="passenger-count" y="4">+{{ item.passengers.length }}</text></g>
        </g>
      </g>
    </svg>
    <div class="map-hint">{{ t('拖动平移，滚轮缩放；+ / − 缩放，0 适配全图') }}</div>
  </div>
</template>

<style scoped>
.sector-map-shell { position: relative; min-height: 560px; height: 100%; overflow: hidden; background: #091119; }
.sector-map { display: block; width: 100%; height: 100%; min-height: 560px; outline: 0; touch-action: none; cursor: grab; user-select: none; }
.sector-map.dragging { cursor: grabbing; }.sector-map:focus-visible { box-shadow: inset 0 0 0 3px var(--accent); }.map-backdrop,.map-grid { pointer-events: all; }
.map-toolbar { position: absolute; z-index: 4; bottom: 14px; left: 14px; right: auto; display: flex; gap: 6px; align-items: center; max-width: calc(100% - 28px); flex-wrap: wrap; justify-content: flex-start; padding: 5px; border: 1px solid rgba(135,160,178,.2); border-radius: 11px; background: rgba(7,14,21,.82); backdrop-filter: blur(10px); }
.map-tool { display: inline-flex; gap: 5px; align-items: center; justify-content: center; min-width: 32px; height: 32px; padding: 0 8px; border: 1px solid transparent; border-radius: 7px; color: #c6d2dc; background: transparent; transition: color .16s,border-color .16s,background .16s; }
.map-tool:hover,.map-tool.active { border-color: #82979f; color: #bcefff; background: #263e48; }.map-tool:disabled { opacity: .35; cursor: not-allowed; }.map-zoom { min-width: 36px; color: #91a6b5; font: 10px var(--font-mono,monospace); text-align: center; }.text-tool { font-size: 11px; }
.terrain { filter: drop-shadow(0 18px 20px rgba(0,0,0,.24)); }.terrain-left.floor { fill: #718189; }.terrain-right.floor { fill: #5d707a; }.terrain-top.floor { fill: url(#ls-floor-top); }
.terrain-left.flight,.terrain-right.flight,.terrain-top.flight { display: none; }.terrain-marks { fill: none; stroke: #758086; stroke-width: .8; opacity: .52; vector-effect: non-scaling-stroke; }.terrain-sheen { fill: none; stroke: rgba(255,255,255,.4); stroke-width: .7; vector-effect: non-scaling-stroke; }
.terrain-outline { fill: none; stroke: #858f93; stroke-width: .55; opacity: .38; vector-effect: non-scaling-stroke; }
.wall-side.left { fill: #7e8d94; }.wall-side.right { fill: #657982; }.wall-top { fill: #e5e4e0; stroke: #a2aaac; stroke-width: 1.1; vector-effect: non-scaling-stroke; }.wall-outline { fill: none; stroke: #f8f7f3; stroke-width: .8; opacity: .75; vector-effect: non-scaling-stroke; }
.routes { pointer-events: none; }.route-outline,.route-line { fill: none; stroke-linecap: round; stroke-linejoin: round; vector-effect: non-scaling-stroke; }.route-outline { stroke: #33464f; stroke-width: 5px; opacity: .72; }.route-line { stroke-width: 2.4px; }.route-line.jump,.route-line.rotate { stroke-dasharray: 7 6; }.route-line.flight { stroke-width: 2.8px; }.route-line.wait { stroke-dasharray: 2 6; }.route-outline.jump,.route-outline.rotate { stroke-dasharray: 7 6; }.route-target { fill: #edf8ff; stroke-width: 1.5px; vector-effect: non-scaling-stroke; }.route-target-halo { fill: none; stroke-width: 1px; opacity: .5; vector-effect: non-scaling-stroke; }
.entity { cursor: pointer; outline: 0; }.entity-visual-scale { transform: scale(1.25); transform-origin: 0 0; }.object-visual,.actor-visual { filter: none; }.actor-visual { transform: scale(1.1); transform-origin: 0 0; }.entity:focus-visible .entity-area,.entity.selected .entity-area { stroke: #62d9ef; stroke-width: 2px; }.entity text { fill: #f3f6f7; font-size: 9px; font-weight: 600; text-anchor: middle; paint-order: stroke; stroke: #26373f; stroke-width: 3px; stroke-linejoin: round; pointer-events: none; }.entity .entity-sub { fill: #bcefff; font-size: 9px; }.object-shadow,.actor-shadow { fill: rgba(22,35,42,.22); }
.entity-area { fill: rgba(62,78,86,.2); stroke: #dce5e8; stroke-width: 1px; vector-effect: non-scaling-stroke; }.plate .entity-area,.capacity .entity-area { fill: transparent; stroke: transparent; }.plate-base { fill: rgba(77,91,97,.3); stroke: #aeb9bd; stroke-width: 1.5px; }.plate-mark,.plate-ring-inner { fill: none; stroke: #f1f5f5; stroke-width: 2.2px; }.plate-ring-inner { stroke-width: 1.2px; }.plate-glyph { fill: none; stroke: #eef4f5; stroke-width: 1.2px; }.plate-light { fill: none; stroke: #62d9ef; stroke-width: 2px; }.plate-toggle,.plate-clock,.capacity-plus { fill: none; stroke: #263f4a; stroke-width: 1.5px; }.plate-broken { fill: none; stroke: #d85c68; stroke-width: 2px; }.plate text,.capacity text { fill: #f3f6f7; }
.door-post-side { fill: #60727a; }.door-post { fill: #e9eeee; stroke: #a5b1b5; stroke-width: .8; }.door-cap { fill: #2b4955; }.door-field { fill: url(#ls-honeycomb); stroke: #f4ffff; stroke-width: 1px; opacity: .9; }.door.open .door-bars { opacity: .05; }.door.open .door-cap { fill: #62d9ef; }.door text { fill: #f3f6f7; }
.portal .entity-area { fill: rgba(99,120,134,.28); stroke: #d7e2e8; }.portal-base { fill: #45545f; stroke: #b8c4cf; stroke-width: 1.5px; }.portal-ring { fill: none; stroke: #edf8ff; stroke-width: 2px; }.portal-ring.outer { stroke: #a9b8c2; stroke-width: 3px; }.portal-core { fill: #edf8ff; opacity: .85; }.portal-fin { fill: none; stroke: #d7e0e5; stroke-width: 3px; stroke-linecap: round; }
.goal .box-mark,.box .box-mark { fill: #c8d0d1; stroke: #f2f5f5; stroke-width: 1px; }.box-front { fill: #65767c; }.box-side { fill: #475c64; }.box-lid { fill: #d7dddd; stroke: #f2f5f5; stroke-width: 1px; }.box-band { fill: #eef2f2; }.box-lock { fill: #62d9ef; stroke: #40545c; stroke-width: 1px; }.bomb-body { fill: #30363e; stroke: #d7e0e5; stroke-width: 1.5px; }.bomb-highlight { fill: none; stroke: #9da9b0; stroke-width: 2px; stroke-linecap: round; }.bomb-fuse { fill: none; stroke: #dce5e8; stroke-width: 2px; }.bomb-light { fill: #ff718e; }.hack-circuit { fill: none; stroke: #d8fbff; stroke-width: 1.5px; }.goal.final .box-mark { fill: #bcefff; stroke: #f4ffff; }.goal.final .box-lid { fill: #8db9c4; stroke: #e9fcff; }.goal.final .box-front { fill: #567680; }.goal.final .box-side { fill: #3c5963; }.goal.complete { opacity: .28; }.box .box-front { fill: #65767c; }.box .box-side { fill: #475c64; }
.enemy .entity-area { fill: rgba(255,85,119,.18); stroke: #ff718e; }.enemy-leg { fill: none; stroke: #a4afb6; stroke-width: 3px; stroke-linecap: round; }.enemy-body { fill: #30363c; stroke: #89959e; stroke-width: 1px; }.enemy-armor { fill: #59636a; }.enemy-core { fill: #ff718e; }.enemy.complete { opacity: .25; }.enemy text { fill: #ffb0be; }
.terminal-base { fill: #52666f; }.terminal-mark { fill: #cbd5d8; stroke: #f2f7f7; stroke-width: 1px; }.terminal-screen { fill: #62d9ef; }.terminal-light { fill: #f2f7f7; }.rotate-icon { fill: none; stroke: #334b55; stroke-width: 1.7px; stroke-linecap: round; }.dice-pips { fill: #334b55; }.terminal.active .terminal-mark { fill: #a9e8f2; stroke: #f4ffff; }
.rock .entity-area { fill: rgba(74,76,80,.65); stroke: #8f959c; }.rock-mark { fill: #60666d; stroke: #a9b0b8; stroke-width: 1px; }.rock-mark.back { fill: #454b51; }.rock-facet { fill: none; stroke: #8e969e; stroke-width: 1px; }.bridge .entity-area { fill: url(#ls-bridge-planks); stroke: #dce5e8; }.bridge-rail { fill: none; stroke: #dce5e8; stroke-width: 1.5px; }.bridge.absent .entity-area { fill: rgba(16,25,35,.25); stroke-dasharray: 5 4; opacity: .65; }.bridge.absent .bridge-rail { opacity: 0; }.hazard .entity-area { fill: rgba(98,217,239,.16); stroke: #bcefff; stroke-dasharray: 3 2; }.hazard-bolt { fill: #e8fbff; }
.enemy-visual { transform: scale(1.2); transform-origin: 0 0; }.rock.hard .rock-mark { fill: #3d454c; stroke: #717c85; }.box.charged .box-mark { fill: #a9f5ff; filter: url(#ls-target-glow); }.box.charged .hack-circuit { stroke: #fff; }.bridge.color-red .entity-area { fill: rgba(229,72,77,.35); }.bridge.color-blue .entity-area { fill: rgba(59,130,214,.35); }.bridge.color-green .entity-area { fill: rgba(48,164,108,.35); }.bridge.color-orange .entity-area { fill: rgba(247,107,21,.35); }.bridge.color-yellow .entity-area { fill: rgba(213,185,35,.35); }.bridge.color-purple .entity-area { fill: rgba(142,78,198,.35); }
.plate.color-red .plate-mark,.door.color-red .door-cap { fill: #e5484d; }.plate.color-blue .plate-mark,.door.color-blue .door-cap { fill: #3b82d6; }.plate.color-green .plate-mark,.door.color-green .door-cap { fill: #30a46c; }.plate.color-orange .plate-mark,.door.color-orange .door-cap { fill: #f76b15; }.plate.color-yellow .plate-mark,.door.color-yellow .door-cap { fill: #d5b923; }.plate.color-purple .plate-mark,.door.color-purple .door-cap { fill: #8e4ec6; }.door.color-red .door-bars path { stroke: #ff7d85; }.door.color-blue .door-bars path { stroke: #75a7ff; }.door.color-green .door-bars path { stroke: #70dfa0; }.door.color-orange .door-bars path { stroke: #ffad66; }.door.color-yellow .door-bars path { stroke: #f5e768; }.door.color-purple .door-bars path { stroke: #d5a0ff; }.bridge.color-red .entity-area { stroke: #ff7d85; }.bridge.color-blue .entity-area { stroke: #75a7ff; }.bridge.color-green .entity-area { stroke: #70dfa0; }.bridge.color-orange .entity-area { stroke: #ffad66; }.bridge.color-yellow .entity-area { stroke: #f5e768; }.bridge.color-purple .entity-area { stroke: #d5a0ff; }
.actor { cursor: pointer; outline: 0; }.actor-shadow { opacity: .7; }.actor-platform-side { fill: #1a2934; }.actor-base { fill: rgba(25,44,56,.94); stroke-width: 2px; vector-effect: non-scaling-stroke; }.actor-direction { fill: none; stroke-width: 2px; stroke-linecap: round; }.robot-leg { fill: none; stroke: #65747f; stroke-width: 3px; }.robot-body { stroke: #17222b; stroke-width: 1.5px; }.robot-armor { fill: rgba(20,30,38,.55); }.robot-rotor { fill: none; stroke: #d7e0e7; stroke-width: 2px; }.squad-base { stroke: #17222b; stroke-width: 1px; }.squad-member { fill: #f3d7c5; stroke: #2b3b46; stroke-width: .8px; }.squad-member .member-body { fill: #eef4f8; }.squad-member .member-hair { stroke: none; }.squad-member:nth-of-type(1) .member-hair { fill: #e8edf2; }.squad-member:nth-of-type(2) .member-hair { fill: #ffd166; }.squad-member:nth-of-type(3) .member-hair { fill: #c792ea; }.squad-member:nth-of-type(4) .member-hair { fill: #62d0ff; }.squad-member:nth-of-type(5) .member-hair { fill: #ff8a70; }.robot-fists { fill: #8b9097; stroke: #d5dade; stroke-width: 1px; }.robot-antenna { fill: none; stroke: #7fe7fa; stroke-width: 2px; stroke-linecap: round; }.robot-repair { fill: #d7ffe9; stroke: #287a61; stroke-width: 1px; }.robot-shield { fill: #b7d8ff; stroke: #345b8c; stroke-width: 1.2px; fill-rule: evenodd; }.robot-bridge { fill: none; stroke: #fff0ae; stroke-width: 2px; }.actor-symbol { fill: #fff; font-size: 9px; font-weight: 800; text-anchor: middle; pointer-events: none; }.squad-count { fill: #fff; font-size: 10px; font-weight: 800; paint-order: stroke; stroke: #101923; stroke-width: 3px; }.actor-label-bg { fill: rgba(7,14,21,.92); stroke: #5d7484; stroke-width: .8px; }.actor-label { fill: #fff; font-size: 10px; font-weight: 700; text-anchor: middle; pointer-events: none; }.actor:focus-visible .actor-base { stroke: #fff; stroke-width: 4px; }.actor.asleep { opacity: .45; }.passenger-badge circle { fill: #ffd166; stroke: #101923; stroke-width: 2px; }.passenger-count { fill: #101923; font-size: 10px; font-weight: 800; text-anchor: middle; }
.robot-body { fill: #52666f; stroke: #eef4f5; stroke-width: 1.4px; }.robot-armor { fill: #263f49; }.robot-canopy,.robot-cage { fill: rgba(226,237,239,.25); stroke: #f2f7f7; stroke-width: 1.5px; }.robot-cage.inner { fill: none; stroke-width: 1px; }.robot-spokes { fill: none; stroke: #dce7e9; stroke-width: 1px; }.robot-platform { fill: #6e8188; stroke: #eef4f5; stroke-width: 1.2px; }.robot-bolt { fill: #bcefff; }.robot-carrier,.robot-bridge { fill: none; stroke: #f2f7f7; stroke-width: 1.5px; }.robot-fists { fill: #7b898e; stroke: #eef4f5; stroke-width: 1px; }.robot-antenna { stroke: #f2f7f7; }.robot-repair { fill: #eef4f5; stroke: #52666f; stroke-width: 1px; }.squad-base { fill: rgba(45,65,74,.85); stroke-width: 1.5px; }.squad-member .member-hair { fill: #e8edf2; }.squad-member .member-body { fill: #dce5e8; }.actor-label-bg { fill: rgba(25,42,50,.88); stroke: #82979f; stroke-width: .7px; }.passenger-badge circle { fill: #bcefff; }
.map-hint { position: absolute; top: 12px; right: 12px; left: 12px; color: #8297a6; font-size: 10.5px; text-align: center; pointer-events: none; }.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }
@keyframes target-pulse { from { opacity: .25; } to { opacity: .85; } }
@media (prefers-reduced-motion:reduce) { .route-target-halo { animation: none; }.map-tool { transition: none; } }
@media (max-width: 768px) { .sector-map-shell,.sector-map { min-height: 470px; }.map-tool { min-width: 40px; height: 40px; }.map-zoom { display: none; }.text-tool { font-size: 11px; } }
</style>
