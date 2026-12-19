<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AppIcon from './AppIcon.vue'
import LostSectorMap from './LostSectorMap.vue'
import { t } from '../i18n'
import { lostSectorAssetUrl } from '../features/lost-sector/catalog'
import {
  actorCarrier, actorMembers, boxCarrier, boxPosition, carriedBoxIds, effectiveActorPosition, isBridgePresent,
  isDoorOpen, isPlateActive, isPlateBroken, materializeStates, plateWeight, portalStateInfo, terminalTurns,
  type ActorDefinition, type Callout, type CatalogLevel, type GridPoint, type GuideSegment, type LevelDefinition,
  type RouteSegment, type RuntimeState, type StepDefinition,
} from '../features/lost-sector/model'

interface MapSelection { id: string; kind: string; x: number; y: number }
interface TargetItem { id: string; group: string; label: string; detail: string; done: boolean; locateId: string }
interface ObjectItem { id: string; group: string; label: string; status: string; tone: 'ok' | 'active' | 'idle' | 'warn'; locateId: string }

const props = withDefaults(defineProps<{ level: LevelDefinition; levels?: CatalogLevel[] }>(), { levels: () => [] })
const emit = defineEmits<{ exit: []; switch: [id: string] }>()
const mapRef = ref<InstanceType<typeof LostSectorMap>>()
const stepListRef = ref<HTMLElement>()
const targetListRef = ref<HTMLElement>()
const objectListRef = ref<HTMLElement>()

const stepIndex = ref(0)
const speed = ref(1)
const autoPlaying = ref(false)
const animating = ref(false)
const visualPositions = ref<Record<string, GridPoint>>({})
const selected = ref<MapSelection | null>(null)
const activeTab = ref<'steps' | 'targets' | 'objects'>('steps')
const objectFilter = ref<'all' | 'mechanism' | 'box' | 'battle'>('all')
const reducedMotion = ref(false)
const AUTO_PLAYBACK_SCALE = 2 / 3
let animation: { resolve: (value: boolean) => void; frame: number } | null = null
let autoGeneration = 0
let motionQuery: MediaQueryList | undefined

const actorIcons: Record<string, string> = {
  squad: 'ele_marker_selected_squad.png', basic: 'icn_assist_squad_default.png', flyCarry: 'icn_assist_squad_convertfly.png',
  punch: 'icn_assist_destroy.png', hack: 'icn_assist_hacking.png', transport: 'icn_assist_transport.png',
  repair: 'icn_assist_fix.png', insulator: 'icn_assist_squad_electric.png', bridgeWalker: 'icn_assist_squad_convertground.png',
  bridgeFlyer: 'icn_assist_squad_convertfly.png',
}
const kindLabels: Record<string, string> = {
  actor: '角色', plate: '踏板', door: '门', portal: '传送门', terminal: '控制台', bridge: '动态桥',
  capacity: '扩容格', goal: '目标箱', carryBox: '搬运箱', hackBox: '黑客箱', bombBox: '炸弹', rock: '岩石群',
  hardRock: '硬岩', rapture: '异构体群',
}
const colorNames: Record<string, string> = {
  red: '红色', blue: '蓝色', green: '绿色', orange: '橙色', yellow: '黄色', purple: '紫色', cyan: '青色', white: '白色',
}

const currentLevelIndex = computed(() => props.levels.findIndex(entry => entry.id === props.level.id))
const previousLevel = computed(() => currentLevelIndex.value > 0 ? props.levels[currentLevelIndex.value - 1] : null)
const nextLevel = computed(() => {
  const index = currentLevelIndex.value
  return index >= 0 && index < props.levels.length - 1 ? props.levels[index + 1] : null
})

/** 直接切换到相邻关卡，不打开额外面板。 */
function switchLevel(target: CatalogLevel | null): void {
  if (target && target.id !== props.level.id) emit('switch', target.id)
}

/** 返回角色栏和检查器共用的源游戏图标路径。 */
function iconFor(kind: string): string {
  return lostSectorAssetUrl(`icons/${actorIcons[kind] || actorIcons.basic}`)
}

/** 将对象颜色名转为中文说明，未知颜色保留原值。 */
function colorName(value?: string): string {
  return value ? (colorNames[value] || value) : '默认'
}

