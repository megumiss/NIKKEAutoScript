export type GridPoint = { x: number; y: number }
export type SizePoint = GridPoint & { w?: number; h?: number }
export type BoxPosition = GridPoint | null
export type LevelKind = 'normal' | 'ex'

export interface ActorDefinition {
  id: string
  kind: string
  role: 'squad' | 'robot'
  robotType?: string
  name: string
  x: number
  y: number
  color: string
  members: number | null
  weight: number
  count: number | null
}

export interface PlateDefinition {
  id: string
  x: number
  y: number
  kind: 'latch' | 'hold' | 'toggleColor'
  requiredMembers?: number
  initialColor?: string
  initialOpenColor?: string
  broken?: boolean
  timed?: { seconds?: number; color?: string }
}

export interface DoorDefinition {
  id: string
  x: number
  y: number
  kind: 'plain' | 'red' | 'blue' | string
  orientation: 'horizontal' | 'vertical'
  defaultOpen: boolean
  timedColor?: string
}

export interface PointDefinition extends GridPoint { id: string }
export interface PortalSetDefinition {
  enter: string
  exit: string
  portalType: number
  reverseState?: number
}
export interface TerminalDefinition extends PointDefinition {
  rotate?: { bridges: Array<{ area: { x: number; y: number; size: number }; cells: GridPoint[] }>; direction?: string }
  dice?: {
    area: { x: number; y: number; w: number; h: number }
    dice: Array<{ x: number; y: number; faces: Record<string, string> }>
    tiles: Array<GridPoint & { color: string; order?: number }>
  }
}
export interface ClusterDefinition { id: string; cells: GridPoint[] }
export interface RaptureDefinition { id: string; blocks: GridPoint[]; requiredMembers?: number; power?: number }
export interface BoxDefinition extends GridPoint { id: string }
export interface CapacityPadDefinition extends GridPoint { id: string; members: number }
export interface GoalDefinition extends GridPoint { id: string; kind: 'normal' | 'final' | string }
export interface BridgeDefinition {
  id: string
  color: string
  buttonX: number
  buttonY: number
  presentCells: GridPoint[]
  absentCells: GridPoint[]
}

export interface LostSectorMap {
  id: string
  version: string
  width: number
  height: number
  rows: string[]
  plates: PlateDefinition[]
  doors: DoorDefinition[]
  portals: PointDefinition[]
  portalSets?: PortalSetDefinition[]
  terminals: TerminalDefinition[]
  rockClusters: ClusterDefinition[]
  hardRocks: PointDefinition[]
  bridges: BridgeDefinition[]
  raptureClusters: RaptureDefinition[]
  carryBoxes: BoxDefinition[]
  hackBoxes: BoxDefinition[]
  bombBoxes: BoxDefinition[]
  capacityPads: CapacityPadDefinition[]
  goals: GoalDefinition[]
  robotsAvailable: string[]
  initialMaxMembers?: number
  timedSecondsPerCell?: number
}

export interface GuideSegment {
  text?: string
  chip?: string
  role?: 'target' | 'via' | 'near' | 'exit' | string
  locate?: string
  tint?: string
}
export interface DiceCommand { step?: number; rolls: string; consoleId: string; label?: string }
export interface PreMove { x: number; y: number; actorId?: string }
export interface StepDefinition {
  index: number
  text: string
  segments: GuideSegment[]
  actorId?: string
  hint?: string
  part?: number | string
  preMoves?: PreMove[]
  pathIndices?: number[]
  arrowIndices?: number[]
  dice?: DiceCommand[]
}

export interface RuntimeSquad { name: string; members: number }
export interface RuntimeState {
  actors: Record<string, GridPoint>
  squads: Record<string, RuntimeSquad>
  embarked: Record<string, string | null>
  colorStates: Record<string, string>
  rocksBroken: string[]
  bombBoxesArmed: string[]
  boxesCollected: string[]
  latchActivated: string[]
  terminalsHacked: string[]
  bombBoxPositions: Record<string, BoxPosition>
  carriedBombBoxes: Record<string, string>
  carriedHackBoxes: Record<string, string>
  defeatedRaptures: string[]
  hackBoxPositions: Record<string, BoxPosition>
  hackBoxesCharged: string[]
  andLatchActivated: string[]
  carryBoxPositions: Record<string, BoxPosition>
  open: string[]
  maxMembers: number
  goalMet: boolean
}
export type RuntimePatch = Partial<RuntimeState>

