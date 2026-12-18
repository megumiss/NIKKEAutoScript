<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import AppIcon from './AppIcon.vue'
import {
  actorCarrier, actorMembers, boxCarrier, boxPosition, carriedBoxIds, effectiveActorPosition,
  isBridgePresent, isDoorOpen, isPlateActive, isPlateBroken, plateWeight, portalStateInfo, rotatedCells,
  terminalTurns, type Callout, type GridPoint, type LevelDefinition, type RouteSegment, type RuntimeState,
} from '../features/lost-sector/model'
import {
  SCENE_HEIGHT, SCENE_WIDTH, gridToWorld, projectGrid, projectWorld, sceneObjectWorld,
  type ProjectedPoint, type SceneDefinition, type SceneObject,
} from '../features/lost-sector/scene'

type SelectionKind = 'actor' | 'plate' | 'door' | 'portal' | 'terminal' | 'rock' | 'hardRock' | 'bridge'
  | 'rapture' | 'carryBox' | 'hackBox' | 'bombBox' | 'capacity' | 'goal'
interface MapSelection { id: string; kind: SelectionKind | ''; x: number; y: number }
interface HitTarget {
  id: string; kind: SelectionKind; gridX: number; gridY: number; label: string
  x: number; y: number; f: number; radius: number
}
interface ActorView {
  id: string; name: string; kind: string; role: string; color: string; gridX: number; gridY: number
  projected: ProjectedPoint; lift: number; icon: string; iconSize: number; circleRadius: number
  riding: boolean; carrierId: string; members: number; badge: string; passengers: number; boxes: string[]
  active: boolean; selected: boolean
}
interface RouteView extends RouteSegment {
  color: string; path: string; points: ProjectedPoint[]; arrow: string; end: ProjectedPoint; hasTimes: boolean
}
interface CalloutView extends Callout {
  path: string; center: ProjectedPoint; labelX: number; labelY: number; width: number
}

const props = withDefaults(defineProps<{
  level: LevelDefinition
  state: RuntimeState
  routes: RouteSegment[]
  callouts: Callout[]
  currentStep: number
  visualPositions: Record<string, GridPoint>
  activeActorId?: string
  animating?: boolean
}>(), { activeActorId: '', animating: false })
const emit = defineEmits<{ select: [selection: MapSelection] }>()

const SCENE_W = SCENE_WIDTH
const SCENE_H = SCENE_HEIGHT
const COLORS: Record<string, string> = {
  blue: '#48bbff', red: '#ff696e', plain: '#abecff', green: '#6df1ad', yellow: '#ffe577',
  orange: '#ffac56', indigo: '#939eff', violet: '#d590ff', cyan: '#62e3ff', white: '#fff7df',
}
const TRACK_COLORS = ['#72ebff', '#9df08d', '#ffd36f', '#d5abff']
const ACTOR_ICONS: Record<string, string> = {
  squad: 'ele_marker_selected_squad', basic: 'icn_assist_squad_default', flyCarry: 'icn_assist_squad_convertfly',
  punch: 'icn_assist_destroy', hack: 'icn_assist_hacking', transport: 'icn_assist_transport',
  repair: 'icn_repair', insulator: 'icn_assist_squad_electric', bridgeWalker: 'icn_assist_squad_convertground',
  bridgeFlyer: 'icn_assist_squad_convertfly',
}
const PLATE_ICONS: Record<string, string> = {
  hold: 'fx_io_button_down', timed: 'fx_io_button_timed', assist: 'fx_io_button_assistsuqad',
}
const FX_ICON_NAMES = [
  'fx_io_button_down', 'fx_io_button_timed', 'fx_io_button_assistsuqad', 'icn_assist_squad_hexahedron',
  'icn_squadplus', 'icn_assist_hacking', 'icn_questionmark', 'icn_quiz_mark',
]
const KIND_LABELS: Record<string, string> = {
  actor: '角色', plate: '踏板', door: '门', portal: '传送门', terminal: '控制台', bridge: '动态桥',
  capacity: '扩容格', goal: '目标箱', carryBox: '搬运箱', hackBox: '黑客箱', bombBox: '炸弹', rock: '岩石群',
  hardRock: '硬岩', rapture: '异构体群',
}

const viewportRef = ref<HTMLElement>()
const lightCanvasRef = ref<HTMLCanvasElement>()
const scene = shallowRef<SceneDefinition | null>(null)
const loadingScene = ref(true)
const sceneError = ref('')
const viewportSize = ref({ width: 900, height: 640 })
const baseScale = ref(1)
const zoom = ref(1)
const tx = ref(0)
const ty = ref(0)
const viewMode = ref<'game' | 'fit'>('game')
const follow = ref(false)
const labels = ref(false)
const legendOpen = ref(false)
const selectedId = ref('')
const dragging = ref(false)
const iconImages: Record<string, HTMLImageElement> = {}
const sceneCache = new Map<string, SceneDefinition>()
let resizeObserver: ResizeObserver | undefined
let gesture: { id: number; x: number; y: number; tx: number; ty: number; captured: boolean } | null = null
let dragDistance = 0
let suppressClick = false

const sceneId = computed(() => props.level.id)
const mapSrc = computed(() => `/static/lost-sector/maps/${sceneId.value}.webp`)
const propsSrc = computed(() => `/static/lost-sector/props/${sceneId.value}.webp`)
const totalScale = computed(() => baseScale.value * zoom.value)
const worldStyle = computed(() => ({
  width: `${SCENE_W}px`, height: `${SCENE_H}px`,
  transform: `translate(${tx.value}px, ${ty.value}px) scale(${totalScale.value})`,
}))
const zoomText = computed(() => `${Math.round(zoom.value * 100)}%`)

/** 预加载动态光效画布所需的实际游戏图标；加载完成后重绘灯光层。 */
function ensureIcons(): void {
  for (const name of FX_ICON_NAMES) {
    if (iconImages[name]) continue
    const image = new Image()
    image.onload = () => renderEffects()
    image.src = `/static/lost-sector/icons/${name}.png`
    iconImages[name] = image
  }
}

/** 按关卡 ID 读取场景相机和对象真实坐标，缓存后供切换步骤和重新进入复用。 */
async function loadScene(): Promise<void> {
  const id = props.level.id
  loadingScene.value = true
  sceneError.value = ''
  try {
    let data = sceneCache.get(id)
    if (!data) {
      const response = await fetch(`/static/lost-sector/scenes/${encodeURIComponent(id)}.json`, { cache: 'no-cache' })
      if (!response.ok) throw new Error(`场景数据读取失败 (${response.status})`)
      data = await response.json() as SceneDefinition
      sceneCache.set(id, data)
    }
    if (props.level.id !== id) return
    scene.value = data
    ensureIcons()
    await nextTick()
    updateViewportSize()
    resetView(false)
    renderEffects()
  } catch (exception: any) {
    if (props.level.id === id) sceneError.value = exception?.message || '场景数据读取失败'
  } finally {
    if (props.level.id === id) loadingScene.value = false
  }
}

function updateViewportSize(): void {
  const rect = viewportRef.value?.getBoundingClientRect()
  if (rect && rect.width > 1 && rect.height > 1) viewportSize.value = { width: rect.width, height: rect.height }
}

function recalcBaseScale(): void {
  if (!scene.value) return
  const { width, height } = viewportSize.value
  const fitScale = Math.min(width / SCENE_W, height / SCENE_H)
  const frameHeight = scene.value.camera?.frameHeight
  baseScale.value = viewMode.value === 'game' && frameHeight
    ? Math.min(width / (frameHeight * 16 / 9), height / frameHeight)
    : fitScale
}

/** 重置为游戏校准视角或全图视角，并清理缩放和跟随状态。 */
function resetView(disableFollow = true): void {
  if (!scene.value) return
  recalcBaseScale()
  zoom.value = 1
  const [centerX, centerY] = viewMode.value === 'game' && scene.value.camera?.frameHeight
    ? scene.value.camera.origin
    : [SCENE_W / 2, SCENE_H / 2]
  tx.value = viewportSize.value.width / 2 - baseScale.value * centerX
  ty.value = viewportSize.value.height / 2 - baseScale.value * centerY
  if (disableFollow) follow.value = false
}

function setViewMode(mode: 'game' | 'fit'): void {
  viewMode.value = mode
  resetView(true)
}

/** 以屏幕锚点为缩放中心，范围限制为 45% 到 600%，与本地查看器保持一致。 */
function zoomBy(factor: number, anchor?: { x: number; y: number }): void {
  const point = anchor || { x: viewportSize.value.width / 2, y: viewportSize.value.height / 2 }
  const nextZoom = Math.max(.45, Math.min(6, zoom.value * factor))
  const ratio = nextZoom / zoom.value
  tx.value = point.x - (point.x - tx.value) * ratio
  ty.value = point.y - (point.y - ty.value) * ratio
  zoom.value = nextZoom
  follow.value = false
}

function onWheel(event: WheelEvent): void {
  const rect = viewportRef.value?.getBoundingClientRect()
  if (!rect) return
  zoomBy(Math.exp(-event.deltaY * .0013), { x: event.clientX - rect.left, y: event.clientY - rect.top })
}

function onPointerDown(event: PointerEvent): void {
  if (event.button !== 0 || !viewportRef.value) return
  gesture = { id: event.pointerId, x: event.clientX, y: event.clientY, tx: tx.value, ty: ty.value, captured: false }
  dragDistance = 0
}

