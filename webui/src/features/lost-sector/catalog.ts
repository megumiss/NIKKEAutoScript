import { getImportedLevel } from './levelStore'
import { parseLevel, type CatalogDefinition, type LevelDefinition } from './model'

export const SECTOR_IDS = [
  '1', '2', '3', '4', '5', 'ex-01', '6', '7', '8', '9', '10', 'ex-02',
  '11', '12', '13', 'ex-03', '14', 'ex-04', 'ex-05', '15', '16', '17', '18', 'ex-06',
  '19', '20', '21', 'ex-07', '22', 'ex-08', '23', '24', '25', 'ex-09', '26', 'ex-10',
  'ex-11', 'ex-12', 'ex-13', 'ex-14', '27', 'ex-15', '28', 'ex-16', '29', 'ex-17', '30', '31',
]

const LOST_SECTOR_DATA_URL = '/static/lost-sector'
const CATALOG_URL = `${LOST_SECTOR_DATA_URL}/catalog.json`

/** 返回与游戏列表一致的双语显示编号，URL 编号和游戏顺序分开保存。 */
export function sectorLabel(id: string): string {
  return id.startsWith('ex-') ? `EX-${id.slice(3)}` : `SECTOR ${id}`
}

/** 读取不包含逐帧数据的目录索引，供图鉴首屏展示 48 关规模与特征。 */
export async function loadCatalog(): Promise<CatalogDefinition> {
  const response = await fetch(CATALOG_URL, { cache: 'no-cache' })
  if (!response.ok) throw new Error(`目录数据读取失败 (${response.status})`)
  const catalog = await response.json() as CatalogDefinition
  if (catalog.schemaVersion !== 2 || !Array.isArray(catalog.levels)) throw new Error('目录数据版本不受支持')
  return catalog
}

/** 优先读取浏览器内导入的 v2 关卡，再按稳定 ID 请求静态攻略包。 */
export async function loadLevel(id: string): Promise<LevelDefinition | undefined> {
  try {
    const imported = await getImportedLevel(id)
    if (imported) return parseLevel(imported)
  } catch {
    // IndexedDB 不可用时继续回退到静态关卡，避免影响只读模式。
  }
  const url = `${LOST_SECTOR_DATA_URL}/sectors/${encodeURIComponent(id)}.json`
  const response = await fetch(url, { cache: 'no-cache' })
  if (response.status === 404) return undefined
  if (!response.ok) throw new Error(`关卡数据读取失败 (${response.status})`)
  return parseLevel(await response.json())
}