export interface RouteSegment {
  actorId: string
  dashed: boolean
  points: SizePoint[]
  pre?: boolean
  track?: number
  times?: number[]
  label?: string
}
export interface Callout {
  x: number
  y: number
  w: number
  h: number
  key: string
  role: 'start' | 'target' | 'via' | 'exit' | string
  label: string
}
export interface LevelFrame {
  index: number
  patch: RuntimePatch
  routes: RouteSegment[]
  callouts: Callout[]
}
export interface LevelSource { name: string; url: string; mapVersion?: string; exportSchemaVersion?: number }
export interface LevelStats { steps: number; frames: number; actors: number; routes: number; objects: number; goals: number }
export interface LevelDefinition {
  schemaVersion: 2
  id: string
  order: number
  kind: LevelKind
  title: string
  summary: string
  source: LevelSource
  map: LostSectorMap
  actors: ActorDefinition[]
  steps: StepDefinition[]
  frames: LevelFrame[]
  goalMet: boolean
  dice?: DiceCommand[]
  squadAdvice?: Record<string, unknown>
  stats: LevelStats
}
export interface CatalogLevel {
  id: string
  order: number
  kind: LevelKind
  title: string
  file: string
  mapVersion: string
  summary: string
  width: number
  height: number
  steps: number
  frames: number
  actors: number
  routes: number
  objects: number
  goals: number
  features: string[]
  robotTypes: string[]
  preview?: string[]
  imported?: boolean
}
export interface CatalogDefinition {
  schemaVersion: 2
  source?: { name?: string; url?: string }
  contents?: Record<string, string>
  counts: { levels: number; steps: number; frames: number; actors: number; routes: number; objects: number }
  levels: CatalogLevel[]
}

export function isLevelDefinition(value: unknown): value is LevelDefinition {
  return Boolean(value && (value as LevelDefinition).schemaVersion === 2)
}

/** 校验静态关卡包的最小结构，避免损坏数据在渲染阶段才触发空引用。 */
export function validateLevel(level: LevelDefinition): string[] {
  const errors: string[] = []
  if (!level || level.schemaVersion !== 2) return ['schemaVersion 必须为 2']
  const map = level.map
  if (!map || !Array.isArray(map.rows) || !map.rows.length) return ['缺少有效地图地形']
  if (map.rows.length !== map.height) errors.push('地图行数与 height 不一致')
  map.rows.forEach((row, index) => { if (row.length !== map.width) errors.push(`地图第 ${index + 1} 行宽度不一致`) })
  if (!Array.isArray(level.actors)) errors.push('actors 必须为数组')
  if (!Array.isArray(level.steps)) errors.push('steps 必须为数组')
  if (!Array.isArray(level.frames) || level.frames.length !== level.steps.length + 1) {
    errors.push('frames 必须比 steps 多一个初始帧')
  }
  const actorIds = new Set((level.actors || []).map(actor => actor.id))
  for (const actor of level.actors || []) {
    if (!Number.isFinite(actor.x) || !Number.isFinite(actor.y)) errors.push(`角色 ${actor.id} 坐标无效`)
  }
  level.frames?.forEach((frame, index) => {
    if (index === 0 && !frame.patch?.actors) errors.push('初始帧必须包含完整运行时状态')
    for (const route of frame.routes || []) {
      if (!actorIds.has(route.actorId)) errors.push(`第 ${index} 帧路线引用了未知角色 ${route.actorId}`)
      if (!route.points?.length) errors.push(`第 ${index} 帧存在空路线`)
    }
    if (index > 0 && (frame.patch?.embarked !== undefined)) {
      for (const actorId of Object.keys(frame.patch.embarked)) {
        if (!actorIds.has(actorId) && frame.patch.embarked[actorId] !== null) errors.push(`第 ${index} 帧搭载关系引用了未知角色 ${actorId}`)
      }
    }
  })
  for (const field of ['plates', 'doors', 'portals', 'terminals', 'rockClusters', 'hardRocks', 'bridges', 'raptureClusters', 'carryBoxes', 'hackBoxes', 'bombBoxes', 'capacityPads', 'goals'] as const) {
    if (!Array.isArray(map[field])) errors.push(`map.${field} 必须为数组`)
  }
  return errors
}

