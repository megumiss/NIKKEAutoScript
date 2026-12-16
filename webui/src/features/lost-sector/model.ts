import { uiLanguage } from '../../i18n'

export type LocalizedText = { 'zh-CN': string; 'en-US': string; 'ja-JP': string }
export type GridPoint = { x: number; y: number }
export type ActorKind = 'squad' | 'robot'
export type EntityKind = 'plate' | 'door' | 'portal' | 'goal' | 'enemy' | 'rock' | 'box' | 'terminal' | 'bridge' | 'capacity' | 'hazard'
export type TerrainKind = 'floor' | 'flight'

export interface TimedPoint extends GridPoint { time?: number }
export interface EntityRuntime {
  position?: GridPoint
  carrierId?: string | null
  open?: boolean
  active?: boolean
  color?: string
  collected?: boolean
  defeated?: boolean
  broken?: boolean
  repaired?: boolean
  charged?: boolean
  armed?: boolean
  detonated?: boolean
  present?: boolean
  angle?: number
  faces?: string[]
  value?: string | number
}
export interface ActorRuntime {
  position: GridPoint
  members?: number
  carrierId?: string | null
  active?: boolean
  asleep?: boolean
}
export interface RuntimePatch {
  actors?: Record<string, Partial<ActorRuntime>>
  entities?: Record<string, Partial<EntityRuntime>>
  maxMembers?: number
  goalMet?: boolean
}
export interface RuntimeState {
  actors: Record<string, ActorRuntime>
  entities: Record<string, EntityRuntime>
  maxMembers: number
  goalMet: boolean
}

export interface MapEntity {
  id: string
  kind: EntityKind
  label: string
  position: GridPoint
  cells?: GridPoint[]
  size?: [number, number]
  orientation?: 'horizontal' | 'vertical'
  variant?: string
  requiredMembers?: number
  seconds?: number
  targetId?: string
  targetIds?: string[]
  meta?: Record<string, unknown>
  initial?: EntityRuntime
}
export interface ActorDefinition {
  id: string
  kind: ActorKind
  name: LocalizedText
  position: GridPoint
  robotType?: 'basic' | 'carrier' | 'flyingCarrier' | 'punch' | 'hack' | 'transport' | 'repair' | 'insulator' | 'bridge' | 'flyingBridge'
  members?: number
  weight?: number
  color?: string
}
export interface LevelMap {
  width: number
  height: number
  rows: string[]
  entities: MapEntity[]
}
export interface RouteSegment {
  id: string
  actorId: string
  kind: 'walk' | 'jump' | 'flight' | 'wait' | 'rotate'
  points: TimedPoint[]
  phase?: 'pre' | 'main'
  track?: number
  duration?: number
  label?: LocalizedText
}
export interface LevelStep {
  title: LocalizedText
  detail?: LocalizedText
  actorId?: string
  routeIds?: string[]
  part?: number
  timelineId?: string
}
export interface LevelFrame {
  patch?: RuntimePatch
  routes?: RouteSegment[]
  events?: { time: number; patch: RuntimePatch }[]
}
export interface LevelDefinition {
  schemaVersion: 1
  id: string
  order?: number
  title: LocalizedText
  subtitle?: LocalizedText
  unlock?: string
  source?: { name: string; url: string; version: string }
  map: LevelMap
  actors: ActorDefinition[]
  initialState?: RuntimePatch
  steps: LevelStep[]
  frames: LevelFrame[]
}

export const TERRAIN_CHARS: Record<string, TerrainKind | undefined> = { '.': 'floor', '~': 'flight' }

/** 按当前界面语言读取关卡文案，缺少翻译时回退简体中文。 */
export function localized(text: LocalizedText | string | undefined): string {
  if (!text) return ''
  if (typeof text === 'string') return text
  return text[uiLanguage.value as keyof LocalizedText] || text['zh-CN']
}

/** 返回地形字符对应的类型；空白和未知字符均视为不参与绘制的空洞。 */
export function terrainAt(map: LevelMap, x: number, y: number): TerrainKind | undefined {
  if (x < 0 || y < 0 || x >= map.width || y >= map.height) return undefined
  return TERRAIN_CHARS[map.rows[y]?.[x] || ' ']
}

function clone<T>(value: T): T { return JSON.parse(JSON.stringify(value)) as T }

/** 合并稀疏帧补丁；缺失字段保持原值，实体与角色按稳定 ID 逐项更新。 */
export function applyPatch(state: RuntimeState, patch?: RuntimePatch): RuntimeState {
  if (!patch) return state
  for (const [id, value] of Object.entries(patch.actors || {})) {
    if (state.actors[id]) state.actors[id] = { ...state.actors[id], ...clone(value) }
  }
  for (const [id, value] of Object.entries(patch.entities || {})) {
    state.entities[id] = { ...state.entities[id], ...clone(value) }
  }
  if (patch.maxMembers !== undefined) state.maxMembers = patch.maxMembers
  if (patch.goalMet !== undefined) state.goalMet = patch.goalMet
  return state
}

