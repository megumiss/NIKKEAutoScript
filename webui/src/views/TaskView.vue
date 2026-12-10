<script setup lang="ts">
import { computed, defineAsyncComponent, watch } from 'vue'
import { storeToRefs } from 'pinia'
import AppComboSelect from '../components/AppComboSelect.vue'
import AppIcon from '../components/AppIcon.vue'
import AppSelect from '../components/AppSelect.vue'
import LinkifiedText from '../components/LinkifiedText.vue'
import LiveLog from '../components/LiveLog.vue'
import CampaignPanel from '../components/CampaignPanel.vue'
import CampaignSettingsGroup from '../components/CampaignSettingsGroup.vue'
import CampaignNotice from '../components/CampaignNotice.vue'
import FieldItemTable from '../components/config/FieldItemTable.vue'
import FieldNotify from '../components/config/FieldNotify.vue'
import FieldPathPicker from '../components/config/FieldPathPicker.vue'
import FieldPriority from '../components/config/FieldPriority.vue'
import FieldVddStatus from '../components/config/FieldVddStatus.vue'
import { highlightTextarea, isStructuredTextarea, onTextareaInput, vAutosize } from '../composables/useTextarea'
import { useRouteInfo } from '../composables/useRouteInfo'
import { useEventStageRefresh } from '../composables/useEventStageRefresh'
import { t } from '../i18n'
import { onTextInput } from '../utils'
import { useBlaBindBotStore } from '../stores/blaBindBot'
import { useBlaLoginStore } from '../stores/blaLogin'
import { useInstancesStore } from '../stores/instances'
import { useToastStore } from '../stores/toast'
import { useWorkspaceStore } from '../stores/workspace'

// ECharts is only needed by one statistics field.  Loading it on
// demand keeps normal configuration and scheduler pages within the first-load
// budget defined by the UI plan.
const FieldInterception = defineAsyncComponent(() => import('../components/config/FieldInterception.vue'))
const InterceptionDailyEditor = defineAsyncComponent(() => import('../components/config/InterceptionDailyEditor.vue'))

const { selectedPage, selectedTask } = useRouteInfo()
const workspace = useWorkspaceStore()
useEventStageRefresh()
const { schemaReady, collapsed, activeGroup, taskSchema, importBusy, notifyTestBusy, physicalBusy, serialDevices, serialDevicesBusy, vddBusy } = storeToRefs(workspace)
const { clientOptions, selectedClientName, clientPlaceholder } = storeToRefs(workspace)
const { isWideField, save, saveValue, datetimeValue, scheduleDatetimeSave, flushDatetimeSave, clearField, pickedPath, importInterception, testNotify, saveNotifyConfig, saveNotifyRaw, startTool, physicalResolution, loadSerialDevices, refreshMonitors, vddSet, loadClientProfiles, applyClientProfile } = workspace
const instancesStore = useInstancesStore()
const { lifecycle } = instancesStore
const selectedInstance = computed(() => instancesStore.instances.find(item => item.name === workspace.selectedName))
const isCollectibleDeveloping = computed(() => selectedPage.value === 'tool' && selectedTask.value === 'AutoMainCollectible')
const isCampaign = computed(() => selectedPage.value === 'tool' && selectedTask.value === 'AutoMainStory')
const configGroups = computed(() => (taskSchema.value?.groups || [])
  .filter((group: any) => !isCampaign.value || group.key !== 'CampaignSettings'))
const { blaLoginBusy } = storeToRefs(useBlaLoginStore())
const { startBlaLogin } = useBlaLoginStore()
const { bindBusy } = storeToRefs(useBlaBindBotStore())
const { openBind } = useBlaBindBotStore()
const toast = useToastStore()

const serialDeviceOptions = computed(() => serialDevices.value.map(device => ({ value: device.serial, label: `${device.serial} (${device.status})` })))

