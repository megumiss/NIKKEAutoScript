import { api } from '../api/client'
import { t } from '../i18n'
import router from '../router'
import { useToastStore } from '../stores/toast'

export type ResourceComponentKey = 'campaign' | 'lost-sector'

const notifiedRemotes = new Map<string, string>()

/**
 * 仅检查扩展资源远端是否有更新，不触发任何下载；发现新版本时弹出常驻提示并引导前往「资源」页。
 *
 * 默认按（模块 + 远端版本/提交号）在当前会话内去重，避免切换页面反复弹窗；
 * 点击启动自动推图等主动操作可传 `force: true` 确保每次启动都能提示。
 */
export async function checkResourceUpdate(
  component: ResourceComponentKey,
  options: { force?: boolean; warnMissing?: boolean } = {},
): Promise<any | null> {
  try {
    const result: any = await api.get('/api/resource')
    const mod = result?.local?.modules?.[component]
    const toast = useToastStore()
    if (!mod?.installed) {
      if (options.warnMissing) {
        const msg = component === 'campaign'
          ? t('尚未下载剧情自动推图资源，请前往「资源」页下载')
          : t('尚未下载迷失地区资源，请前往「资源」页下载')
        toast.notify(msg, 'error', 0, {
          label: t('前往资源管理'),
          run: () => router.push(`/resources?component=${encodeURIComponent(component)}`),
        })
      }
      return result
    }
    if (result?.condition === 'outdated') {
      const remoteId = String(result?.remote?.sha || result?.remote?.version || 'outdated')
      if (options.force || notifiedRemotes.get(component) !== remoteId) {
        notifiedRemotes.set(component, remoteId)
        toast.notify(t('扩展资源有新版本可用，可在资源页更新'), 'ok', 0, {
          label: t('前往资源管理'),
          run: () => router.push(`/resources?component=${encodeURIComponent(component)}`),
        })
      }
    }
    return result
  } catch {
    return null
  }
}