/** 解析外部 JSON 并返回经过结构校验的 v2 关卡；校验失败时抛出聚合错误。 */
export function parseLevel(value: unknown): LevelDefinition {
  const level = value as LevelDefinition
  const errors = validateLevel(level)
  if (errors.length) throw new Error(errors.join('；'))
  return level
}

function emptyState(): RuntimeState {
  return {
    actors: {}, squads: {}, embarked: {}, colorStates: {}, rocksBroken: [], bombBoxesArmed: [], boxesCollected: [],
    latchActivated: [], terminalsHacked: [], bombBoxPositions: {}, carriedBombBoxes: {}, carriedHackBoxes: {},
    defeatedRaptures: [], hackBoxPositions: {}, hackBoxesCharged: [], andLatchActivated: [], carryBoxPositions: {},
    open: [], maxMembers: 0, goalMet: false,
  }
}

/** 返回不修改原状态的新运行时状态；补丁中的字典和数组都是完整快照。 */
export function applyPatch(state: RuntimeState, patch: RuntimePatch = {}): RuntimeState {
  return { ...state, ...patch }
}

/** 从首帧完整补丁生成运行时状态；后续所有帧只需依次合并顶层增量。 */
export function materializeStates(level: LevelDefinition): RuntimeState[] {
  let state = applyPatch(emptyState(), level.frames[0]?.patch || {})
  const states: RuntimeState[] = [state]
  for (let index = 1; index < level.frames.length; index++) {
    state = applyPatch(state, level.frames[index].patch)
    states.push(state)
  }
  return states
}

/** 根据关卡对象动态生成目录摘要，供浏览器内导入的新关卡合并到图鉴。 */
export function catalogFromLevel(level: LevelDefinition): CatalogLevel {
  const kindFeatures: string[] = []
  if (level.actors.filter(actor => actor.role === 'squad').length > 1) kindFeatures.push('多小队')
  if (level.actors.some(actor => actor.kind === 'transport')) kindFeatures.push('运输')
  if (level.actors.some(actor => actor.kind === 'flyCarry')) kindFeatures.push('空运')
  if (level.map.bridges.length) kindFeatures.push('动态桥')
  if (level.map.capacityPads.length) kindFeatures.push('扩编格')
  if (level.map.terminals.some(terminal => terminal.rotate)) kindFeatures.push('旋转桥')
  if (level.map.terminals.some(terminal => terminal.dice)) kindFeatures.push('骰子')
  if (level.map.bombBoxes.length) kindFeatures.push('炸弹')
  if (level.map.raptureClusters.length) kindFeatures.push('战斗')
  const objects = level.map.plates.length + level.map.doors.length + level.map.portals.length
    + level.map.terminals.length + level.map.rockClusters.length + level.map.hardRocks.length
    + level.map.bridges.length + level.map.raptureClusters.length + level.map.carryBoxes.length
    + level.map.hackBoxes.length + level.map.bombBoxes.length + level.map.capacityPads.length + level.map.goals.length
  return {
    id: level.id, order: level.order, kind: level.kind, title: level.title, file: `${level.id}.json`,
    mapVersion: level.source.mapVersion || level.map.version, summary: level.summary,
    width: level.map.width, height: level.map.height, steps: level.steps.length, frames: level.frames.length,
    actors: level.actors.length, routes: level.frames.reduce((sum, frame) => sum + frame.routes.length, 0),
    objects, goals: level.map.goals.length, features: kindFeatures,
    robotTypes: Array.from(new Set(level.actors.map(actor => actor.kind))),
    preview: buildTerrainPreview(level.map.rows), imported: true,
  }
}

/** 将地图压缩为少量字符组成的俯视缩略图，不伪造图形且不加载完整对象数据。 */
export function buildTerrainPreview(rows: string[], columns = 14, lines = 8): string[] {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  rows.forEach((row, y) => {
    for (let x = 0; x < row.length; x++) {
      if (row[x] !== ' ') {
        minX = Math.min(minX, x); maxX = Math.max(maxX, x)
        minY = Math.min(minY, y); maxY = Math.max(maxY, y)
      }
    }
  })
  if (!Number.isFinite(minX)) return []
  const width = maxX - minX + 1, height = maxY - minY + 1
  const scale = Math.min(columns / width, lines / height)
  const outWidth = Math.max(1, Math.round(width * scale)), outHeight = Math.max(1, Math.round(height * scale))
  const output: string[] = []
  for (let py = 0; py < outHeight; py++) {
    let line = ''
    for (let px = 0; px < outWidth; px++) {
      let floor = false, flight = false
      const x0 = minX + Math.floor(px * width / outWidth), x1 = minX + Math.max(1, Math.ceil((px + 1) * width / outWidth))
      const y0 = minY + Math.floor(py * height / outHeight), y1 = minY + Math.max(1, Math.ceil((py + 1) * height / outHeight))
      for (let y = y0; y < Math.min(maxY + 1, y1); y++) {
        const row = rows[y] || ''
        for (let x = x0; x < Math.min(maxX + 1, x1); x++) {
          if (row[x] === '.') floor = true
          else if (row[x] === '~') flight = true
        }
      }
      line += floor ? '.' : (flight ? '~' : ' ')
    }
    output.push(line)
  }
  return output
}