function onPointerMove(event: PointerEvent): void {
  if (!gesture || gesture.id !== event.pointerId) return
  const dx = event.clientX - gesture.x, dy = event.clientY - gesture.y
  dragDistance = Math.max(dragDistance, Math.abs(dx) + Math.abs(dy))
  if (dragDistance <= 3) return
  if (!gesture.captured) {
    viewportRef.value?.setPointerCapture(event.pointerId)
    gesture.captured = true
  }
  dragging.value = true
  follow.value = false
  tx.value = gesture.tx + dx
  ty.value = gesture.ty + dy
}

function onPointerUp(event: PointerEvent): void {
  if (!gesture || gesture.id !== event.pointerId) return
  if (dragDistance > 4) {
    suppressClick = true
    window.setTimeout(() => { suppressClick = false; dragDistance = 0 }, 0)
  }
  if (gesture.captured && viewportRef.value?.hasPointerCapture(event.pointerId)) viewportRef.value.releasePointerCapture(event.pointerId)
  gesture = null
  dragging.value = false
}

function onViewportClick(): void {
  if (suppressClick) return
  selectedId.value = ''
  emit('select', { id: '', kind: '', x: 0, y: 0 })
}

/** 将指定场景坐标移到视口中心，并在需要时提高缩放以便看清对象。 */
function focusProjectedPoint(point: ProjectedPoint, minZoom = 1.7): void {
  if (!scene.value) return
  if (minZoom > zoom.value) zoom.value = Math.min(6, minZoom)
  const scale = baseScale.value * zoom.value
  tx.value = viewportSize.value.width / 2 - point.x * scale
  ty.value = viewportSize.value.height / 2 - point.y * scale
  follow.value = false
}

/** 将一组投影点形成的包围盒中心移到视口中央，供跟随步骤和聚焦区域使用。 */
function focusProjectedBox(points: ProjectedPoint[], minZoom = 1.35): void {
  if (!points.length) return
  const xs = points.map(point => point.x), ys = points.map(point => point.y)
  const center: ProjectedPoint = {
    x: (Math.min(...xs) + Math.max(...xs)) / 2,
    y: (Math.min(...ys) + Math.max(...ys)) / 2,
    f: points.reduce((sum, point) => sum + point.f, 0) / points.length,
  }
  focusProjectedPoint(center, minZoom)
}

let lastLevelId = ''
watch(() => props.level.id, async id => {
  if (lastLevelId === id) return
  lastLevelId = id
  selectedId.value = ''
  follow.value = false
  zoom.value = 1
  await loadScene()
}, { immediate: true })

watch(() => props.state, () => nextTick(renderEffects))
watch(labels, () => nextTick(renderEffects))

watch(() => props.currentStep, () => {
  if (follow.value) nextTick(focusCurrentAction)
})

onMounted(() => {
  lastLevelId = props.level.id
  ensureIcons()
  updateViewportSize()
  if (viewportRef.value) {
    resizeObserver = new ResizeObserver(entries => {
      const rect = entries[0]?.contentRect
      if (!rect || rect.width < 10 || rect.height < 10) return
      const wasReset = zoom.value === 1
      viewportSize.value = { width: rect.width, height: rect.height }
      recalcBaseScale()
      if (wasReset) resetView(false)
      else renderEffects()
    })
    resizeObserver.observe(viewportRef.value)
  }
  window.addEventListener('keydown', onMapKeydown)
})

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  window.removeEventListener('keydown', onMapKeydown)
})

/** 地图区域聚焦时支持加减号缩放、0 复位和 G 切换游戏/全图视角。 */
function onMapKeydown(event: KeyboardEvent): void {
  const target = event.target as HTMLElement | null
  if (target?.closest('input,textarea,select,[contenteditable]')) return
  if (!viewportRef.value?.contains(document.activeElement) && document.activeElement !== document.body) return
  if (event.key === '+' || event.key === '=') zoomBy(1.25)
  else if (event.key === '-') zoomBy(.8)
  else if (event.key === '0') resetView()
  else if (event.key.toLowerCase() === 'g') setViewMode(viewMode.value === 'game' ? 'fit' : 'game')
}

const SCENE_GROUPS = [
  'plates', 'doors', 'portals', 'terminals', 'rockClusters', 'hardRocks', 'bridges',
  'raptureClusters', 'carryBoxes', 'hackBoxes', 'bombBoxes', 'capacityPads', 'goals', 'actors',
] as const

const sceneObjects = computed<Map<string, SceneObject>>(() => {
  const map = new Map<string, SceneObject>()
  if (!scene.value) return map
  for (const group of SCENE_GROUPS) {
    for (const object of scene.value[group] || []) {
      if (object.id) map.set(object.id, object)
    }
  }
  for (const object of scene.value.extra || []) {
    if (object.id) map.set(object.id, object)
  }
  return map
})

/** 返回对象或格点在 2000×1375 场景层中的投影坐标。 */
function projectGridPoint(x: number, y: number): ProjectedPoint | null {
  return scene.value ? projectGrid(scene.value, x, y) : null
}

/** 优先按对象真实世界坐标投影，缺失时回退到关卡格点；同时返回对象对应场景记录。 */
function projectObjectPoint(id: string, fallbackX = 0, fallbackY = 0): { point: ProjectedPoint; object?: SceneObject } | null {
  const current = scene.value
  if (!current) return null
  const object = sceneObjects.value.get(id)
  return { point: projectWorld(sceneObjectWorld(current, object, fallbackX, fallbackY), current.camera), object }
}

function sceneLabelWidth(text: string, fontSize = 22): number {
  return Math.max(44, Array.from(text).reduce((sum, char) => sum + (char.charCodeAt(0) > 255 ? fontSize : fontSize * .62), 0) + 20)
}

const actorColor = (actorId?: string): string => props.level.actors.find(actor => actor.id === actorId)?.color || '#70e8ff'

const actorViews = computed<ActorView[]>(() => {
  const current = scene.value
  if (!current) return []
  return props.level.actors.map(actor => {
    const animated = Object.prototype.hasOwnProperty.call(props.visualPositions, actor.id)
    const grid = props.visualPositions[actor.id] || effectiveActorPosition(props.state, actor.id)
    const projected = projectGrid(current, grid.x, grid.y)
    const carrierId = actorCarrier(props.state, actor.id)
    const riding = Boolean(carrierId) && !animated
    const passengers = props.level.actors.filter(other => other.id !== actor.id && actorCarrier(props.state, other.id) === actor.id).length
    const boxes = carriedBoxIds(props.state, actor.id)
    const isSquad = actor.role === 'squad'
    const members = actorMembers(props.state, actor)
    const iconName = ACTOR_ICONS[actor.kind] || ACTOR_ICONS.basic
    return {
      id: actor.id, name: actor.name, kind: actor.kind, role: actor.role, color: actor.color || '#70e8ff',
      gridX: grid.x, gridY: grid.y, projected, lift: projected.f * (isSquad ? 1.7 : 1.45),
      icon: `/static/lost-sector/icons/${iconName}.png`,
      iconSize: Math.max(26, Math.min(96, projected.f * (isSquad ? 2.7 : 2.35))),
      circleRadius: Math.max(14, Math.min(44, projected.f * 1.4)),
      riding, carrierId, members,
      badge: isSquad ? String(members) : (actor.count && actor.count > 1 ? String(actor.count) : ''),
      passengers, boxes, active: props.activeActorId === actor.id, selected: selectedId.value === actor.id,
    }
  }).sort((a, b) => a.projected.y - b.projected.y)
})
const visibleActors = computed(() => actorViews.value.filter(actor => !actor.riding))

const routeViews = computed<RouteView[]>(() => {
  const current = scene.value
  if (!current) return []
  return props.routes.map((route, index) => {
    const points = route.points.map(point => projectGrid(current, point.x, point.y))
    const path = points.map((point, pointIndex) => `${pointIndex ? 'L' : 'M'}${point.x.toFixed(1)},${point.y.toFixed(1)}`).join('')
    const color = actorColor(route.actorId) || TRACK_COLORS[index % TRACK_COLORS.length]
    const end = points[points.length - 1] || { x: 0, y: 0, f: 1 }
    const prev = points[points.length - 2] || end
    const dx = end.x - prev.x, dy = end.y - prev.y
    const length = Math.hypot(dx, dy)
    const size = Math.max(10, Math.min(20, end.f * .65))
    let arrow = ''
    if (length > 1) {
      const ux = dx / length, uy = dy / length
      const tip = { x: end.x + ux * size * .25, y: end.y + uy * size * .25 }
      const left = { x: end.x - ux * size - uy * size * .55, y: end.y - uy * size + ux * size * .55 }
      const right = { x: end.x - ux * size + uy * size * .55, y: end.y - uy * size - ux * size * .55 }
      arrow = `M${tip.x.toFixed(1)},${tip.y.toFixed(1)}L${left.x.toFixed(1)},${left.y.toFixed(1)}L${right.x.toFixed(1)},${right.y.toFixed(1)}Z`
    }
    return { ...route, color, path, points, arrow, end, hasTimes: Boolean(route.times?.length) }
  })
})

