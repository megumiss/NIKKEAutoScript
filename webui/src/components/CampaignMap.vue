<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { t } from '../i18n'
import CampaignMarker from './CampaignMarker.vue'

export type Point = [number, number]
export type Enemy = { kind: 'normal' | 'ex' | 'boss'; position: Point }
export type RememberedEnemy = { id: string; kind: 'normal' | 'ex' | 'boss' | null; position: Point; status: 'pending' | 'engaged'; visible?: boolean }
export type Block = { id: string; point: Point; segment: [Point, Point] }
export type RouteSegmentData = { kind: 'walk' | 'portal'; points: Point[]; portal_id?: string }
export type RoutePath = { target_id: string; points: Point[]; segments?: RouteSegmentData[]; distance: number; uses_portal?: boolean }
export type PlannedRoutes = { execution?: RoutePath; destination?: RoutePath }
export type ChapterRouteStep = {
  order: number
  zone: number
  kind: 'stage' | 'trigger'
  id: string
  label: string
  category: string
  position: Point
  status: 'done' | 'current' | 'pending'
  segments: RouteSegmentData[]
}
export type ChapterRouteData = { zone_count: number; steps: ChapterRouteStep[] }
export type Goal = { kind: string; id: string; position: Point; reason_text?: string; enemy_kind?: 'normal' | 'boss' | null }
export type FacilityPoint = { id: string; label: string; category: 'ground_mechanism' | 'ground_elevator'; position: Point }
export type ElevatorTransfer = { id: string; entry: Point; exit: Point; directed: boolean; status?: 'active' | 'locked' }
export type MechanismState = 'on' | 'unknown'
export type ChapterFacilities = { points: FacilityPoint[]; transfers: ElevatorTransfer[] }
export type CollectibleStatus = 'uncollected' | 'confirmed' | 'likely_collected' | 'blocked_ex' | 'unreachable'
export type CollectiblePin = {
  id: string
  index?: number
  label: string
  position: Point
  status: CollectibleStatus
  reason?: string
  near_ex?: boolean
  off_mesh?: boolean
}

type Chevron = { x: number; y: number; angle: number }
type RenderedWalkSegment = {
  kind: 'walk'
  d: string
  chevrons: Chevron[]
  endArrow: Chevron | null
}
type RenderedPortalSegment = {
  kind: 'portal'
  d: string
  entry: Point
  exit: Point
  mid: Point
  angle: number
  portalId?: string
}
type RenderedRoute = {
  kind: 'execution' | 'destination'
  targetId: string
  distance: number
  usesPortal: boolean
  segments: Array<RenderedWalkSegment | RenderedPortalSegment>
}

const props = withDefaults(defineProps<{
  image: string; size: Point; squad?: Point | null; enemies: Enemy[]
  remembered?: RememberedEnemy[]
  blocks?: Block[]
  goal?: Goal | null
  routeGoal?: Goal | null
  routes?: PlannedRoutes
  chapterRoute?: ChapterRouteData | null
  facilities?: ChapterFacilities | null
  mechanismStates?: Record<string, MechanismState>
  collectibles?: CollectiblePin[]
  selectedCollectibleId?: string | null
  interactive?: boolean
  label: string
}>(), {
  remembered: () => [],
  blocks: () => [],
  goal: null,
  routeGoal: null,
  routes: () => ({}),
  chapterRoute: null,
  facilities: null,
  mechanismStates: () => ({}),
  collectibles: () => [],
  selectedCollectibleId: null,
  interactive: false,
})

const emit = defineEmits<{ error: []; selectCollectible: [id: string] }>()

const svgRef = ref<SVGSVGElement | null>(null)
const showChapterRoute = ref(true)
const viewZoom = ref(1)
const panX = ref(0)
const panY = ref(0)
const dragging = ref(false)
let dragOrigin: { clientX: number; clientY: number; panX: number; panY: number; pointerId: number } | null = null

const MIN_ZOOM = 1
const MAX_ZOOM = 6

function isValidPoint(point: unknown): point is Point {
  return Array.isArray(point) && point.length === 2 && Number.isFinite(point[0]) && Number.isFinite(point[1])
}

function clampView(nextZoom: number, nextX: number, nextY: number) {
  const z = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, nextZoom))
  const w = props.size[0]
  const h = props.size[1]
  const vbW = w / z
  const vbH = h / z
  viewZoom.value = z
  panX.value = Math.min(Math.max(0, nextX), Math.max(0, w - vbW))
  panY.value = Math.min(Math.max(0, nextY), Math.max(0, h - vbH))
}

function resetView() {
  viewZoom.value = 1
  panX.value = 0
  panY.value = 0
}

function zoomBy(factor: number, anchor?: Point) {
  if (!props.interactive) return
  const oldZ = viewZoom.value
  const nextZ = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, oldZ * factor))
  if (Math.abs(nextZ - oldZ) < 1e-4) return
  const w = props.size[0]
  const h = props.size[1]
  const oldW = w / oldZ
  const oldH = h / oldZ
  const newW = w / nextZ
  const newH = h / nextZ
  const ax = anchor ? anchor[0] : panX.value + oldW / 2
  const ay = anchor ? anchor[1] : panY.value + oldH / 2
  const rx = (ax - panX.value) / oldW
  const ry = (ay - panY.value) / oldH
  clampView(nextZ, ax - rx * newW, ay - ry * newH)
}

