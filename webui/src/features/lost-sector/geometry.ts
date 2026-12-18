import type { GridPoint, LostSectorMap, SizePoint } from './model'

export const TILE_WIDTH = 70
export const TILE_HEIGHT = 35
export const TILE_DEPTH = 18
export const WALL_HEIGHT = 32

export interface ScreenPoint { x: number; y: number }
export interface Bounds { x: number; y: number; width: number; height: number }
export type TerrainKind = 'floor' | 'flight'
export interface TerrainPaths {
  top: Record<TerrainKind, string>
  left: Record<TerrainKind, string>
  right: Record<TerrainKind, string>
  wallTop: string
  wallLeft: string
  wallRight: string
  marks: string
  outline: string
  bounds: Bounds
}

/** 读取地形行中的字符，`. ` 为地面，`~` 为飞行通路，空格为虚空。 */
export function terrainAt(rows: string[], x: number, y: number): TerrainKind | null {
  const value = rows[y]?.[x]
  if (value === '.') return 'floor'
  if (value === '~') return 'flight'
  return null
}

/** 将网格坐标投影为等距 SVG 坐标，所有地形、对象、路线共用同一坐标变换。 */
export function gridToScreen(point: GridPoint): ScreenPoint {
  return { x: (point.x - point.y) * TILE_WIDTH / 2, y: (point.x + point.y) * TILE_HEIGHT / 2 }
}

function pathPoint(point: ScreenPoint): string {
  return `${point.x.toFixed(1)},${point.y.toFixed(1)}`
}

/** 返回单元格顶面菱形路径。 */
export function diamondPath(x: number, y: number): string {
  const a = gridToScreen({ x, y })
  const b = gridToScreen({ x: x + 1, y })
  const c = gridToScreen({ x: x + 1, y: y + 1 })
  const d = gridToScreen({ x, y: y + 1 })
  return `M${pathPoint(a)}L${pathPoint(b)}L${pathPoint(c)}L${pathPoint(d)}Z`
}

/** 把单元格数组聚合为单条 SVG 路径，避免为障碍和桥梁区域生成大量节点。 */
export function cellsPath(cells: GridPoint[]): string {
  return cells.map(cell => diamondPath(cell.x, cell.y)).join('')
}

function sidePath(x: number, y: number, side: 'left' | 'right'): string {
  const b = side === 'right' ? gridToScreen({ x: x + 1, y }) : gridToScreen({ x: x + 1, y: y + 1 })
  const c = side === 'right' ? gridToScreen({ x: x + 1, y: y + 1 }) : gridToScreen({ x, y: y + 1 })
  return `M${pathPoint(b)}L${pathPoint(c)}L${pathPoint({ x: c.x, y: c.y + TILE_DEPTH })}`
    + `L${pathPoint({ x: b.x, y: b.y + TILE_DEPTH })}Z`
}

function wallDiamondPath(x: number, y: number): string {
  const a = gridToScreen({ x, y }), b = gridToScreen({ x: x + 1, y })
  const c = gridToScreen({ x: x + 1, y: y + 1 }), d = gridToScreen({ x, y: y + 1 })
  for (const point of [a, b, c, d]) point.y -= WALL_HEIGHT
  return `M${pathPoint(a)}L${pathPoint(b)}L${pathPoint(c)}L${pathPoint(d)}Z`
}

function wallSidePath(x: number, y: number, side: 'left' | 'right'): string {
  const b = side === 'right' ? gridToScreen({ x: x + 1, y }) : gridToScreen({ x: x + 1, y: y + 1 })
  const c = side === 'right' ? gridToScreen({ x: x + 1, y: y + 1 }) : gridToScreen({ x, y: y + 1 })
  b.y -= WALL_HEIGHT
  c.y -= WALL_HEIGHT
  return `M${pathPoint(b)}L${pathPoint(c)}L${pathPoint({ x: c.x, y: c.y + WALL_HEIGHT + TILE_DEPTH })}`
    + `L${pathPoint({ x: b.x, y: b.y + WALL_HEIGHT + TILE_DEPTH })}Z`
}

