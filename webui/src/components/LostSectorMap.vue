<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import AppIcon from './AppIcon.vue'
import { getLostSectorAssetVersion, lostSectorAssetUrl } from '../features/lost-sector/catalog'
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
  orange: '#ffac56', indigo: '#939eff', violet: '#d590ff', purple: '#d590ff', cyan: '#62e3ff', white: '#fff7df',
}
const TRACK_COLORS = ['#72ebff', '#9df08d', '#ffd36f', '#d5abff']
const ACTOR_ICONS: Record<string, string> = {
  squad: 'ele_marker_selected_squad', basic: 'icn_assist_squad_default', flyCarry: 'icn_assist_pickup',
  punch: 'icn_assist_destroy', hack: 'icn_assist_hacking', transport: 'icn_assist_transport',
  repair: 'icn_assist_fix', insulator: 'icn_assist_squad_electric', bridgeWalker: 'icn_assist_squad_convertground',
  bridgeFlyer: 'icn_assist_squad_convertfly',
}
const PLATE_ICONS: Record<string, string> = {
  hold: 'fx_io_button_down', timed: 'fx_io_button_timed', assist: 'fx_io_button_assistsuqad',
}
const FX_ICON_NAMES = [
  'fx_io_button_down', 'fx_io_button_timed', 'fx_io_button_assistsuqad', 'icn_assist_squad_hexahedron',
  'icn_squadplus', 'icn_assist_hacking', 'icn_questionmark', 'icn_quiz_mark',
]
const PLATE_SPRITE_COLORS = ['plain', 'red', 'blue', 'green', 'orange', 'yellow', 'purple', 'cyan'] as const
const LARGE_PLATE_SPRITE_COLORS = ['plain', 'down', 'red', 'blue', 'green', 'orange', 'yellow', 'purple', 'cyan'] as const
const DYNAMIC_SPRITE_NAMES = [
  'portal_open', 'portal_close',
  'carry_box',
  'hack_normal_idle', 'hack_normal_open',
  'hack_timed_idle', 'hack_timed_open',
  'bomb_idle', 'bomb_on',
  'rapture_normal', 'rapture_boss',
  ...['crate_normal_close', 'crate_normal_open', 'crate_final_close', 'crate_final_open', 'rock', 'hard_rock']
    .flatMap(base => [0, 90, 180, 270].map(deg => `${base}_${deg}`)),
  ...PLATE_SPRITE_COLORS.flatMap(color => [`btn_${color}_off`, `btn_${color}_on`]),
  ...LARGE_PLATE_SPRITE_COLORS.flatMap(color => [`lbtn_${color}_off`, `lbtn_${color}_on`]),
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
const follow = ref(true)
const smoothCamera = ref(false)
const labels = ref(false)
const legendOpen = ref(false)
const selectedId = ref('')
const dragging = ref(false)
const iconImages: Record<string, HTMLImageElement> = {}
const sceneCache = new Map<string, SceneDefinition>()
const crateAtlasCache = new Map<string, HTMLImageElement>()
const rockAtlasCache = new Map<string, HTMLImageElement>()
const objectAtlasCache = new Map<string, HTMLImageElement>()
let activeCrateAtlas: HTMLImageElement | null = null
let activeRockAtlas: HTMLImageElement | null = null
let activeObjectAtlas: HTMLImageElement | null = null
let resizeObserver: ResizeObserver | undefined
let gesture: { id: number; x: number; y: number; tx: number; ty: number; captured: boolean } | null = null
let dragDistance = 0
let suppressClick = false

const sceneId = computed(() => props.level.id)
const mapSrc = computed(() => lostSectorAssetUrl(`maps/${encodeURIComponent(sceneId.value)}.webp`))
const propsSrc = computed(() => lostSectorAssetUrl(`props/${encodeURIComponent(sceneId.value)}.webp`))
const totalScale = computed(() => baseScale.value * zoom.value)
const worldStyle = computed(() => ({
  width: `${SCENE_W}px`, height: `${SCENE_H}px`,
  transform: `translate(${tx.value}px, ${ty.value}px) scale(${totalScale.value})`,
}))
const zoomText = computed(() => `${Math.round(zoom.value * 100)}%`)

/** 预加载动态光效画布所需的实际游戏图标与动态 3D 贴图；加载完成后重绘灯光层。 */
function ensureIcons(): void {
  for (const name of FX_ICON_NAMES) {
    if (iconImages[name]) continue
    const image = new Image()
    image.onload = () => renderEffects()
    image.src = lostSectorAssetUrl(`icons/${name}.png`)
    iconImages[name] = image
  }
  for (const name of DYNAMIC_SPRITE_NAMES) {
    if (iconImages[name]) continue
    const image = new Image()
    image.onload = () => renderEffects()
    image.src = lostSectorAssetUrl(`sprites/${name}.webp`)
    iconImages[name] = image
  }
}

/** 按关卡 ID 读取场景相机和对象真实坐标，缓存后供切换步骤和重新进入复用。 */
async function loadScene(): Promise<void> {
  const id = props.level.id
  const cacheKey = `${id}@${getLostSectorAssetVersion()}`
  loadingScene.value = true
  sceneError.value = ''
  try {
    let data = sceneCache.get(cacheKey)
    if (!data) {
      const response = await fetch(lostSectorAssetUrl(`scenes/${encodeURIComponent(id)}.json`), { cache: 'no-cache' })
      if (!response.ok) throw new Error(`场景数据读取失败 (${response.status})`)
      data = await response.json() as SceneDefinition
      sceneCache.set(cacheKey, data)
    }
    if (props.level.id !== id) return
    scene.value = data
    const loadAtlas = (
      cache: Map<string, HTMLImageElement>,
      relPath: string,
      enabled: boolean,
    ): HTMLImageElement | null => {
      if (!enabled) return null
      let atlas = cache.get(cacheKey)
      if (!atlas) {
        atlas = new Image()
        atlas.onload = () => {
          if (props.level.id === id) renderEffects()
        }
        atlas.src = lostSectorAssetUrl(relPath)
        cache.set(cacheKey, atlas)
      }
      return atlas
    }
    const hasCrateAtlas = Boolean(data.goals?.some(goal => goal.sprite && !Array.isArray(goal.sprite)))
    const hasRockAtlas = Boolean(
      data.rockClusters?.some(cluster => Array.isArray(cluster.sprite))
      || data.hardRocks?.some(rock => Array.isArray(rock.sprite)),
    )
    const hasObjectAtlas = Boolean(
      (['portals', 'plates', 'carryBoxes', 'hackBoxes', 'bombBoxes'] as const)
        .some(group => data[group]?.some(item => Boolean(item.sprite))),
    )
    activeCrateAtlas = loadAtlas(crateAtlasCache, `crates/${encodeURIComponent(id)}.webp`, hasCrateAtlas)
    activeRockAtlas = loadAtlas(rockAtlasCache, `rocks/${encodeURIComponent(id)}.webp`, hasRockAtlas)
    activeObjectAtlas = loadAtlas(objectAtlasCache, `objects/${encodeURIComponent(id)}.webp`, hasObjectAtlas)
    loadingScene.value = false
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

/** 按地图真实世界单位计算默认游戏视角缩放（约 52 世界单位高），避免大图默认缩成全图。 */
function recalcBaseScale(): void {
  if (!scene.value) return
  const { width, height } = viewportSize.value
  const fitScale = Math.min(width / SCENE_W, height / SCENE_H)
  if (viewMode.value !== 'game') {
    baseScale.value = fitScale
    return
  }
  const centerPoint = projectGrid(scene.value, props.level.map.width / 2, props.level.map.height / 2)
  const unitPx = Math.max(1, centerPoint.f)
  const gameScale = Math.min(width / (74 * unitPx), height / (52 * unitPx))
  baseScale.value = Math.max(fitScale * 1.15, Math.min(fitScale * 2.8, gameScale))
}

/** 计算当前地图可通行格点在场景层中的包围盒，用于自动聚焦时避免边缘留出大块空白。 */
const sceneContentBounds = computed(() => {
  const current = scene.value
  if (!current) return { minX: 0, maxX: SCENE_W, minY: 0, maxY: SCENE_H }
  const cells = miniCells.value
  if (!cells.length) return { minX: 0, maxX: SCENE_W, minY: 0, maxY: SCENE_H }
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity
  for (const cell of cells) {
    const point = projectGrid(current, cell.x, cell.y)
    if (point.x < minX) minX = point.x
    if (point.x > maxX) maxX = point.x
    if (point.y < minY) minY = point.y
    if (point.y > maxY) maxY = point.y
  }
  return { minX, maxX, minY, maxY }
})

/** 将自动聚焦/跟随时的平移量约束在地图内容留白范围内，减少边缘步骤的大片黑边。 */
function clampCamera(nextTx: number, nextTy: number, scale: number): { x: number; y: number } {
  const { width, height } = viewportSize.value
  const { minX, maxX, minY, maxY } = sceneContentBounds.value
  const padX = 120, topPad = 150, bottomPad = 120
  const left = (minX - padX) * scale
  const right = (maxX + padX) * scale
  const top = (minY - topPad) * scale
  const bottom = (maxY + bottomPad) * scale
  const x = right - left <= width
    ? (width - (left + right)) / 2
    : Math.max(width - right, Math.min(-left, nextTx))
  const y = bottom - top <= height
    ? (height - (top + bottom)) / 2
    : Math.max(height - bottom, Math.min(-top, nextTy))
  return { x, y }
}

/** 重置为默认游戏视角或全图视角；开启跟随时自动聚焦当前步骤目标。 */
function resetView(disableFollow = false): void {
  if (!scene.value) return
  if (disableFollow) follow.value = false
  smoothCamera.value = false
  recalcBaseScale()
  zoom.value = 1
  if (viewMode.value === 'game' && follow.value && focusCurrentAction(false)) return
  const [centerX, centerY] = viewMode.value === 'game' && scene.value.camera?.origin
    ? scene.value.camera.origin
    : [SCENE_W / 2, SCENE_H / 2]
  tx.value = viewportSize.value.width / 2 - baseScale.value * centerX
  ty.value = viewportSize.value.height / 2 - baseScale.value * centerY
}

function setViewMode(mode: 'game' | 'fit'): void {
  viewMode.value = mode
  if (mode === 'fit') {
    resetView(true)
    return
  }
  smoothCamera.value = true
  recalcBaseScale()
  zoom.value = 1
  if (!focusCurrentAction(true)) resetView(false)
}

/** 以屏幕锚点为缩放中心，范围限制为 45% 到 600%；缩放不关闭自动跟随。 */
function zoomBy(factor: number, anchor?: { x: number; y: number }): void {
  smoothCamera.value = false
  const point = anchor || { x: viewportSize.value.width / 2, y: viewportSize.value.height / 2 }
  const nextZoom = Math.max(.45, Math.min(6, zoom.value * factor))
  const ratio = nextZoom / zoom.value
  tx.value = point.x - (point.x - tx.value) * ratio
  ty.value = point.y - (point.y - ty.value) * ratio
  zoom.value = nextZoom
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
  smoothCamera.value = false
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

/** 将指定场景坐标移到视口中心；手动定位时暂停跟随并按需拉近，自动跟随时保留当前舒适缩放。 */
function focusProjectedPoint(
  point: ProjectedPoint,
  minZoom = 1.15,
  options: { keepFollow?: boolean; smooth?: boolean } = {},
): void {
  if (!scene.value) return
  const { keepFollow = false, smooth = true } = options
  if (viewMode.value === 'fit' && !keepFollow) {
    viewMode.value = 'game'
    recalcBaseScale()
    zoom.value = 1
  }
  smoothCamera.value = smooth
  if (!keepFollow && minZoom > zoom.value) zoom.value = Math.min(6, minZoom)
  const scale = baseScale.value * zoom.value
  const clamped = clampCamera(
    viewportSize.value.width / 2 - point.x * scale,
    viewportSize.value.height / 2 - point.y * scale,
    scale,
  )
  tx.value = clamped.x
  ty.value = clamped.y
  if (!keepFollow) follow.value = false
}

/** 将一组投影点形成的包围盒中心移到视口中央，供跟随步骤和聚焦区域使用。 */
function focusProjectedBox(
  points: ProjectedPoint[],
  minZoom = 1,
  options: { keepFollow?: boolean; smooth?: boolean } = {},
): void {
  if (!points.length) return
  const xs = points.map(point => point.x), ys = points.map(point => point.y)
  const center: ProjectedPoint = {
    x: (Math.min(...xs) + Math.max(...xs)) / 2,
    y: (Math.min(...ys) + Math.max(...ys)) / 2,
    f: points.reduce((sum, point) => sum + point.f, 0) / points.length,
  }
  focusProjectedPoint(center, minZoom, options)
}

let lastLevelId = ''
watch(() => props.level.id, async id => {
  if (lastLevelId === id) return
  lastLevelId = id
  selectedId.value = ''
  zoom.value = 1
  await loadScene()
}, { immediate: true })

watch(() => props.state, () => nextTick(renderEffects))
watch(labels, () => nextTick(renderEffects))

watch(() => props.currentStep, () => {
  if (follow.value && viewMode.value === 'game') nextTick(() => focusCurrentAction(true))
})

watch(() => props.visualPositions, positions => {
  if (!follow.value || viewMode.value !== 'game' || !props.animating || !scene.value) return
  const actorId = props.activeActorId && Object.prototype.hasOwnProperty.call(positions, props.activeActorId)
    ? props.activeActorId
    : Object.keys(positions)[0]
  const grid = actorId ? positions[actorId] : null
  if (!grid) return
  const point = projectGrid(scene.value, grid.x, grid.y)
  const scale = baseScale.value * zoom.value
  const target = clampCamera(
    viewportSize.value.width / 2 - point.x * scale,
    viewportSize.value.height / 2 - point.y * scale,
    scale,
  )
  smoothCamera.value = false
  tx.value += (target.x - tx.value) * .16
  ty.value += (target.y - ty.value) * .16
}, { deep: true })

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

/** 地图区域聚焦时支持加减号缩放、0 复位、F 切换自动跟随和 G 切换游戏/全图视角。 */
function onMapKeydown(event: KeyboardEvent): void {
  const target = event.target as HTMLElement | null
  if (target?.closest('input,textarea,select,[contenteditable]')) return
  if (!viewportRef.value?.contains(document.activeElement) && document.activeElement !== document.body) return
  if (event.key === '+' || event.key === '=') zoomBy(1.25)
  else if (event.key === '-') zoomBy(.8)
  else if (event.key === '0') resetView()
  else if (event.key.toLowerCase() === 'f') toggleFollow()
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

/** 优先按对象真实世界坐标投影，缺失时回退到关卡格点；同时返回世界坐标与场景记录。 */
function projectObjectPoint(id: string, fallbackX = 0, fallbackY = 0): { point: ProjectedPoint; world: number[]; object?: SceneObject } | null {
  const current = scene.value
  if (!current) return null
  const object = sceneObjects.value.get(id)
  const world = sceneObjectWorld(current, object, fallbackX, fallbackY)
  return { point: projectWorld(world, current.camera), world, object }
}

function sceneLabelWidth(text: string, fontSize = 15): number {
  return Math.max(30, Array.from(text).reduce((sum, char) => sum + (char.charCodeAt(0) > 255 ? fontSize : fontSize * .62), 0) + 14)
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
      icon: lostSectorAssetUrl(`icons/${iconName}.png`),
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

/** 将标注框对齐到对象真实场景坐标与范围（兼容多格集群左上角坐标、光幕门朝向及带坐标偏移的静态机关）。 */
function projectArea(callout: Callout): { points: ProjectedPoint[]; path: string; center: ProjectedPoint; top: number } {
  const current = scene.value!
  const rawId = (callout.key || '').split(':').pop() || ''
  const sceneObj = rawId ? sceneObjects.value.get(rawId) : undefined
  const map = props.level.map
  let points: ProjectedPoint[] | null = null

  // 1) 异构体群与岩石群：callout.x/y 是左上角格点，按每个实体的真实世界坐标计算精确包围盒。
  const raptureCluster = rawId ? map.raptureClusters.find(item => item.id === rawId) : undefined
  const rockCluster = !raptureCluster && rawId ? map.rockClusters.find(item => item.id === rawId) : undefined
  if (raptureCluster || rockCluster) {
    const fallbackCells = raptureCluster ? raptureCluster.blocks : rockCluster!.cells
    const sceneCells = (raptureCluster ? sceneObj?.blocks : sceneObj?.cells) || []
    const worlds = fallbackCells.map((cell, index) => {
      const matched = sceneCells[index]
      if (matched?.pos && matched.pos.length >= 3) return matched.pos
      return gridToWorld(current, cell.x, cell.y)
    })
    if (worlds.length) {
      const pad = raptureCluster ? 1.55 : 1.15
      const minX = Math.min(...worlds.map(pos => pos[0])) - pad
      const maxX = Math.max(...worlds.map(pos => pos[0])) + pad
      const minZ = Math.min(...worlds.map(pos => pos[2])) - pad
      const maxZ = Math.max(...worlds.map(pos => pos[2])) + pad
      const wy = worlds[0][1] ?? current.ground ?? 0
      points = [
        projectWorld([minX, wy + .08, minZ], current.camera),
        projectWorld([maxX, wy + .08, minZ], current.camera),
        projectWorld([maxX, wy + .08, maxZ], current.camera),
        projectWorld([minX, wy + .08, maxZ], current.camera),
      ]
    }
  }

  // 2) 光幕门：按门真实中心坐标与朝向轴绘制矩形框，与 renderEffects 中的门体完全重合。
  if (!points && rawId) {
    const door = map.doors.find(item => item.id === rawId)
    if (door) {
      const world = sceneObjectWorld(current, sceneObj, door.x, door.y)
      const axis = sceneObj?.axis || (door.orientation === 'horizontal' ? [1, 0, 0] : [0, 0, -1])
      const len = Math.hypot(axis[0] || 0, axis[2] || 0) || 1
      const ax = (axis[0] || 0) / len, az = (axis[2] || 0) / len
      const px = -az, pz = ax
      const halfLen = 2.75, halfThick = 1.15, wy = (world[1] ?? 0) + .08
      const at = (u: number, v: number): ProjectedPoint => projectWorld(
        [world[0] + ax * u + px * v, wy, world[2] + az * u + pz * v],
        current.camera,
      )
      points = [at(-halfLen, -halfThick), at(halfLen, -halfThick), at(halfLen, halfThick), at(-halfLen, halfThick)]
    }
  }

  // 3) 单点静态机关与未移动的可搬运箱：优先对齐 sceneObj.pos，大踏板按真实半径放大框体。
  if (!points) {
    const plate = rawId ? map.plates.find(item => item.id === rawId) : undefined
    const staticItem = plate
      || (rawId ? map.goals.find(item => item.id === rawId) : undefined)
      || (rawId ? map.portals.find(item => item.id === rawId) : undefined)
      || (rawId ? map.terminals.find(item => item.id === rawId) : undefined)
      || (rawId ? map.capacityPads.find(item => item.id === rawId) : undefined)
      || (rawId ? map.hardRocks.find(item => item.id === rawId) : undefined)
    const movableBox = !staticItem && rawId
      ? (map.carryBoxes.find(item => item.id === rawId)
        || map.hackBoxes.find(item => item.id === rawId)
        || map.bombBoxes.find(item => item.id === rawId))
      : undefined
    const useScenePos = Boolean(staticItem) || (Boolean(movableBox) && movableBox!.x === callout.x && movableBox!.y === callout.y)
    const [wx, wy, wz] = useScenePos
      ? sceneObjectWorld(current, sceneObj, callout.x, callout.y)
      : gridToWorld(current, callout.x, callout.y)
    const isLargePlate = Boolean(plate && sceneObj?.large === true)
    const halfX = isLargePlate ? 3.2 : Math.max(1.35, callout.w)
    const halfZ = isLargePlate ? 3.2 : Math.max(1.35, callout.h)
    points = [
      projectWorld([wx - halfX, wy + .08, wz - halfZ], current.camera),
      projectWorld([wx + halfX, wy + .08, wz - halfZ], current.camera),
      projectWorld([wx + halfX, wy + .08, wz + halfZ], current.camera),
      projectWorld([wx - halfX, wy + .08, wz + halfZ], current.camera),
    ]
  }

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
  return props.callouts
    .filter(callout => callout.role !== 'start')
    .map(callout => {
      const projected = projectArea(callout)
      return {
        ...callout, path: projected.path, center: projected.center,
        labelX: projected.center.x, labelY: projected.top - 16, width: sceneLabelWidth(callout.label || callout.key, 15),
      }
    })
})

function isBoxAtInitialPos(family: 'bomb' | 'hack' | 'carry', id: string, fallback: GridPoint): boolean {
  const runtimeMap = family === 'bomb' ? props.state.bombBoxPositions : family === 'hack' ? props.state.hackBoxPositions : props.state.carryBoxPositions
  if (!Object.prototype.hasOwnProperty.call(runtimeMap || {}, id)) return true
  const position = runtimeMap[id]
  return Boolean(position && position.x === fallback.x && position.y === fallback.y)
}

function boxWorld(family: 'bomb' | 'hack' | 'carry', id: string, fallback: GridPoint): number[] | null {
  const current = scene.value
  if (!current) return null
  const runtimeMap = family === 'bomb' ? props.state.bombBoxPositions : family === 'hack' ? props.state.hackBoxPositions : props.state.carryBoxPositions
  if (Object.prototype.hasOwnProperty.call(runtimeMap || {}, id)) {
    const position = runtimeMap[id]
    if (!position) return null
    if (position.x === fallback.x && position.y === fallback.y) {
      return projectObjectPoint(id, fallback.x, fallback.y)?.world || gridToWorld(current, position.x, position.y)
    }
    return gridToWorld(current, position.x, position.y)
  }
  return projectObjectPoint(id, fallback.x, fallback.y)?.world || null
}

function boxProjection(family: 'bomb' | 'hack' | 'carry', id: string, fallback: GridPoint): ProjectedPoint | null {
  const current = scene.value
  if (!current) return null
  const world = boxWorld(family, id, fallback)
  return world ? projectWorld(world, current.camera) : null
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
  for (const box of props.level.map.carryBoxes) if (!boxCarrier(props.state, box.id)) {
    const pos = props.state.carryBoxPositions[box.id] || box
    add(box.id, 'carryBox', pos.x, pos.y, boxProjection('carry', box.id, box), 1.6)
  }
  for (const box of props.level.map.hackBoxes) if (!boxCarrier(props.state, box.id)) {
    const pos = props.state.hackBoxPositions[box.id] || box
    add(box.id, 'hackBox', pos.x, pos.y, boxProjection('hack', box.id, box), 1.6)
  }
  for (const box of props.level.map.bombBoxes) if (!boxCarrier(props.state, box.id)) {
    const pos = props.state.bombBoxPositions[box.id] || box
    add(box.id, 'bombBox', pos.x, pos.y, boxProjection('bomb', box.id, box), 1.6)
  }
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

/** 选中并聚焦一个对象；被搬运中的箱子聚焦到搬运单位，其余缺失命中目标时再回退到静态场景位置。 */
function focusObjectId(id: string, emitSelection = true): boolean {
  const hit = hitTargets.value.find(item => item.id === id)
  if (hit) {
    if (emitSelection) selectObject(hit.id, hit.kind, hit.gridX, hit.gridY)
    focusProjectedPoint({ x: hit.x, y: hit.y, f: hit.f }, 1.15)
    return true
  }
  const carrierId = boxCarrier(props.state, id)
  if (carrierId) {
    const carrier = actorViews.value.find(item => item.id === carrierId)
    if (carrier) {
      if (emitSelection) selectObject(carrier.id, 'actor', carrier.gridX, carrier.gridY)
      focusProjectedPoint({ x: carrier.projected.x, y: carrier.projected.y - carrier.lift, f: carrier.projected.f }, 1.15)
      return true
    }
  }
  const definition = resolveDefinition(id)
  if (!definition) return false
  const projection = projectObjectPoint(id, definition.gridX, definition.gridY)?.point
  if (!projection) return false
  if (emitSelection) selectObject(id, definition.kind, definition.gridX, definition.gridY)
  focusProjectedPoint(projection, 1.15)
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
  focusProjectedPoint(callout.center, 1.05)
}

/** 聚焦指定实际角色并同步通知播放器打开对象检查器。 */
function focusActor(actorId: string): void {
  const actor = actorViews.value.find(item => item.id === actorId)
  if (!actor) return
  selectObject(actor.id, 'actor', actor.gridX, actor.gridY)
  focusProjectedPoint({ x: actor.projected.x, y: actor.projected.y - actor.lift, f: actor.projected.f }, 1.15)
}

/** 将当前步骤的活动路线、目标或当前行动单位移到视口中央，供自动跟随与初始定位使用。 */
function focusCurrentAction(smooth = true): boolean {
  const solidRoutePoints = routeViews.value.filter(route => !route.dashed).flatMap(route => route.points)
  const targetPoints = calloutViews.value.map(item => item.center)
  const focusPoints = [...solidRoutePoints, ...targetPoints]
  if (focusPoints.length) {
    focusProjectedBox(focusPoints, 1, { keepFollow: true, smooth })
    return true
  }
  const allRoutePoints = routeViews.value.flatMap(route => route.points)
  if (allRoutePoints.length) {
    focusProjectedBox(allRoutePoints, 1, { keepFollow: true, smooth })
    return true
  }
  const activeActor = actorViews.value.find(actor => actor.id === props.activeActorId) || visibleActors.value[0]
  if (activeActor) {
    focusProjectedPoint(activeActor.projected, 1, { keepFollow: true, smooth })
    return true
  }
  return false
}

function toggleFollow(): void {
  follow.value = !follow.value
  if (!follow.value) return
  if (viewMode.value !== 'game') {
    viewMode.value = 'game'
    recalcBaseScale()
    zoom.value = 1
  }
  focusCurrentAction(true)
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

function normalizeSpriteColor(raw?: string): string {
  if (!raw) return 'plain'
  if (raw === 'violet') return 'purple'
  if (raw === 'indigo') return 'cyan'
  return (PLATE_SPRITE_COLORS as readonly string[]).includes(raw) ? raw : 'plain'
}

/** 根据踏板尺寸、类型、实时颜色与踩踏状态选择对应的 3D 贴图名。 */
function plateSpriteName(
  plate: LevelDefinition['map']['plates'][number],
  large: boolean,
  sceneKind: string,
  active: boolean,
  broken: boolean,
): string {
  const stateKey = active && !broken ? 'on' : 'off'
  let colorKey = 'plain'
  if (plate.kind === 'toggleColor') {
    colorKey = normalizeSpriteColor(props.state.colorStates[plate.id] ?? plate.initialColor)
  } else if (plate.timed?.color) {
    colorKey = normalizeSpriteColor(plate.timed.color)
  } else if (large && sceneKind === 'hold') {
    colorKey = 'down'
  }
  return `${large ? 'lbtn' : 'btn'}_${colorKey}_${stateKey}`
}

/** 从按关卡真 3D 预渲染图集中绘制单个状态裁片，失败返回 false 以便回退到通用精灵。 */
function drawAtlasSprite(
  ctx: CanvasRenderingContext2D,
  atlas: HTMLImageElement | null,
  sprite: SceneObject['sprite'],
  stateKey?: string,
  shadow = false,
): boolean {
  if (!atlas?.complete || !atlas.naturalWidth || !sprite) return false
  const rect = Array.isArray(sprite) ? sprite : (stateKey ? sprite[stateKey] : undefined)
  if (!Array.isArray(rect) || rect.length !== 6) return false
  const [sx, sy, sw, sh, dx, dy] = rect
  if (!shadow) {
    ctx.drawImage(atlas, sx, sy, sw, sh, dx, dy, sw, sh)
    return true
  }
  ctx.save()
  ctx.shadowColor = 'rgba(0, 0, 0, 0.26)'
  ctx.shadowOffsetX = 0
  ctx.shadowOffsetY = 6
  ctx.shadowBlur = 8
  ctx.drawImage(atlas, sx, sy, sw, sh, dx, dy, sw, sh)
  ctx.restore()
  return true
}

function canvasSprite(
  ctx: CanvasRenderingContext2D,
  name: string,
  point: ProjectedPoint,
  worldUnits: number,
  options?: { shadow?: boolean },
): void {
  const image = iconImages[name]
  if (!image?.complete || !image.naturalWidth) return
  const drawSize = worldUnits * point.f
  if (!options?.shadow) {
    ctx.drawImage(image, point.x - drawSize * .5, point.y - drawSize * .62, drawSize, drawSize)
    return
  }
  ctx.save()
  ctx.shadowColor = 'rgba(0, 0, 0, 0.28)'
  ctx.shadowOffsetX = 0
  ctx.shadowOffsetY = Math.max(2, point.f * .42)
  ctx.shadowBlur = Math.max(3, point.f * .55)
  ctx.drawImage(image, point.x - drawSize * .5, point.y - drawSize * .62, drawSize, drawSize)
  ctx.restore()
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

/** 绘制未破坏的岩石群与硬岩；优先使用按关卡真实 3D 相机与地形 Z-buffer 预渲染的岩石图集，破坏后不绘制以露出底图。 */
function renderRocks(ctx: CanvasRenderingContext2D, current: SceneDefinition): void {
  const broken = new Set(props.state.rocksBroken)
  const snapRot = (raw?: number): number => (((Math.round(Number(raw ?? 0) / 90) * 90) % 360) + 360) % 360
  for (const cluster of props.level.map.rockClusters) {
    if (broken.has(cluster.id)) continue
    const sceneRock = sceneObjects.value.get(cluster.id)
    if (drawAtlasSprite(ctx, activeRockAtlas, sceneRock?.sprite, undefined, true)) continue
    const realCells = (sceneRock?.cells || []) as Array<{ pos?: number[]; x?: number; y?: number; rot?: number }>
    cluster.cells.forEach((cell, index) => {
      const matched = realCells[index]
      const world = matched?.pos?.length ? matched.pos : gridToWorld(current, cell.x, cell.y)
      const projected = projectWorld(world, current.camera)
      canvasSprite(ctx, `rock_${snapRot(matched?.rot)}`, projected, 5, { shadow: true })
    })
  }
  for (const rock of props.level.map.hardRocks) {
    if (broken.has(rock.id)) continue
    const resolved = projectObjectPoint(rock.id, rock.x, rock.y)
    if (!resolved) continue
    if (drawAtlasSprite(ctx, activeRockAtlas, resolved.object?.sprite, undefined, true)) continue
    canvasSprite(ctx, `hard_rock_${snapRot(resolved.object?.rot)}`, resolved.point, 8, { shadow: true })
  }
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
  renderRocks(ctx, current)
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
    const color = COLORS[door.timedColor || door.kind] || COLORS.plain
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

  // 踏板：按尺寸、真实配色与按下/未按下状态绘制 3D 踏板贴图，并叠加人数需求与压板图标贴花。
  for (const plate of props.level.map.plates) {
    const scenePlate = sceneObjects.value.get(plate.id)
    const world = sceneObjectWorld(current, scenePlate, plate.x, plate.y)
    const projected = project(world)
    const large = scenePlate?.large === true
    const sceneKind = String(scenePlate?.kind || plate.kind)
    const active = isPlateActive(props.level, props.state, plate)
    const broken = isPlateBroken(props.state, plate)
    const sprite = plateSpriteName(plate, large, sceneKind, active, broken)
    const stateKey = active && !broken ? 'on' : 'off'
    const plateStateKey = plate.kind === 'toggleColor'
      ? `${normalizeSpriteColor(props.state.colorStates[plate.id] ?? plate.initialColor)}_${stateKey}`
      : stateKey
    ctx.save()
    if (broken) ctx.globalAlpha = .58
    if (!drawAtlasSprite(ctx, activeObjectAtlas, scenePlate?.sprite, plateStateKey, false)) {
      canvasSprite(ctx, sprite, projected, large ? 10 : 5)
    }
    ctx.restore()

    const color = active
      ? '#65ffe2'
      : plate.kind === 'toggleColor'
        ? COLORS[props.state.colorStates[plate.id] ?? plate.initialColor ?? 'white'] || '#baf5ff'
        : plate.timed?.color ? COLORS[plate.timed.color] || '#baf5ff' : '#fffef4'
    const radius = projected.f * (large ? 2.12 : 1.05)
    const center = { x: projected.x, y: projected.y - .2 * projected.f }
    canvasGlow(ctx, projected.x, projected.y, radius * 2.1, color, active ? .32 : .18)
    ctx.save()
    ctx.shadowColor = color
    ctx.shadowBlur = 10
    const hasDecal = sceneKind === 'hold' || sceneKind === 'timed' || sceneKind === 'assist' || Boolean(plate.timed)
    if (!large) canvasRing(ctx, center, radius, color, hasDecal ? null : `${color}38`, Math.max(1.4, projected.f * .11))
    else if (active) canvasRing(ctx, center, radius * 1.28, color, `${color}38`, 3)
    if (plate.requiredMembers || broken) {
      canvasLabel(ctx, projected.x, projected.y + radius * .92, broken ? '×' : String(plate.requiredMembers), broken ? '#ff8c99' : color, 17)
    }
    ctx.restore()

    const icon = sceneKind === 'assist' ? PLATE_ICONS.assist
      : plate.timed || sceneKind === 'timed' ? PLATE_ICONS.timed
        : sceneKind === 'hold' ? PLATE_ICONS.hold : ''
    if (icon && !(large && sceneKind === 'hold')) {
      const y = world[1] + (large ? (active ? .4 : .53) : (active ? .14 : .25))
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

  // 成对电梯按开闭状态切换真实 3D 贴图（入口开启、出口关闭），双向传送门保持开启。
  for (const portal of props.level.map.portals) {
    const resolved = projectObjectPoint(portal.id, portal.x, portal.y)
    if (!resolved) continue
    const projected = resolved.point
    const info = portalStateInfo(props.level, props.state, portal.id)
    const isOpen = !info || info.portalType === 0 || info.role === 'both' || info.role === 'entry'
    const center = { x: projected.x, y: projected.y - projected.f * .42 }
    const color = !info || info.portalType !== 1
      ? (info?.portalType === 2 && info.role === 'exit' ? '#b58cff' : '#29adff')
      : (isOpen ? '#61ffe0' : '#ffbe6b')
    if (!drawAtlasSprite(ctx, activeObjectAtlas, resolved.object?.sprite, isOpen ? 'open' : 'close', !isOpen)) {
      canvasSprite(ctx, isOpen ? 'portal_open' : 'portal_close', projected, 8, { shadow: !isOpen })
    }
    canvasGlow(ctx, center.x, center.y, projected.f * (isOpen ? 2.1 : 1.7), color, isOpen ? .14 : .08)
  }

  // 目标箱优先使用按关卡真实 3D 透视相机与地形 Z-buffer 预渲染的关/开图集，彻底消除浮层感与前墙穿帮。
  for (const goal of props.level.map.goals) {
    const resolved = projectObjectPoint(goal.id, goal.x, goal.y)
    if (!resolved) continue
    const projected = resolved.point
    const collected = props.state.boxesCollected.includes(goal.id)
    const finalBox = goal.kind === 'final'
    const center = { x: projected.x, y: projected.y - projected.f * .28 }
    if (!collected) {
      canvasGlow(ctx, center.x, center.y, projected.f * 2.1, finalBox ? '#ffae48' : '#e8fbff', finalBox ? .24 : .12)
    } else {
      canvasGlow(ctx, center.x, center.y, projected.f * 2.1, '#65ffd2', .2)
    }
    if (!drawAtlasSprite(ctx, activeCrateAtlas, resolved.object?.sprite, collected ? 'open' : 'close', true)) {
      const rawRot = Number(resolved.object?.rot ?? 0)
      const rot = (((Math.round(rawRot / 90) * 90) % 360) + 360) % 360
      const spriteName = finalBox
        ? (collected ? `crate_final_open_${rot}` : `crate_final_close_${rot}`)
        : (collected ? `crate_normal_open_${rot}` : `crate_normal_close_${rot}`)
      canvasSprite(ctx, spriteName, projected, 6, { shadow: true })
    }
  }

  // 可搬运箱、黑客箱（含普通/定时与充能展开态）与炸弹（含激活警告与引爆消失）随步骤动态绘制；位于初始位置时优先使用真 3D 图集。
  for (const box of props.level.map.carryBoxes) {
    if (boxCarrier(props.state, box.id)) continue
    const world = boxWorld('carry', box.id, box)
    if (!world) continue
    const sceneBox = sceneObjects.value.get(box.id)
    if (isBoxAtInitialPos('carry', box.id, box) && drawAtlasSprite(ctx, activeObjectAtlas, sceneBox?.sprite, 'idle', true)) continue
    canvasSprite(ctx, 'carry_box', project(world), 5, { shadow: true })
  }

  for (const box of props.level.map.hackBoxes) {
    if (boxCarrier(props.state, box.id)) continue
    const world = boxWorld('hack', box.id, box)
    if (!world) continue
    const projected = project(world)
    const sceneBox = sceneObjects.value.get(box.id)
    const timed = sceneBox?.timed === true
    const charged = props.state.hackBoxesCharged.includes(box.id)
    if (charged) {
      canvasGlow(ctx, projected.x, projected.y - projected.f * .45, projected.f * 2.3, '#5effd8', .32)
    }
    if (!charged && isBoxAtInitialPos('hack', box.id, box) && drawAtlasSprite(ctx, activeObjectAtlas, sceneBox?.sprite, 'idle', true)) continue
    const spriteName = timed
      ? (charged ? 'hack_timed_open' : 'hack_timed_idle')
      : (charged ? 'hack_normal_open' : 'hack_normal_idle')
    canvasSprite(ctx, spriteName, projected, 5, { shadow: true })
  }

  for (const box of props.level.map.bombBoxes) {
    if (boxCarrier(props.state, box.id)) continue
    const world = boxWorld('bomb', box.id, box)
    if (!world) continue
    const projected = project(world)
    const sceneBox = sceneObjects.value.get(box.id)
    const armed = props.state.bombBoxesArmed.includes(box.id)
    if (armed) {
      canvasRing(
        ctx,
        { x: projected.x, y: projected.y - projected.f * .1 },
        projected.f * 1.15,
        '#ff6d4d',
        '#ff523338',
        Math.max(2, projected.f * .12),
      )
      canvasGlow(ctx, projected.x, projected.y - projected.f * .45, projected.f * 2.4, '#ff5e3a', .42)
    }
    if (!armed && isBoxAtInitialPos('bomb', box.id, box) && drawAtlasSprite(ctx, activeObjectAtlas, sceneBox?.sprite, 'idle', true)) continue
    canvasSprite(ctx, armed ? 'bomb_on' : 'bomb_idle', projected, 5, { shadow: true })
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
    canvasLabel(ctx, projected.x, projected.y + radius * .9, String(pad.members), active ? '#a8ffeb' : '#8feaff', 17)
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
    canvasGlow(ctx, button.x, button.y, button.f * 2.2, color, present ? .35 : .16)
    canvasRing(ctx, { x: button.x, y: button.y }, button.f * 1.15, color, present ? `${color}44` : null, Math.max(1.8, button.f * .11))
  }

  // 终端：旋转桥按累计转数重算桥板，骰子终端还原骰面、编号格与六面体。
  for (const terminal of props.level.map.terminals) {
    const projected = projectObjectPoint(terminal.id, terminal.x, terminal.y)?.point
    const color = terminal.dice ? '#8edbff' : '#66d7ff'
    if (terminal.rotate && Array.isArray(terminal.rotate.bridges)) {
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
          canvasLabel(ctx, point.x, point.y, String(tile.order), '#effcff', 16)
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
      if (turns) canvasLabel(ctx, projected.x, projected.y + radius * .75, `${turns * 90}°`, '#a5f7ff', 16)
    }
  }

  // 异构体群：使用游戏原版 3D SD 莱彻贴图（区分普通/Boss）替代占位图标，击败后仅保留淡绿清除微光。
  for (const cluster of props.level.map.raptureClusters) {
    const points = cellsProjection(cluster.id, cluster.blocks)
    const defeated = props.state.defeatedRaptures.includes(cluster.id)
    const sceneBlocks = sceneObjects.value.get(cluster.id)?.blocks || []
    points.forEach((point, index) => {
      if (defeated) {
        canvasGlow(ctx, point.x, point.y, point.f * 1.7, '#62ffd0', .15)
        return
      }
      const isBoss = sceneBlocks[index]?.boss === true
      const ringColor = isBoss ? '#ff5547' : '#e84855'
      canvasGlow(ctx, point.x, point.y, point.f * (isBoss ? 2.1 : 1.7), ringColor, isBoss ? .32 : .22)
      canvasRing(
        ctx,
        { x: point.x, y: point.y + point.f * .04 },
        point.f * (isBoss ? 1.02 : .84),
        `${ringColor}d8`,
        isBoss ? '#61141966' : '#3a10164a',
        Math.max(1.5, point.f * (isBoss ? .11 : .08)),
      )
      canvasSprite(ctx, isBoss ? 'rapture_boss' : 'rapture_normal', point, 4, { shadow: true })
    })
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
      <button
        class="ls-map-tool follow-toggle" :class="{ active: follow }" type="button"
        title="视角自动跟随当前步骤 (F)" :aria-pressed="follow" @click="toggleFollow"
      ><i class="follow-dot" aria-hidden="true"></i><span>自动跟随</span></button>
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

    <div v-else class="ls-scene-world" :class="{ smooth: smoothCamera && !dragging && !animating }" :style="worldStyle">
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
            <g v-if="route.label" class="scene-route-label" :transform="`translate(${route.end.x + 18},${route.end.y - 16})`">
              <rect x="-12" y="-12" width="24" height="24" rx="8" /><text y="1">{{ route.label }}</text>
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
              <rect :x="-callout.width / 2" y="-11" :width="callout.width" height="22" rx="8" />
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
            <rect :x="-sceneLabelWidth(hit.id, 14) / 2" y="-10.5" :width="sceneLabelWidth(hit.id, 14)" height="21" rx="8" />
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
            <g v-if="labels || actor.active || actor.selected" class="scene-actor-name" :transform="`translate(${actor.projected.x},${actor.projected.y + actor.projected.f * 1.02})`">
              <rect :x="-sceneLabelWidth(actor.name, 15) / 2" y="-11" :width="sceneLabelWidth(actor.name, 15)" height="22" rx="8" />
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
.ls-scene-world.smooth { transition: transform .3s cubic-bezier(.22, 1, .36, 1); }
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
.ls-map-tool.follow-toggle { gap: 6px; padding: 0 10px; font-size: 11px; font-weight: 600; }
.ls-map-tool.follow-toggle .follow-dot { width: 7px; height: 7px; border-radius: 50%; background: rgba(159,192,203,.5); transition: background .18s, box-shadow .18s; }
.ls-map-tool.follow-toggle.active .follow-dot { background: #5cf2be; box-shadow: 0 0 8px rgba(92,242,190,.9); }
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
.scene-route-label rect { fill: #061922; stroke: #69d6ed; stroke-width: 2; }
.scene-route-label text { fill: #e9fcff; font-size: 15px; font-weight: 800; text-anchor: middle; dominant-baseline: middle; }

.scene-callout { pointer-events: all; cursor: pointer; }
.scene-callout-frame { fill: rgba(255,255,255,.015); stroke-width: 3.5; stroke-linejoin: round; pointer-events: none; }
.scene-callout-halo { fill: none; stroke-width: 14; stroke-linejoin: round; opacity: .16; pointer-events: none; }
.scene-callout.start .scene-callout-frame, .scene-callout.start .scene-callout-halo { stroke: #79eeaa; }
.scene-callout.target .scene-callout-frame, .scene-callout.target .scene-callout-halo { stroke: #ffd16f; }
.scene-callout.target .scene-callout-frame { fill: rgba(255,196,90,.11); stroke-width: 4.5; animation: scene-target-pulse 1.4s ease-in-out infinite alternate; }
.scene-callout.via .scene-callout-frame, .scene-callout.via .scene-callout-halo { stroke: #6dddf4; }
.scene-callout.exit .scene-callout-frame, .scene-callout.exit .scene-callout-halo { stroke: #bd9cff; }
.scene-callout-tag { pointer-events: none; }
.scene-callout-tag rect { fill: rgba(4,18,26,.92); stroke: #6dd9ec; stroke-width: 1.8; }
.scene-callout-tag text { fill: #f1fdff; font-size: 15px; font-weight: 750; text-anchor: middle; dominant-baseline: middle; }
.scene-callout.start .scene-callout-tag rect { stroke: #79eeaa; }
.scene-callout.target .scene-callout-tag rect { fill: #3c2b10; stroke: #ffd16f; }
.scene-callout.target .scene-callout-tag text { fill: #fff0c4; }
.scene-callout.exit .scene-callout-tag rect { stroke: #bd9cff; }

.scene-hit { cursor: pointer; }
.scene-hit circle { fill: rgba(0,0,0,.001); stroke: none; pointer-events: all; }
.scene-object-labels { pointer-events: none; }
.scene-object-labels rect { fill: rgba(4,18,26,.9); stroke: rgba(132,185,201,.58); stroke-width: 1.6; }
.scene-object-labels text { fill: #effcff; font-size: 14px; font-weight: 700; text-anchor: middle; dominant-baseline: middle; }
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
.scene-actor-name rect { fill: rgba(4,18,26,.9); stroke: rgba(126,190,207,.58); stroke-width: 1.6; }
.scene-actor-name text { fill: #f2fdff; font-size: 15px; font-weight: 650; text-anchor: middle; dominant-baseline: middle; }
.scene-actor.active .scene-actor-name rect, .scene-actor.selected .scene-actor-name rect { stroke: #9cf3ff; stroke-width: 2.2; }

@keyframes scene-route-flow { to { stroke-dashoffset: -43; } }
@keyframes scene-target-pulse { from { opacity: .64; } to { opacity: 1; } }
@keyframes scene-spin { to { transform: rotate(360deg); } }
@media (max-width: 1260px) { .ls-map-tool.text > span:not(.app-icon) { display: none; } .ls-map-tool.text { padding: 0 8px; } .ls-map-toolbar { flex-wrap: wrap; } .ls-map-legend { grid-template-columns: repeat(2, auto); } }
@media (prefers-reduced-motion: reduce) { .scene-route-line.animated, .scene-callout.target .scene-callout-frame, .actor-active-ring, .scene-selection-ring, .ls-map-spinner { animation: none !important; } }
</style>
