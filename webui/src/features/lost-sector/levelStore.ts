import type { LevelDefinition } from './model'

const DATABASE_NAME = 'nkas-lost-sector-v2'
const STORE_NAME = 'levels'
const DATABASE_VERSION = 1

/** 打开浏览器内关卡覆盖数据库。数据库名升级到 v2，隔离旧 schema v1 的导入数据。 */
function openDatabase(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DATABASE_NAME, DATABASE_VERSION)
    request.onupgradeneeded = () => {
      if (!request.result.objectStoreNames.contains(STORE_NAME)) request.result.createObjectStore(STORE_NAME, { keyPath: 'id' })
    }
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(request.error || new Error('IndexedDB unavailable'))
    request.onblocked = () => reject(new Error('IndexedDB blocked'))
  })
}

/** 在单个事务内执行 IndexedDB 请求并确保连接关闭。 */
async function run<T>(mode: IDBTransactionMode, operation: (store: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const database = await openDatabase()
  try {
    return await new Promise<T>((resolve, reject) => {
      const transaction = database.transaction(STORE_NAME, mode)
      const request = operation(transaction.objectStore(STORE_NAME))
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(request.error || new Error('IndexedDB request failed'))
    })
  } finally {
    database.close()
  }
}

/** 读取浏览器内全部 v2 自主导入关卡。 */
export async function listImportedLevels(): Promise<LevelDefinition[]> {
  return run<LevelDefinition[]>('readonly', store => store.getAll() as IDBRequest<LevelDefinition[]>)
}

/** 按稳定关卡 ID 读取 v2 导入数据，供直接路由和刷新恢复使用。 */
export async function getImportedLevel(id: string): Promise<LevelDefinition | undefined> {
  return run<LevelDefinition | undefined>('readonly', store => store.get(id) as IDBRequest<LevelDefinition | undefined>)
}

/** 以原子 IndexedDB 写入保存完整 v2 关卡包，同 ID 再次导入时显式替换。 */
export async function saveImportedLevel(level: LevelDefinition): Promise<void> {
  await run<IDBValidKey>('readwrite', store => store.put(level))
}