/** 从角色定义和初始补丁生成完整首帧，运输搭载等关系使用显式 carrierId 表达。 */
export function initialRuntime(level: LevelDefinition): RuntimeState {
  const state: RuntimeState = {
    actors: Object.fromEntries(level.actors.map(actor => [actor.id, {
      position: clone(actor.position), members: actor.members, carrierId: null, active: true, asleep: false,
    }])),
    entities: Object.fromEntries(level.map.entities.map(entity => [entity.id, clone(entity.initial || {})])),
    maxMembers: level.actors.reduce((sum, actor) => sum + (actor.members || 0), 0),
    goalMet: false,
  }
  return applyPatch(state, level.initialState)
}

/** 预物化全部帧，保证任意跳步、倒放和拖动进度都不会漏掉中间稀疏补丁。 */
export function materializeStates(level: LevelDefinition): RuntimeState[] {
  let state = initialRuntime(level)
  const states: RuntimeState[] = [clone(state)]
  for (let index = 1; index <= level.steps.length; index++) {
    state = applyPatch(state, level.frames[index]?.patch)
    states.push(clone(state))
  }
  return states
}

function validPoint(point: GridPoint): boolean {
  return Boolean(point && Number.isFinite(point.x) && Number.isFinite(point.y))
}

/** 校验导入关卡的尺寸、坐标、引用和帧数，错误集中返回，避免地图加载后才出现空引用。 */
export function validateLevel(level: LevelDefinition): string[] {
  const errors: string[] = []
  if (!level || level.schemaVersion !== 1) return ['schemaVersion 必须为 1']
  if (!level.map || !Array.isArray(level.map.rows) || !Array.isArray(level.map.entities)
      || !Array.isArray(level.actors) || !Array.isArray(level.steps) || !Array.isArray(level.frames)) {
    return ['map、actors、steps 和 frames 必须使用完整数组结构']
  }
  if (!/^[a-z0-9][a-z0-9-]*$/i.test(level.id || '')) errors.push('关卡 ID 格式无效')
  if (!Number.isInteger(level.map?.width) || !Number.isInteger(level.map?.height) || level.map.width < 1 || level.map.height < 1) errors.push('地图尺寸无效')
  if (level.map.rows?.length !== level.map.height) errors.push('地图行数与 height 不一致')
  level.map.rows?.forEach((row, index) => { if (row.length !== level.map.width) errors.push(`地图第 ${index + 1} 行宽度不一致`) })
  const actorIds = new Set<string>()
  for (const actor of level.actors || []) {
    if (actorIds.has(actor.id)) errors.push(`重复角色 ID：${actor.id}`)
    actorIds.add(actor.id)
    if (!validPoint(actor.position)) errors.push(`角色 ${actor.id} 坐标无效`)
  }
  const entityIds = new Set<string>()
  for (const entity of level.map.entities || []) {
    if (entityIds.has(entity.id)) errors.push(`重复实体 ID：${entity.id}`)
    entityIds.add(entity.id)
    if (!validPoint(entity.position)) errors.push(`实体 ${entity.id} 坐标无效`)
  }
  if (level.frames?.length !== level.steps.length + 1) errors.push('frames 必须比 steps 多一个初始帧')
  level.frames?.forEach((frame, index) => {
    for (const event of frame.events || []) {
      if (!Number.isFinite(event.time) || event.time < 0) errors.push(`第 ${index} 帧存在无效事件时间`)
    }
    for (const patch of [frame.patch, ...(frame.events || []).map(event => event.patch)]) {
      for (const id of Object.keys(patch?.actors || {})) if (!actorIds.has(id)) errors.push(`第 ${index} 帧补丁引用了未知角色 ${id}`)
      for (const id of Object.keys(patch?.entities || {})) if (!entityIds.has(id)) errors.push(`第 ${index} 帧补丁引用了未知实体 ${id}`)
    }
    const routeIds = new Set<string>()
    for (const route of frame.routes || []) {
      if (routeIds.has(route.id)) errors.push(`第 ${index} 帧重复路线 ID：${route.id}`)
      routeIds.add(route.id)
      if (!actorIds.has(route.actorId)) errors.push(`路线 ${route.id} 引用了未知角色 ${route.actorId}`)
      if (!route.points?.length || route.points.some(point => !validPoint(point))) errors.push(`路线 ${route.id} 坐标无效`)
    }
    if (index < level.steps.length) {
      for (const routeId of level.steps[index].routeIds || []) {
        if (!routeIds.has(routeId)) errors.push(`第 ${index + 1} 步引用了未知路线 ${routeId}`)
      }
    }
  })
  return errors
}

/** 解析并校验外部 JSON；校验失败时抛出包含全部问题的本地化错误。 */
export function parseLevel(value: unknown): LevelDefinition {
  const level = value as LevelDefinition
  const errors = validateLevel(level)
  if (errors.length) throw new Error(errors.join('；'))
  return level
}