function projectArea(callout: Callout): { points: ProjectedPoint[]; path: string; center: ProjectedPoint; top: number } {
  const current = scene.value!
  const [wx, wy, wz] = gridToWorld(current, callout.x, callout.y)
  const halfX = Math.max(1, callout.w), halfZ = Math.max(1, callout.h)
  const points = [
    projectWorld([wx - halfX, wy + .08, wz - halfZ], current.camera),
    projectWorld([wx + halfX, wy + .08, wz - halfZ], current.camera),
    projectWorld([wx + halfX, wy + .08, wz + halfZ], current.camera),
    projectWorld([wx - halfX, wy + .08, wz + halfZ], current.camera),
  ]
  const center = {
    x: points.reduce((sum, point) => sum + point.x, 0) / points.length,
    y: points.reduce((sum, point) => sum + point.y, 0) / points.length,
    f: points.reduce((sum, point) => sum + point.f, 0) / points.length,
  }
  return {
    points, center, path: points.map((point, index) => `${index ? 'L' : 'M'}${point.x.toFixed(1)},${point.y.toFixed(1)}`).join('') + 'Z',
    top: Math.min(...points.map(point => point.y)),
  }
}

const calloutViews = computed<CalloutView[]>(() => {
  if (!scene.value) return []
  return props.callouts.map(callout => {
    const projected = projectArea(callout)
    return {
      ...callout, path: projected.path, center: projected.center,
      labelX: projected.center.x, labelY: projected.top - 28, width: sceneLabelWidth(callout.label || callout.key, 22),
    }
  })
})

function boxProjection(family: 'bomb' | 'hack' | 'carry', id: string, fallback: GridPoint): ProjectedPoint | null {
  const current = scene.value
  if (!current) return null
  const runtimeMap = family === 'bomb' ? props.state.bombBoxPositions : family === 'hack' ? props.state.hackBoxPositions : props.state.carryBoxPositions
  if (Object.prototype.hasOwnProperty.call(runtimeMap || {}, id)) {
    const position = runtimeMap[id]
    return position ? projectGrid(current, position.x, position.y) : null
  }
  return projectObjectPoint(id, fallback.x, fallback.y)?.point || null
}

function cellsProjection(id: string, fallback: GridPoint[]): ProjectedPoint[] {
  const current = scene.value
  if (!current) return []
  const sceneObject = sceneObjects.value.get(id)
  const realCells = (sceneObject?.blocks || sceneObject?.cells || []) as Array<{ pos?: number[]; x?: number; y?: number }>
  return fallback.map((cell, index) => {
    const matched = realCells[index]
    if (matched?.pos?.length) return projectWorld(matched.pos, current.camera)
    return projectGrid(current, cell.x, cell.y)
  })
}

const hitTargets = computed<HitTarget[]>(() => {
  const current = scene.value
  if (!current) return []
  const result: HitTarget[] = []
  const add = (id: string, kind: SelectionKind, gridX: number, gridY: number, projection: ProjectedPoint | null, radiusScale = 1.7, labelOverride = ''): void => {
    if (!projection) return
    const label = labelOverride || KIND_LABELS[kind] || kind
    result.push({ id, kind, gridX, gridY, label, x: projection.x, y: projection.y, f: projection.f, radius: Math.max(22, projection.f * radiusScale) })
  }
  for (const plate of props.level.map.plates) add(plate.id, 'plate', plate.x, plate.y, projectObjectPoint(plate.id, plate.x, plate.y)?.point || null, 1.9)
  for (const door of props.level.map.doors) add(door.id, 'door', door.x, door.y, projectObjectPoint(door.id, door.x, door.y)?.point || null, 3.2)
  for (const portal of props.level.map.portals) {
    const title = portalStateInfo(props.level, props.state, portal.id)?.title
    add(portal.id, 'portal', portal.x, portal.y, projectObjectPoint(portal.id, portal.x, portal.y)?.point || null, 2, title)
  }
  for (const terminal of props.level.map.terminals) add(terminal.id, 'terminal', terminal.x, terminal.y, projectObjectPoint(terminal.id, terminal.x, terminal.y)?.point || null, 2.1)
  for (const pad of props.level.map.capacityPads) add(pad.id, 'capacity', pad.x, pad.y, projectObjectPoint(pad.id, pad.x, pad.y)?.point || null, 1.9)
  for (const goal of props.level.map.goals) add(goal.id, 'goal', goal.x, goal.y, projectObjectPoint(goal.id, goal.x, goal.y)?.point || null, 1.9)
  for (const bridge of props.level.map.bridges) {
    const cells = [...bridge.presentCells, ...bridge.absentCells]
    const points = cells.map(cell => projectGrid(current, cell.x, cell.y))
    if (!points.length) continue
    const center: ProjectedPoint = {
      x: points.reduce((sum, point) => sum + point.x, 0) / points.length,
      y: points.reduce((sum, point) => sum + point.y, 0) / points.length,
      f: points.reduce((sum, point) => sum + point.f, 0) / points.length,
    }
    add(bridge.id, 'bridge', bridge.buttonX, bridge.buttonY, center, 2.1)
  }
  for (const box of props.level.map.carryBoxes) if (!boxCarrier(props.state, box.id)) add(box.id, 'carryBox', box.x, box.y, boxProjection('carry', box.id, box), 1.6)
  for (const box of props.level.map.hackBoxes) if (!boxCarrier(props.state, box.id)) add(box.id, 'hackBox', box.x, box.y, boxProjection('hack', box.id, box), 1.6)
  for (const box of props.level.map.bombBoxes) if (!boxCarrier(props.state, box.id)) add(box.id, 'bombBox', box.x, box.y, boxProjection('bomb', box.id, box), 1.6)
  for (const rock of props.level.map.hardRocks) add(rock.id, 'hardRock', rock.x, rock.y, projectObjectPoint(rock.id, rock.x, rock.y)?.point || null, 1.6)
  for (const cluster of props.level.map.rockClusters) {
    const points = cellsProjection(cluster.id, cluster.cells)
    if (!points.length) continue
    const center: ProjectedPoint = {
      x: points.reduce((sum, point) => sum + point.x, 0) / points.length,
      y: points.reduce((sum, point) => sum + point.y, 0) / points.length,
      f: points.reduce((sum, point) => sum + point.f, 0) / points.length,
    }
    add(cluster.id, 'rock', cluster.cells[0]?.x || 0, cluster.cells[0]?.y || 0, center, 2.2)
  }
  for (const cluster of props.level.map.raptureClusters) {
    const points = cellsProjection(cluster.id, cluster.blocks)
    if (!points.length) continue
    const center: ProjectedPoint = {
      x: points.reduce((sum, point) => sum + point.x, 0) / points.length,
      y: points.reduce((sum, point) => sum + point.y, 0) / points.length,
      f: points.reduce((sum, point) => sum + point.f, 0) / points.length,
    }
    add(cluster.id, 'rapture', cluster.blocks[0]?.x || 0, cluster.blocks[0]?.y || 0, center, 2.3)
  }
  return result
})

const selectedAnchor = computed(() => {
  const hit = hitTargets.value.find(item => item.id === selectedId.value)
  if (hit) return { x: hit.x, y: hit.y, radius: hit.radius * 1.2 }
  const actor = actorViews.value.find(item => item.id === selectedId.value)
  if (actor) return { x: actor.projected.x, y: actor.projected.y - actor.lift, radius: Math.max(actor.circleRadius, actor.iconSize * .48) }
  return null
})

const miniCells = computed(() => {
  const result: Array<{ x: number; y: number }> = []
  const grid = scene.value?.miniGrid || []
  grid.forEach((row, y) => Array.from(row).forEach((cell, x) => { if (cell === '.') result.push({ x, y }) }))
  return result
})
const miniWidth = computed(() => Math.max(1, ...(scene.value?.miniGrid || ['']).map(row => row.length)))
const miniHeight = computed(() => Math.max(1, (scene.value?.miniGrid || []).length))
const miniActors = computed(() => actorViews.value.filter(actor => !actor.riding).map(actor => ({
  id: actor.id, x: actor.gridX + .5, y: actor.gridY + .5, color: actor.color,
})))
const miniGoals = computed(() => props.level.map.goals.map(goal => ({
  id: goal.id, x: goal.x + .5, y: goal.y + .5,
  color: props.state.boxesCollected.includes(goal.id) ? '#ffcf70' : goal.kind === 'final' ? '#ffae45' : '#e8f7ff',
})))
const miniTarget = computed(() => {
  const callout = [...props.callouts].reverse().find(item => item.role !== 'start')
  return callout ? { x: callout.x + .5, y: callout.y + .5 } : null
})

function selectObject(id: string, kind: SelectionKind, x: number, y: number): void {
  if (suppressClick) return
  selectedId.value = id
  emit('select', { id, kind, x, y })
}

function selectHit(hit: HitTarget): void {
  selectObject(hit.id, hit.kind, hit.gridX, hit.gridY)
}

