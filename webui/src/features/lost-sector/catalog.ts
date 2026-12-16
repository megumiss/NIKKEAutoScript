import { demoLevel } from './data/demo'
import { getImportedLevel } from './levelStore'
import { parseLevel, type LevelDefinition } from './model'

export const SECTOR_IDS = [
  '1', '2', '3', '4', '5', 'ex-01', '6', '7', '8', '9', '10', 'ex-02',
  '11', '12', '13', 'ex-03', '14', 'ex-04', 'ex-05', '15', '16', '17', '18', 'ex-06',
  '19', '20', '21', 'ex-07', '22', 'ex-08', '23', '24', '25', 'ex-09', '26', 'ex-10',
  'ex-11', 'ex-12', 'ex-13', 'ex-14', '27', 'ex-15', '28', 'ex-16', '29', 'ex-17', '30', '31',
]

/** 返回与游戏列表一致的双语显示编号，URL 编号和游戏顺序分开保存。 */
export function sectorLabel(id: string): string {
  return id.startsWith('ex-') ? `EX-${id.slice(3)}` : `SECTOR ${id}`
}

/** 优先读取用户覆盖包，再按稳定 ID 动态加载内置关卡；内置演示仍保持独立入口。 */
export async function loadLevel(id: string): Promise<LevelDefinition | undefined> {
  if (id === demoLevel.id) return demoLevel
  const imported = await getImportedLevel(id)
  if (imported) return imported
  const url = `${import.meta.env.BASE_URL}lost-sector/sectors/${encodeURIComponent(id)}.json`
  const response = await fetch(url)
  if (response.status === 404) return undefined
  if (!response.ok) throw new Error(`关卡数据读取失败 (${response.status})`)
  return parseLevel(await response.json())
}
