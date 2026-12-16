import { terrainAt, type GridPoint, type LevelMap, type TerrainKind, type TimedPoint } from './model'

export const TILE_WIDTH = 64
export const TILE_HEIGHT = 32
export const TILE_DEPTH = 20

export interface ScreenPoint { x: number; y: number }
export interface Bounds { x: number; y: number; width: number; height: number }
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

/** 将网格角点投影到等距 SVG 坐标，Y 向下，所有实体与地形共用此变换。 */
export function gridToScreen(point: GridPoint): ScreenPoint {
  return { x: (point.x - point.y) * TILE_WIDTH / 2, y: (point.x + point.y) * TILE_HEIGHT / 2 }
}

function pathPoint(point: ScreenPoint): string { return `${point.x.toFixed(1)},${point.y.toFixed(1)}` }

/** 返回一个地块顶面的菱形路径；合并大量字符串可避免数千个 SVG 地块节点。 */
export function diamondPath(x: number, y: number): string {
  const a = gridToScreen({ x, y })
  const b = gridToScreen({ x: x + 1, y })
  const c = gridToScreen({ x: x + 1, y: y + 1 })
  const d = gridToScreen({ x, y: y + 1 })
  return `M${pathPoint(a)}L${pathPoint(b)}L${pathPoint(c)}L${pathPoint(d)}Z`
}

function sidePath(x: number, y: number, side: 'left' | 'right'): string {
  const b = side === 'right' ? gridToScreen({ x: x + 1, y }) : gridToScreen({ x: x + 1, y: y + 1 })
  const c = side === 'right' ? gridToScreen({ x: x + 1, y: y + 1 }) : gridToScreen({ x, y: y + 1 })
  return `M${pathPoint(b)}L${pathPoint(c)}L${pathPoint({ x: c.x, y: c.y + TILE_DEPTH })}L${pathPoint({ x: b.x, y: b.y + TILE_DEPTH })}Z`
}

const WALL_HEIGHT = 42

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
  return `M${pathPoint(b)}L${pathPoint(c)}L${pathPoint({ x: c.x, y: c.y + WALL_HEIGHT + TILE_DEPTH })}L${pathPoint({ x: b.x, y: b.y + WALL_HEIGHT + TILE_DEPTH })}Z`
}

/** 聚合静态地形的顶面、侧面与描边，并只绘制临空侧面以降低大地图节点和填充开销。 */
export function buildTerrain(map: LevelMap): TerrainPaths {
  const top: Record<TerrainKind, string[]> = { floor: [], flight: [] }
  const left: Record<TerrainKind, string[]> = { floor: [], flight: [] }
  const right: Record<TerrainKind, string[]> = { floor: [], flight: [] }
  const outline: string[] = []
  const wallTop: string[] = [], wallLeft: string[] = [], wallRight: string[] = [], marks: string[] = []
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
  for (let y = 0; y < map.height; y++) {
    for (let x = 0; x < map.width; x++) {
      const terrain = terrainAt(map, x, y)
      if (!terrain) continue
      const diamond = diamondPath(x, y)
      top[terrain].push(diamond)
      if (terrain === 'flight') continue
      outline.push(diamond)
      const mark = gridToScreen({ x, y })
      marks.push(`M${mark.x - 2},${mark.y}L${mark.x + 2},${mark.y}M${mark.x},${mark.y - 2}L${mark.x},${mark.y + 2}`)
      if (terrainAt(map, x, y + 1) !== 'floor') left[terrain].push(sidePath(x, y, 'left'))
      if (terrainAt(map, x + 1, y) !== 'floor') right[terrain].push(sidePath(x, y, 'right'))
      if (terrainAt(map, x - 1, y) !== 'floor' || terrainAt(map, x + 1, y) !== 'floor' || terrainAt(map, x, y - 1) !== 'floor' || terrainAt(map, x, y + 1) !== 'floor') {
        wallTop.push(wallDiamondPath(x, y))
        wallLeft.push(wallSidePath(x, y, 'left'))
        wallRight.push(wallSidePath(x, y, 'right'))
      }
      const a = gridToScreen({ x, y })
      const b = gridToScreen({ x: x + 1, y: y + 1 })
      minX = Math.min(minX, a.x - TILE_WIDTH / 2, b.x - TILE_WIDTH / 2)
      maxX = Math.max(maxX, a.x + TILE_WIDTH / 2, b.x + TILE_WIDTH / 2)
      minY = Math.min(minY, a.y - TILE_HEIGHT - WALL_HEIGHT, b.y - TILE_HEIGHT - WALL_HEIGHT)
      maxY = Math.max(maxY, a.y + TILE_HEIGHT, b.y + TILE_HEIGHT + TILE_DEPTH)
    }
  }
  if (!Number.isFinite(minX)) return { top: { floor: '', flight: '' }, left: { floor: '', flight: '' }, right: { floor: '', flight: '' }, wallTop: '', wallLeft: '', wallRight: '', marks: '', outline: '', bounds: { x: 0, y: 0, width: 100, height: 100 } }
  return {
    top: { floor: top.floor.join(''), flight: top.flight.join('') },
    left: { floor: left.floor.join(''), flight: left.flight.join('') },
    right: { floor: right.floor.join(''), flight: right.flight.join('') },
    wallTop: wallTop.join(''), wallLeft: wallLeft.join(''), wallRight: wallRight.join(''),
    marks: marks.join(''),
    outline: outline.join(''),
    bounds: { x: minX - 48, y: minY - 64, width: maxX - minX + 96, height: maxY - minY + 112 },
  }
}

/** 角色路线坐标表示角色占地锚点；投影时偏移到默认 2×2 占地的视觉中心。 */
export function actorPoint(point: GridPoint | TimedPoint): ScreenPoint {
  const center = gridToScreen({ x: point.x + 1, y: point.y + 1 })
  return { x: center.x, y: center.y - 18 }
}

/** 将一条路线转换为 SVG polyline 点集，跳跃与旋转仍保留独立段，禁止跨段补线。 */
export function routePoints(points: TimedPoint[]): string {
  return points.map(point => { const screen = actorPoint(point); return `${screen.x},${screen.y}` }).join(' ')
}

/** 按容器宽高比扩展内容边界，保证适配全图时不会裁剪，也不会改变地图比例。 */
export function fitBounds(bounds: Bounds, width: number, height: number): Bounds {
  const ratio = width / Math.max(1, height)
  const current = bounds.width / Math.max(1, bounds.height)
  if (current > ratio) {
    const nextHeight = bounds.width / ratio
    return { ...bounds, y: bounds.y - (nextHeight - bounds.height) / 2, height: nextHeight }
  }
  const nextWidth = bounds.height * ratio
  return { ...bounds, x: bounds.x - (nextWidth - bounds.width) / 2, width: nextWidth }
}