/** 在关卡定义中解析稳定 ID 的类别与格点，供隐藏箱子或文字芯片回退定位。 */
function resolveDefinition(id: string): { kind: SelectionKind; gridX: number; gridY: number } | null {
  const map = props.level.map
  for (const [kind, items] of [
    ['plate', map.plates], ['door', map.doors], ['portal', map.portals], ['terminal', map.terminals],
    ['capacity', map.capacityPads], ['goal', map.goals], ['hardRock', map.hardRocks],
    ['carryBox', map.carryBoxes], ['hackBox', map.hackBoxes], ['bombBox', map.bombBoxes],
  ] as Array<[SelectionKind, Array<{ id: string; x: number; y: number }>]>) {
    const item = items.find(entry => entry.id === id)
    if (item) return { kind, gridX: item.x, gridY: item.y }
  }
  const bridge = map.bridges.find(entry => entry.id === id)
  if (bridge) return { kind: 'bridge', gridX: bridge.buttonX, gridY: bridge.buttonY }
  const rock = map.rockClusters.find(entry => entry.id === id)
  if (rock) return { kind: 'rock', gridX: rock.cells[0]?.x || 0, gridY: rock.cells[0]?.y || 0 }
  const rapture = map.raptureClusters.find(entry => entry.id === id)
  if (rapture) return { kind: 'rapture', gridX: rapture.blocks[0]?.x || 0, gridY: rapture.blocks[0]?.y || 0 }
  const actor = props.level.actors.find(entry => entry.id === id)
  if (actor) {
    const position = effectiveActorPosition(props.state, id)
    return { kind: 'actor', gridX: position.x, gridY: position.y }
  }
  return null
}

/** 选中并聚焦一个对象；支持当前不可见的被搬运箱子回退到静态场景位置。 */
function focusObjectId(id: string, emitSelection = true): boolean {
  const hit = hitTargets.value.find(item => item.id === id)
  if (hit) {
    if (emitSelection) selectObject(hit.id, hit.kind, hit.gridX, hit.gridY)
    focusProjectedPoint({ x: hit.x, y: hit.y, f: hit.f }, 1.7)
    return true
  }
  const definition = resolveDefinition(id)
  if (!definition) return false
  const projection = projectObjectPoint(id, definition.gridX, definition.gridY)?.point
  if (!projection) return false
  if (emitSelection) selectObject(id, definition.kind, definition.gridX, definition.gridY)
  focusProjectedPoint(projection, 1.7)
  return true
}

/** 解析攻略分段中的 locate 字符串并定位到对应对象或当前目标框。 */
function focusLocate(locate?: string): void {
  if (!locate) return
  const rawId = locate.split(':').pop() || ''
  if (focusObjectId(rawId)) return
  const callout = calloutViews.value.find(item => item.key === locate || item.key === rawId)
  if (callout) focusCallout(callout)
}

function focusCallout(callout: CalloutView): void {
  focusProjectedPoint(callout.center, 1.45)
}

/** 聚焦指定实际角色并同步通知播放器打开对象检查器。 */
function focusActor(actorId: string): void {
  const actor = actorViews.value.find(item => item.id === actorId)
  if (!actor) return
  selectObject(actor.id, 'actor', actor.gridX, actor.gridY)
  focusProjectedPoint({ x: actor.projected.x, y: actor.projected.y - actor.lift, f: actor.projected.f }, 1.7)
}

/** 把当前步骤目标框或路线包围盒移到视口中央，供跟随开关和自动播放使用。 */
function focusCurrentAction(): void {
  const target = [...calloutViews.value].reverse().find(item => item.role !== 'start')
  if (target) {
    focusProjectedPoint(target.center, 1.35)
    return
  }
  const points = routeViews.value.flatMap(route => route.points)
  if (points.length) focusProjectedBox(points, 1.25)
}

function toggleFollow(): void {
  follow.value = !follow.value
  if (follow.value) focusCurrentAction()
}

function clearSelection(): void {
  selectedId.value = ''
}

function fitView(): void {
  resetView(true)
}

defineExpose({ focusActor, focusLocate, focusObjectId, focusStep: focusCurrentAction, clearSelection, fitView, focusCurrentAction, zoomBy })

const TAU = Math.PI * 2

function canvasPath(ctx: CanvasRenderingContext2D, points: Array<{ x: number; y: number }>, fill: string | null, stroke: string | null, width = 1): void {
  if (!points.length) return
  ctx.beginPath()
  ctx.moveTo(points[0].x, points[0].y)
  for (let index = 1; index < points.length; index++) ctx.lineTo(points[index].x, points[index].y)
  ctx.closePath()
  if (fill) { ctx.fillStyle = fill; ctx.fill() }
  if (stroke) { ctx.strokeStyle = stroke; ctx.lineWidth = width; ctx.stroke() }
}

function canvasGlow(ctx: CanvasRenderingContext2D, x: number, y: number, radius: number, color: string, strength = .5): void {
  const gradient = ctx.createRadialGradient(x, y, 0, x, y, Math.max(1, radius))
  gradient.addColorStop(0, color)
  gradient.addColorStop(1, `${color}00`)
  ctx.save()
  ctx.globalCompositeOperation = 'lighter'
  ctx.globalAlpha = strength
  ctx.fillStyle = gradient
  ctx.fillRect(x - radius, y - radius, radius * 2, radius * 2)
  ctx.restore()
}

function canvasRing(ctx: CanvasRenderingContext2D, point: { x: number; y: number }, radius: number, color: string, fill: string | null, width = 2, dash?: number[]): void {
  ctx.save()
  if (dash?.length) ctx.setLineDash(dash)
  ctx.beginPath()
  ctx.ellipse(point.x, point.y, radius, radius * .8, 0, 0, TAU)
  if (fill) { ctx.fillStyle = fill; ctx.fill() }
  ctx.strokeStyle = color
  ctx.lineWidth = width
  ctx.stroke()
  ctx.restore()
}

function roundRectPath(ctx: CanvasRenderingContext2D, x: number, y: number, width: number, height: number, radius: number): void {
  const r = Math.min(radius, width / 2, height / 2)
  ctx.beginPath()
  ctx.moveTo(x + r, y)
  ctx.arcTo(x + width, y, x + width, y + height, r)
  ctx.arcTo(x + width, y + height, x, y + height, r)
  ctx.arcTo(x, y + height, x, y, r)
  ctx.arcTo(x, y, x + width, y, r)
  ctx.closePath()
}

function canvasLabel(ctx: CanvasRenderingContext2D, x: number, y: number, text: string, color = '#fbfdff', size = 24): void {
  ctx.save()
  ctx.font = `700 ${size}px "Segoe UI", "Microsoft YaHei UI", sans-serif`
  ctx.textAlign = 'center'
  ctx.textBaseline = 'middle'
  const width = ctx.measureText(text).width + size * .7
  ctx.fillStyle = 'rgba(3,18,30,.92)'
  roundRectPath(ctx, x - width / 2, y - size * .72, width, size * 1.44, size * .3)
  ctx.fill()
  ctx.fillStyle = color
  ctx.fillText(text, x, y + size * .04)
  ctx.restore()
}

function canvasSticker(ctx: CanvasRenderingContext2D, name: string, x: number, y: number, size: number): void {
  const image = iconImages[name]
  if (!image?.complete || !image.naturalWidth) return
  const width = size * Math.min(1, image.width / image.height)
  const height = size * Math.min(1, image.height / image.width)
  ctx.drawImage(image, x - width / 2, y - height / 2, width, height)
}

function canvasCell(
  ctx: CanvasRenderingContext2D,
  object: SceneObject,
  color: string,
  dashed = false,
  width = 1,
  height = 1,
): void {
  const current = scene.value!
  const [wx, wy, wz] = sceneObjectWorld(current, object, object.x, object.y)
  const corners = [[-1, 1], [width * 2 - 1, 1], [width * 2 - 1, 1 - height * 2], [-1, 1 - height * 2]]
    .map(([dx, dz]) => projectWorld([wx + dx, wy + .05, wz + dz], current.camera))
  ctx.save()
  if (dashed) ctx.setLineDash([8, 8])
  canvasPath(ctx, corners, `${color}${dashed ? '12' : '55'}`, `${color}df`, 3)
  ctx.restore()
}