/** 围绕小队与当前执行路线自动计算合适视野，便于在超宽/双岛章节清晰查看局部路径。 */
function focusSquad() {
  if (!props.interactive) return
  const pts: Point[] = []
  if (isValidPoint(props.squad)) pts.push(props.squad)
  if (props.goal && isValidPoint(props.goal.position)) pts.push(props.goal.position)
  const activeRoute = props.routes.execution ?? props.routes.destination
  if (activeRoute) {
    for (const seg of normalizeSegments(activeRoute)) {
      if (seg.kind === 'walk') {
        for (const pt of seg.points) pts.push(pt)
      }
    }
  }
  if (!pts.length) {
    resetView()
    return
  }
  let minX = pts[0][0], maxX = pts[0][0], minY = pts[0][1], maxY = pts[0][1]
  for (const [x, y] of pts) {
    if (x < minX) minX = x
    if (x > maxX) maxX = x
    if (y < minY) minY = y
    if (y > maxY) maxY = y
  }
  const w = props.size[0]
  const h = props.size[1]
  const pad = Math.max(w, h) * 0.11
  const spanX = Math.max(maxX - minX + pad * 2, w * 0.22)
  const spanY = Math.max(maxY - minY + pad * 2, h * 0.22)
  const targetZ = Math.min(5.2, Math.max(1.5, Math.min(w / spanX, h / spanY)))
  const cx = (minX + maxX) / 2
  const cy = (minY + maxY) / 2
  clampView(targetZ, cx - w / targetZ / 2, cy - h / targetZ / 2)
}

function clientToSvgPoint(event: MouseEvent | WheelEvent): Point | null {
  const el = svgRef.value
  if (!el) return null
  const rect = el.getBoundingClientRect()
  if (rect.width <= 0 || rect.height <= 0) return null
  const vbW = props.size[0] / viewZoom.value
  const vbH = props.size[1] / viewZoom.value
  const scale = Math.min(rect.width / vbW, rect.height / vbH)
  const drawW = vbW * scale
  const drawH = vbH * scale
  const offsetX = rect.left + (rect.width - drawW) / 2
  const offsetY = rect.top + (rect.height - drawH) / 2
  const sx = panX.value + (event.clientX - offsetX) / scale
  const sy = panY.value + (event.clientY - offsetY) / scale
  return [sx, sy]
}

function onWheel(event: WheelEvent) {
  if (!props.interactive) return
  event.preventDefault()
  const anchor = clientToSvgPoint(event) ?? undefined
  zoomBy(event.deltaY < 0 ? 1.24 : 1 / 1.24, anchor)
}

function onPointerDown(event: PointerEvent) {
  if (!props.interactive || event.button !== 0 || viewZoom.value <= 1.001) return
  const el = svgRef.value
  if (!el) return
  el.setPointerCapture(event.pointerId)
  dragging.value = true
  dragOrigin = { clientX: event.clientX, clientY: event.clientY, panX: panX.value, panY: panY.value, pointerId: event.pointerId }
}

function onPointerMove(event: PointerEvent) {
  if (!dragging.value || !dragOrigin || !svgRef.value) return
  const rect = svgRef.value.getBoundingClientRect()
  if (rect.width <= 0 || rect.height <= 0) return
  const vbW = props.size[0] / viewZoom.value
  const vbH = props.size[1] / viewZoom.value
  const scale = Math.min(rect.width / vbW, rect.height / vbH)
  const dx = (event.clientX - dragOrigin.clientX) / scale
  const dy = (event.clientY - dragOrigin.clientY) / scale
  clampView(viewZoom.value, dragOrigin.panX - dx, dragOrigin.panY - dy)
}

function onPointerUp(event: PointerEvent) {
  if (!dragOrigin) return
  if (svgRef.value?.hasPointerCapture(event.pointerId)) {
    svgRef.value.releasePointerCapture(event.pointerId)
  }
  dragging.value = false
  dragOrigin = null
}

watch(() => props.image, () => resetView())

const viewBoxStr = computed(() => {
  const vbW = props.size[0] / viewZoom.value
  const vbH = props.size[1] / viewZoom.value
  return `${panX.value.toFixed(1)} ${panY.value.toFixed(1)} ${vbW.toFixed(1)} ${vbH.toFixed(1)}`
})

/** 按画布长边与当前缩放比自适配标记尺寸，避免竖图过小或放大后符号互相遮挡。 */
const marker = computed(() => {
  const base = Math.max(props.size[0], props.size[1]) * 0.0115
  return base / Math.pow(viewZoom.value, 0.58)
})

function normalizeSegments(route: RoutePath): RouteSegmentData[] {
  if (Array.isArray(route.segments) && route.segments.length) {
    return route.segments.filter(seg => Array.isArray(seg.points) && seg.points.length >= 2 && seg.points.every(isValidPoint))
  }
  if (Array.isArray(route.points) && route.points.length >= 2 && route.points.every(isValidPoint)) {
    return [{ kind: 'walk', points: route.points }]
  }
  return []
}