const states = computed(() => materializeStates(props.level))
const state = computed(() => states.value[stepIndex.value] || states.value[0])
const initialState = computed(() => states.value[0])
const finalState = computed(() => states.value[states.value.length - 1] || state.value)
const currentStep = computed(() => props.level.steps[stepIndex.value])
const playbackAdvance = computed(() => (
  currentStep.value?.part === 0 && props.level.steps[stepIndex.value + 1]?.part === 1 ? 2 : 1
))
const currentSecondaryStep = computed(() => playbackAdvance.value === 2 ? props.level.steps[stepIndex.value + 1] : undefined)
const activeFrameIndices = computed(() => {
  const indices = [stepIndex.value]
  if (playbackAdvance.value === 2) indices.push(stepIndex.value + 1)
  return indices
})
const currentRoutes = computed<RouteSegment[]>(() => activeFrameIndices.value.flatMap(index => props.level.frames[index]?.routes || []))
const currentCallouts = computed<Callout[]>(() => {
  const seen = new Set<string>()
  return activeFrameIndices.value.flatMap(index => props.level.frames[index]?.callouts || []).filter(callout => {
    const key = `${callout.key}:${callout.x}:${callout.y}`
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
})
const activeActorId = computed(() => currentStep.value?.actorId || currentRoutes.value[0]?.actorId || props.level.actors[0]?.id || '')
const actorName = (actorId?: string): string => props.level.actors.find(actor => actor.id === actorId)?.name || '队伍'
const actorColor = (actorId?: string): string => props.level.actors.find(actor => actor.id === actorId)?.color || '#70e8ff'
const actorBar = computed(() => props.level.actors.map(actor => {
  const position = effectiveActorPosition(state.value, actor.id)
  const carrierId = actorCarrier(state.value, actor.id)
  return {
    ...actor, position, carrierId, carrierName: carrierId ? actorName(carrierId) : '',
    liveMembers: actorMembers(state.value, actor), boxes: carriedBoxIds(state.value, actor.id),
  }
}))
const totalSquadMembers = computed(() => actorBar.value.filter(actor => actor.role === 'squad').reduce((sum, actor) => sum + actor.liveMembers, 0))

function routeDuration(route: RouteSegment): number {
  if (route.times && route.times.length === route.points.length && route.times[route.times.length - 1] > 0) {
    return route.times[route.times.length - 1] * 1000
  }
  let distance = 0
  for (let index = 1; index < route.points.length; index++) {
    distance += Math.hypot(route.points[index].x - route.points[index - 1].x, route.points[index].y - route.points[index - 1].y)
  }
  return Math.max(520, Math.min(2600, 360 + distance * 105))
}

function positionAt(route: RouteSegment, elapsed: number, duration: number): GridPoint {
  const points = route.points
  if (!points.length || points.length === 1) return points[0] || { x: 0, y: 0 }
  if (route.times && route.times.length === points.length && route.times[route.times.length - 1] > 0) {
    const time = elapsed / 1000
    for (let index = 1; index < points.length; index++) {
      const toTime = route.times[index]
      if (time <= toTime) {
        const fromTime = route.times[index - 1]
        const progress = Math.max(0, Math.min(1, (time - fromTime) / Math.max(.001, toTime - fromTime)))
        return { x: points[index - 1].x + (points[index].x - points[index - 1].x) * progress, y: points[index - 1].y + (points[index].y - points[index - 1].y) * progress }
      }
    }
    return { x: points[points.length - 1].x, y: points[points.length - 1].y }
  }
  const lengths = points.slice(1).map((point, index) => Math.hypot(point.x - points[index].x, point.y - points[index].y))
  const total = lengths.reduce((sum, value) => sum + value, 0) || 1
  let remaining = total * Math.max(0, Math.min(1, elapsed / Math.max(1, duration)))
  for (let index = 0; index < lengths.length; index++) {
    if (remaining <= lengths[index] || index === lengths.length - 1) {
      const from = points[index], to = points[index + 1]
      const progress = Math.min(1, remaining / Math.max(.001, lengths[index]))
      return { x: from.x + (to.x - from.x) * progress, y: from.y + (to.y - from.y) * progress }
    }
    remaining -= lengths[index]
  }
  return { x: points[points.length - 1].x, y: points[points.length - 1].y }
}

interface TimelinePart { route: RouteSegment; delay: number; duration: number }

function timelineParts(routes: RouteSegment[]): { parts: TimelinePart[]; duration: number } {
  const parts: TimelinePart[] = []
  let timelineStart = 0
  for (const pre of [true, false]) {
    const byActor = new Map<string, RouteSegment[]>()
    for (const route of routes.filter(item => Boolean(item.pre) === pre)) {
      const list = byActor.get(route.actorId) || []
      list.push(route)
      byActor.set(route.actorId, list)
    }
    let phaseDuration = 0
    for (const actorRoutes of byActor.values()) {
      let delay = timelineStart
      for (const route of actorRoutes) {
        const duration = routeDuration(route)
        parts.push({ route, delay, duration })
        delay += duration
      }
      phaseDuration = Math.max(phaseDuration, delay - timelineStart)
    }
    timelineStart += phaseDuration
  }
  return { parts, duration: timelineStart }
}

/** 并行播放各角色路线，并为没有独立路线的位移角色做线性过渡；取消时恢复本步初始状态。 */
function animateRoutes(routes: RouteSegment[], rate = speed.value): Promise<boolean> {
  if (reducedMotion.value || !routes.length) return Promise.resolve(true)
  const timeline = timelineParts(routes)
  const duration = timeline.duration
  if (!duration) return Promise.resolve(true)
  const startState = state.value
  const endState = states.value[Math.min(states.value.length - 1, stepIndex.value + playbackAdvance.value)]
  return new Promise(resolve => {
    const started = performance.now()
    const playbackSpeed = rate
    const tick = (now: number) => {
      const elapsed = Math.min(duration, (now - started) * playbackSpeed)
      const positions: Record<string, GridPoint> = {}
      const progress = elapsed / duration
      for (const [id, from] of Object.entries(startState.actors)) {
        const to = endState.actors[id] || from
        if (to.x !== from.x || to.y !== from.y) {
          positions[id] = { x: from.x + (to.x - from.x) * progress, y: from.y + (to.y - from.y) * progress }
        }
      }
      for (const part of timeline.parts) {
        if (elapsed >= part.delay) positions[part.route.actorId] = positionAt(part.route, elapsed - part.delay, part.duration)
      }
      visualPositions.value = positions
      if (elapsed >= duration) {
        visualPositions.value = {}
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

/** 取消当前路线动画；不会改动已完成步数或运行时状态。 */
function cancelAnimation(finish = false): void {
  visualPositions.value = {}
  if (!animation) return
  if (animation.frame) cancelAnimationFrame(animation.frame)
  const resolve = animation.resolve
  animation = null
  animating.value = false
  resolve(finish)
}

function delay(milliseconds: number): Promise<void> {
  return new Promise(resolve => window.setTimeout(resolve, milliseconds))
}

/** 播放当前步骤路线并在动画完成后推进到下一状态；相邻 part 0/1 作为同一时间轴一次推进。 */
async function goNext(rate = speed.value): Promise<boolean> {
  if (stepIndex.value >= props.level.steps.length || animating.value) return false
  const advance = playbackAdvance.value
  animating.value = true
  const completed = await animateRoutes(currentRoutes.value, rate)
  if (completed) stepIndex.value = Math.min(props.level.steps.length, stepIndex.value + advance)
  animating.value = false
  return completed
}

function stopAuto(): void {
  autoPlaying.value = false
  autoGeneration++
}

async function nextManual(): Promise<void> {
  stopAuto()
  if (animating.value) return
  await goNext()
}

/** 回到上一状态；正在播放时先取消动画并停留在当前步。 */
function previous(): void {
  stopAuto()
  if (animating.value) { cancelAnimation(false); return }
  stepIndex.value = Math.max(0, stepIndex.value - 1)
}

/** 跳到任意已完成步数；非法索引被限制在 0 到总步数之间。 */
function seek(index: number): void {
  stopAuto()
  cancelAnimation(false)
  stepIndex.value = Math.max(0, Math.min(props.level.steps.length, index))
}

function onSeek(event: Event): void {
  seek(Number((event.target as HTMLInputElement).value))
}

async function autoLoop(): Promise<void> {
  const generation = ++autoGeneration
  while (autoPlaying.value && generation === autoGeneration && stepIndex.value < props.level.steps.length) {
    const rate = speed.value * AUTO_PLAYBACK_SCALE
    const completed = await goNext(rate)
    if (!completed || generation !== autoGeneration) break
    await delay(220 / rate)
  }
  if (generation === autoGeneration) autoPlaying.value = false
}

/** 切换自动播放；在终点再次播放时从头开始。 */
function toggleAuto(): void {
  if (autoPlaying.value) { stopAuto(); return }
  if (stepIndex.value >= props.level.steps.length) stepIndex.value = 0
  autoPlaying.value = true
  if (!animating.value) void autoLoop()
}

function focusActor(actorId: string): void {
  mapRef.value?.focusActor(actorId)
}

function focusTarget(locate?: string): void {
  if (locate) mapRef.value?.focusLocate(locate)
}

function onMapSelect(selection: MapSelection): void {
  selected.value = selection?.id ? selection : null
}

const selectedInfo = computed(() => {
  const current = selected.value
  if (!current?.id) return null
  const { id, kind } = current
  const map = props.level.map
  const base = { id, kindLabel: kindLabels[kind] || '对象' }
  if (kind === 'actor') {
    const actor = props.level.actors.find(item => item.id === id)
    if (!actor) return null
    const carrier = actorCarrier(state.value, id)
    const position = effectiveActorPosition(state.value, id)
    const members = actorMembers(state.value, actor)
    const boxes = carriedBoxIds(state.value, id)
    return {
      ...base, title: actor.name, status: carrier ? `搭载于 ${actorName(carrier)}` : `位于 (${position.x}, ${position.y})`,
      tone: carrier ? 'active' : 'ok',
      detail: actor.role === 'squad' ? `小队 ${members} 人 · 重量 ${members}` : `机器人重量 ${actor.weight}${actor.count && actor.count > 1 ? ` · 数量 ×${actor.count}` : ''}`
        + (boxes.length ? ` · 携带 ${boxes.join('、')}` : ''),
    }
  }
  const plate = map.plates.find(item => item.id === id)
  if (plate) {
    const broken = isPlateBroken(state.value, plate)
    const active = isPlateActive(props.level, state.value, plate)
    const weight = plate.kind === 'hold' ? plateWeight(props.level, state.value, plate) : 0
    const color = state.value.colorStates[id] ?? plate.initialColor
    const status = broken ? '损坏，需先修复' : active ? '已激活'
      : plate.kind === 'hold' ? `按住式 · ${weight}/${plate.requiredMembers || 1} 承重`
        : plate.kind === 'toggleColor' ? `变色踏板 · ${colorName(color)}` : plate.timed ? `限时 ${plate.timed.seconds} 秒` : '未激活'
    return {
      ...base, title: plate.kind === 'latch' ? '锁定踏板' : plate.kind === 'hold' ? '按住式踏板' : '变色踏板',
      status, tone: broken ? 'warn' : active ? 'ok' : 'idle',
      detail: `坐标 (${plate.x}, ${plate.y}) · ${plate.requiredMembers ? `需求 ${plate.requiredMembers} 人` : '踩过即保持'}`,
    }
  }
  const door = map.doors.find(item => item.id === id)
  if (door) {
    const open = isDoorOpen(state.value, id)
    return {
      ...base, title: `${colorName(door.kind)}门`, status: open ? '已开启' : '已关闭', tone: open ? 'ok' : 'idle',
      detail: `坐标 (${door.x}, ${door.y}) · ${door.orientation === 'horizontal' ? '横向' : '纵向'}门框`,
    }
  }
  const portal = map.portals.find(item => item.id === id)
  if (portal) {
    const info = portalStateInfo(props.level, state.value, id)
    if (!info) {
      return { ...base, title: '传送门', status: '状态未知', tone: 'idle', detail: `坐标 (${portal.x}, ${portal.y})` }
    }
    const status = info.role === 'both' ? `双向 ↔ ${info.targetId}` : info.role === 'entry' ? `入口 → ${info.targetId}` : `出口 ← ${info.targetId}`
    const direction = info.portalType === 0 ? `双向 ${info.entryId} ↔ ${info.exitId}` : `当前方向 ${info.entryId} → ${info.exitId}`
    return {
      ...base, title: info.title, status, tone: info.role === 'exit' ? 'active' : 'ok',
      detail: `坐标 (${portal.x}, ${portal.y}) · ${direction}` + (info.portalType === 1 ? ' · 每次使用后翻转' : ''),
    }
  }
  const terminal = map.terminals.find(item => item.id === id)
  if (terminal) {
    const hacked = state.value.terminalsHacked.includes(id)
    const turns = terminalTurns(state.value, id)
    const status = hacked ? '已破解' : terminal.rotate ? `旋转 ${turns * 90}° · ${terminal.rotate.direction === 'ccw' ? '逆时针' : '顺时针'}`
      : terminal.dice ? '骰子控制台待操作' : '等待破解'
    return {
      ...base, title: terminal.rotate ? '旋转桥控制台' : terminal.dice ? '骰子控制台' : '终端控制台', status,
      tone: hacked ? 'ok' : turns ? 'active' : 'idle', detail: `坐标 (${terminal.x}, ${terminal.y})`,
    }
  }
  const bridge = map.bridges.find(item => item.id === id)
  if (bridge) {
    const present = isBridgePresent(state.value, id)
    return {
      ...base, title: `${colorName(bridge.color)}动态桥`, status: present ? '桥面已展开' : '桥面已收起',
      tone: present ? 'ok' : 'idle', detail: `按钮 (${bridge.buttonX}, ${bridge.buttonY}) · 展开 ${bridge.presentCells.length} 格 / 收起 ${bridge.absentCells.length} 格`,
    }
  }
  const pad = map.capacityPads.find(item => item.id === id)
  if (pad) {
    const active = state.value.latchActivated.includes(id)
    return {
      ...base, title: '扩容格', status: active ? `已激活 · 上限 ${pad.members} 人` : `未激活 · 可扩至 ${pad.members} 人`,
      tone: active ? 'ok' : 'idle', detail: `坐标 (${pad.x}, ${pad.y})`,
    }
  }
  const goal = map.goals.find(item => item.id === id)
  if (goal) {
    const collected = state.value.boxesCollected.includes(id)
    return {
      ...base, title: goal.kind === 'final' ? '最终目标箱' : '目标箱', status: collected ? '已收集' : '未收集',
      tone: collected ? 'ok' : 'warn', detail: `坐标 (${goal.x}, ${goal.y})`,
    }
  }
  const box = map.bombBoxes.find(item => item.id === id)
  if (box) {
    const position = boxPosition(state.value, 'bomb', id, box)
    const carrier = boxCarrier(state.value, id)
    const armed = state.value.bombBoxesArmed.includes(id)
    return {
      ...base, title: '炸弹箱', status: carrier ? `由 ${actorName(carrier)} 搬运` : !position ? '不可见' : armed ? '已武装' : '未武装',
      tone: carrier || armed ? 'active' : position ? 'idle' : 'warn',
      detail: position ? `当前位置 (${position.x}, ${position.y})` : '当前被搬运或已隐藏',
    }
  }
  const hackBox = map.hackBoxes.find(item => item.id === id)
  if (hackBox) {
    const position = boxPosition(state.value, 'hack', id, hackBox)
    const carrier = boxCarrier(state.value, id)
    const charged = state.value.hackBoxesCharged.includes(id)
    return {
      ...base, title: '黑客箱', status: carrier ? `由 ${actorName(carrier)} 搬运` : !position ? '不可见' : charged ? '已充能' : '未充能',
      tone: carrier || charged ? 'active' : position ? 'idle' : 'warn',
      detail: position ? `当前位置 (${position.x}, ${position.y})` : '当前被搬运或已隐藏',
    }
  }
  const carryBox = map.carryBoxes.find(item => item.id === id)
  if (carryBox) {
    const position = boxPosition(state.value, 'carry', id, carryBox)
    const carrier = boxCarrier(state.value, id)
    return {
      ...base, title: '搬运箱', status: carrier ? `由 ${actorName(carrier)} 搬运` : !position ? '不可见' : '等待搬运',
      tone: carrier ? 'active' : position ? 'idle' : 'warn', detail: position ? `当前位置 (${position.x}, ${position.y})` : '当前被搬运或已隐藏',
    }
  }
  const rock = map.rockClusters.find(item => item.id === id)
  if (rock) {
    const broken = state.value.rocksBroken.includes(id)
    return { ...base, title: '岩石群', status: broken ? '已击碎' : '未破坏', tone: broken ? 'ok' : 'warn', detail: `覆盖 ${rock.cells.length} 格` }
  }
  const hardRock = map.hardRocks.find(item => item.id === id)
  if (hardRock) {
    return { ...base, title: '硬岩', status: '固定障碍', tone: 'idle', detail: `坐标 (${hardRock.x}, ${hardRock.y})` }
  }
  const rapture = map.raptureClusters.find(item => item.id === id)
  if (rapture) {
    const defeated = state.value.defeatedRaptures.includes(id)
    const requirement = rapture.requiredMembers ? ` · 需求 ${rapture.requiredMembers} 人` : ''
    return { ...base, title: '异构体群', status: defeated ? '已击败' : `未击败${requirement}`, tone: defeated ? 'ok' : 'warn', detail: `覆盖 ${rapture.blocks.length} 格` }
  }
  return null
})

function naturalCompare(a: string, b: string): number {
  return a.localeCompare(b, 'zh-CN', { numeric: true })
}

const targetGroupOrder = ['目标箱', '机关状态', '战斗与障碍', '收集与搬运']
const targetItems = computed<TargetItem[]>(() => {
  const map = props.level.map, initial = initialState.value, final = finalState.value, current = state.value
  const items: TargetItem[] = []
  for (const goal of map.goals) {
    if (!final.boxesCollected.includes(goal.id)) continue
    items.push({
      id: `goal-${goal.id}`, group: '目标箱', label: `${goal.id} ${goal.kind === 'final' ? '最终箱' : '普通箱'}`,
      detail: goal.kind === 'final' ? '最终目标，攻略终帧已收集' : '目标箱，攻略终帧已收集',
      done: current.boxesCollected.includes(goal.id), locateId: goal.id,
    })
  }
  for (const door of map.doors) {
    const before = isDoorOpen(initial, door.id), target = isDoorOpen(final, door.id)
    if (before === target) continue
    items.push({
      id: `door-${door.id}`, group: '机关状态', label: `${door.id} ${target ? '开启' : '关闭'}`,
      detail: `初始${before ? '开启' : '关闭'} → 终帧${target ? '开启' : '关闭'}`, done: isDoorOpen(current, door.id) === target, locateId: door.id,
    })
  }
  for (const plate of map.plates.filter(item => item.kind === 'toggleColor')) {
    const before = initial.colorStates[plate.id] ?? plate.initialColor, target = final.colorStates[plate.id] ?? before
    if (!target || before === target) continue
    items.push({
      id: `color-${plate.id}`, group: '机关状态', label: `${plate.id} 变为${colorName(target)}`,
      detail: `初始${colorName(before)} → 终帧${colorName(target)}`, done: (current.colorStates[plate.id] ?? before) === target, locateId: plate.id,
    })
  }
  for (const bridge of map.bridges) {
    const before = isBridgePresent(initial, bridge.id), target = isBridgePresent(final, bridge.id)
    if (before === target) continue
    items.push({
      id: `bridge-${bridge.id}`, group: '机关状态', label: `${bridge.id} ${target ? '展开' : '收起'}`,
      detail: `初始${before ? '展开' : '收起'} → 终帧${target ? '展开' : '收起'}`, done: isBridgePresent(current, bridge.id) === target, locateId: bridge.id,
    })
  }
  for (const terminal of map.terminals.filter(item => item.rotate)) {
    const before = terminalTurns(initial, terminal.id), target = terminalTurns(final, terminal.id)
    if (before === target) continue
    items.push({
      id: `rotate-${terminal.id}`, group: '机关状态', label: `${terminal.id} 旋转至 ${target * 90}°`,
      detail: `初始 ${before * 90}° → 终帧 ${target * 90}°`, done: terminalTurns(current, terminal.id) === target, locateId: terminal.id,
    })
  }
  for (const id of final.terminalsHacked) {
    if (initial.terminalsHacked.includes(id)) continue
    items.push({ id: `hack-${id}`, group: '机关状态', label: `破解 ${id}`, detail: '攻略终帧保持破解状态', done: current.terminalsHacked.includes(id), locateId: id })
  }
  for (const pad of map.capacityPads) {
    if (!final.latchActivated.includes(pad.id) || initial.latchActivated.includes(pad.id)) continue
    items.push({
      id: `cp-${pad.id}`, group: '机关状态', label: `${pad.id} 扩编至 ${pad.members} 人`,
      detail: '扩容格已激活，编队上限提升', done: current.latchActivated.includes(pad.id), locateId: pad.id,
    })
  }
  for (const token of final.latchActivated.filter(item => item.startsWith('repaired:') && !initial.latchActivated.includes(item))) {
    const id = token.slice('repaired:'.length)
    items.push({ id: `repair-${id}`, group: '机关状态', label: `修复 ${id}`, detail: '踏板在攻略过程中恢复', done: current.latchActivated.includes(token), locateId: id })
  }
  for (const token of final.latchActivated.filter(item => item.startsWith('portal-flip:') && !initial.latchActivated.includes(item))) {
    const [from, to] = token.slice('portal-flip:'.length).split('>')
    items.push({ id: `portal-${token}`, group: '机关状态', label: `电梯 ${from} ↔ ${to} 翻转`, detail: '电梯每次使用后方向翻转', done: current.latchActivated.includes(token), locateId: from })
  }
  for (const id of final.defeatedRaptures) {
    const cluster = map.raptureClusters.find(item => item.id === id)
    const requirement = cluster?.requiredMembers ? ` · 需求 ${cluster.requiredMembers} 人` : ''
    items.push({ id: `rapture-${id}`, group: '战斗与障碍', label: `击败 ${id}`, detail: `异构体群${requirement}`, done: current.defeatedRaptures.includes(id), locateId: id })
  }
  for (const id of final.rocksBroken) {
    items.push({ id: `rock-${id}`, group: '战斗与障碍', label: `击碎 ${id}`, detail: '障碍在攻略终帧已清除', done: current.rocksBroken.includes(id), locateId: id })
  }
  for (const id of final.bombBoxesArmed) {
    items.push({ id: `armed-${id}`, group: '收集与搬运', label: `${id} 已武装`, detail: '炸弹箱终帧保持武装', done: current.bombBoxesArmed.includes(id), locateId: id })
  }
  for (const id of final.hackBoxesCharged) {
    items.push({ id: `charged-${id}`, group: '收集与搬运', label: `${id} 已充能`, detail: '黑客箱终帧保持充能', done: current.hackBoxesCharged.includes(id), locateId: id })
  }
  return items.sort((a, b) => targetGroupOrder.indexOf(a.group) - targetGroupOrder.indexOf(b.group) || naturalCompare(a.id, b.id))
})
const targetGroups = computed(() => targetGroupOrder.map(group => ({
  group, items: targetItems.value.filter(item => item.group === group),
})).filter(entry => entry.items.length))
const targetDoneCount = computed(() => targetItems.value.filter(item => item.done).length)

const objectGroupOrder = ['mechanism', 'box', 'battle']
const objectGroupLabels: Record<string, string> = { mechanism: '机关', box: '箱子', battle: '战斗与障碍' }
const objectItems = computed<ObjectItem[]>(() => {
  const map = props.level.map, runtime = state.value
  const mechanisms: ObjectItem[] = []
  const boxes: ObjectItem[] = []
  const battle: ObjectItem[] = []
  for (const plate of map.plates) {
    const broken = isPlateBroken(runtime, plate), active = isPlateActive(props.level, runtime, plate)
    const status = broken ? '损坏' : active ? '已激活' : plate.kind === 'hold' ? `${plateWeight(props.level, runtime, plate)}/${plate.requiredMembers || 1} 承重`
      : plate.kind === 'toggleColor' ? colorName(runtime.colorStates[plate.id] ?? plate.initialColor) : plate.timed ? `${plate.timed.seconds} 秒` : '待机'
    mechanisms.push({ id: plate.id, group: 'mechanism', label: '踏板', status, tone: broken ? 'warn' : active ? 'ok' : 'idle', locateId: plate.id })
  }
  for (const door of map.doors) {
    const open = isDoorOpen(runtime, door.id)
    mechanisms.push({ id: door.id, group: 'mechanism', label: '门', status: open ? '开启' : '关闭', tone: open ? 'ok' : 'idle', locateId: door.id })
  }
  for (const portal of map.portals) {
    const info = portalStateInfo(props.level, runtime, portal.id)
    if (!info) {
      mechanisms.push({ id: portal.id, group: 'mechanism', label: '传送门', status: '就绪', tone: 'active', locateId: portal.id })
      continue
    }
    const status = info.role === 'both' ? `↔ ${info.targetId}` : info.role === 'entry' ? `入口 → ${info.targetId}` : `出口 ← ${info.targetId}`
    mechanisms.push({ id: portal.id, group: 'mechanism', label: info.title, status, tone: info.role === 'exit' ? 'active' : 'ok', locateId: portal.id })
  }
  for (const terminal of map.terminals) {
    const hacked = runtime.terminalsHacked.includes(terminal.id)
    const turns = terminalTurns(runtime, terminal.id)
    const status = hacked ? '已破解' : terminal.rotate ? `${turns * 90}°` : terminal.dice ? '骰子' : '待机'
    mechanisms.push({ id: terminal.id, group: 'mechanism', label: terminal.rotate ? '旋转控制台' : terminal.dice ? '骰子控制台' : '控制台', status, tone: hacked ? 'ok' : turns ? 'active' : 'idle', locateId: terminal.id })
  }
  for (const bridge of map.bridges) {
    const present = isBridgePresent(runtime, bridge.id)
    mechanisms.push({ id: bridge.id, group: 'mechanism', label: '动态桥', status: present ? '展开' : '收起', tone: present ? 'ok' : 'idle', locateId: bridge.id })
  }
  for (const pad of map.capacityPads) {
    const active = runtime.latchActivated.includes(pad.id)
    boxes.push({ id: pad.id, group: 'box', label: '扩容格', status: `+${pad.members}`, tone: active ? 'ok' : 'idle', locateId: pad.id })
  }

  for (const goal of map.goals) {
    const collected = runtime.boxesCollected.includes(goal.id)
    boxes.push({ id: goal.id, group: 'box', label: goal.kind === 'final' ? '最终箱' : '目标箱', status: collected ? '已收集' : '未收集', tone: collected ? 'ok' : 'warn', locateId: goal.id })
  }
  for (const box of map.carryBoxes) {
    const carrier = boxCarrier(runtime, box.id)
    const position = boxPosition(runtime, 'carry', box.id, box)
    boxes.push({ id: box.id, group: 'box', label: '搬运箱', status: carrier ? `由 ${actorName(carrier)} 搬运` : position ? '待搬运' : '隐藏', tone: carrier ? 'active' : position ? 'idle' : 'warn', locateId: box.id })
  }
  for (const box of map.hackBoxes) {
    const carrier = boxCarrier(runtime, box.id)
    const position = boxPosition(runtime, 'hack', box.id, box)
    const charged = runtime.hackBoxesCharged.includes(box.id)
    boxes.push({ id: box.id, group: 'box', label: '黑客箱', status: carrier ? `由 ${actorName(carrier)} 搬运` : position ? (charged ? '已充能' : '未充能') : '隐藏', tone: carrier || charged ? 'active' : position ? 'idle' : 'warn', locateId: box.id })
  }
  for (const box of map.bombBoxes) {
    const carrier = boxCarrier(runtime, box.id)
    const position = boxPosition(runtime, 'bomb', box.id, box)
    const armed = runtime.bombBoxesArmed.includes(box.id)
    boxes.push({ id: box.id, group: 'box', label: '炸弹箱', status: carrier ? `由 ${actorName(carrier)} 搬运` : position ? (armed ? '已武装' : '未武装') : '隐藏', tone: carrier || armed ? 'active' : position ? 'idle' : 'warn', locateId: box.id })
  }
  for (const rock of map.rockClusters) {
    const broken = runtime.rocksBroken.includes(rock.id)
    battle.push({ id: rock.id, group: 'battle', label: '岩石群', status: broken ? '已击碎' : `${rock.cells.length} 格`, tone: broken ? 'ok' : 'warn', locateId: rock.id })
  }
  for (const rock of map.hardRocks) {
    battle.push({ id: rock.id, group: 'battle', label: '硬岩', status: '固定障碍', tone: 'idle', locateId: rock.id })
  }
  for (const rapture of map.raptureClusters) {
    const defeated = runtime.defeatedRaptures.includes(rapture.id)
    battle.push({ id: rapture.id, group: 'battle', label: '异构体群', status: defeated ? '已击败' : `需求 ${rapture.requiredMembers || '未知'} 人`, tone: defeated ? 'ok' : 'warn', locateId: rapture.id })
  }
  const sortItems = (list: ObjectItem[]) => list.sort((a, b) => naturalCompare(a.id, b.id))
  return [...sortItems(mechanisms), ...sortItems(boxes), ...sortItems(battle)]
})
const objectFilterOptions = computed(() => [
  { key: 'all' as const, label: '全部', count: objectItems.value.length },
  ...objectGroupOrder.map(group => ({ key: group as 'mechanism' | 'box' | 'battle', label: objectGroupLabels[group], count: objectItems.value.filter(item => item.group === group).length })),
])
const filteredObjectItems = computed(() => objectFilter.value === 'all'
  ? objectItems.value
  : objectItems.value.filter(item => item.group === objectFilter.value))

function partBadge(step: StepDefinition, index: number): string {
  if (step.part === 0 && props.level.steps[index + 1]?.part === 1) return '同时开始'
  if (step.part === 1 && props.level.steps[index - 1]?.part === 0) return '同时进行'
  if (step.part === 'pre') return '预移动'
  if (step.part === 'main') return '主行动'
  return ''
}

/** 将 `1S2W1D` 一类骰子指令拆成可单独着色的短按键，无法匹配时原样返回整串。 */
function rollTokens(rolls: string): string[] {
  return rolls.match(/\d+[A-Za-z]/g) || (rolls ? [rolls] : [])
}

/** 定位芯片在找不到对象时回退为文字提示，不抛出运行时错误。 */
function locateChip(segment: GuideSegment): void {
  if (segment.locate) focusTarget(segment.locate)
}

const progressPercent = computed(() => {
  const total = Math.max(1, props.level.steps.length)
  return Math.max(0, Math.min(100, stepIndex.value / total * 100))
})
const complete = computed(() => stepIndex.value >= props.level.steps.length && state.value.goalMet)

function onKeydown(event: KeyboardEvent): void {
  const target = event.target as HTMLElement | null
  if (target?.closest('input,textarea,select,[contenteditable]')) return
  if (event.key === 'ArrowRight') { event.preventDefault(); void nextManual() }
  else if (event.key === 'ArrowLeft') { event.preventDefault(); previous() }
  else if (event.key === ' ' && !target?.closest('button,a')) { event.preventDefault(); toggleAuto() }
  else if (event.key === 'Escape') stopAuto()
}

function onMotionChange(event: MediaQueryListEvent): void {
  reducedMotion.value = event.matches
  if (event.matches) cancelAnimation(false)
}

watch(() => props.level.id, () => {
  stopAuto()
  cancelAnimation(false)
  stepIndex.value = 0
  selected.value = null
  activeTab.value = 'steps'
  objectFilter.value = 'all'
})

watch(stepIndex, async index => {
  selected.value = null
  await nextTick()
  if (activeTab.value !== 'steps') return
  const list = stepListRef.value
  const item = list?.querySelector<HTMLElement>(`[data-step="${index}"]`)
  if (list && item) list.scrollTo({ top: Math.max(0, item.offsetTop - list.clientHeight / 2), behavior: reducedMotion.value ? 'auto' : 'smooth' })
})

onMounted(() => {
  motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)')
  reducedMotion.value = motionQuery.matches
  motionQuery.addEventListener('change', onMotionChange)
  document.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  stopAuto()
  cancelAnimation(false)
  motionQuery?.removeEventListener('change', onMotionChange)
  document.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <div class="ls-player-page">
    <header class="ls-level-header">
      <button class="ls-back-btn" type="button" @click="emit('exit')"><AppIcon name="undo" :size="14" />关卡目录</button>
      <div class="ls-head-title">
        <div class="ls-title-row">
          <span class="ls-kind-pill" :class="level.kind">{{ level.kind === 'ex' ? 'EX' : 'NORMAL' }}</span>
          <h2>{{ level.title }} <small>· 迷失地区</small></h2>
        </div>
      </div>
      <div class="ls-head-side">
        <div class="ls-stat-row">
          <span><b>{{ level.steps.length }}</b> 步</span>
          <span><b>{{ level.actors.length }}</b> 单位</span>
          <span><b>{{ level.stats.routes }}</b> 路线</span>
          <span><b>{{ level.map.width }}×{{ level.map.height }}</b> 地图</span>
        </div>
      </div>
      <div class="ls-region-nav">
        <button
          class="ls-back-btn" type="button" :disabled="!previousLevel"
          :title="previousLevel ? `上一地区：${previousLevel.title}` : '已经是第一个地区'" @click="switchLevel(previousLevel)"
        >上一地区</button>
        <button
          class="ls-back-btn" type="button" :disabled="!nextLevel"
          :title="nextLevel ? `下一地区：${nextLevel.title}` : '已经是最后一个地区'" @click="switchLevel(nextLevel)"
        >下一地区</button>
      </div>
    </header>

    <div class="ls-player-grid">
      <main class="ls-map-column">
        <section class="ls-actor-bar card">
          <button
            v-for="actor in actorBar" :key="actor.id" type="button" class="ls-actor-chip"
            :class="{ active: actor.id === activeActorId }" @click="focusActor(actor.id)"
          >
            <span class="ls-actor-avatar" :style="{ background: actor.color }"><img :src="iconFor(actor.kind)" alt="" /></span>
            <span class="ls-actor-copy">
              <strong>{{ actor.name }}</strong>
              <small v-if="actor.carrierId">搭载于 {{ actor.carrierName }}</small>
              <small v-else-if="actor.role === 'squad'">{{ actor.liveMembers }} 人 · ({{ actor.position.x }}, {{ actor.position.y }})</small>
              <small v-else>{{ actor.count && actor.count > 1 ? `×${actor.count} · ` : '' }}重量 {{ actor.weight }}<template v-if="actor.boxes.length"> · {{ actor.boxes.join(' / ') }}</template></small>
            </span>
            <i v-if="actor.id === activeActorId" class="ls-active-dot"></i>
          </button>
          <div v-if="actorBar.some(actor => actor.role === 'squad')" class="ls-capacity-pill">
            <span>编队容量</span><strong>{{ totalSquadMembers }} / {{ state.maxMembers || '—' }}</strong>
          </div>
        </section>

        <section class="ls-map-panel card">
          <div class="ls-map-stage">
            <LostSectorMap
              ref="mapRef" :level="level" :state="state" :routes="currentRoutes" :callouts="currentCallouts"
              :current-step="stepIndex" :visual-positions="visualPositions" :active-actor-id="activeActorId"
              :animating="animating" @select="onMapSelect"
            />
          </div>
          <div class="ls-inspector" :class="{ empty: !selectedInfo }">
            <template v-if="selectedInfo">
              <span class="ls-status-dot" :class="selectedInfo.tone"></span>
              <div class="ls-inspector-copy">
                <div class="ls-inspector-line"><strong>{{ selectedInfo.title }}</strong><code>{{ selectedInfo.id }}</code><span>{{ selectedInfo.kindLabel }}</span><em :class="selectedInfo.tone">{{ selectedInfo.status }}</em></div>
                <p>{{ selectedInfo.detail }}</p>
              </div>
              <button class="ls-inspector-close" type="button" aria-label="关闭对象详情" @click="selected = null"><AppIcon name="x" :size="12" /></button>
            </template>
            <template v-else>
              <span class="ls-inspector-hint"><AppIcon name="info-circle" :size="14" />点击地图上的踏板、门、箱子或角色查看实时状态；也可从右侧机关列表定位。</span>
            </template>
          </div>
        </section>
      </main>

      <aside class="ls-guide-panel card">
        <section class="ls-playback">
          <div class="ls-progress-head">
            <span class="ls-progress-label">攻略进度</span>
            <strong>{{ stepIndex }} <i>/ {{ level.steps.length }}</i></strong>
            <span v-if="complete" class="ls-complete"><AppIcon name="check" :size="12" />已完成</span>
          </div>
          <input
            class="ls-slider" type="range" min="0" :max="level.steps.length" :value="stepIndex"
            :style="{ '--progress': `${progressPercent}%` }" aria-label="攻略进度" @input="onSeek"
          />
          <div class="ls-controls">
            <button class="ls-btn icon-only" type="button" title="回到起点" aria-label="回到起点" :disabled="stepIndex === 0 || animating" @click="seek(0)">
              <AppIcon name="undo" :size="14" />
            </button>
            <button class="ls-btn" type="button" :disabled="stepIndex === 0 || animating" @click="previous">上一步</button>
            <button class="ls-btn primary" type="button" :disabled="animating || stepIndex >= level.steps.length" @click="nextManual">
              <span v-if="animating" class="ls-spinner"></span>{{ animating ? '播放中' : '下一步' }}<AppIcon v-if="!animating" name="arrow-right" :size="14" />
            </button>
            <button
              class="ls-btn icon-only auto" type="button" :class="{ active: autoPlaying }"
              :title="autoPlaying ? '暂停自动播放' : '自动播放'" :aria-label="autoPlaying ? '暂停自动播放' : '自动播放'"
              @click="toggleAuto"
            >
              <AppIcon :name="autoPlaying ? 'stop' : 'play'" :size="14" />
            </button>
          </div>
          <div class="ls-speed-row">
            <span>播放速度</span>
            <div class="ls-speed-buttons">
              <button v-for="option in [0.5, 1, 2, 4]" :key="option" type="button" :class="{ active: speed === option }" @click="speed = option">{{ option }}×</button>
            </div>
          </div>
        </section>

        <section class="ls-current-step">
          <template v-if="currentStep">
            <div class="ls-current-top">
              <span class="ls-current-label">当前步骤 {{ stepIndex + 1 }}</span>
              <span v-if="partBadge(currentStep, stepIndex)" class="ls-part-pill">{{ partBadge(currentStep, stepIndex) }}</span>
              <span v-if="currentStep.actorId" class="ls-step-actor"><i :style="{ background: actorColor(currentStep.actorId) }"></i>{{ actorName(currentStep.actorId) }}</span>
            </div>
            <div class="ls-current-text">
              <template v-for="(segment, index) in currentStep.segments" :key="index">
                <span v-if="segment.text">{{ segment.text }}</span>
                <button v-else-if="segment.chip" class="ls-chip" :class="segment.role" type="button" @click="locateChip(segment)">{{ segment.chip }}</button>
              </template>
            </div>
            <div v-if="currentSecondaryStep" class="ls-secondary-step">
              <span class="ls-secondary-label">同时</span>
              <span class="ls-secondary-text">
                <template v-for="(segment, index) in currentSecondaryStep.segments" :key="index">
                  <span v-if="segment.text">{{ segment.text }}</span>
                  <button v-else-if="segment.chip" class="ls-chip" :class="segment.role" type="button" @click="locateChip(segment)">{{ segment.chip }}</button>
                </template>
              </span>
            </div>
            <p v-if="currentStep.hint" class="ls-hint"><AppIcon name="lightbulb" :size="13" /><span>{{ currentStep.hint }}</span></p>
            <div v-if="currentStep.dice?.length" class="ls-dice-list">
              <div v-for="command in currentStep.dice" :key="`${command.consoleId}-${command.rolls}`" class="ls-dice-command">
                <span class="ls-dice-console">{{ command.consoleId }}</span>
                <span class="ls-rolls"><kbd v-for="(token, tokenIndex) in rollTokens(command.rolls)" :key="tokenIndex">{{ token }}</kbd></span>
              </div>
            </div>
            <div v-if="currentStep.preMoves?.length" class="ls-premoves">
              <span>预移动</span>
              <em v-for="(move, index) in currentStep.preMoves" :key="index">{{ actorName(move.actorId) }} → ({{ move.x }}, {{ move.y }})</em>
            </div>
          </template>
          <template v-else>
            <div class="ls-finish-row">
              <span class="ls-finish-icon"><AppIcon name="check" :size="18" /></span>
              <div>
                <span class="ls-current-label">攻略结束</span>
                <h4>{{ state.goalMet ? '全部步骤已完成' : '已到最终状态' }}</h4>
                <p>{{ targetDoneCount }} / {{ targetItems.length }} 项目标已达成</p>
              </div>
            </div>
          </template>
        </section>

        <nav class="ls-tabs" aria-label="攻略信息">
          <button type="button" :class="{ active: activeTab === 'steps' }" @click="activeTab = 'steps'">步骤 <span>{{ level.steps.length }}</span></button>
          <button type="button" :class="{ active: activeTab === 'targets' }" @click="activeTab = 'targets'">目标 <span>{{ targetDoneCount }}/{{ targetItems.length }}</span></button>
          <button type="button" :class="{ active: activeTab === 'objects' }" @click="activeTab = 'objects'">机关 <span>{{ objectItems.length }}</span></button>
        </nav>

        <div class="ls-tab-body">
          <div v-if="activeTab === 'steps'" ref="stepListRef" class="ls-step-list">
            <div
              v-for="(step, index) in level.steps" :key="index" class="ls-step-item" :data-step="index"
              :class="{ active: index === stepIndex, done: index < stepIndex }" @click="seek(index)"
            >
              <span class="ls-step-num">{{ index + 1 }}</span>
              <span class="ls-step-copy">
                <span class="ls-step-meta">
                  <i :style="{ background: actorColor(step.actorId) }"></i>{{ actorName(step.actorId) }}
                  <em v-if="partBadge(step, index)">{{ partBadge(step, index) }}</em>
                  <em v-if="step.dice?.length" class="dice">骰子</em>
                </span>
                <span class="ls-step-text">
                  <template v-for="(segment, segmentIndex) in step.segments" :key="segmentIndex">
                    <span v-if="segment.text">{{ segment.text }}</span>
                    <span v-else-if="segment.chip" class="ls-inline-chip" :class="segment.role" @click.stop="locateChip(segment)">{{ segment.chip }}</span>
                  </template>
                </span>
              </span>
            </div>
          </div>

          <div v-else-if="activeTab === 'targets'" ref="targetListRef" class="ls-target-list">
            <div class="ls-target-summary">
              <div><strong>攻略终态目标</strong><span>由终帧与初始状态对比生成，实时显示当前是否达成</span></div>
              <b>{{ targetDoneCount }} / {{ targetItems.length }}</b>
            </div>
            <div v-if="!targetItems.length" class="ls-empty-state">本关以收集目标箱为主，按左侧步骤推进即可。</div>
            <template v-for="group in targetGroups" :key="group.group">
              <h4 class="ls-target-group">{{ group.group }}<span>{{ group.items.length }} 项</span></h4>
              <div
                v-for="item in group.items" :key="item.id" class="ls-target-item" :class="{ done: item.done }"
                @click="focusTarget(item.locateId)"
              >
                <span class="ls-check"><AppIcon v-if="item.done" name="check" :size="11" /></span>
                <span class="ls-target-copy"><strong>{{ item.label }}</strong><small>{{ item.detail }}</small></span>
              </div>
            </template>
          </div>

          <div v-else class="ls-object-panel">
            <div class="ls-object-filters">
              <button
                v-for="option in objectFilterOptions" :key="option.key" type="button"
                :class="{ active: objectFilter === option.key }" @click="objectFilter = option.key"
              >{{ option.label }}<span>{{ option.count }}</span></button>
            </div>
            <div ref="objectListRef" class="ls-object-list">
              <div v-for="item in filteredObjectItems" :key="`${item.group}-${item.id}`" class="ls-object-item" @click="focusTarget(item.locateId)">
                <span class="ls-object-dot" :class="item.tone"></span>
                <span class="ls-object-copy"><strong>{{ item.id }}</strong><small>{{ item.label }} · {{ objectGroupLabels[item.group] }}</small></span>
                <span class="ls-status-pill" :class="item.tone">{{ item.status }}</span>
              </div>
            </div>
          </div>
        </div>

        <footer class="ls-key-hint"><kbd>←</kbd><kbd>→</kbd> 切换步骤 · <kbd>Space</kbd> 自动播放</footer>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.ls-player-page { display: flex; flex-direction: column; gap: 14px; max-width: 1720px; margin: 0 auto; }
.ls-level-header { display: flex; gap: 16px; align-items: center; padding: 14px 18px; border: 1px solid rgba(0,153,255,.2); border-radius: 16px; color: var(--text); background: radial-gradient(680px 220px at 88% 0, rgba(0,153,255,.13), transparent 64%), linear-gradient(125deg, #f4f9ff 0%, #f5f7fa 55%, #edf6ff 100%); box-shadow: var(--shadow); }
.ls-back-btn { display: inline-flex; gap: 6px; align-items: center; flex: none; height: 34px; padding: 0 13px; border: 1px solid rgba(15,23,42,.16); border-radius: 9px; color: var(--text); background: #ffffff; box-shadow: 0 1px 2px rgba(15,23,42,.06); font-size: 12.5px; font-weight: 600; transition: border-color .15s, color .15s, background .15s; }
.ls-back-btn:hover:not(:disabled) { border-color: var(--accent); color: var(--accent); background: #f0f8ff; }
.ls-back-btn:disabled { opacity: .42; cursor: not-allowed; }
.ls-region-nav { display: flex; gap: 6px; align-items: center; flex: none; }
.ls-head-title { min-width: 0; flex: 1; }
.ls-title-row { display: flex; gap: 10px; align-items: center; }
.ls-kind-pill { flex: none; padding: 3px 8px; border: 1px solid rgba(0,153,255,.32); border-radius: 6px; color: #0077cc; background: rgba(0,153,255,.12); font: 800 9.5px 'Cascadia Code', Consolas, monospace; letter-spacing: .08em; }
.ls-kind-pill.ex { border-color: rgba(217,119,6,.36); color: #b45309; background: rgba(245,158,11,.16); }
.ls-title-row h2 { margin: 0; color: var(--text); font-size: 21px; line-height: 1.25; }
.ls-title-row h2 small { color: var(--text-2); font-size: 13px; font-weight: 500; }
.ls-head-side { display: flex; flex: none; flex-direction: column; gap: 7px; align-items: flex-end; }
.ls-stat-row { display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }
.ls-stat-row span { padding: 3px 9px; border: 1px solid var(--border); border-radius: 7px; color: var(--text-2); background: rgba(255,255,255,.82); font-size: 11px; white-space: nowrap; }
.ls-stat-row b { color: var(--text); font-weight: 700; }
:root[data-theme='dark'] .ls-level-header { border-color: rgba(64,176,255,.26); background: radial-gradient(720px 220px at 88% 0, rgba(0,153,255,.18), transparent 65%), linear-gradient(125deg, #17212c 0%, #141920 55%, #16202a 100%); }
:root[data-theme='dark'] .ls-back-btn { border-color: rgba(148,210,240,.34); color: #eef7ff; background: rgba(255,255,255,.1); box-shadow: none; }
:root[data-theme='dark'] .ls-back-btn:hover:not(:disabled) { border-color: #64cbff; color: #ffffff; background: rgba(0,153,255,.24); }
:root[data-theme='dark'] .ls-kind-pill { border-color: rgba(64,176,255,.42); color: #8ad8ff; background: rgba(0,153,255,.18); }
:root[data-theme='dark'] .ls-kind-pill.ex { border-color: rgba(255,199,109,.45); color: #ffe09e; background: rgba(255,174,76,.18); }
:root[data-theme='dark'] .ls-stat-row span { border-color: rgba(255,255,255,.12); color: #b5cad6; background: rgba(255,255,255,.07); }
:root[data-theme='dark'] .ls-stat-row b { color: #f3faff; }

.ls-player-grid { display: grid; grid-template-columns: minmax(0,1fr) minmax(350px,390px); gap: 14px; height: calc(100vh - 245px); min-height: 600px; align-items: stretch; }
.ls-map-column { display: flex; flex-direction: column; gap: 10px; min-width: 0; min-height: 0; }
.ls-actor-bar { display: flex; flex: none; gap: 7px; align-items: center; min-height: 58px; padding: 7px 8px; overflow-x: auto; }
.ls-actor-chip { position: relative; display: flex; flex: none; gap: 8px; align-items: center; max-width: 195px; padding: 5px 11px 5px 5px; border: 1px solid var(--border); border-radius: 10px; color: var(--text-2); background: var(--card-2); text-align: left; }
.ls-actor-chip:hover { border-color: var(--button-border-hover); background: var(--button-bg-hover); }
.ls-actor-chip.active { border-color: var(--accent); background: var(--accent-soft); }
.ls-actor-avatar { display: inline-flex; flex: none; align-items: center; justify-content: center; width: 34px; height: 34px; border: 1px solid rgba(255,255,255,.24); border-radius: 9px; box-shadow: inset 0 0 0 1px rgba(4,20,28,.3), 0 3px 8px rgba(0,0,0,.22); }
.ls-actor-avatar img { width: 22px; height: 22px; object-fit: contain; filter: drop-shadow(0 1px 1px rgba(0,0,0,.35)); }
.ls-actor-copy { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.ls-actor-copy strong { overflow: hidden; color: var(--text); font-size: 12px; text-overflow: ellipsis; white-space: nowrap; }
.ls-actor-copy small { overflow: hidden; color: var(--text-3); font-size: 10px; text-overflow: ellipsis; white-space: nowrap; }
.ls-active-dot { position: absolute; top: 5px; right: 5px; width: 6px; height: 6px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 6px var(--accent); }
.ls-capacity-pill { display: flex; flex: none; flex-direction: column; gap: 1px; margin-left: auto; padding: 3px 10px 3px 14px; border-left: 1px solid var(--border); color: var(--text-3); font-size: 10px; white-space: nowrap; }
.ls-capacity-pill strong { color: var(--text); font: 700 12px 'Cascadia Code', Consolas, monospace; }

.ls-map-panel { display: flex; flex: 1; flex-direction: column; min-height: 0; overflow: hidden; }
.ls-map-stage { position: relative; flex: 1; min-height: 0; background: #08151f; }
.ls-inspector { display: flex; flex: none; gap: 8px; align-items: center; min-height: 34px; padding: 6px 12px; border-top: 1px solid var(--border); color: var(--text-2); background: var(--card); font-size: 11.5px; line-height: 1.35; }
.ls-inspector.empty { color: var(--text-3); }
.ls-inspector-hint { display: inline-flex; gap: 6px; align-items: center; line-height: 1.35; }
.ls-status-dot { width: 9px; height: 9px; border-radius: 50%; flex: none; background: #859ca7; }
.ls-status-dot.ok { background: var(--green); box-shadow: 0 0 8px rgba(34,197,94,.45); }
.ls-status-dot.active { background: var(--accent); box-shadow: 0 0 8px rgba(0,153,255,.45); }
.ls-status-dot.warn { background: var(--yellow); box-shadow: 0 0 8px rgba(255,122,61,.38); }
.ls-inspector-copy { min-width: 0; flex: 1; }
.ls-inspector-line { display: flex; gap: 7px; align-items: center; flex-wrap: wrap; }
.ls-inspector-line strong { color: var(--text); font-size: 13px; }
.ls-inspector-line code { padding: 2px 5px; border-radius: 4px; color: var(--text-3); background: var(--card-2); font: 10px 'Cascadia Code', Consolas, monospace; }
.ls-inspector-line > span { color: var(--text-3); font-size: 10.5px; }
.ls-inspector-line em { padding: 2px 7px; border-radius: 999px; background: var(--card-2); font-size: 10.5px; font-style: normal; font-weight: 650; }
.ls-inspector-line em.ok { color: var(--green); background: var(--green-soft); }
.ls-inspector-line em.active { color: var(--accent); background: var(--accent-soft); }
.ls-inspector-line em.warn { color: var(--yellow); background: var(--yellow-soft); }
.ls-inspector-copy p { margin-top: 3px; overflow: hidden; color: var(--text-3); font-size: 10.5px; text-overflow: ellipsis; white-space: nowrap; }
.ls-inspector-close { display: inline-flex; flex: none; align-items: center; justify-content: center; width: 26px; height: 26px; border: 0; border-radius: 7px; color: var(--text-3); background: transparent; }
.ls-inspector-close:hover { color: var(--text); background: var(--card-2); }

.ls-guide-panel { display: flex; flex-direction: column; min-height: 0; overflow: hidden; }
.ls-playback { flex: none; padding: 15px 16px 13px; border-bottom: 1px solid var(--border); }
.ls-progress-head { display: flex; gap: 8px; align-items: baseline; }
.ls-progress-label { color: var(--text-2); font-size: 12px; font-weight: 650; }
.ls-progress-head strong { color: var(--text); font: 700 20px 'Cascadia Code', Consolas, monospace; }
.ls-progress-head strong i { color: var(--text-3); font-size: 12px; font-style: normal; font-weight: 500; }
.ls-complete { display: inline-flex; gap: 4px; align-items: center; margin-left: auto; color: var(--green); font-size: 11px; font-weight: 650; }
.ls-slider { width: 100%; height: 6px; margin: 12px 0 14px; border-radius: 999px; outline: none; appearance: none; background: linear-gradient(90deg, var(--accent) var(--progress), var(--card-3) var(--progress)); cursor: pointer; }
.ls-slider::-webkit-slider-thumb { width: 14px; height: 14px; border: 2px solid var(--accent); border-radius: 50%; appearance: none; background: #dffaff; box-shadow: 0 0 0 3px var(--accent-soft); }
.ls-slider::-moz-range-thumb { width: 12px; height: 12px; border: 2px solid var(--accent); border-radius: 50%; background: #dffaff; }
.ls-controls { display: grid; grid-template-columns: 36px minmax(0,1fr) minmax(0,1fr) 36px; gap: 6px; }
.ls-btn { display: inline-flex; gap: 5px; align-items: center; justify-content: center; height: 36px; padding: 0 10px; border: 1px solid var(--button-border); border-radius: 9px; color: var(--text); background: var(--button-bg); font-size: 12px; font-weight: 650; white-space: nowrap; }
.ls-btn:hover:not(:disabled) { border-color: var(--button-border-hover); color: var(--accent); background: var(--button-bg-hover); }
.ls-btn:disabled { opacity: .4; cursor: not-allowed; }
.ls-btn.icon-only { padding: 0; }
.ls-btn.primary { border-color: #69ddf8; color: #041b24; background: linear-gradient(135deg, #5ed8f5, #2da5ee); box-shadow: 0 4px 12px rgba(30,159,212,.2); }
.ls-btn.primary:hover:not(:disabled) { border-color: #c5f8ff; color: #021319; background: linear-gradient(135deg, #8be8ff, #53c5fa); }
.ls-btn.auto.active { border-color: var(--accent); color: var(--accent); background: var(--accent-soft); }
.ls-spinner { width: 12px; height: 12px; margin-right: 2px; border: 2px solid rgba(4,27,36,.3); border-top-color: #041b24; border-radius: 50%; animation: ls-spin .8s linear infinite; }
.ls-speed-row { display: flex; align-items: center; justify-content: space-between; margin-top: 10px; color: var(--text-3); font-size: 10.5px; }
.ls-speed-buttons { display: flex; gap: 4px; }
.ls-speed-buttons button { min-width: 39px; height: 24px; padding: 0 7px; border: 1px solid var(--border); border-radius: 6px; color: var(--text-2); background: var(--card-2); font-size: 10.5px; }
.ls-speed-buttons button.active { border-color: var(--accent); color: var(--accent); background: var(--accent-soft); font-weight: 700; }

.ls-current-step { flex: none; padding: 13px 16px; border-bottom: 1px solid var(--border); }
.ls-current-top { display: flex; gap: 7px; align-items: center; flex-wrap: wrap; }
.ls-current-label { color: var(--accent); font-size: 10.5px; font-weight: 750; letter-spacing: .05em; }
.ls-part-pill { padding: 2px 7px; border-radius: 999px; color: #cb7a16; background: rgba(255,167,65,.15); font-size: 9.5px; font-weight: 650; }
:root[data-theme='dark'] .ls-part-pill { color: #ffdc9a; }
.ls-step-actor { display: inline-flex; gap: 5px; align-items: center; margin-left: auto; color: var(--text-2); font-size: 10.5px; }
.ls-step-actor i { width: 7px; height: 7px; border-radius: 50%; }
.ls-current-text { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 3px; margin-top: 8px; color: var(--text); font-size: 14.5px; font-weight: 650; line-height: 1.75; }
.ls-chip { display: inline-flex; align-items: center; margin: 0 1px; padding: 1px 8px; border: 1px solid rgba(56,166,198,.4); border-radius: 7px; color: #168bb1; background: rgba(30,163,205,.1); font-size: 12px; font-weight: 750; line-height: 1.55; }
.ls-chip:hover { border-color: var(--accent); background: var(--accent-soft); }
.ls-chip.target { border-color: rgba(225,145,35,.48); color: #c46d0e; background: rgba(255,165,61,.12); }
.ls-chip.via { border-color: rgba(33,165,197,.44); color: #0b91b9; background: rgba(30,164,200,.1); }
.ls-chip.exit { border-color: rgba(132,91,224,.45); color: #7650c7; background: rgba(131,94,219,.1); }
.ls-chip.near { border-color: var(--border-light); color: var(--text-2); background: var(--card-2); }
:root[data-theme='dark'] .ls-chip { color: #9deaff; }
:root[data-theme='dark'] .ls-chip.target { color: #ffe1a4; }
:root[data-theme='dark'] .ls-chip.exit { color: #d4baff; }
:root[data-theme='dark'] .ls-chip.near { color: var(--text-2); }
.ls-secondary-step { display: flex; gap: 8px; align-items: flex-start; margin-top: 9px; padding: 8px 10px; border-left: 2px solid var(--yellow); border-radius: 0 8px 8px 0; background: var(--yellow-soft); }
.ls-secondary-label { flex: none; padding: 2px 6px; border-radius: 5px; color: var(--yellow); background: var(--card); font-size: 9.5px; font-weight: 750; }
.ls-secondary-text { color: var(--text-2); font-size: 11.5px; line-height: 1.65; }
.ls-hint { display: flex; gap: 7px; align-items: flex-start; margin-top: 9px; padding: 8px 10px; border: 1px solid rgba(255,178,73,.25); border-radius: 8px; color: var(--text-2); background: rgba(255,174,69,.07); font-size: 11px; line-height: 1.55; }
.ls-hint .app-icon { flex: none; margin-top: 1px; color: #ff9f48; }
.ls-dice-list { display: flex; flex-direction: column; gap: 6px; margin-top: 9px; }
.ls-dice-command { display: flex; gap: 8px; align-items: center; padding: 6px 8px; border: 1px solid var(--border); border-radius: 8px; background: var(--card-2); }
.ls-dice-console { flex: none; color: var(--text); font: 700 11px 'Cascadia Code', Consolas, monospace; }
.ls-rolls { display: flex; gap: 3px; flex-wrap: wrap; }
.ls-rolls kbd { min-width: 24px; padding: 2px 5px; border: 1px solid var(--border-light); border-bottom-width: 2px; border-radius: 5px; color: var(--text); background: var(--card); font: 700 10px 'Cascadia Code', Consolas, monospace; text-align: center; }
.ls-premoves { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; margin-top: 8px; color: var(--text-3); font-size: 10px; }
.ls-premoves span { color: var(--text-2); font-weight: 650; }
.ls-premoves em { padding: 2px 6px; border-radius: 5px; color: var(--text-2); background: var(--card-2); font-style: normal; }
.ls-finish-row { display: flex; gap: 12px; align-items: center; }
.ls-finish-icon { display: inline-flex; flex: none; align-items: center; justify-content: center; width: 38px; height: 38px; border: 1px solid rgba(34,197,94,.3); border-radius: 50%; color: var(--green); background: var(--green-soft); }
.ls-finish-row h4 { margin-top: 3px; font-size: 15px; }
.ls-finish-row p { margin-top: 2px; color: var(--text-3); font-size: 11px; }

.ls-tabs { display: flex; flex: none; gap: 2px; padding: 0 12px; border-bottom: 1px solid var(--border); background: var(--card); }
.ls-tabs button { position: relative; padding: 10px 12px 9px; border: 0; color: var(--text-3); background: transparent; font-size: 12px; font-weight: 650; }
.ls-tabs button:hover { color: var(--text); }
.ls-tabs button.active { color: var(--text); }
.ls-tabs button.active::after { position: absolute; right: 11px; bottom: -1px; left: 11px; height: 2px; border-radius: 2px; background: var(--accent); content: ''; }
.ls-tabs button span { margin-left: 4px; color: var(--text-3); font: 10px 'Cascadia Code', Consolas, monospace; }
.ls-tabs button.active span { color: var(--accent); }
.ls-tab-body { position: relative; flex: 1; min-height: 0; overflow: hidden; }

.ls-step-list, .ls-target-list, .ls-object-list { height: 100%; padding: 4px 7px 10px; overflow: auto; }
.ls-step-item { display: grid; grid-template-columns: 27px minmax(0,1fr); gap: 8px; margin: 3px 0; padding: 9px 8px; border: 1px solid transparent; border-radius: 9px; color: var(--text-2); cursor: pointer; }
.ls-step-item:hover { background: var(--card-2); }
.ls-step-item.active { border-color: var(--border-light); color: var(--text); background: var(--accent-soft); }
.ls-step-item.done { color: var(--text-3); }
.ls-step-num { display: inline-flex; align-items: center; justify-content: center; width: 25px; height: 25px; border-radius: 7px; color: var(--text-3); background: var(--card-2); font: 700 10.5px 'Cascadia Code', Consolas, monospace; }
.ls-step-item.active .ls-step-num { color: #fff; background: var(--accent); }
.ls-step-item.done .ls-step-num { color: var(--green); background: var(--green-soft); }
.ls-step-copy { min-width: 0; }
.ls-step-meta { display: flex; gap: 5px; align-items: center; color: var(--text-3); font-size: 10px; }
.ls-step-meta i { width: 6px; height: 6px; border-radius: 50%; }
.ls-step-meta em { padding: 1px 5px; border-radius: 4px; color: var(--text-2); background: var(--card-2); font-size: 9px; font-style: normal; }
.ls-step-meta em.dice { color: #9c6ee0; background: rgba(131,92,213,.12); }
:root[data-theme='dark'] .ls-step-meta em.dice { color: #d5b5ff; }
.ls-step-text { display: block; margin-top: 4px; font-size: 11.5px; line-height: 1.62; overflow-wrap: anywhere; }
.ls-inline-chip { display: inline-block; margin: 0 2px; padding: 0 5px; border: 1px solid rgba(52,164,197,.36); border-radius: 4px; color: #168cb2; background: rgba(30,163,205,.09); font-size: 10.5px; font-weight: 650; cursor: pointer; }
.ls-inline-chip.target { border-color: rgba(224,145,37,.45); color: #c06b0e; background: rgba(255,165,61,.11); }
.ls-inline-chip.exit { border-color: rgba(132,91,224,.42); color: #7650c7; background: rgba(131,94,219,.09); }
:root[data-theme='dark'] .ls-inline-chip { color: #9deaff; }
:root[data-theme='dark'] .ls-inline-chip.target { color: #ffe1a4; }
:root[data-theme='dark'] .ls-inline-chip.exit { color: #d4baff; }

.ls-target-summary { display: flex; gap: 12px; align-items: center; justify-content: space-between; margin: 10px 8px 8px; padding: 11px 12px; border: 1px solid var(--border); border-radius: 10px; background: var(--card-2); }
.ls-target-summary strong { display: block; font-size: 12.5px; }
.ls-target-summary span { display: block; margin-top: 3px; color: var(--text-3); font-size: 10px; line-height: 1.45; }
.ls-target-summary b { color: var(--accent); font: 700 17px 'Cascadia Code', Consolas, monospace; white-space: nowrap; }
.ls-target-group { display: flex; justify-content: space-between; margin: 14px 9px 5px; color: var(--text-2); font-size: 10.5px; letter-spacing: .05em; }
.ls-target-group span { color: var(--text-3); font-weight: 500; letter-spacing: 0; }
.ls-target-item { display: flex; gap: 9px; align-items: flex-start; padding: 8px 9px; border-radius: 8px; cursor: pointer; }
.ls-target-item:hover { background: var(--card-2); }
.ls-check { display: inline-flex; flex: none; align-items: center; justify-content: center; width: 17px; height: 17px; margin-top: 1px; border: 1.5px solid var(--border-light); border-radius: 50%; color: #fff; background: transparent; }
.ls-target-item.done .ls-check { border-color: var(--green); background: var(--green); }
.ls-target-copy { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.ls-target-copy strong { color: var(--text); font-size: 11.5px; }
.ls-target-item.done .ls-target-copy strong { color: var(--text-2); }
.ls-target-copy small { color: var(--text-3); font-size: 10px; line-height: 1.4; }
.ls-empty-state { margin: 18px 10px; padding: 18px; border: 1px dashed var(--border-light); border-radius: 10px; color: var(--text-3); font-size: 11.5px; line-height: 1.6; text-align: center; }

.ls-object-panel { display: flex; flex-direction: column; height: 100%; min-height: 0; }
.ls-object-filters { display: flex; flex: none; gap: 5px; flex-wrap: wrap; padding: 9px 10px 7px; border-bottom: 1px solid var(--border); }
.ls-object-filters button { display: inline-flex; gap: 4px; align-items: center; height: 25px; padding: 0 8px; border: 1px solid var(--border); border-radius: 999px; color: var(--text-2); background: var(--card-2); font-size: 10px; }
.ls-object-filters button span { color: var(--text-3); font: 9.5px 'Cascadia Code', Consolas, monospace; }
.ls-object-filters button.active { border-color: var(--accent); color: var(--accent); background: var(--accent-soft); }
.ls-object-item { display: flex; gap: 8px; align-items: center; margin: 2px 0; padding: 7px 9px; border-radius: 8px; cursor: pointer; }
.ls-object-item:hover { background: var(--card-2); }
.ls-object-dot { flex: none; width: 7px; height: 7px; border-radius: 50%; background: #8ca4ae; }
.ls-object-dot.ok { background: var(--green); } .ls-object-dot.active { background: var(--accent); } .ls-object-dot.warn { background: var(--yellow); }
.ls-object-copy { display: flex; flex: 1; flex-direction: column; gap: 1px; min-width: 0; }
.ls-object-copy strong { color: var(--text); font: 700 11.5px 'Cascadia Code', Consolas, monospace; }
.ls-object-copy small { color: var(--text-3); font-size: 10px; }
.ls-status-pill { flex: none; padding: 2px 7px; border-radius: 999px; color: var(--text-3); background: var(--card-2); font-size: 9.5px; white-space: nowrap; }
.ls-status-pill.ok { color: var(--green); background: var(--green-soft); }
.ls-status-pill.active { color: var(--accent); background: var(--accent-soft); }
.ls-status-pill.warn { color: var(--yellow); background: var(--yellow-soft); }
.ls-key-hint { display: flex; flex: none; gap: 5px; align-items: center; justify-content: center; min-height: 34px; padding: 6px 12px; border-top: 1px solid var(--border); color: var(--text-3); background: var(--card); font-size: 11.5px; line-height: 1.35; text-align: center; }
.ls-key-hint kbd { padding: 1px 5px; border: 1px solid var(--border); border-bottom-width: 2px; border-radius: 4px; color: var(--text-2); background: var(--card-2); font: 10.5px 'Cascadia Code', Consolas, monospace; }

@keyframes ls-spin { to { transform: rotate(360deg); } }
@media (max-width: 1400px) { .ls-player-grid { grid-template-columns: minmax(0,1fr) minmax(330px,360px); } .ls-title-row h2 { font-size: 19px; } .ls-head-side { max-width: 340px; } }
@media (max-width: 1260px) {
  .ls-level-header { flex-wrap: wrap; } .ls-head-side { align-items: flex-start; max-width: none; } .ls-stat-row { justify-content: flex-start; }
  .ls-player-grid { grid-template-columns: 1fr; height: auto; min-height: 0; }
  .ls-map-column { height: min(68vh, 720px); min-height: 560px; }
  .ls-guide-panel { height: 720px; }
}
@media (prefers-reduced-motion: reduce) { .ls-spinner { animation: none; } }
</style>