/** 在 2000×1375 光照画布上重绘门、踏板、桥、终端、目标与障碍的真实游戏风格动态效果。 */
function renderEffects(): void {
  const canvas = lightCanvasRef.value
  const current = scene.value
  if (!canvas || !current) return
  const ctx = canvas.getContext('2d')
  if (!ctx) return
  ctx.clearRect(0, 0, SCENE_W, SCENE_H)
  const cam = current.camera
  const project = (pos: number[]): ProjectedPoint => projectWorld(pos, cam)
  const gridPoint = (x: number, y: number): ProjectedPoint => projectGrid(current, x, y)

  // 场景附加物：提示牌、问答角色与光幕只能通过实时图层表现。
  for (const extra of current.extra || []) {
    if (!extra.pos?.length) continue
    const point = project(extra.pos)
    if (extra.kind === 'MembraneSpawner') {
      canvasRing(ctx, point, point.f * 1.1, '#b6faff', '#4dbfff55', 2)
      canvasGlow(ctx, point.x, point.y, point.f * 2.5, '#4bb8ff', .4)
    } else if (extra.kind === 'NPCSpawner') {
      canvasSticker(ctx, 'icn_questionmark', point.x, point.y - point.f, point.f * 2.1)
    } else if (extra.kind === 'DisplayObject') {
      canvasSticker(ctx, 'icn_quiz_mark', point.x, point.y - point.f, point.f * 2.1)
    }
  }

  // 门：关闭时绘制彩色蜂窝光幕，打开时只保留地面基线提示。
  for (const door of props.level.map.doors) {
    const sceneDoor = sceneObjects.value.get(door.id)
    const world = sceneObjectWorld(current, sceneDoor, door.x, door.y)
    const axis = sceneDoor?.axis || (door.orientation === 'horizontal' ? [1, 0, 0] : [0, 0, -1])
    const projected = project(world)
    const color = COLORS[door.kind] || COLORS.plain
    const at = (u: number, v: number): ProjectedPoint => project([
      world[0] + axis[0] * u, world[1] + v, world[2] + axis[2] * u,
    ])
    const open = isDoorOpen(props.state, door.id)
    ctx.save()
    if (!open) {
      ctx.shadowColor = color
      ctx.shadowBlur = projected.f * .42
      canvasPath(ctx, [at(-2.45, .1), at(2.45, .1), at(2.45, 3.15), at(-2.45, 3.15)], `${color}75`, color, 2)
      ctx.shadowBlur = 0
      for (let row = 0; row < 4; row++) {
        for (let col = -2; col <= 2; col++) {
          const u = col * .87 + (row % 2) * .43 - .2
          const hex = Array.from({ length: 6 }, (_, index) => at(
            u + .49 * Math.sin(index * Math.PI / 3),
            .5 + row * .73 + .49 * Math.cos(index * Math.PI / 3),
          ))
          canvasPath(ctx, hex, null, '#ffffff9c', 1.35)
        }
      }
      canvasGlow(ctx, projected.x, projected.y - projected.f * 1.1, projected.f * 3, color, .32)
    } else {
      canvasPath(ctx, [at(-2.3, 0), at(2.3, 0)], null, color, 2)
    }
    ctx.restore()
  }

  // 踏板：状态环、人数需求与游戏原版压板图标贴花。
  for (const plate of props.level.map.plates) {
    const scenePlate = sceneObjects.value.get(plate.id)
    const world = sceneObjectWorld(current, scenePlate, plate.x, plate.y)
    const projected = project(world)
    const large = scenePlate?.large === true
    const sceneKind = String(scenePlate?.kind || plate.kind)
    const active = isPlateActive(props.level, props.state, plate)
    const broken = isPlateBroken(props.state, plate)
    const color = active
      ? '#65ffe2'
      : plate.kind === 'toggleColor'
        ? COLORS[props.state.colorStates[plate.id] ?? plate.initialColor ?? 'white'] || '#baf5ff'
        : plate.timed?.color ? COLORS[plate.timed.color] || '#baf5ff' : '#fffef4'
    const radius = projected.f * (large ? 2.12 : 1.05)
    const center = { x: projected.x, y: projected.y - .2 * projected.f }
    canvasGlow(ctx, projected.x, projected.y, radius * 2.3, color, .23)
    ctx.save()
    ctx.shadowColor = color
    ctx.shadowBlur = 10
    const hasDecal = sceneKind === 'hold' || sceneKind === 'timed' || sceneKind === 'assist' || Boolean(plate.timed)
    if (!large) canvasRing(ctx, center, radius, color, hasDecal ? null : `${color}55`, Math.max(1.4, projected.f * .12))
    else if (active) canvasRing(ctx, center, radius * 1.28, color, `${color}45`, 3)
    if (plate.requiredMembers || broken) {
      canvasLabel(ctx, projected.x, projected.y + radius * .92, broken ? '×' : String(plate.requiredMembers), broken ? '#ff8c99' : color, 24)
    }
    ctx.restore()

    const icon = sceneKind === 'assist' ? PLATE_ICONS.assist
      : plate.timed || sceneKind === 'timed' ? PLATE_ICONS.timed
        : sceneKind === 'hold' ? PLATE_ICONS.hold : ''
    if (icon && !(large && sceneKind === 'hold')) {
      const y = world[1] + (large ? .53 : .25)
      const p = project([world[0], y, world[2]])
      const u = project([world[0] + 1, y, world[2]])
      const v = project([world[0], y, world[2] - 1])
      ctx.save()
      ctx.setTransform(u.x - p.x, u.y - p.y, v.x - p.x, v.y - p.y, p.x, p.y)
      ctx.fillStyle = active ? '#007a70' : '#30364ecc'
      ctx.beginPath()
      ctx.arc(0, 0, large ? 1.1 : .87, 0, TAU)
      ctx.fill()
      canvasSticker(ctx, icon, 0, 0, large ? 3.4 : 2.78)
      ctx.restore()
    }
  }

  // 成对电梯按运行时方向区分入口与出口，普通传送门保留蓝色光环。
  for (const portal of props.level.map.portals) {
    const projected = projectObjectPoint(portal.id, portal.x, portal.y)?.point
    if (!projected) continue
    const info = portalStateInfo(props.level, props.state, portal.id)
    const center = { x: projected.x, y: projected.y - projected.f * .58 }
    const radius = projected.f * 1.52
    if (!info || info.portalType !== 1) {
      const color = info?.portalType === 2 && info.role === 'exit' ? '#b58cff' : '#29adff'
      canvasGlow(ctx, center.x, center.y, projected.f * 3.8, color, .5)
      canvasRing(ctx, center, radius, '#d8fbff', `${color}55`, 2.8, info?.portalType === 2 && info.role === 'exit' ? [10, 8] : undefined)
      if (labels && info) canvasLabel(
        ctx, projected.x, projected.y + projected.f * 1.75,
        info.role === 'both' ? `双向 ↔ ${info.targetId}` : info.role === 'entry' ? `入口 → ${info.targetId}` : `出口 ← ${info.targetId}`, '#c9f5ff', 20,
      )
      continue
    }
    const isEntry = info.role === 'entry'
    const color = isEntry ? '#61ffe0' : '#ffbe6b'
    canvasGlow(ctx, center.x, center.y, projected.f * (isEntry ? 4.3 : 3.3), color, isEntry ? .6 : .32)
    canvasRing(ctx, center, radius, isEntry ? '#effffb' : color, `${color}${isEntry ? '55' : '38'}`, isEntry ? 3.2 : 2.4, isEntry ? undefined : [10, 8])
    if (isEntry) canvasRing(ctx, center, radius * 1.22, '#61ffe0aa', null, 2)
    canvasLabel(
      ctx, projected.x, projected.y + projected.f * 1.75,
      isEntry ? `入口 → ${info.targetId}` : `出口 ← ${info.targetId}`,
      isEntry ? '#b8fff2' : '#ffd8a3', Math.max(16, Math.min(22, projected.f * 1.05)),
    )
  }

  // 目标箱的模型已由道具层渲染，这里只叠加收集状态，避免重复贴图。
  for (const goal of props.level.map.goals) {
    const projected = projectObjectPoint(goal.id, goal.x, goal.y)?.point
    if (!projected) continue
    const collected = props.state.boxesCollected.includes(goal.id)
    const finalBox = goal.kind === 'final'
    const center = { x: projected.x, y: projected.y - projected.f * .55 }
    if (!collected) {
      canvasGlow(ctx, center.x, center.y, projected.f * 2.1, finalBox ? '#ffae48' : '#e8fbff', finalBox ? .22 : .09)
      continue
    }
    canvasGlow(ctx, projected.x, projected.y - projected.f * .25, projected.f * 2.8, '#65ffd2', .34)
    canvasRing(ctx, { x: projected.x, y: projected.y + projected.f * .25 }, projected.f * 1.65, '#8fffe4', '#4dffc533', Math.max(1.6, projected.f * .1))
    const badge = { x: projected.x + projected.f * .95, y: center.y - projected.f * .9 }
    const badgeRadius = Math.max(8, projected.f * .42)
    ctx.save()
    ctx.fillStyle = '#0b3f36eb'
    ctx.strokeStyle = '#a7ffec'
    ctx.lineWidth = 2
    ctx.beginPath()
    ctx.arc(badge.x, badge.y, badgeRadius, 0, TAU)
    ctx.fill()
    ctx.stroke()
    ctx.strokeStyle = '#f1fffb'
    ctx.lineWidth = Math.max(2, badgeRadius * .28)
    ctx.lineCap = 'round'
    ctx.lineJoin = 'round'
    ctx.beginPath()
    ctx.moveTo(badge.x - badgeRadius * .44, badge.y + badgeRadius * .02)
    ctx.lineTo(badge.x - badgeRadius * .1, badge.y + badgeRadius * .36)
    ctx.lineTo(badge.x + badgeRadius * .48, badge.y - badgeRadius * .34)
    ctx.stroke()
    ctx.restore()
  }

  for (const pad of props.level.map.capacityPads) {
    const projected = projectObjectPoint(pad.id, pad.x, pad.y)?.point
    if (!projected) continue
    const active = props.state.latchActivated.includes(pad.id)
    const radius = Math.max(15, projected.f * 1.35)
    canvasGlow(ctx, projected.x, projected.y, radius * 2.8, active ? '#62ffe0' : '#80dfff', active ? .34 : .2)
    ctx.save()
    ctx.fillStyle = active ? '#0d4a46e8' : '#0c344ae8'
    ctx.strokeStyle = active ? '#9dffe8' : '#7ddbfa'
    ctx.lineWidth = 2
    ctx.beginPath()
    ctx.arc(projected.x, projected.y - projected.f * 1.15, radius, 0, TAU)
    ctx.fill()
    ctx.stroke()
    ctx.restore()
    canvasSticker(ctx, 'icn_squadplus', projected.x, projected.y - projected.f * 1.15, radius * 1.65)
    canvasLabel(ctx, projected.x, projected.y + radius * .9, String(pad.members), active ? '#a8ffeb' : '#8feaff', 22)
  }

  // 动态桥：当前构型实线高亮，另一构型用虚线保留可行走位置提示。
  for (const bridge of props.level.map.bridges) {
    const color = COLORS[bridge.color] || '#baf5ff'
    const present = isBridgePresent(props.state, bridge.id)
    const activeCells = present ? bridge.presentCells : bridge.absentCells
    const alternateCells = present ? bridge.absentCells : bridge.presentCells
    for (const cell of activeCells) canvasCell(ctx, cell, color, false)
    for (const cell of alternateCells) canvasCell(ctx, cell, color, true)
    const button = projectGrid(current, bridge.buttonX, bridge.buttonY)
    canvasGlow(ctx, button.x, button.y, button.f * 2.6, color, present ? .45 : .22)
    canvasRing(ctx, { x: button.x, y: button.y }, button.f * 1.2, color, present ? `${color}55` : null, Math.max(2, button.f * .12))
    canvasLabel(ctx, button.x, button.y + button.f * 1.55, bridge.id, present ? color : '#bfe9f5', 22)
  }

  // 终端：旋转桥按累计转数重算桥板，骰子终端还原骰面、编号格与六面体。
  for (const terminal of props.level.map.terminals) {
    const projected = projectObjectPoint(terminal.id, terminal.x, terminal.y)?.point
    const color = terminal.dice ? '#8edbff' : '#66d7ff'
    if (terminal.rotate) {
      const turns = terminalTurns(props.state, terminal.id)
      for (const bridge of terminal.rotate.bridges) {
        canvasCell(ctx, { x: bridge.area.x, y: bridge.area.y }, '#77efff', true, bridge.area.size, bridge.area.size)
        for (const cell of rotatedCells(bridge.cells, bridge.area, turns, terminal.rotate.direction)) {
          canvasCell(ctx, cell, '#59ceff', false)
        }
      }
    }
    if (terminal.dice) {
      const dice = terminal.dice
      canvasCell(ctx, { x: dice.area.x, y: dice.area.y }, '#acebff', true, dice.area.w, dice.area.h)
      for (const tile of dice.tiles) {
        const tileColor = COLORS[tile.color] || '#8edbff'
        canvasCell(ctx, { x: tile.x, y: tile.y }, tileColor, false)
        if (tile.order !== undefined) {
          const point = projectGrid(current, tile.x, tile.y)
          canvasLabel(ctx, point.x, point.y, String(tile.order), '#effcff', 20)
        }
      }
      for (const die of dice.dice) {
        const faceColor = COLORS[die.faces.top] || '#dcefff'
        const cell = { x: die.x, y: die.y }
        canvasCell(ctx, cell, faceColor, false)
        const point = projectGrid(current, die.x, die.y)
        canvasSticker(ctx, 'icn_assist_squad_hexahedron', point.x, point.y - point.f * .5, point.f * 2.05)
      }
    }
    if (projected) {
      const hacked = props.state.terminalsHacked.includes(terminal.id)
      const turns = terminalTurns(props.state, terminal.id)
      const radius = Math.max(14, projected.f * 1.35)
      const center = { x: projected.x, y: projected.y - projected.f * 1.2 }
      canvasGlow(ctx, projected.x, projected.y, radius * 3, hacked ? '#5cffd3' : color, hacked ? .35 : .22)
      ctx.save()
      ctx.fillStyle = hacked ? '#0e4a3fdd' : '#0c344ae8'
      ctx.strokeStyle = hacked || turns ? '#8ef7e6' : '#75cdea'
      ctx.lineWidth = 2
      ctx.beginPath()
      ctx.arc(center.x, center.y, radius, 0, TAU)
      ctx.fill()
      ctx.stroke()
      ctx.restore()
      canvasSticker(ctx, terminal.dice ? 'icn_assist_squad_hexahedron' : 'icn_assist_hacking', center.x, center.y, radius * 1.65)
      if (turns) canvasLabel(ctx, projected.x, projected.y + radius * .75, `${turns * 90}°`, '#a5f7ff', 21)
    }
  }

  // 异构体群与击败后的障碍状态。
  for (const cluster of props.level.map.raptureClusters) {
    const points = cellsProjection(cluster.id, cluster.blocks)
    const defeated = props.state.defeatedRaptures.includes(cluster.id)
    for (const point of points) {
      if (defeated) {
        canvasGlow(ctx, point.x, point.y, point.f * 1.7, '#62ffd0', .15)
        continue
      }
      const s = Math.max(5, Math.min(11, point.f * .45))
      ctx.save()
      ctx.shadowColor = '#21080c'
      ctx.shadowBlur = 5
      canvasPath(ctx, [
        { x: point.x - s, y: point.y - s }, { x: point.x, y: point.y - s * .55 },
        { x: point.x + s, y: point.y - s }, { x: point.x + s * .77, y: point.y + s * .19 },
        { x: point.x, y: point.y + s }, { x: point.x - s * .77, y: point.y + s * .19 },
      ], '#be3544', '#ffada7', 1.6)
      canvasPath(ctx, [
        { x: point.x - s * .47, y: point.y - s * .22 },
        { x: point.x + s * .47, y: point.y - s * .22 },
        { x: point.x, y: point.y + s * .32 },
      ], '#ffe1ca', null)
      ctx.restore()
    }
  }

  for (const cluster of props.level.map.rockClusters) {
    if (!props.state.rocksBroken.includes(cluster.id)) continue
    const points = cellsProjection(cluster.id, cluster.cells)
    for (const point of points) canvasGlow(ctx, point.x, point.y, point.f * 1.8, '#62ffd0', .16)
  }
  for (const rock of props.level.map.hardRocks) {
    if (!props.state.rocksBroken.includes(rock.id)) continue
    const point = projectObjectPoint(rock.id, rock.x, rock.y)?.point
    if (point) canvasGlow(ctx, point.x, point.y, point.f * 2, '#62ffd0', .2)
  }
}
</script>

