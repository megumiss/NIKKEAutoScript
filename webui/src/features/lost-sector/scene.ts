export const SCENE_WIDTH = 2000
export const SCENE_HEIGHT = 1375

export interface SceneCamera {
  center: [number, number, number]
  basis: [[number, number, number], [number, number, number], [number, number, number]]
  origin: [number, number]
  focal: number
  frameHeight?: number
}

export type SceneSpriteRect = [number, number, number, number, number, number]

export interface SceneObject {
  id?: string
  x?: number
  y?: number
  buttonX?: number
  buttonY?: number
  pos?: number[]
  rot?: number
  sprite?: SceneSpriteRect | Record<string, SceneSpriteRect | undefined>
  axis?: number[]
  blocks?: Array<{ x?: number; y?: number; pos?: number[]; boss?: boolean }>
  cells?: Array<{ x?: number; y?: number; pos?: number[]; rot?: number }>
  presentCells?: Array<{ x?: number; y?: number }>
  absentCells?: Array<{ x?: number; y?: number }>
  kind?: string
  color?: string
  initialColor?: string
  large?: boolean
  requiredMembers?: number
  timed?: boolean | { seconds?: number; color?: string }
  rotate?: { bridges: Array<{ area: { x: number; y: number; size: number }; cells: Array<{ x: number; y: number }> }>; direction?: string }
  dice?: { area: { x: number; y: number; w: number; h: number }; dice: Array<{ x?: number; y?: number; pos?: number[]; faces: Record<string, string> }>; tiles: Array<{ x?: number; y?: number; color?: string; order?: number }> }
  mechanism?: Record<string, unknown>
  name?: string
  [key: string]: unknown
}

export interface SceneDefinition {
  id: string
  version?: string
  width: number
  height: number
  base: [number, number]
  ground: number
  camera: SceneCamera
  miniGrid?: string[]
  members?: number
  squads?: number
  extra?: SceneObject[]
  links?: string[][]
  plates: SceneObject[]
  doors: SceneObject[]
  portals: SceneObject[]
  terminals: SceneObject[]
  rockClusters: SceneObject[]
  hardRocks: SceneObject[]
  bridges: SceneObject[]
  raptureClusters: SceneObject[]
  carryBoxes: SceneObject[]
  hackBoxes: SceneObject[]
  bombBoxes: SceneObject[]
  capacityPads: SceneObject[]
  goals: SceneObject[]
  actors: SceneObject[]
}

export interface ProjectedPoint { x: number; y: number; f: number }

/** 按关卡透视相机把世界坐标投影到 2000×1375 场景层。 */
export function projectWorld(position: number[], camera: SceneCamera): ProjectedPoint {
  const [cx, cy, cz] = camera.center
  const dx = (position[0] ?? 0) - cx
  const dy = (position[1] ?? 0) - cy
  const dz = (position[2] ?? 0) - cz
  const dot = (axis: 0 | 1 | 2): number => (
    dx * camera.basis[0][axis] + dy * camera.basis[1][axis] + dz * camera.basis[2][axis]
  )
  const depth = Math.max(0.01, dot(2))
  const f = camera.focal / depth
  return {
    x: camera.origin[0] + f * dot(0),
    y: camera.origin[1] - f * dot(1),
    f,
  }
}

/** 把攻略格点映射为游戏世界坐标；地图每格对应 2 个世界单位。 */
export function gridToWorld(scene: SceneDefinition, x: number, y: number): [number, number, number] {
  return [scene.base[0] + 2 * x, scene.ground ?? 0, scene.base[1] - 2 * y]
}

/** 优先使用从游戏预制体匹配到的真实对象坐标，缺失时回退到规则格点坐标。 */
export function sceneObjectWorld(scene: SceneDefinition, object: SceneObject | undefined, x?: number, y?: number): number[] {
  if (object?.pos && object.pos.length >= 3) return object.pos
  const objectX = x ?? object?.x ?? object?.buttonX ?? 0
  const objectY = y ?? object?.y ?? object?.buttonY ?? 0
  return gridToWorld(scene, objectX, objectY)
}

/** 把一个格点直接投影为场景坐标与透视深度。 */
export function projectGrid(scene: SceneDefinition, x: number, y: number): ProjectedPoint {
  return projectWorld(gridToWorld(scene, x, y), scene.camera)
}

/** 计算透视四边形，用于桥面、区域高亮和步骤目标框。 */
export function projectedCell(
  scene: SceneDefinition,
  center: [number, number, number],
  halfWidth: number,
  halfHeight = 0.06,
): ProjectedPoint[] {
  const [x, y, z] = center
  return [
    projectWorld([x - halfWidth, y + halfHeight, z + halfHeight], scene.camera),
    projectWorld([x + halfWidth, y + halfHeight, z + halfHeight], scene.camera),
    projectWorld([x + halfWidth, y + halfHeight, z - halfHeight], scene.camera),
    projectWorld([x - halfWidth, y + halfHeight, z - halfHeight], scene.camera),
  ]
}