/** 返回角色在画面上的有效坐标；搭载状态下跟随运输工具，避免沿用登车前的旧坐标。 */
export function effectiveActorPosition(state: RuntimeState, actorId: string): GridPoint {
  const carrier = state.embarked?.[actorId]
  if (carrier && state.actors[carrier]) return state.actors[carrier]
  return state.actors[actorId] || { x: 0, y: 0 }
}

/** 返回角色的当前搭载者 ID；未搭载时返回空字符串。 */
export function actorCarrier(state: RuntimeState, actorId: string): string {
  const carrier = state.embarked?.[actorId]
  return carrier && state.actors[carrier] ? carrier : ''
}

/** 返回小队当前人数；机器人则返回自身数量或重量，用于编队条和踏板承重计算。 */
export function actorMembers(state: RuntimeState, actor: ActorDefinition): number {
  if (actor.role === 'squad') return state.squads?.[actor.id]?.members ?? actor.members ?? 5
  return actor.count ?? actor.weight ?? 1
}

/** 按对象族返回箱子实时位置；位置表显式为 null 表示被搬运或暂时隐藏，回退值只用于从未出现的箱子。 */
export function boxPosition(
  state: RuntimeState,
  family: 'bomb' | 'hack' | 'carry',
  boxId: string,
  fallback: GridPoint,
): BoxPosition {
  const map = family === 'bomb' ? state.bombBoxPositions : family === 'hack' ? state.hackBoxPositions : state.carryBoxPositions
  return Object.prototype.hasOwnProperty.call(map || {}, boxId) ? map[boxId] : fallback
}

/** 查找当前搬运某个箱子的角色或运输工具 ID，兼容源数据中将搬运箱记入黑客箱表的情况。 */
export function boxCarrier(state: RuntimeState, boxId: string): string {
  for (const map of [state.carriedBombBoxes, state.carriedHackBoxes]) {
    for (const [carrier, carriedId] of Object.entries(map || {})) {
      if (carriedId === boxId) return carrier
    }
  }
  return ''
}

/** 汇总每个角色当前搬运或搭载的箱子，用于在角色旁绘制紧凑徽标。 */
export function carriedBoxIds(state: RuntimeState, actorId: string): string[] {
  const ids = new Set<string>()
  for (const map of [state.carriedBombBoxes, state.carriedHackBoxes]) {
    for (const [carrier, boxId] of Object.entries(map || {})) {
      if (carrier === actorId) ids.add(boxId)
    }
  }
  return Array.from(ids)
}

/** 计算某块 2×2 踏板上当前未搭载角色与未搬运箱子的总承重。 */
export function plateWeight(level: LevelDefinition, state: RuntimeState, plate: PlateDefinition): number {
  const overlaps = (x: number, y: number, w: number, h: number): boolean => (
    x < plate.x + 2 && x + w > plate.x && y < plate.y + 2 && y + h > plate.y
  )
  let weight = 0
  for (const actor of level.actors) {
    if (actorCarrier(state, actor.id)) continue
    if (actor.kind === 'flyCarry' || actor.kind === 'transport' || actor.kind === 'bridgeFlyer') continue
    const position = state.actors[actor.id] || actor
    if (overlaps(position.x, position.y, 2, 2)) {
      weight += actor.role === 'squad' ? actorMembers(state, actor) : actor.weight
    }
  }
  const boxes: Array<[string, 'bomb' | 'hack' | 'carry', GridPoint]> = [
    ...level.map.bombBoxes.map(box => [box.id, 'bomb', box] as [string, 'bomb', GridPoint]),
    ...level.map.hackBoxes.map(box => [box.id, 'hack', box] as [string, 'hack', GridPoint]),
    ...level.map.carryBoxes.map(box => [box.id, 'carry', box] as [string, 'carry', GridPoint]),
  ]
  for (const [boxId, family, fallback] of boxes) {
    if (boxCarrier(state, boxId)) continue
    const position = boxPosition(state, family, boxId, fallback)
    if (position && overlaps(position.x, position.y, 1, 1)) weight += 1
  }
  return weight
}