<template>
  <div
    ref="viewportRef" class="ls-map-viewport" :class="{ dragging, fit: viewMode === 'fit' }" tabindex="0"
    aria-label="迷失地区游戏地图" @wheel.prevent="onWheel" @pointerdown="onPointerDown"
    @pointermove="onPointerMove" @pointerup="onPointerUp" @pointercancel="onPointerUp" @click="onViewportClick"
  >
    <div class="ls-map-toolbar" @pointerdown.stop @click.stop>
      <div class="ls-mode-switch">
        <button type="button" :class="{ active: viewMode === 'game' }" @click="setViewMode('game')">游戏视角</button>
        <button type="button" :class="{ active: viewMode === 'fit' }" @click="setViewMode('fit')">全图</button>
      </div>
      <button class="ls-map-tool" type="button" aria-label="缩小" title="缩小" @click="zoomBy(.8)"><AppIcon name="minus" :size="14" /></button>
      <span class="ls-map-zoom">{{ zoomText }}</span>
      <button class="ls-map-tool" type="button" aria-label="放大" title="放大" @click="zoomBy(1.25)"><AppIcon name="plus" :size="14" /></button>
      <button class="ls-map-tool text" type="button" title="复位视角 (0)" @click="resetView()"><AppIcon name="refresh" :size="13" /><span>复位</span></button>
      <button class="ls-map-tool text" :class="{ active: labels }" type="button" title="显示对象编号" @click="labels = !labels"><AppIcon name="book" :size="13" /><span>标签</span></button>
      <button class="ls-map-tool text" :class="{ active: legendOpen }" type="button" title="打开图例" @click="legendOpen = !legendOpen"><AppIcon name="layers" :size="13" /><span>图例</span></button>
    </div>

    <div class="ls-map-watermark">{{ level.title }}<span>{{ level.map.width }} × {{ level.map.height }}</span></div>

    <button
      v-if="scene?.miniGrid?.length" class="ls-mini-map" type="button" title="地图缩略图 · 点击查看全图"
      @pointerdown.stop @click.stop="setViewMode('fit')"
    >
      <svg :viewBox="`0 0 ${miniWidth} ${miniHeight}`" preserveAspectRatio="xMidYMid meet" aria-hidden="true">
        <rect v-for="(cell, index) in miniCells" :key="index" :x="cell.x" :y="cell.y" width="1" height="1" rx=".13" class="mini-cell" />
        <circle v-for="goal in miniGoals" :key="goal.id" :cx="goal.x" :cy="goal.y" r=".62" :fill="goal.color" />
        <circle v-for="actor in miniActors" :key="actor.id" :cx="actor.x" :cy="actor.y" r=".82" :fill="actor.color" />
        <circle v-if="miniTarget" class="mini-target" :cx="miniTarget.x" :cy="miniTarget.y" r="1.25" />
      </svg>
    </button>

    <div v-if="legendOpen" class="ls-map-legend" @pointerdown.stop @click.stop>
      <span><i class="legend-dot plate"></i>压板</span><span><i class="legend-dot door"></i>光幕 / 门</span>
      <span><i class="legend-dot portal"></i>传送门 / 电梯</span><span><i class="legend-dot terminal"></i>终端</span>
      <span><i class="legend-dot goal"></i>目标箱</span><span><i class="legend-dot enemy"></i>异构体群</span>
      <span><i class="legend-dot actor"></i>当前角色</span><span><i class="legend-dot route"></i>当前路线</span>
    </div>

    <div v-if="loadingScene" class="ls-map-state"><span class="ls-map-spinner"></span><div><strong>正在加载游戏地图…</strong><p>读取真实地形、道具层与透视相机</p></div></div>
    <div v-else-if="sceneError" class="ls-map-state error">
      <AppIcon name="alert-triangle" :size="22" /><div><strong>地图场景读取失败</strong><p>{{ sceneError }}</p></div>
    </div>

    <div v-else class="ls-scene-world" :style="worldStyle">
      <img class="scene-haze" :src="mapSrc" alt="" draggable="false" />
      <img class="scene-terrain" :src="mapSrc" alt="" draggable="false" />
      <img class="scene-props" :src="propsSrc" alt="" draggable="false" />
      <canvas ref="lightCanvasRef" class="scene-lights" :width="SCENE_W" :height="SCENE_H"></canvas>

      <svg class="scene-overlay" :viewBox="`0 0 ${SCENE_W} ${SCENE_H}`" :width="SCENE_W" :height="SCENE_H" aria-hidden="true">
        <g class="scene-routes">
          <template v-for="(route, index) in routeViews" :key="index">
            <path class="scene-route-halo" :d="route.path" :stroke="route.color" />
            <path
              class="scene-route-line" :class="{ dashed: route.dashed, animated: animating, pre: route.pre }"
              :d="route.path" :stroke="route.color" :stroke-width="route.hasTimes ? 9 : 7.5"
            />
            <path v-if="route.arrow" class="scene-route-arrow" :d="route.arrow" :fill="route.color" />
            <g v-if="route.label" class="scene-route-label" :transform="`translate(${route.end.x + 24},${route.end.y - 22})`">
              <rect x="-16" y="-17" width="32" height="34" rx="11" /><text y="1">{{ route.label }}</text>
            </g>
          </template>
        </g>

        <g class="scene-callouts">
          <g
            v-for="callout in calloutViews" :key="`${callout.key}-${callout.x}-${callout.y}`"
            class="scene-callout" :class="callout.role" @click.stop="focusLocate(callout.key)"
          >
            <path class="scene-callout-halo" :d="callout.path" />
            <path class="scene-callout-frame" :d="callout.path" />
            <g class="scene-callout-tag" :transform="`translate(${callout.labelX},${callout.labelY})`">
              <rect :x="-callout.width / 2" y="-16" :width="callout.width" height="32" rx="13" />
              <text y="1">{{ callout.label }}</text>
            </g>
          </g>
        </g>

        <g class="scene-hits">
          <g v-for="hit in hitTargets" :key="hit.id" class="scene-hit" @click.stop="selectHit(hit)">
            <circle :cx="hit.x" :cy="hit.y" :r="hit.radius" />
            <title>{{ hit.id }} · {{ hit.label }}</title>
          </g>
        </g>

        <g v-if="labels" class="scene-object-labels" aria-hidden="true">
          <g v-for="hit in hitTargets" :key="hit.id" :transform="`translate(${hit.x},${hit.y - hit.f * 1.05})`">
            <rect :x="-sceneLabelWidth(hit.id, 21) / 2" y="-15" :width="sceneLabelWidth(hit.id, 21)" height="30" rx="12" />
            <text y="1">{{ hit.id }}</text>
          </g>
        </g>

        <circle
          v-if="selectedAnchor" class="scene-selection-ring" :cx="selectedAnchor.x" :cy="selectedAnchor.y"
          :r="selectedAnchor.radius" aria-hidden="true"
        />

        <g class="scene-actors">
          <g
            v-for="actor in visibleActors" :key="actor.id" class="scene-actor"
            :class="{ active: actor.active, selected: actor.selected, squad: actor.role === 'squad' }"
            :style="{ '--actor-color': actor.color }" :data-actor-id="actor.id"
            @click.stop="selectObject(actor.id, 'actor', actor.gridX, actor.gridY)"
          >
            <circle class="scene-actor-hit" :cx="actor.projected.x" :cy="actor.projected.y - actor.lift" :r="Math.max(actor.circleRadius * 1.45, actor.iconSize * .5)" />
            <g :transform="`translate(${actor.projected.x},${actor.projected.y - actor.lift})`">
              <template v-if="actor.role === 'squad'">
                <circle v-if="actor.active || actor.selected" class="actor-active-ring" :r="actor.circleRadius * 1.5" />
                <image
                  class="actor-squad-icon" :href="actor.icon" :x="-actor.iconSize / 2" :y="-actor.iconSize / 2"
                  :width="actor.iconSize" :height="actor.iconSize" preserveAspectRatio="xMidYMid meet"
                />
              </template>
              <template v-else>
                <circle class="actor-robot-disc" :r="actor.circleRadius" />
                <image
                  class="actor-robot-icon" :href="actor.icon" :x="-actor.iconSize * .36" :y="-actor.iconSize * .36"
                  :width="actor.iconSize * .72" :height="actor.iconSize * .72" preserveAspectRatio="xMidYMid meet"
                />
              </template>
              <g v-if="actor.badge" class="scene-badge" :transform="`translate(${actor.circleRadius * .95},${actor.circleRadius * .72})`">
                <circle :r="Math.max(10, actor.circleRadius * .48)" />
                <text y="4">{{ actor.badge }}</text>
              </g>
              <g v-if="actor.passengers" class="scene-passenger-badge" :transform="`translate(${-actor.circleRadius * .92},${-actor.circleRadius * .95})`">
                <circle :r="Math.max(10, actor.circleRadius * .48)" />
                <text y="4">{{ actor.passengers }}</text>
              </g>
              <g v-if="actor.boxes.length" class="scene-box-badge" :transform="`translate(${actor.circleRadius * .88},${-actor.circleRadius * 1.02})`">
                <rect x="-28" y="-14" width="56" height="28" rx="9" />
                <text y="4">{{ actor.boxes[0] }}</text>
              </g>
            </g>
            <g v-if="labels || actor.active || actor.selected" class="scene-actor-name" :transform="`translate(${actor.projected.x},${actor.projected.y + actor.projected.f * 1.05})`">
              <rect :x="-sceneLabelWidth(actor.name, 22) / 2" y="-16" :width="sceneLabelWidth(actor.name, 22)" height="32" rx="13" />
              <text y="1">{{ actor.name }}</text>
            </g>
            <title>{{ actor.name }} · {{ actor.role === 'squad' ? `${actor.members} 人` : actor.kind }}</title>
          </g>
        </g>
      </svg>
    </div>

    <div class="ls-scene-vignette" aria-hidden="true"></div>
  </div>
