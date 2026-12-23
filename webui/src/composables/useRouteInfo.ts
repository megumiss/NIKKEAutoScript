import { computed } from 'vue'
import { useRoute } from 'vue-router'

// 路由派生的页面判定，壳组件与视图共用。
export function useRouteInfo() {
  const route = useRoute()
  const selectedName = computed(() => String(route.params.name || ''))
  const selectedPage = computed(() => String(route.params.page || ''))
  const selectedTask = computed(() => String(route.params.task || ''))
  const isDashboard = computed(() => route.path === '/')
  const isManage = computed(() => route.path === '/manage')
  const isSettings = computed(() => route.path === '/settings')
  const isResources = computed(() => route.path === '/resources')
  const isDeploy = computed(() => route.path === '/deploy')
  const isLogs = computed(() => route.path === '/logs')
  const isHelpers = computed(() => route.path.startsWith('/helpers'))
  const helperTab = computed(() => String(route.params.tab || 'lost-sector'))
  const helperSub = computed(() => String(route.params.sub || ''))
  const isTools = computed(() => route.path.startsWith('/tools'))
  const lostSectorId = computed(() => (isHelpers.value && helperTab.value === 'lost-sector' ? helperSub.value : ''))
  const toolsTab = computed(() => String(route.params.tab || 'hosts'))
  const isLinks = computed(() => route.path === '/links')
  const isAbout = computed(() => route.path === '/about')
  const isWorkspace = computed(() => Boolean(selectedName.value))
  return { selectedName, selectedPage, selectedTask, isDashboard, isManage, isSettings, isResources, isDeploy, isLogs, isHelpers, helperTab, helperSub, isTools, lostSectorId, toolsTab, isLinks, isAbout, isWorkspace }
}