/** 判断踏板是否因损坏而失效；恢复令牌 `repaired:<id>` 会解除损坏。 */
export function isPlateBroken(state: RuntimeState, plate: PlateDefinition): boolean {
  return Boolean(plate.broken) && !state.latchActivated.includes(`repaired:${plate.id}`)
}

/** 判断踏板当前是否处于激活状态；带人数要求的大踏板需精确相等，普通按住式踏板承重 ≥ 1。 */
export function isPlateActive(level: LevelDefinition, state: RuntimeState, plate: PlateDefinition): boolean {
  if (isPlateBroken(state, plate)) return false
  if (state.latchActivated.includes(plate.id)) return true
  if (plate.kind === 'hold') {
    const w = plateWeight(level, state, plate)
    return plate.requiredMembers ? w === plate.requiredMembers : w >= 1
  }
  return false
}

/** 从开放对象快照读取旋转控制台的累计转数，返回 0 到 3 的模四角度。 */
export function terminalTurns(state: RuntimeState, terminalId: string): number {
  const prefix = `~r:${terminalId}:`
  const token = (state.open || []).find(item => item.startsWith(prefix))
  if (!token) return 0
  const parts = token.split(':')
  const value = Number(parts[3] || 0)
  return Number.isFinite(value) ? ((Math.trunc(value) % 4) + 4) % 4 : 0
}

/** 把旋转桥的一组格子绕控制台区域中心旋转指定次数；逆时针控制台使用屏幕坐标逆时针方向。 */
export function rotatedCells(
  cells: GridPoint[],
  area: { x: number; y: number; size: number },
  turns: number,
  direction?: string,
): GridPoint[] {
  if (!turns) return cells.map(cell => ({ ...cell }))
  const centerX = area.x + area.size / 2
  const centerY = area.y + area.size / 2
  return cells.map(cell => {
    let x = cell.x + .5
    let y = cell.y + .5
    for (let index = 0; index < turns; index++) {
      const dx = x - centerX, dy = y - centerY
      if (direction === 'ccw') { x = centerX + dy; y = centerY - dx }
      else { x = centerX - dy; y = centerY + dx }
    }
    return { x: Math.floor(x), y: Math.floor(y) }
  })
}

/** 判定动态桥当前是否展开；`open` 快照中的 `~b:<id>:p` 表示桥面存在。 */
export function isBridgePresent(state: RuntimeState, bridgeId: string): boolean {
  return (state.open || []).includes(`~b:${bridgeId}:p`)
}

/** 判定门当前是否打开。 */
export function isDoorOpen(state: RuntimeState, doorId: string): boolean {
  return (state.open || []).includes(doorId)
}

export interface PortalStateInfo {
  portalType: number
  role: 'entry' | 'exit' | 'both'
  entryId: string
  exitId: string
  targetId: string
  flipped: boolean
  title: string
}

/** 根据成对电梯的方向状态解析某个传送门当前是入口、出口还是双向通道。 */
export function portalStateInfo(level: LevelDefinition, state: RuntimeState, portalId: string): PortalStateInfo | null {
  const set = (level.map.portalSets || []).find(item => item.enter === portalId || item.exit === portalId)
  if (!set) return null
  const portalType = Number(set.portalType ?? 0)
  if (portalType === 0) {
    return {
      portalType, role: 'both', entryId: set.enter, exitId: set.exit,
      targetId: portalId === set.enter ? set.exit : set.enter, flipped: false, title: '双向传送门',
    }
  }
  const flips = portalType === 1
  const flipped = flips && (Boolean(set.reverseState) !== state.latchActivated.includes(`portal-flip:${set.enter}>${set.exit}`))
  const entryId = flipped ? set.exit : set.enter
  const exitId = flipped ? set.enter : set.exit
  const role = portalId === entryId ? 'entry' : 'exit'
  return {
    portalType, role, entryId, exitId,
    targetId: role === 'entry' ? exitId : entryId,
    flipped, title: flips ? '电梯' : '单向传送门',
  }
}