/** 用有界二次贝塞尔圆角平滑折线拐点：直段保持绝对贴路，拐角严格落在凸包内不越出道路边缘。 */
function buildSmoothWalkPath(points: Point[], filletRadius: number): string {
  if (points.length < 2) return ''
  if (points.length === 2 || filletRadius <= 0.5) {
    return points.map((p, idx) => `${idx === 0 ? 'M' : 'L'} ${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(' ')
  }
  const cmds: string[] = [`M ${points[0][0].toFixed(1)} ${points[0][1].toFixed(1)}`]
  for (let i = 1; i < points.length - 1; i++) {
    const prev = points[i - 1]
    const cur = points[i]
    const next = points[i + 1]
    const dx1 = cur[0] - prev[0]
    const dy1 = cur[1] - prev[1]
    const dx2 = next[0] - cur[0]
    const dy2 = next[1] - cur[1]
    const len1 = Math.hypot(dx1, dy1)
    const len2 = Math.hypot(dx2, dy2)
    if (len1 < 1e-3 || len2 < 1e-3) continue
    const ux1 = dx1 / len1, uy1 = dy1 / len1
    const ux2 = dx2 / len2, uy2 = dy2 / len2
    const dot = ux1 * ux2 + uy1 * uy2
    const r = Math.min(filletRadius, len1 * 0.36, len2 * 0.36)
    if (dot > 0.994 || r < 0.8) {
      cmds.push(`L ${cur[0].toFixed(1)} ${cur[1].toFixed(1)}`)
    } else {
      const bx = cur[0] - ux1 * r
      const by = cur[1] - uy1 * r
      const ax = cur[0] + ux2 * r
      const ay = cur[1] + uy2 * r
      cmds.push(`L ${bx.toFixed(1)} ${by.toFixed(1)} Q ${cur[0].toFixed(1)} ${cur[1].toFixed(1)} ${ax.toFixed(1)} ${ay.toFixed(1)}`)
    }
  }
  const last = points[points.length - 1]
  cmds.push(`L ${last[0].toFixed(1)} ${last[1].toFixed(1)}`)
  return cmds.join(' ')
}

/** 将传送门/电梯跳转绘制为带弧度的二次贝塞尔连接线，避免与步行直线混淆。 */
function buildPortalArc(entry: Point, exit: Point): { d: string; mid: Point; angle: number } {
  const dx = exit[0] - entry[0]
  const dy = exit[1] - entry[1]
  const dist = Math.hypot(dx, dy)
  const angle = Math.atan2(dy, dx) * 180 / Math.PI
  if (dist < 1e-3) {
    return { d: `M ${entry[0].toFixed(1)} ${entry[1].toFixed(1)} L ${exit[0].toFixed(1)} ${exit[1].toFixed(1)}`, mid: entry, angle }
  }
  const mx = (entry[0] + exit[0]) / 2
  const my = (entry[1] + exit[1]) / 2
  const bend = Math.min(88, Math.max(16, dist * 0.16))
  // 统一法向偏向使跨岛长距离传送弧线清晰舒展
  const nx = -dy / dist
  const ny = dx / dist
  const cx = mx + nx * bend
  const cy = my + ny * bend
  const midX = 0.25 * entry[0] + 0.5 * cx + 0.25 * exit[0]
  const midY = 0.25 * entry[1] + 0.5 * cy + 0.25 * exit[1]
  return {
    d: `M ${entry[0].toFixed(1)} ${entry[1].toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${exit[0].toFixed(1)} ${exit[1].toFixed(1)}`,
    mid: [midX, midY],
    angle,
  }
}

/** 沿步行折线按弧长均匀采样方向箭头，自动避开起止端标记区防止遮挡。 */
function sampleWalkChevrons(points: Point[], spacing: number, edgeMargin: number): Chevron[] {
  if (points.length < 2) return []
  const segLens: number[] = []
  let total = 0
  for (let i = 0; i < points.length - 1; i++) {
    const len = Math.hypot(points[i + 1][0] - points[i][0], points[i + 1][1] - points[i][1])
    segLens.push(len)
    total += len
  }
  if (total < edgeMargin * 2.2) return []
  const usable = total - edgeMargin * 2
  const count = Math.min(12, Math.max(1, Math.floor(usable / spacing) + 1))
  const step = count === 1 ? 0 : usable / (count - 1)
  const targets: number[] = count === 1
    ? [total / 2]
    : Array.from({ length: count }, (_, idx) => edgeMargin + idx * step)

  const chevrons: Chevron[] = []
  let segIdx = 0
  let acc = 0
  for (const distAt of targets) {
    while (segIdx < segLens.length - 1 && acc + segLens[segIdx] < distAt) {
      acc += segLens[segIdx]
      segIdx++
    }
    const segLen = segLens[segIdx]
    if (segLen < 1e-3) continue
    const ratio = Math.min(1, Math.max(0, (distAt - acc) / segLen))
    const a = points[segIdx]
    const b = points[segIdx + 1]
    chevrons.push({
      x: a[0] + (b[0] - a[0]) * ratio,
      y: a[1] + (b[1] - a[1]) * ratio,
      angle: Math.atan2(b[1] - a[1], b[0] - a[0]) * 180 / Math.PI,
    })
  }
  return chevrons
}

/** 在最后一段步行路线临近终点处放置收尾箭头，使箭头尖端清晰指向目标圈边缘。 */
function computeTerminalArrow(points: Point[], inset: number): Chevron | null {
  if (points.length < 2) return null
  let total = 0
  for (let i = 0; i < points.length - 1; i++) {
    total += Math.hypot(points[i + 1][0] - points[i][0], points[i + 1][1] - points[i][1])
  }
  if (total < inset * 1.45) return null
  let remain = inset
  for (let i = points.length - 1; i > 0; i--) {
    const a = points[i - 1]
    const b = points[i]
    const segLen = Math.hypot(b[0] - a[0], b[1] - a[1])
    if (segLen < 1e-3) continue
    if (segLen >= remain) {
      const ratio = (segLen - remain) / segLen
      return {
        x: a[0] + (b[0] - a[0]) * ratio,
        y: a[1] + (b[1] - a[1]) * ratio,
        angle: Math.atan2(b[1] - a[1], b[0] - a[0]) * 180 / Math.PI,
      }
    }
    remain -= segLen
  }
  return null
}

/** 仅显示与当前目标绑定且坐标有效的结构化路线；换目标或无路径时不保留旧线。 */
const renderedRoutes = computed<RenderedRoute[]>(() => {
  const fillet = marker.value * 0.85
  const spacing = marker.value * 5.2
  const edgeMargin = marker.value * 2.2
  const arrowInset = marker.value * 1.45

  return (['destination', 'execution'] as const).flatMap((kind): RenderedRoute[] => {
    const route = props.routes[kind]
    const target = kind === 'execution' ? props.goal : (props.routeGoal ?? props.goal)
    if (!route || !target || route.target_id !== target.id) return []
    const rawSegs = normalizeSegments(route)
    if (!rawSegs.length) return []

    const lastWalkIdx = rawSegs.reduce((last, seg, idx) => (seg.kind === 'walk' ? idx : last), -1)
    const segments: Array<RenderedWalkSegment | RenderedPortalSegment> = rawSegs.map((seg, idx) => {
      if (seg.kind === 'portal') {
        const entry = seg.points[0]
        const exit = seg.points[seg.points.length - 1]
        const arc = buildPortalArc(entry, exit)
        return { kind: 'portal', d: arc.d, entry, exit, mid: arc.mid, angle: arc.angle, portalId: seg.portal_id }
      }
      const d = buildSmoothWalkPath(seg.points, fillet)
      const chevrons = sampleWalkChevrons(seg.points, kind === 'execution' ? spacing : spacing * 1.25, edgeMargin)
      const endArrow = idx === lastWalkIdx ? computeTerminalArrow(seg.points, arrowInset) : null
      return { kind: 'walk', d, chevrons, endArrow }
    })

    return [{
      kind,
      targetId: route.target_id,
      distance: route.distance,
      usesPortal: Boolean(route.uses_portal || rawSegs.some(s => s.kind === 'portal')),
      segments,
    }]
  })
})

/** 将后端缓存的全章静态规划路线转为低对比度参考底线，区分已完成与待执行分段。 */
const renderedChapterRoute = computed(() => {
  if (!props.chapterRoute?.steps?.length || !showChapterRoute.value) return null
  const fillet = marker.value * 0.7
  const walkLegs: Array<{ key: string; d: string; status: ChapterRouteStep['status'] }> = []
  const portalLegs: Array<{ key: string; d: string; mid: Point; angle: number; status: ChapterRouteStep['status'] }> = []
  const milestones: Array<{
    key: string; order: number; zone: number; kind: 'stage' | 'trigger'; label: string; category: string
    position: Point; status: ChapterRouteStep['status']
  }> = []

  for (const step of props.chapterRoute.steps) {
    for (let i = 0; i < (step.segments?.length ?? 0); i++) {
      const seg = step.segments[i]
      if (!seg?.points || seg.points.length < 2 || !seg.points.every(isValidPoint)) continue
      const key = `${step.order}-${i}`
      if (seg.kind === 'portal') {
        const arc = buildPortalArc(seg.points[0], seg.points[seg.points.length - 1])
        portalLegs.push({ key, d: arc.d, mid: arc.mid, angle: arc.angle, status: step.status })
      } else {
        walkLegs.push({ key, d: buildSmoothWalkPath(seg.points, fillet), status: step.status })
      }
    }
    if (isValidPoint(step.position)) {
      milestones.push({
        key: `ms-${step.order}-${step.id}`,
        order: step.order,
        zone: step.zone,
        kind: step.kind,
        label: step.label,
        category: step.category,
        position: step.position,
        status: step.status,
      })
    }
  }
  return { walkLegs, portalLegs, milestones }
})

/** 当路程目标与当前执行目标为同一地点时不叠加重复外圈，仅在绕行解封等双目标场景独立绘制。 */
const showDistinctRouteGoal = computed(() => {
  if (!props.routeGoal || !isValidPoint(props.routeGoal.position)) return false
  if (!props.goal || !isValidPoint(props.goal.position)) return true
  if (props.routeGoal.id !== props.goal.id) return true
  return Math.hypot(props.routeGoal.position[0] - props.goal.position[0], props.routeGoal.position[1] - props.goal.position[1]) > 4
})

const goalMarkerKind = computed(() => (props.goal?.kind === 'scout' ? 'scout' : 'execution'))

const activeRouteHud = computed(() => {
  const exec = renderedRoutes.value.find(r => r.kind === 'execution')
  if (exec) return { kind: 'execution' as const, targetId: exec.targetId, distance: exec.distance, usesPortal: exec.usesPortal }
  const dest = renderedRoutes.value.find(r => r.kind === 'destination')
  if (dest) return { kind: 'destination' as const, targetId: dest.targetId, distance: dest.distance, usesPortal: dest.usesPortal }
  return null
})

const statusLabels: Record<RememberedEnemy['status'], string> = { pending: '待处理', engaged: '已交战' }
const collectibleStatusLabels: Record<CollectibleStatus, string> = {
  confirmed: '确定已收集',
  likely_collected: '可能已收集',
  uncollected: '未检查',
  blocked_ex: 'EX 阻挡',
  unreachable: '地形/旋转不可达',
}

/** 按后端 3D 真值状态展示存活/交战敌人；小地图面板无 memory 时直接展示当前帧检测。 */
const enemyMarkers = computed(() => {
  if (props.remembered.length) {
    return props.remembered.map(enemy => ({
      ...enemy, visible: enemy.visible ?? false,
    }))
  }
  return props.enemies.map((enemy, index) => ({
    ...enemy, id: `visible-${index}`, status: 'pending' as const, visible: true,
  }))
})

/** 已触发的机关状态由后端真值归一为 on；未观测到触发证据时保持 unknown。 */
function mechanismState(point: FacilityPoint): MechanismState { return props.mechanismStates[point.id] ?? 'unknown' }
const mechanismLabels: Record<MechanismState, string> = { on: '已开启', unknown: '未检测到状态' }

/** 展示实际敌人类型；Boss 和 EX 不映射成普通敌人。 */
function enemyLabel(kind: Enemy['kind'] | null) {
  return kind === 'boss' ? 'Boss' : kind === 'ex' ? 'EX' : t('敌人')
}

/** 电梯连线方向取自当前生效端点（支持单向翻转电梯实时反向），返回 SVG 旋转角度。 */
function transferAngle(transfer: ElevatorTransfer) {
  return Math.atan2(transfer.exit[1] - transfer.entry[1], transfer.exit[0] - transfer.entry[0]) * 180 / Math.PI
}
</script>

<template>
  <div class="campaign-map-wrap" :class="{ interactive, zoomed: interactive && viewZoom > 1.01, dragging }">
    <svg
      ref="svgRef"
      class="campaign-map"
      :viewBox="viewBoxStr"
      :aria-label="label"
      role="img"
      @wheel="onWheel"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerUp"
      @dblclick="interactive && resetView()"
    >
      <image :href="image" :width="size[0]" :height="size[1]" @error="emit('error')" />

      <!-- 1. 全章规划参考骨架（低对比度贴路底层，不抢占本段金色主路线视觉焦点） -->
      <g v-if="renderedChapterRoute" class="chapter-route-layer">
        <g v-for="leg in renderedChapterRoute.walkLegs" :key="leg.key" class="chapter-walk-leg" :class="leg.status">
          <path class="chapter-walk-casing" :d="leg.d" vector-effect="non-scaling-stroke" />
          <path class="chapter-walk-core" :d="leg.d" vector-effect="non-scaling-stroke" />
        </g>
        <g v-for="leg in renderedChapterRoute.portalLegs" :key="`cp-${leg.key}`" class="chapter-portal-leg" :class="leg.status">
          <path class="chapter-portal-core" :d="leg.d" vector-effect="non-scaling-stroke" />
          <g :transform="`translate(${leg.mid[0].toFixed(1)} ${leg.mid[1].toFixed(1)}) rotate(${leg.angle.toFixed(1)})`">
            <path class="chapter-portal-arrow" :d="`M ${(-marker * .38).toFixed(1)} ${(-marker * .3).toFixed(1)} L ${(marker * .32).toFixed(1)} 0 L ${(-marker * .38).toFixed(1)} ${(marker * .3).toFixed(1)}`" vector-effect="non-scaling-stroke" />
          </g>
        </g>
        <g
          v-for="ms in renderedChapterRoute.milestones"
          :key="ms.key"
          class="chapter-milestone"
          :class="[ms.status, ms.kind]"
          :transform="`translate(${ms.position[0].toFixed(1)} ${ms.position[1].toFixed(1)})`"
        >
          <circle :r="(marker * (ms.status === 'done' ? .2 : .28)).toFixed(1)" vector-effect="non-scaling-stroke" />
          <title>#{{ ms.order + 1 }} · {{ ms.label }} · Z{{ ms.zone + 1 }} · {{ ms.status === 'done' ? t('已完成') : ms.status === 'current' ? t('当前执行') : t('待推进') }}</title>
        </g>
      </g>

      <!-- 2. 电梯/传送门设施拓扑连线（区分可用与未通电锁定态，箭头居中对齐） -->
      <g v-for="transfer in facilities?.transfers ?? []" :key="transfer.id" class="elevator-transfer" :class="transfer.status ?? 'active'">
        <line :x1="transfer.entry[0]" :y1="transfer.entry[1]" :x2="transfer.exit[0]" :y2="transfer.exit[1]" vector-effect="non-scaling-stroke" />
        <g :transform="`translate(${((transfer.entry[0] + transfer.exit[0]) / 2).toFixed(1)} ${((transfer.entry[1] + transfer.exit[1]) / 2).toFixed(1)}) rotate(${transferAngle(transfer).toFixed(1)})`">
          <path
            v-if="transfer.directed"
            :d="`M ${(-marker * .45).toFixed(1)} ${(-marker * .48).toFixed(1)} L ${(marker * .55).toFixed(1)} 0 L ${(-marker * .45).toFixed(1)} ${(marker * .48).toFixed(1)}`"
            vector-effect="non-scaling-stroke"
          />
          <template v-else>
            <path :d="`M ${(marker * .18).toFixed(1)} ${(-marker * .42).toFixed(1)} L ${(marker * .92).toFixed(1)} 0 L ${(marker * .18).toFixed(1)} ${(marker * .42).toFixed(1)}`" vector-effect="non-scaling-stroke" />
            <path :d="`M ${(-marker * .18).toFixed(1)} ${(-marker * .42).toFixed(1)} L ${(-marker * .92).toFixed(1)} 0 L ${(-marker * .18).toFixed(1)} ${(marker * .42).toFixed(1)}`" vector-effect="non-scaling-stroke" />
          </template>
        </g>
        <title>{{ t('电梯连接') }} {{ transfer.id }} · {{ transfer.directed ? t('单向') : t('双向') }}<template v-if="transfer.status === 'locked'"> · {{ t('未通电') }}</template> · {{ transfer.entry.join(', ') }} {{ transfer.directed ? '→' : '↔' }} {{ transfer.exit.join(', ') }}</title>
      </g>

      <!-- 3. 动态规划路线：先绘制紫色目的地预览路线，再绘制金色本段执行路线 -->
      <g v-for="route in renderedRoutes" :key="route.kind" class="planned-route" :class="route.kind">
        <template v-for="(seg, segIdx) in route.segments" :key="`${route.kind}-${segIdx}`">
          <g v-if="seg.kind === 'walk'" class="route-walk-seg">
            <path v-if="route.kind === 'execution'" class="route-halo" :d="seg.d" vector-effect="non-scaling-stroke" />
            <path class="route-outline" :d="seg.d" vector-effect="non-scaling-stroke" />
            <path class="route-core" :d="seg.d" vector-effect="non-scaling-stroke" />
            <path v-if="route.kind === 'execution'" class="route-flow" :d="seg.d" vector-effect="non-scaling-stroke" />
            <g
              v-for="(chv, ci) in seg.chevrons"
              :key="`chv-${ci}`"
              class="route-chevron"
              :transform="`translate(${chv.x.toFixed(1)} ${chv.y.toFixed(1)}) rotate(${chv.angle.toFixed(1)})`"
            >
              <path
                class="chevron-outline"
                :d="`M ${(-marker * .46).toFixed(1)} ${(-marker * .36).toFixed(1)} L ${(marker * .34).toFixed(1)} 0 L ${(-marker * .46).toFixed(1)} ${(marker * .36).toFixed(1)}`"
                vector-effect="non-scaling-stroke"
              />
              <path
                class="chevron-core"
                :d="`M ${(-marker * .46).toFixed(1)} ${(-marker * .36).toFixed(1)} L ${(marker * .34).toFixed(1)} 0 L ${(-marker * .46).toFixed(1)} ${(marker * .36).toFixed(1)}`"
                vector-effect="non-scaling-stroke"
              />
            </g>
            <g
              v-if="seg.endArrow"
              class="route-end-arrow"
              :transform="`translate(${seg.endArrow.x.toFixed(1)} ${seg.endArrow.y.toFixed(1)}) rotate(${seg.endArrow.angle.toFixed(1)})`"
            >
              <path
                :d="`M ${(marker * .66).toFixed(1)} 0 L ${(-marker * .48).toFixed(1)} ${(-marker * .46).toFixed(1)} L ${(-marker * .2).toFixed(1)} 0 L ${(-marker * .48).toFixed(1)} ${(marker * .46).toFixed(1)} Z`"
                vector-effect="non-scaling-stroke"
              />
            </g>
            <path class="route-hit" :d="seg.d" vector-effect="non-scaling-stroke">
              <title>{{ t(route.kind === 'execution' ? '本段路线' : '目的地路线') }} · {{ route.targetId }} · {{ route.distance.toFixed(1) }} {{ t('世界单位') }}<template v-if="route.usesPortal"> · {{ t('经传送门') }}</template></title>
            </path>
          </g>

          <g v-else class="route-portal-seg">
            <path class="portal-arc-outline" :d="seg.d" vector-effect="non-scaling-stroke" />
            <path class="portal-arc-core" :d="seg.d" vector-effect="non-scaling-stroke" />
            <circle class="portal-node-ring entry" :cx="seg.entry[0]" :cy="seg.entry[1]" :r="(marker * .85).toFixed(1)" vector-effect="non-scaling-stroke" />
            <circle class="portal-node-ring exit" :cx="seg.exit[0]" :cy="seg.exit[1]" :r="(marker * .85).toFixed(1)" vector-effect="non-scaling-stroke" />
            <g class="portal-arc-arrow" :transform="`translate(${seg.mid[0].toFixed(1)} ${seg.mid[1].toFixed(1)}) rotate(${seg.angle.toFixed(1)})`">
              <path
                :d="`M ${(marker * .7).toFixed(1)} 0 L ${(-marker * .5).toFixed(1)} ${(-marker * .48).toFixed(1)} L ${(-marker * .18).toFixed(1)} 0 L ${(-marker * .5).toFixed(1)} ${(marker * .48).toFixed(1)} Z`"
                vector-effect="non-scaling-stroke"
              />
            </g>
            <path class="route-hit" :d="seg.d" vector-effect="non-scaling-stroke">
              <title>{{ t('传送门跳转') }} · {{ route.targetId }}</title>
            </path>
          </g>
        </template>
      </g>

      <!-- 4. 设施标记、封锁光幕、敌人、目标与小队 -->
      <g v-for="point in facilities?.points ?? []" :key="point.id" :transform="`translate(${point.position.join(' ')})`" :class="['facility', point.category, mechanismState(point)]">
        <CampaignMarker :kind="point.category === 'ground_mechanism' ? 'mechanism' : 'elevator'" :state="mechanismState(point)" :size="marker * 2.6" :x="-marker * 1.3" :y="-marker * 1.3" />
        <title>{{ point.category === 'ground_mechanism' ? t('地面机关') : t('电梯') }} · {{ point.label || point.id }}<template v-if="point.category === 'ground_mechanism'"> · {{ t(mechanismLabels[mechanismState(point)]) }}</template> · {{ point.position.join(', ') }}</title>
      </g>

      <g v-for="block in blocks" :key="block.id" class="block">
        <line class="block-outline" :x1="block.segment[0][0]" :y1="block.segment[0][1]" :x2="block.segment[1][0]" :y2="block.segment[1][1]" vector-effect="non-scaling-stroke" />
        <line :x1="block.segment[0][0]" :y1="block.segment[0][1]" :x2="block.segment[1][0]" :y2="block.segment[1][1]" vector-effect="non-scaling-stroke" />
        <rect v-for="(end, index) in block.segment" :key="index" :x="end[0] - marker * .35" :y="end[1] - marker * .35" :width="marker * .7" :height="marker * .7" :rx="marker * .1" vector-effect="non-scaling-stroke" />
        <title>{{ t('道路封锁') }} · {{ block.point.join(', ') }}</title>
      </g>

      <g v-for="enemy in enemyMarkers" :key="enemy.id" :transform="`translate(${enemy.position.join(' ')})`" :class="['enemy-marker', enemy.kind, enemy.status, { visible: enemy.visible }]">
        <CampaignMarker :kind="enemy.kind === 'boss' ? 'boss' : enemy.kind === 'ex' ? 'ex' : 'enemy'" :state="enemy.status === 'pending' ? enemy.visible ? 'visible' : 'remembered' : enemy.status" :size="marker * (enemy.kind === 'boss' ? 3.2 : 2.5)" :x="-marker * (enemy.kind === 'boss' ? 1.6 : 1.25)" :y="-marker * (enemy.kind === 'boss' ? 1.6 : 1.25)" />
        <title>{{ enemy.visible ? t('当前可见') : t('本轮确认的敌人') }} · {{ enemyLabel(enemy.kind) }} · {{ enemy.id }} · {{ t(statusLabels[enemy.status]) }} · {{ enemy.position.join(', ') }}</title>
      </g>

      <g
        v-for="item in collectibles"
        :key="`col-${item.id}`"
        :transform="`translate(${item.position.join(' ')})`"
        :class="['collectible-marker', item.status, { selected: selectedCollectibleId === item.id }]"
        @click.stop="emit('selectCollectible', item.id)"
      >
        <circle
          v-if="selectedCollectibleId === item.id"
          class="collectible-select-ring"
          :r="(marker * 1.9).toFixed(1)"
          vector-effect="non-scaling-stroke"
        />
        <CampaignMarker kind="collectible" :state="item.status" :size="marker * 2.7" :x="-marker * 1.35" :y="-marker * 1.35" />
        <text
          v-if="item.index != null"
          class="collectible-index"
          :y="(-marker * 1.45).toFixed(1)"
          :font-size="(marker * 1.05).toFixed(1)"
          text-anchor="middle"
        >{{ item.index }}</text>
        <title>#{{ item.index ?? '' }} {{ item.label }} · {{ t(collectibleStatusLabels[item.status] || item.status) }}<template v-if="item.reason"> · {{ item.reason }}</template></title>
      </g>

      <g v-if="showDistinctRouteGoal && routeGoal" class="route-goal" :transform="`translate(${routeGoal.position.join(' ')})`">
        <CampaignMarker kind="destination" :size="marker * 3.8" :x="-marker * 1.9" :y="-marker * 1.9" />
        <title>{{ t('路程目标') }} · {{ routeGoal.id }} · {{ routeGoal.position.join(', ') }}</title>
      </g>

      <g v-if="goal" class="goal" :transform="`translate(${goal.position.join(' ')})`">
        <CampaignMarker :kind="goalMarkerKind" :size="marker * 3.5" :x="-marker * 1.75" :y="-marker * 1.75" />
        <title>{{ t('执行目标') }} · {{ goal.enemy_kind === 'boss' ? 'Boss' : goal.kind }} {{ goal.id }} · {{ goal.position.join(', ') }}</title>
      </g>

      <g v-if="squad" class="squad" :transform="`translate(${squad.join(' ')})`">
        <circle class="squad-halo" :r="(marker * 1.45).toFixed(1)" vector-effect="non-scaling-stroke" />
        <CampaignMarker kind="squad" :size="marker * 3.2" :x="-marker * 1.6" :y="-marker * 1.6" />
        <title>{{ t('小队位置') }} · {{ squad.join(', ') }}</title>
      </g>
    </svg>

    <!-- 章节地图悬浮工具栏（小地图模式不显示） -->
    <div v-if="interactive" class="map-toolbar">
      <button
        v-if="chapterRoute?.steps?.length"
        type="button"
        class="map-btn"
        :class="{ active: showChapterRoute }"
        @click="showChapterRoute = !showChapterRoute"
      >
        {{ t('全章路线') }}
      </button>
      <button v-if="squad || goal" type="button" class="map-btn" @click="focusSquad">{{ t('聚焦小队') }}</button>
      <button type="button" class="map-btn icon" :title="t('放大')" @click="zoomBy(1.3)">+</button>
      <button type="button" class="map-btn icon" :title="t('缩小')" :disabled="viewZoom <= 1.01" @click="zoomBy(1 / 1.3)">−</button>
      <button v-if="viewZoom > 1.01" type="button" class="map-btn" @click="resetView">{{ t('重置视图') }}</button>
    </div>

    <!-- 实时路线摘要浮标 -->
    <div v-if="interactive && activeRouteHud" class="route-hud" :class="activeRouteHud.kind">
      <span class="hud-dot" aria-hidden="true" />
      <span class="hud-target">{{ activeRouteHud.targetId }}</span>
      <span class="hud-dist">{{ activeRouteHud.distance.toFixed(1) }}u</span>
      <span v-if="activeRouteHud.usesPortal" class="hud-portal">{{ t('经传送门') }}</span>
    </div>
  </div>
</template>

<style scoped>
.campaign-map-wrap { position:relative; display:block; width:100%; max-height:var(--map-max-height, 520px); background:#101b27; border-radius:8px; overflow:hidden; }
.campaign-map-wrap.interactive { user-select:none; }
.campaign-map-wrap.zoomed { cursor:grab; }
.campaign-map-wrap.dragging { cursor:grabbing; }
.campaign-map { display:block; width:100%; max-height:inherit; background:#101b27; }

/* 全章静态参考路线 */
.chapter-route-layer { fill:none; stroke-linecap:round; stroke-linejoin:round; }
.chapter-walk-casing { stroke:#0b131d; stroke-width:4.5px; opacity:.5; pointer-events:none; }
.chapter-walk-core { stroke:#56ccf2; stroke-width:2.1px; opacity:.62; pointer-events:none; }
.chapter-walk-leg.done .chapter-walk-casing { stroke:#0b131d; stroke-width:3.4px; opacity:.36; }
.chapter-walk-leg.done .chapter-walk-core { stroke:#7dd3fc; stroke-width:1.7px; opacity:.52; stroke-dasharray:5 4; }
.chapter-portal-core { stroke:#a78bfa; stroke-width:1.8px; stroke-dasharray:6 5; opacity:.62; pointer-events:none; }
.chapter-portal-leg.done .chapter-portal-core { stroke:#a78bfa; opacity:.42; }
.chapter-portal-arrow { stroke:#c4b5fd; stroke-width:1.6px; opacity:.75; pointer-events:none; }
.chapter-portal-leg.done .chapter-portal-arrow { stroke:#c4b5fd; opacity:.48; }
.chapter-milestone circle { fill:#0e1b29; stroke:#56ccf2; stroke-width:1.4px; opacity:.85; }
.chapter-milestone.trigger circle { stroke:#facc15; }
.chapter-milestone.done circle { fill:#1e3a52; stroke:#7dd3fc; opacity:.65; }
.chapter-milestone.current circle { fill:#ffd166; stroke:#101b27; stroke-width:1.8px; opacity:1; }

/* 规划步行与传送门分段 */
.planned-route { fill:none; stroke-linejoin:round; stroke-linecap:round; }
.route-halo { stroke:#ffd166; stroke-width:10px; opacity:.2; pointer-events:none; }
.route-outline { stroke:#0c1622; stroke-width:6.4px; opacity:.9; pointer-events:none; }
.route-core { stroke:#ffd166; stroke-width:3.2px; pointer-events:none; }
.route-flow { stroke:#fff5cc; stroke-width:1.8px; stroke-dasharray:10 18; opacity:.88; pointer-events:none; animation:route-dash-flow 1.15s linear infinite; }

.planned-route.destination .route-outline { stroke:#0c1622; stroke-width:5px; opacity:.78; }
.planned-route.destination .route-core { stroke:#c998ff; stroke-width:2.3px; stroke-dasharray:7 5; }

.route-chevron { pointer-events:none; }
.collectible-marker { cursor:pointer; }
.collectible-select-ring { fill:rgba(255,209,102,.18); stroke:#ffd166; stroke-width:2.4px; }
.collectible-index { fill:#eaf6ff; font-weight:700; paint-order:stroke; stroke:#0b131d; stroke-width:3px; stroke-linejoin:round; pointer-events:none; }
.chevron-outline { stroke:#0c1622; stroke-width:4.4px; opacity:.88; }
.chevron-core { stroke:#fff1bd; stroke-width:2px; }
.planned-route.destination .chevron-core { stroke:#e3c6ff; stroke-width:1.7px; }

.route-end-arrow { pointer-events:none; }
.route-end-arrow path { fill:#ffd166; stroke:#0c1622; stroke-width:1.6px; stroke-linejoin:round; }
.planned-route.destination .route-end-arrow path { fill:#c998ff; }

.portal-arc-outline { stroke:#0c1622; stroke-width:5.4px; opacity:.86; pointer-events:none; }
.portal-arc-core { stroke:#64e5ff; stroke-width:2.6px; stroke-dasharray:8 5; pointer-events:none; animation:route-dash-flow 1.2s linear infinite; }
.planned-route.destination .portal-arc-core { stroke:#b794f6; stroke-width:2.1px; }
.portal-node-ring { fill:rgba(100,229,255,.14); stroke:#64e5ff; stroke-width:1.8px; pointer-events:none; }
.portal-node-ring.exit { stroke-dasharray:3 2.5; }
.planned-route.destination .portal-node-ring { fill:rgba(183,148,246,.14); stroke:#b794f6; }
.portal-arc-arrow { pointer-events:none; }
.portal-arc-arrow path { fill:#64e5ff; stroke:#0c1622; stroke-width:1.5px; }
.planned-route.destination .portal-arc-arrow path { fill:#c998ff; }

.route-hit { stroke:transparent; stroke-width:14px; pointer-events:stroke; cursor:help; }

/* 封锁、电梯与小队 */
.block line { stroke:#ff718e; stroke-width:4px; stroke-linecap:round; }
.block line.block-outline { stroke:#101b27; stroke-width:7px; }
.block rect { fill:#1e2c39; stroke:#ff718e; stroke-width:1.5px; }

.elevator-transfer { fill:none; stroke:#64e5ff; stroke-width:1.5px; opacity:.72; }
.elevator-transfer line { stroke-dasharray:5 4; }
.elevator-transfer.locked { stroke:#7c8ea3; opacity:.4; }

.squad-halo { fill:rgba(114,226,255,.16); stroke:rgba(186,238,255,.65); stroke-width:1.3px; pointer-events:none; }

/* 地图悬浮控制栏与路线摘要 */
.map-toolbar {
  position:absolute; top:10px; right:10px; display:flex; align-items:center; gap:5px; z-index:4;
  padding:4px; border-radius:8px; background:rgba(11,20,30,.78); border:1px solid rgba(114,160,198,.26);
  backdrop-filter:blur(6px);
}
.map-btn {
  appearance:none; border:1px solid transparent; background:transparent; color:#cfe0f0;
  font-size:11px; line-height:1; padding:5px 8px; border-radius:6px; cursor:pointer;
  transition:background .15s, color .15s, border-color .15s;
}
.map-btn.icon { width:24px; padding:5px 0; text-align:center; font-weight:700; font-size:13px; }
.map-btn:hover:not(:disabled) { background:rgba(86,204,242,.18); color:#fff; }
.map-btn.active { background:rgba(86,204,242,.22); border-color:rgba(86,204,242,.5); color:#8ce5ff; }
.map-btn:disabled { opacity:.38; cursor:default; }

.route-hud {
  position:absolute; left:10px; bottom:10px; display:inline-flex; align-items:center; gap:7px; z-index:4;
  padding:5px 10px; border-radius:999px; font-size:11px; color:#eaf3fc;
  background:rgba(11,20,30,.82); border:1px solid rgba(255,209,102,.38); backdrop-filter:blur(6px);
  pointer-events:none;
}
.route-hud.destination { border-color:rgba(201,152,255,.42); }
.hud-dot { width:7px; height:7px; border-radius:50%; background:#ffd166; flex:none; }
.route-hud.destination .hud-dot { background:#c998ff; }
.hud-target { font-weight:600; max-width:160px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.hud-dist { font-family:var(--font-mono,monospace); color:#ffd982; }
.route-hud.destination .hud-dist { color:#dec0ff; }
.hud-portal {
  padding:1px 6px; border-radius:999px; font-size:10px; font-weight:600;
  background:rgba(100,229,255,.18); color:#7eeaff; border:1px solid rgba(100,229,255,.4);
}

@keyframes route-dash-flow {
  to { stroke-dashoffset: -28; }
}
@media (prefers-reduced-motion: reduce) {
  .route-flow, .portal-arc-core { animation: none; }
}
</style>