function groupId(group: any) { return `group-${group.key}` }
function onSelectOpen(field: any) { if (field.key.endsWith('.ScreenNumber')) refreshMonitors(field) }
function onViewScroll(event: Event) {
  const groups = taskSchema.value?.groups || []
  if (!groups.length) return
  let current = groups[0].key
  for (const group of groups) {
    const el = document.getElementById(groupId(group))
    if (el && el.getBoundingClientRect().top <= 140) current = group.key
  }
  activeGroup.value = current
}
function jumpToGroup(group: any) { activeGroup.value = group.key; document.getElementById(groupId(group))?.scrollIntoView({ behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth', block: 'start' }) }
// 客户端列表只在 PC 端设置里用到，按任务切换时刷新，避免每次实例加载都扫描 %APPDATA%。
watch(selectedTask, task => { if (task === 'PCClient') loadClientProfiles() }, { immediate: true })
</script>

<template>
  <section class="view" :class="{ 'tool-view': selectedPage === 'tool', 'campaign-view': isCampaign }" @scroll.passive="onViewScroll">
    <div class="task-layout" :class="{ 'developing-layout': isCollectibleDeveloping }">
      <div>
        <article v-if="taskSchema" class="card task-hero">
          <div class="task-icon"><AppIcon :name="selectedPage === 'tool' ? 'designtools' : 'gear'" :size="22" /></div>
          <div style="flex:1"><h2>{{ taskSchema?.name || selectedTask }}{{ selectedTask === 'PhysicalDevice' ? '(BETA)' : '' }}</h2><div class="sub">{{ isCollectibleDeveloping ? t('开发中') : taskSchema?.help || '' }}</div></div>
          <button v-if="selectedPage === 'tool' && (!isCollectibleDeveloping || selectedInstance?.state === 1)" class="btn" :class="selectedInstance?.state === 1 ? 'danger' : 'primary'" @click="selectedInstance?.state === 1 ? lifecycle('stop') : startTool()"><template v-if="selectedInstance?.state === 1"><AppIcon name="stop" :size="14" /> {{ t('停止') }}</template><template v-else><AppIcon name="play" :size="14" /> {{ t('启动') }}</template></button>
        </article>
        <!-- 未选中任务时原空白 hero 没有信息量，换成引导提示（移动端任务列表收在右侧抽屉里） -->
        <article v-else class="card group-card">
          <div class="group-body special-empty" style="padding:16px 22px">{{ selectedPage === 'tool' ? t('请从列表选择工具') : t('请从任务列表选择任务') }}</div>
        </article>
        <article v-if="isCollectibleDeveloping" class="card development-placeholder" role="status">
          <AppIcon name="designtools" :size="40" />
          <h3>{{ t('开发中') }}</h3>
          <p>{{ t('自动主线收集品功能正在开发中，暂不开放使用。') }}</p>
        </article>
        <CampaignNotice v-if="isCampaign" />
        <CampaignSettingsGroup v-if="isCampaign" />
        <CampaignPanel v-if="isCampaign" :name="workspace.selectedName" />
        <div v-if="!isCollectibleDeveloping" class="cfg-groups">
          <article v-for="group in configGroups" :id="groupId(group)" :key="group.key" class="card group-card" :class="{ collapsed: collapsed[group.key] }">
            <button class="group-head" @click="collapsed[group.key] = !collapsed[group.key]">
              <div class="group-title">
                <h4>{{ group.name }}</h4>
                <div v-if="group.help" class="group-help"><LinkifiedText :text="group.help" /></div>
              </div>
              <span class="group-summary">›</span>
            </button>
            <div class="group-body">
              <div v-if="selectedTask === 'BlaAuth' && group.key === 'BlaAuth'" class="field">
                <div class="field-label"><div class="fname">{{ t('登录获取 Cookie（BETA）') }}</div><div class="fhelp">{{ t('使用NKAS设置-账号设置中的LiPass账号自动登录妮游社，成功后自动填写 Cookie 和 XCommonParams；如出现滑块验证码，在弹窗中的图片上拖动完成。') }}</div></div>
                <div class="field-control"><button class="btn primary" :disabled="blaLoginBusy" @click="startBlaLogin"><AppIcon name="key" :size="14" /> {{ blaLoginBusy ? t('登录中…') : t('一键登录') }}</button></div>
              </div>
              <div v-if="selectedTask === 'BlaAuth' && group.key === 'BlaAuth'" class="field">
                <div class="field-label"><div class="fname">{{ t('绑定到 Bot') }}</div><div class="fhelp">{{ t('绑定步骤：① 私聊机器人发送 #妮姬 账号 绑定，获取 10 分钟内有效、仅可使用一次的绑定链接；② 切到该账号所在实例，点本按钮并粘贴完整链接确认绑定；③ 若提示缺少 game_uid 或 Cookie 已失效，请先重新「一键登录」再绑定。') }}</div></div>
                <div class="field-control"><button class="btn" :disabled="bindBusy" @click="openBind"><AppIcon name="external" :size="14" /> {{ t('绑定到 Bot') }}</button></div>
              </div>
              <template v-for="field in group.fields" :key="field.key">
                <div v-if="field.key.endsWith('.PCClientInfo.LauncherPath')" class="field">
                  <div class="field-label"><div class="fname">{{ t('选择游戏客户端') }}</div><div class="fhelp">{{ t('列出本机检测到的可用游戏客户端，选择后会覆盖下方的启动器路径和游戏路径。') }}</div></div>
                  <div class="field-control">
                    <AppSelect :model-value="selectedClientName" :options="clientOptions" :placeholder="clientPlaceholder" :empty-text="t('未检测到可用客户端')" :disabled="field.display !== 'show'" @change="applyClientProfile" @open="loadClientProfiles"/>
                  </div>
                </div>
                <InterceptionDailyEditor v-if="field.widget === 'interception_stone_charts' && field.data_endpoint && field.special_data?.csv_path && field.special_data.today"
                  :key="field.data_endpoint" :stats="field.special_data" :endpoint="field.data_endpoint" @updated="field.special_data = $event" />
                <!-- 通知渠道自带整行布局（标题与渠道下拉同行），不吃通用的 field 结构 -->
                <FieldNotify v-if="field.widget === 'notify_channel'" :field="field" :data="field.special_data" :scope="workspace.selectedName" :disabled="field.display !== 'show'" :busy="notifyTestBusy" @save="(payload: any) => saveNotifyConfig(field, payload)" @save-raw="(value: string) => saveNotifyRaw(field, value)" @test="testNotify"/>
                <div v-else :id="`field-${field.key}`" class="field" :class="{ 'field-wide': isWideField(field) }">
                  <div class="field-label"><div class="fname">{{ field.title }}</div><div v-if="field.help" class="fhelp"><LinkifiedText :text="field.help" /></div></div>
                  <div class="field-control">
                    <label v-if="field.widget === 'checkbox'" class="switch"><input type="checkbox" :checked="field.value" :disabled="field.display !== 'show'" @change="save(field, $event)"><span class="slider"></span></label>
                    <AppSelect v-else-if="field.widget === 'select'" :model-value="field.value" :options="field.options" :disabled="field.display !== 'show'" @change="(value: any) => saveValue(field, value).catch(() => {})" @open="onSelectOpen(field)"/>
                    <template v-else-if="field.path_picker">
                      <div class="path-field">
                        <input type="text" :value="field.value" :readonly="field.display !== 'show'" @input="onTextInput(field, $event)" @change="save(field, $event)">
                        <FieldPathPicker :value="field.value" :picker="field.path_picker" :disabled="field.display !== 'show'" @picked="pickedPath(field, $event)" @error="toast.error = $event"/>
                      </div>
                    </template>
                    <div v-else-if="field.widget === 'textarea'" class="code-wrap" :class="{ 'code-wrap-resizable': isStructuredTextarea(field) }">
                      <pre v-if="isStructuredTextarea(field)" class="code-highlight" v-html="highlightTextarea(field)"></pre>
                      <textarea v-autosize :class="{ 'code-input': isStructuredTextarea(field), 'textarea-mono': field.mode !== 'text' }" :value="field.value" :readonly="field.display !== 'show'" :inputmode="field.mode === 'url' ? 'url' : 'text'" spellcheck="false" @input="onTextareaInput(field, $event)" @change="save(field, $event)"></textarea>
                    </div>
                    <FieldItemTable v-else-if="field.widget === 'item_table'" :data="field.special_data" :loading="!field.special_data"/>
                    <FieldPriority v-else-if="field.widget === 'priority'" :value="field.value" :options="field.options" :disabled="field.display !== 'show'" :placeholder="t('添加')" @change="(value: string) => saveValue(field, value).catch(() => {})"/>
                    <FieldInterception v-else-if="field.widget === 'interception_stone_import'" :widget="field.widget" :busy="Boolean(importBusy[field.key])" @import="importInterception(field, $event)" @error="toast.error = $event"/>
                    <FieldInterception v-else-if="field.widget === 'interception_stone_charts'" :key="field.data_endpoint" :widget="field.widget" :data="field.special_data"/>
                    <template v-else-if="field.widget === 'datetime'">
                      <div class="dt-field">
                        <input type="datetime-local" :value="datetimeValue(field.value)" :readonly="field.display !== 'show'" @input="scheduleDatetimeSave(field, $event)" @blur="flushDatetimeSave(field, $event)">
                        <button v-if="field.display === 'show'" type="button" class="dt-clear" :title="t('清空')" @mousedown.prevent @click="clearField(field)"><AppIcon name="x" :size="12" /></button>
                      </div>
                    </template>
                    <AppComboSelect v-else-if="field.widget === 'combobox'" :input-id="`input-${field.key}`" :label="field.title" :model-value="field.value" :options="field.options" :disabled="field.display !== 'show'" @update:model-value="(value: string) => field.value = value" @change="(value: string) => saveValue(field, value).catch(() => {})"/>
                    <AppComboSelect v-else-if="field.key.endsWith('.Serial')" :model-value="field.value" :options="serialDeviceOptions" :loading="serialDevicesBusy" :loading-text="t('查询中…')" :empty-text="t('未检测到设备')" :disabled="field.display !== 'show'" @update:model-value="(v: string) => field.value = v" @change="(v: string) => saveValue(field, v).catch(() => {})" @dropdown="loadSerialDevices"/>
                    <input v-else :type="field.key.endsWith('.Password') ? 'password' : 'text'" :value="field.value" :readonly="field.display !== 'show'" @input="onTextInput(field, $event)" @change="save(field, $event)">
                  </div>
                </div>
                <div v-if="field.key.endsWith('.Vdd.VddAutoManage')" class="field">
                  <div class="field-label"><div class="fname">{{ t('手动管理VDD屏幕') }}</div><div class="fhelp">{{ t('启用或禁用虚拟屏幕，可以手动测试安装的驱动是否能够使用，或者当自动管理未生效时手动设置屏幕状态。') }}</div></div>
                  <div class="field-control">
                    <div style="display:flex;gap:8px">
                      <button class="btn primary" :disabled="vddBusy" @click="vddSet('enable')"><AppIcon name="play" :size="14" /> {{ t('启动虚拟屏幕') }}</button>
                      <button class="btn danger" :disabled="vddBusy" @click="vddSet('disable')"><AppIcon name="stop" :size="14" /> {{ t('禁用虚拟屏幕') }}</button>
                    </div>
                  </div>
                </div>
                <FieldVddStatus v-if="field.key.endsWith('.Vdd.VddAutoManage')" :type="workspace.vddTypeValue()" :scope="workspace.selectedName" :busy="vddBusy" />
              </template>
              <div v-if="group.key === 'PhysicalDevice'" class="field">
                <div class="field-label"><div class="fname">{{ t('分辨率控制') }}</div><div class="fhelp">{{ t('手动将设备分辨率设为 720x1280（DPI 240）并锁定竖屏，或还原为原生分辨率与屏幕方向。') }}</div></div>
                <div class="field-control" style="display:flex;gap:8px">
                  <button class="btn primary" :disabled="Boolean(physicalBusy)" @click="physicalResolution('set')"><AppIcon name="monitor" :size="14" /> {{ physicalBusy === 'set' ? t('设置中…') : t('设置分辨率') }}</button>
                  <button class="btn" :disabled="Boolean(physicalBusy)" @click="physicalResolution('reset')"><AppIcon name="undo" :size="14" /> {{ physicalBusy === 'reset' ? t('还原中…') : t('还原分辨率') }}</button>
                </div>
              </div>
            </div>
          </article>
        </div>
        <article v-if="selectedTask && schemaReady && !taskSchema" class="card group-card">
          <div class="group-body special-empty" style="padding:16px 22px">{{ t('未知任务') }}: {{ selectedTask }}</div>
        </article>
        <LiveLog v-if="selectedPage === 'tool' && !isCollectibleDeveloping" class="tool-log" />
      </div>
      <aside v-if="!isCollectibleDeveloping" class="card anchor-nav">
        <div class="side-label">{{ t('本页分组') }}</div>
        <button v-if="isCampaign" class="anchor-nav-item" :class="{ active: activeGroup === 'CampaignSettings' }" @click="jumpToGroup({ key: 'CampaignSettings' })">{{ t('推图设置') }}</button>
        <button v-for="group in configGroups" :key="group.key" class="anchor-nav-item" :class="{ active: activeGroup === group.key }" @click="jumpToGroup(group)">{{ group.name }}</button>
      </aside>
    </div>
  </section>
</template>

<style scoped>
.task-layout.developing-layout { grid-template-columns: minmax(0, 1100px); }
.development-placeholder {
  display: flex;
  flex: 1;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  min-height: 240px;
  padding: 32px 24px;
  text-align: center;
}
.development-placeholder h3 { color: var(--text); font-size: 20px; }
.development-placeholder p { color: var(--text-2); font-size: 13px; line-height: 1.8; }
</style>
