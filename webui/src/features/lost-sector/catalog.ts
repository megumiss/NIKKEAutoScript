import { getImportedLevel } from './levelStore'
import { parseLevel, type CatalogDefinition, type LevelDefinition } from './model'

export const SECTOR_IDS = [
  '1', '2', '3', '4', '5', 'ex-01', '6', '7', '8', '9', '10', 'ex-02',
  '11', '12', '13', 'ex-03', '14', 'ex-04', 'ex-05', '15', '16', '17', '18', 'ex-06',
  '19', '20', '21', 'ex-07', '22', 'ex-08', '23', '24', '25', 'ex-09', '26', 'ex-10',
  'ex-11', 'ex-12', 'ex-13', 'ex-14', '27', 'ex-15', '28', 'ex-16', '29', 'ex-17', '30', '31',
]

const LOST_SECTOR_DATA_URL = '/api/lost-sector/assets'
let assetVersion = ''

/** 更新迷失地区资源版本号，用于同步更新后自动绕过浏览器图片与 JSON 缓存。 */
export function setLostSectorAssetVersion(version: string | null | undefined): void {
  assetVersion = String(version || '').trim()
}

/** 读取当前迷失地区资源版本号。 */
export function getLostSectorAssetVersion(): string {
  return assetVersion
}

/** 构造指向扩展资源仓库（data/resources/lost-sector）的静态文件请求路径。 */
export function lostSectorAssetUrl(relPath: string): string {
  const clean = relPath.replace(/^\/+/, '')
  const base = `${LOST_SECTOR_DATA_URL}/${clean}`
  return assetVersion ? `${base}?v=${encodeURIComponent(assetVersion)}` : base
}

/** 返回与游戏列表一致的双语显示编号，URL 编号和游戏顺序分开保存。 */
export function sectorLabel(id: string): string {
  return id.startsWith('ex-') ? `EX-${id.slice(3)}` : `SECTOR ${id}`
}

/** 读取不包含逐帧数据的目录索引；资源未安装返回 404 时返回 undefined 而不报错。 */
export async function loadCatalog(): Promise<CatalogDefinition | undefined> {
  const response = await fetch(lostSectorAssetUrl('catalog.json'), { cache: 'no-cache' })
  if (response.status === 404) return undefined
  if (!response.ok) throw new Error(`目录数据读取失败 (${response.status})`)
  const catalog = await response.json() as CatalogDefinition
  if (catalog.schemaVersion !== 2 || !Array.isArray(catalog.levels)) throw new Error('目录数据版本不受支持')
  return catalog
}

/** 优先读取浏览器内导入的 v2 关卡，再按稳定 ID 请求动态托管的攻略包。 */
export async function loadLevel(id: string): Promise<LevelDefinition | undefined> {
  try {
    const imported = await getImportedLevel(id)
    if (imported) return parseLevel(imported)
  } catch {
    // IndexedDB 不可用时继续回退到静态关卡，避免影响只读模式。
  }
  const url = lostSectorAssetUrl(`sectors/${encodeURIComponent(id)}.json`)
  const response = await fetch(url, { cache: 'no-cache' })
  if (response.status === 404) return undefined
  if (!response.ok) throw new Error(`关卡数据读取失败 (${response.status})`)
  return parseLevel(await response.json())
}