</template>

<style scoped>
.ls-map-viewport { position: relative; width: 100%; height: 100%; min-height: 440px; overflow: hidden; outline: 0; cursor: grab; touch-action: none; user-select: none; background: radial-gradient(circle at 50% 45%, #15313d 0, #0c1d26 43%, #071016 100%); }
.ls-map-viewport.dragging { cursor: grabbing; }
.ls-scene-world { position: absolute; top: 0; left: 0; transform-origin: 0 0; will-change: transform; }
.scene-haze { position: absolute; top: -120px; left: -160px; width: 2320px; height: 1595px; opacity: .28; filter: blur(25px) brightness(1.35); pointer-events: none; }
.scene-terrain { position: absolute; top: 0; left: 0; width: 2000px; height: 1375px; pointer-events: none; filter: drop-shadow(0 20px 44px rgba(0,0,0,.45)); }
.scene-props { position: absolute; top: 0; left: 0; width: 2000px; height: 1375px; pointer-events: none; filter: drop-shadow(0 8px 10px rgba(0,0,0,.25)); }
.scene-lights { position: absolute; top: 0; left: 0; width: 2000px; height: 1375px; pointer-events: none; }
.scene-overlay { position: absolute; top: 0; left: 0; overflow: visible; pointer-events: none; font-family: 'Segoe UI', 'Microsoft YaHei UI', sans-serif; }
.ls-scene-vignette { position: absolute; inset: 0; z-index: 3; background: radial-gradient(ellipse at 50% 48%, transparent 30%, rgba(4,14,20,.27) 62%, rgba(2,8,12,.81) 100%); pointer-events: none; }

.ls-map-toolbar { position: absolute; z-index: 8; top: 10px; right: 10px; display: flex; gap: 5px; align-items: center; justify-content: flex-end; max-width: calc(100% - 20px); flex-wrap: wrap; }
.ls-mode-switch { display: flex; gap: 2px; padding: 3px; border: 1px solid rgba(119,200,223,.22); border-radius: 11px; background: rgba(5,18,27,.82); backdrop-filter: blur(8px); }
.ls-mode-switch button { height: 29px; padding: 0 11px; border: 0; border-radius: 8px; color: #9fc0cb; background: transparent; font-size: 11px; font-weight: 650; }
.ls-mode-switch button:hover { color: #edfcff; }
.ls-mode-switch button.active { color: #061a22; background: linear-gradient(135deg, #7ce7fa, #42b7ed); box-shadow: 0 2px 8px rgba(39,160,212,.3); }
.ls-map-tool { display: inline-flex; gap: 4px; align-items: center; justify-content: center; min-width: 31px; height: 35px; padding: 0 8px; border: 1px solid rgba(119,200,223,.22); border-radius: 9px; color: #d3f0f6; background: rgba(5,18,27,.82); font-size: 10.5px; backdrop-filter: blur(8px); }
.ls-map-tool:hover { border-color: #72d8ed; color: #fff; background: rgba(27,73,90,.9); }
.ls-map-tool.active { border-color: #67d9ed; color: #f0fdff; background: rgba(44,143,169,.42); }
.ls-map-zoom { min-width: 43px; color: #c7e9f1; font: 11px/1 'Cascadia Code', Consolas, monospace; text-align: center; text-shadow: 0 1px 3px #000; }
.ls-map-watermark { position: absolute; z-index: 5; top: 13px; left: 14px; display: flex; gap: 8px; align-items: baseline; color: rgba(230,250,255,.8); font-size: 11px; font-weight: 750; letter-spacing: .12em; text-shadow: 0 2px 5px rgba(0,0,0,.65); pointer-events: none; }
.ls-map-watermark span { color: rgba(146,207,223,.58); font: 10px 'Cascadia Code', Consolas, monospace; letter-spacing: 0; }

.ls-mini-map { position: absolute; z-index: 7; top: 45px; left: 12px; width: 152px; height: 106px; padding: 7px; border: 1px solid rgba(135,211,231,.26); border-radius: 10px; background: rgba(4,16,24,.78); box-shadow: 0 8px 22px rgba(0,0,0,.25); backdrop-filter: blur(8px); cursor: pointer; }
.ls-mini-map:hover { border-color: #70d7ec; }
.ls-mini-map svg { display: block; width: 100%; height: 100%; }
.mini-cell { fill: #2497cf; }
.mini-target { fill: none; stroke: #ffd166; stroke-width: .42; }

.ls-map-legend { position: absolute; z-index: 8; bottom: 12px; left: 12px; display: grid; grid-template-columns: repeat(4, auto); gap: 8px 14px; padding: 11px 13px; border: 1px solid rgba(125,207,228,.25); border-radius: 11px; color: #cae8ef; background: rgba(5,19,28,.87); font-size: 10.5px; backdrop-filter: blur(8px); }
.ls-map-legend span { display: inline-flex; gap: 6px; align-items: center; white-space: nowrap; }
.legend-dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; box-shadow: 0 0 7px currentColor; }
.legend-dot.plate { color: #fff5d6; } .legend-dot.door { color: #ff7287; } .legend-dot.portal { color: #50cfff; } .legend-dot.terminal { color: #b79aff; } .legend-dot.goal { color: #ffc55f; } .legend-dot.enemy { color: #ff506c; } .legend-dot.actor { color: #66e4ff; } .legend-dot.route { color: #8ff1c4; }

.ls-map-state { position: absolute; z-index: 10; inset: 0; display: flex; gap: 13px; align-items: center; justify-content: center; padding: 22px; color: #cfeaf2; background: rgba(5,17,25,.9); font-size: 12px; text-align: left; }
.ls-map-state strong { display: block; color: #f1fcff; font-size: 14px; }
.ls-map-state p { margin-top: 4px; color: #8fb3c0; font-size: 11px; }
.ls-map-spinner { width: 24px; height: 24px; flex: none; border: 3px solid rgba(128,192,210,.25); border-top-color: #62d9ef; border-radius: 50%; animation: scene-spin .8s linear infinite; }
.ls-map-state.error { color: #ff8796; }

.scene-routes { pointer-events: none; }
.scene-route-halo { fill: none; stroke-width: 20; stroke-linecap: round; stroke-linejoin: round; opacity: .24; pointer-events: none; }
.scene-route-line { fill: none; stroke-linecap: round; stroke-linejoin: round; opacity: .97; pointer-events: none; filter: drop-shadow(0 2px 4px rgba(0,0,0,.62)); }
.scene-route-line.dashed { stroke-dasharray: 20 15; }
.scene-route-line.animated { stroke-dasharray: 25 18; animation: scene-route-flow .72s linear infinite; }
.scene-route-line.pre { opacity: .78; stroke-dasharray: 12 12; }
.scene-route-arrow { stroke: #06151d; stroke-width: 2.5; stroke-linejoin: round; pointer-events: none; filter: drop-shadow(0 2px 3px rgba(0,0,0,.6)); }
.scene-route-label rect { fill: #061922; stroke: #69d6ed; stroke-width: 2.5; }
.scene-route-label text { fill: #e9fcff; font-size: 23px; font-weight: 800; text-anchor: middle; dominant-baseline: middle; }

.scene-callout { pointer-events: all; cursor: pointer; }
.scene-callout-frame { fill: rgba(255,255,255,.015); stroke-width: 4; stroke-linejoin: round; pointer-events: none; }
.scene-callout-halo { fill: none; stroke-width: 16; stroke-linejoin: round; opacity: .18; pointer-events: none; }
.scene-callout.start .scene-callout-frame, .scene-callout.start .scene-callout-halo { stroke: #79eeaa; }
.scene-callout.target .scene-callout-frame, .scene-callout.target .scene-callout-halo { stroke: #ffd16f; }
.scene-callout.target .scene-callout-frame { fill: rgba(255,196,90,.11); stroke-width: 5; animation: scene-target-pulse 1.4s ease-in-out infinite alternate; }
.scene-callout.via .scene-callout-frame, .scene-callout.via .scene-callout-halo { stroke: #6dddf4; }
.scene-callout.exit .scene-callout-frame, .scene-callout.exit .scene-callout-halo { stroke: #bd9cff; }
.scene-callout-tag { pointer-events: none; }
.scene-callout-tag rect { fill: rgba(4,18,26,.93); stroke: #6dd9ec; stroke-width: 2.4; }
.scene-callout-tag text { fill: #f1fdff; font-size: 23px; font-weight: 750; text-anchor: middle; dominant-baseline: middle; }
.scene-callout.start .scene-callout-tag rect { stroke: #79eeaa; }
.scene-callout.target .scene-callout-tag rect { fill: #3c2b10; stroke: #ffd16f; }
.scene-callout.target .scene-callout-tag text { fill: #fff0c4; }
.scene-callout.exit .scene-callout-tag rect { stroke: #bd9cff; }

.scene-hit { cursor: pointer; }
.scene-hit circle { fill: rgba(0,0,0,.001); stroke: none; pointer-events: all; }
.scene-object-labels { pointer-events: none; }
.scene-object-labels rect { fill: rgba(4,18,26,.9); stroke: rgba(132,185,201,.58); stroke-width: 2; }
.scene-object-labels text { fill: #effcff; font-size: 21px; font-weight: 700; text-anchor: middle; dominant-baseline: middle; }
.scene-selection-ring { fill: none; stroke: #fff; stroke-width: 5; stroke-dasharray: 14 11; opacity: .92; pointer-events: none; filter: drop-shadow(0 0 8px rgba(255,255,255,.75)); animation: scene-spin 6s linear infinite; transform-box: fill-box; transform-origin: center; }

.scene-actor { --actor-color: #70e8ff; cursor: pointer; pointer-events: all; outline: none; }
.scene-actor-hit { fill: rgba(0,0,0,.001); stroke: none; pointer-events: all; }
.actor-squad-icon { pointer-events: none; filter: drop-shadow(0 7px 9px rgba(0,0,0,.52)) drop-shadow(0 0 13px rgba(74,182,255,.8)); }
.actor-robot-disc { fill: rgba(6,30,44,.93); stroke: var(--actor-color); stroke-width: 5; filter: drop-shadow(0 6px 9px rgba(0,0,0,.5)); }
.actor-robot-icon { pointer-events: none; filter: drop-shadow(0 2px 3px rgba(0,0,0,.55)); }
.actor-active-ring { fill: rgba(72,187,255,.12); stroke: #9cf3ff; stroke-width: 5; stroke-dasharray: 15 10; filter: drop-shadow(0 0 10px #49baff); animation: scene-spin 4s linear infinite; transform-box: fill-box; transform-origin: center; pointer-events: none; }
.scene-actor.selected .actor-robot-disc { stroke: #fff; }
.scene-badge circle { fill: #071a23; stroke: var(--actor-color); stroke-width: 3.2; }
.scene-badge text { fill: #fff; font-size: 22px; font-weight: 800; text-anchor: middle; }
.scene-passenger-badge circle { fill: #ffd166; stroke: #071a23; stroke-width: 3; }
.scene-passenger-badge text { fill: #17252a; font-size: 21px; font-weight: 800; text-anchor: middle; }
.scene-box-badge rect { fill: #071a23; stroke: var(--actor-color); stroke-width: 3; }
.scene-box-badge text { fill: #effcff; font-size: 19px; font-weight: 700; text-anchor: middle; }
.scene-actor-name { pointer-events: none; }
.scene-actor-name rect { fill: rgba(4,18,26,.92); stroke: rgba(126,190,207,.58); stroke-width: 2; }
.scene-actor-name text { fill: #f2fdff; font-size: 22px; font-weight: 650; text-anchor: middle; dominant-baseline: middle; }
.scene-actor.active .scene-actor-name rect, .scene-actor.selected .scene-actor-name rect { stroke: #9cf3ff; stroke-width: 2.7; }

@keyframes scene-route-flow { to { stroke-dashoffset: -43; } }
@keyframes scene-target-pulse { from { opacity: .64; } to { opacity: 1; } }
@keyframes scene-spin { to { transform: rotate(360deg); } }
@media (max-width: 1450px) { .ls-map-tool.text span { display: none; } .ls-map-tool.text { padding: 0 8px; } }
@media (max-width: 1260px) { .ls-map-toolbar { flex-wrap: wrap; } .ls-map-legend { grid-template-columns: repeat(2, auto); } }
@media (prefers-reduced-motion: reduce) { .scene-route-line.animated, .scene-callout.target .scene-callout-frame, .actor-active-ring, .scene-selection-ring, .ls-map-spinner { animation: none !important; } }
</style>