/** 聚合静态地形的顶面、侧面、外墙与中心标记；仅绘制临空侧面，保持大地图渲染轻量。 */
export function buildTerrain(map: LostSectorMap): TerrainPaths {
  const top: Record<TerrainKind, string[]> = { floor: [], flight: [] }
  const left: Record<TerrainKind, string[]> = { floor: [], flight: [] }
  const right: Record<TerrainKind, string[]> = { floor: [], flight: [] }
  const outline: string[] = [], marks: string[] = []
  const wallTop: string[] = [], wallLeft: string[] = [], wallRight: string[] = []
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity

  for (let y = 0; y < map.height; y++) {
    for (let x = 0; x < map.width; x++) {
      const terrain = terrainAt(map.rows, x, y)
      if (!terrain) continue
      const diamond = diamondPath(x, y)
      top[terrain].push(diamond)
      const a = gridToScreen({ x, y }), b = gridToScreen({ x: x + 1, y: y + 1 })
      minX = Math.min(minX, a.x - TILE_WIDTH / 2, b.x - TILE_WIDTH / 2)
      maxX = Math.max(maxX, a.x + TILE_WIDTH / 2, b.x + TILE_WIDTH / 2)
      minY = Math.min(minY, a.y - TILE_HEIGHT - WALL_HEIGHT, b.y - TILE_HEIGHT - WALL_HEIGHT)
      maxY = Math.max(maxY, a.y + TILE_HEIGHT, b.y + TILE_HEIGHT + TILE_DEPTH)

      if (terrain === 'flight') {
        outline.push(diamond)
        continue
      }

      outline.push(diamond)
      const mark = gridToScreen({ x: x + .5, y: y + .5 })
      marks.push(`M${(mark.x - 1.3).toFixed(1)},${mark.y.toFixed(1)}L${mark.x.toFixed(1)},${(mark.y - .8).toFixed(1)}`
        + `L${(mark.x + 1.3).toFixed(1)},${mark.y.toFixed(1)}L${mark.x.toFixed(1)},${(mark.y + .8).toFixed(1)}Z`)
      if (terrainAt(map.rows, x, y + 1) !== 'floor') left.floor.push(sidePath(x, y, 'left'))
      if (terrainAt(map.rows, x + 1, y) !== 'floor') right.floor.push(sidePath(x, y, 'right'))
      const boundary = terrainAt(map.rows, x - 1, y) !== 'floor'
        || terrainAt(map.rows, x + 1, y) !== 'floor'
        || terrainAt(map.rows, x, y - 1) !== 'floor'
        || terrainAt(map.rows, x, y + 1) !== 'floor'
      if (boundary) {
        wallTop.push(wallDiamondPath(x, y))
        wallLeft.push(wallSidePath(x, y, 'left'))
        wallRight.push(wallSidePath(x, y, 'right'))
      }
    }
  }

  if (!Number.isFinite(minX)) {
    return {
      top: { floor: '', flight: '' }, left: { floor: '', flight: '' }, right: { floor: '', flight: '' },
      wallTop: '', wallLeft: '', wallRight: '', marks: '', outline: '', bounds: { x: 0, y: 0, width: 100, height: 100 },
    }
  }
  return {
    top: { floor: top.floor.join(''), flight: top.flight.join('') },
    left: { floor: left.floor.join(''), flight: left.flight.join('') },
    right: { floor: right.floor.join(''), flight: right.flight.join('') },
    wallTop: wallTop.join(''), wallLeft: wallLeft.join(''), wallRight: wallRight.join(''),
    marks: marks.join(''), outline: outline.join(''),
    bounds: { x: minX - 58, y: minY - 56, width: maxX - minX + 116, height: maxY - minY + 112 },
  }
}

/** 返回实体占地中心的屏幕坐标，可按类型抬高图标避免被角色与路面遮挡。 */
export function footprintCenter(point: GridPoint, width = 1, height = 1, lift = 0): ScreenPoint {
  const center = gridToScreen({ x: point.x + width / 2, y: point.y + height / 2 })
  return { x: center.x, y: center.y - lift }
}

/** 路线锚点默认覆盖 2×2 角色占地，返回角色脚下的视觉中心。 */
export function routePointCenter(point: SizePoint, lift = 12): ScreenPoint {
  return footprintCenter(point, point.w || 2, point.h || 2, lift)
}

/** 计算两个屏幕点之间的直线距离与夹角，供门框等定向图标摆放使用。 */
export function screenVector(from: ScreenPoint, to: ScreenPoint): { dx: number; dy: number; length: number; angle: number } {
  const dx = to.x - from.x, dy = to.y - from.y
  return { dx, dy, length: Math.hypot(dx, dy), angle: Math.atan2(dy, dx) * 180 / Math.PI }
}

/** 将路线点转换成屏幕折线字符串；保留各点间直线，禁止跨传送跳跃补线。 */
export function routePoints(points: SizePoint[]): string {
  return points.map(point => {
    const screen = routePointCenter(point)
    return `${screen.x.toFixed(1)},${screen.y.toFixed(1)}`
  }).join(' ')
}

/** 按目标容器宽高比扩展视口边界，保证整图适配后不裁剪且保持原始比例。 */
export function fitBounds(bounds: Bounds, width: number, height: number): Bounds {
  const ratio = Math.max(.1, width / Math.max(1, height))
  const current = bounds.width / Math.max(1, bounds.height)
  if (current > ratio) {
    const nextHeight = bounds.width / ratio
    return { ...bounds, y: bounds.y - (nextHeight - bounds.height) / 2, height: nextHeight }
  }
  const nextWidth = bounds.height * ratio
  return { ...bounds, x: bounds.x - (nextWidth - bounds.width) / 2, width: nextWidth }
}

/** 把一组屏幕点转化为带边距的视口边界，用于跟随当前路线或聚焦实体。 */
export function boundsFromPoints(points: ScreenPoint[], padding = 48): Bounds {
  if (!points.length) return { x: 0, y: 0, width: 100, height: 100 }
  const xs = points.map(point => point.x), ys = points.map(point => point.y)
  const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys)
  return { x: minX - padding, y: minY - padding, width: maxX - minX + padding * 2, height: maxY - minY + padding * 2 }
}
